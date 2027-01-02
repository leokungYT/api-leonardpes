# -*- coding: utf-8 -*-
"""Team / Player Checker for ``accounts/*.dat`` (single-ID inspection & batch player scan)."""
from __future__ import annotations

import io
import json
import random
import re
import threading
import time
import zipfile
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from ..client.pes_http import PesApiError, PesHttpClient, ProtocolConfig
from ..client.player_db import (
    DEFAULT_PLAYER_CACHE,
    _get_index_cache,
    _get_mem_cache,
    infer_card_type_from_id,
    sync_player_index_from_server,
)
from ..models.dat_account import PesDatAccount, extract_user_code_from_filename, has_any_dat_file, iter_dat_files
from .dat_vault import (
    DEFAULT_GACHA_HIT_DIR,
    DEFAULT_GACHA_NORANDOM_DIR,
    DEFAULT_INBOX_DIR,
    DEFAULT_PES_INPUT_DIR,
    list_vault_items,
)
from .id_creator import DEFAULT_GEN_DIR, DEFAULT_OUTPUT_DIR
from .reroll_runner import load_proxies_text, parse_proxy_lines

DEFAULT_TEAM_CACHE = Path(__file__).resolve().parents[1] / "team_cache.json"
_TEAM_CACHE_LOCK = threading.Lock()
_TEAM_FLUSH_LOCK = threading.Lock()
_TEAM_MEM_CACHE: Optional[Dict[str, Dict[str, Any]]] = None
_TEAM_LAST_FLUSH: float = 0.0
_TEAM_DIRTY: bool = False


def _overlay_card_types(data: Dict[str, Dict[str, Any]]) -> None:
    pc = _get_mem_cache()
    if not pc:
        return
    for entry in data.values():
        players = entry.get("players") or []
        for pl in players:
            pid_str = str(pl.get("id") or "")
            info = pc.get(pid_str)
            if info and info.get("card_type") and str(pl.get("type") or "NORMAL") in ("NORMAL", "STANDARD", ""):
                pl["type"] = info["card_type"]


def _load_team_cache(cache_path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    global _TEAM_MEM_CACHE
    target = cache_path if cache_path is not None else DEFAULT_TEAM_CACHE
    if target == DEFAULT_TEAM_CACHE and _TEAM_MEM_CACHE is not None:
        return _TEAM_MEM_CACHE
    data: Dict[str, Dict[str, Any]] = {}
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    _overlay_card_types(data)
    if target == DEFAULT_TEAM_CACHE:
        _TEAM_MEM_CACHE = data
    return data


def _flush_team_cache(force: bool = False, cache_path: Optional[Path] = None) -> None:
    global _TEAM_LAST_FLUSH, _TEAM_DIRTY
    target = cache_path if cache_path is not None else DEFAULT_TEAM_CACHE
    snapshot: Optional[Dict[str, Dict[str, Any]]] = None
    with _TEAM_CACHE_LOCK:
        if not _TEAM_DIRTY or _TEAM_MEM_CACHE is None:
            return
        now = time.time()
        if not force and (now - _TEAM_LAST_FLUSH) < 10.0:
            return
        snapshot = dict(_TEAM_MEM_CACHE)
        _TEAM_LAST_FLUSH = now
        _TEAM_DIRTY = False

    with _TEAM_FLUSH_LOCK:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(target)
        except Exception:
            with _TEAM_CACHE_LOCK:
                _TEAM_DIRTY = True


def _save_team_entry(info: Dict[str, Any], cache_path: Optional[Path] = None, flush_now: bool = False) -> None:
    global _TEAM_DIRTY
    target = cache_path if cache_path is not None else DEFAULT_TEAM_CACHE
    code = str(info.get("user_code") or "").strip().upper()
    if not code:
        return
    entry = {
        "user_code": code,
        "coins": int(info.get("coins") or 0),
        "gp": int(info.get("gp") or 0),
        "total_players": int(info.get("total_players") or 0),
        "special_count": int(info.get("special_count") or 0),
        "players": info.get("players") or [],
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    custom_snapshot: Optional[Dict[str, Dict[str, Any]]] = None
    with _TEAM_CACHE_LOCK:
        cache = _load_team_cache(target)
        cache[code] = entry
        if target == DEFAULT_TEAM_CACHE:
            _TEAM_DIRTY = True
        else:
            custom_snapshot = dict(cache)
    if custom_snapshot is not None:
        with _TEAM_FLUSH_LOCK:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_suffix(".tmp")
                tmp.write_text(json.dumps(custom_snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                tmp.replace(target)
            except Exception:
                pass
    else:
        _flush_team_cache(force=flush_now, cache_path=target)


def normalize_card_type(raw_type: Any) -> str:
    t = str(raw_type or "NORMAL").upper().replace("-", "_").replace(" ", "_")
    if "BIG" in t and "TIME" in t:
        return "BIG_TIME"
    if "SHOW" in t and "TIME" in t:
        return "SHOW_TIME"
    if "EPIC" in t:
        return "EPIC"
    if "LEGEND" in t:
        return "LEGENDARY"
    if "HIGHLIGHT" in t:
        return "HIGHLIGHT"
    if "FEATURE" in t:
        return "FEATURED"
    if "TREND" in t:
        return "TRENDING"
    if t in ("NORMAL", "STANDARD", ""):
        return "STANDARD"
    return t


def filter_players_by_criteria(
    players: List[Dict[str, Any]],
    terms: Optional[List[str]] = None,
    min_stars: int = 0,
    card_types: Optional[List[str]] = None,
    target_ids: Optional[List[int]] = None,
) -> List[Dict[str, Any]]:
    allowed = {normalize_card_type(c) for c in (card_types or []) if c}
    want_ids = {int(pid) for pid in (target_ids or []) if int(pid) > 0}
    out: List[Dict[str, Any]] = []
    for p in players:
        pid = int(p.get("id") or 0)
        if want_ids:
            # Explicit card IDs selected: match exact ID (or additionally name terms if provided)
            if pid not in want_ids:
                continue
        else:
            if allowed and normalize_card_type(p.get("type")) not in allowed:
                continue
            if min_stars > 0 and int(p.get("stars") or 0) < min_stars:
                continue
        if terms and not any(t in str(p.get("name") or "").lower() for t in terms):
            continue
        out.append(p)
    return out


def match_account_players(
    players: List[Dict[str, Any]],
    terms: Optional[List[str]] = None,
    min_stars: int = 0,
    card_types: Optional[List[str]] = None,
    target_ids: Optional[List[int]] = None,
    match_mode: str = "any",
) -> Tuple[bool, List[Dict[str, Any]], int]:
    """Evaluate whether an account's ``players`` matches criteria (supports ``any`` and ``all`` modes)."""
    want_ids = [int(pid) for pid in (target_ids or []) if int(pid) > 0]
    clean_terms = [t.strip().lower() for t in (terms or []) if t.strip()]
    mode = "all" if str(match_mode or "any").lower() == "all" else "any"

    if want_ids:
        by_id = {int(p.get("id") or 0): p for p in players}
        hit_cards = [by_id[pid] for pid in want_ids if pid in by_id]
        if mode == "all":
            ok = len(hit_cards) == len(set(want_ids))
        else:
            ok = len(hit_cards) > 0
        return ok, hit_cards, len(hit_cards)

    if clean_terms and mode == "all":
        matched_list: List[Dict[str, Any]] = []
        seen_pids = set()
        terms_hit = 0
        allowed = {normalize_card_type(c) for c in (card_types or []) if c}
        for term in clean_terms:
            found_for_term = [
                p for p in players
                if term in str(p.get("name") or "").lower()
                and (not allowed or normalize_card_type(p.get("type")) in allowed)
                and (min_stars <= 0 or int(p.get("stars") or 0) >= min_stars)
            ]
            if found_for_term:
                terms_hit += 1
                for fp in found_for_term:
                    pid = int(fp.get("id") or 0)
                    if pid not in seen_pids:
                        seen_pids.add(pid)
                        matched_list.append(fp)
        return terms_hit == len(clean_terms), matched_list, terms_hit

    matched = filter_players_by_criteria(
        players,
        terms=clean_terms,
        min_stars=min_stars,
        card_types=card_types,
    )
    return bool(matched), matched, len(matched)


def _extract_pack_series(pid: int) -> Tuple[int, bool]:
    """Return ``(series_id, is_ai_dummy)`` extracted from Konami's 64-bit player ID."""
    val = int(pid or 0)
    if val < 10_000_000:
        return (0, False)
    ser = (val >> 28) & 0xFFF
    is_dummy = (val >> 40) == 0x51 and ser >= 0xF00
    return (ser, is_dummy)


def list_player_catalog(
    card_types: str = "",
    search: str = "",
    include_standard: bool = False,
    sort_by: str = "newest",
) -> Dict[str, Any]:
    """List known players from ``player_index.json`` + ``player_cache.json`` + ownership counts from ``team_cache.json``."""
    from .gacha_runner import get_cached_live_pickup_order

    pc = _get_mem_cache()
    idx_cache = _get_index_cache()
    with _TEAM_CACHE_LOCK:
        tc = _load_team_cache()
    live_order = get_cached_live_pickup_order()

    owned_counts: Counter = Counter()
    for entry in tc.values():
        seen_in_acc = set()
        for pl in entry.get("players") or []:
            pid = int(pl.get("id") or 0)
            if pid > 0 and pid not in seen_in_acc:
                seen_in_acc.add(pid)
                owned_counts[pid] += 1

    merged: Dict[str, Dict[str, Any]] = {}
    if idx_cache:
        merged.update(idx_cache)
    merged.update(pc)

    allowed = {normalize_card_type(c.strip()) for c in card_types.split(",") if c.strip()} if card_types else set()
    q = (search or "").strip().lower()
    priority = {"BIG_TIME": 7, "EPIC": 6, "SHOW_TIME": 5, "LEGENDARY": 4, "HIGHLIGHT": 3, "TRENDING": 2, "FEATURED": 1, "STANDARD": 0}

    items: List[Dict[str, Any]] = []
    sers_by_ct: Dict[str, set[int]] = {}
    for k, info in merged.items():
        try:
            pid = int(k)
        except ValueError:
            continue
        raw_ct = info.get("card_type") or infer_card_type_from_id(pid)
        ct = normalize_card_type(raw_ct)
        if not include_standard and ct == "STANDARD" and not allowed:
            continue
        if allowed and ct not in allowed:
            continue
        name = str(info.get("name") or f"Player #{pid}")
        if q and q not in name.lower() and q not in str(pid):
            continue
        idx_ovr = int((idx_cache.get(k) or {}).get("ovr") or 0)
        ovr = idx_ovr or int(info.get("ovr") or 0)
        ser, is_dummy = _extract_pack_series(pid)
        if not is_dummy:
            sers_by_ct.setdefault(ct, set()).add(ser)
        items.append({
            "id": pid,
            "name": name,
            "ovr": ovr,
            "card_type": ct,
            "owned_count": int(owned_counts.get(pid, 0)),
            "_ser": ser,
            "_dummy": is_dummy,
            "is_live": pid in live_order,
        })

    ser_rank: Dict[str, Dict[int, int]] = {
        ct: {s: idx for idx, s in enumerate(sorted(sers, reverse=True))}
        for ct, sers in sers_by_ct.items()
    }
    mode = (sort_by or "newest").strip().lower()
    if mode == "owned":
        items.sort(
            key=lambda x: (x["owned_count"] > 0, priority.get(x["card_type"], 0), x["ovr"], x["owned_count"]),
            reverse=True,
        )
    elif mode == "ovr":
        items.sort(
            key=lambda x: (
                not x["_dummy"],
                x["ovr"],
                priority.get(x["card_type"], 0),
                -ser_rank.get(x["card_type"], {}).get(x["_ser"], 99999),
            ),
            reverse=True,
        )
    else:
        # "newest": live Konami boxes first -> newest pack series rank per card_type -> rarity -> OVR
        items.sort(
            key=lambda x: (
                0 if x["is_live"] else 1,
                live_order.get(x["id"], 999999),
                1 if x["_dummy"] else 0,
                1 if x["card_type"] in ("LEGENDARY", "STANDARD") else 0,
                ser_rank.get(x["card_type"], {}).get(x["_ser"], 99999),
                -priority.get(x["card_type"], 0),
                -x["ovr"],
                -x["owned_count"],
            )
        )

    for it in items:
        it.pop("_ser", None)
        it.pop("_dummy", None)

    return {
        "total": len(items),
        "server_synced": bool(idx_cache),
        "server_total": len(idx_cache),
        "items": items[:1500] if not q else items[:500],
    }


def match_cached_teams(
    target_ids: Optional[List[int]] = None,
    query: str = "",
    card_types: Optional[List[str]] = None,
    match_mode: str = "any",
    min_stars: int = 0,
    min_coins: int = 0,
    skip_empty: bool = True,
    user_codes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Instantly match already-cached teams in ``team_cache.json`` without network calls."""
    with _TEAM_CACHE_LOCK:
        cache_items = list(_load_team_cache().items())
        cache_len = len(cache_items)

    allowed_codes: Optional[set[str]] = None
    if user_codes is not None:
        allowed_codes = {str(c).strip().upper() for c in user_codes if str(c).strip()}

    terms = [t.strip().lower() for t in (query or "").split(",") if t.strip()]
    results: List[Dict[str, Any]] = []
    cached_in_source = 0
    for code, entry in cache_items:
        norm_code = str(entry.get("user_code") or code).strip().upper()
        if allowed_codes is not None and norm_code not in allowed_codes and code.upper() not in allowed_codes:
            continue
        cached_in_source += 1
        coins = int(entry.get("coins") or 0)
        if min_coins > 0 and coins < min_coins:
            continue
        players = entry.get("players") or []
        is_hit, matched, hit_cnt = match_account_players(
            players,
            terms=terms,
            min_stars=min_stars,
            card_types=card_types,
            target_ids=target_ids,
            match_mode=match_mode,
        )
        if not is_hit and skip_empty:
            continue
        results.append({
            "user_code": entry.get("user_code") or code,
            "coins": coins,
            "gp": int(entry.get("gp") or 0),
            "total_players": int(entry.get("total_players") or len(players)),
            "matched_players": matched[:16] if matched else players[:10],
            "top_players": players[:10],
            "hit_count": hit_cnt,
            "ts": entry.get("ts") or "",
        })

    results.sort(
        key=lambda r: (
            r["hit_count"],
            max((int(p.get("ovr") or 0) for p in r["matched_players"]), default=0),
            r["coins"],
        ),
        reverse=True,
    )
    return {
        "cached_total": cache_len,
        "cached_in_source": cached_in_source,
        "source_total": len(allowed_codes) if allowed_codes is not None else cache_len,
        "matched_total": len(results),
        "items": results[:300],
        "matched_codes": [r["user_code"] for r in results],
    }


def resolve_team_source_dir(source: str = "accounts", folder_path: str = "") -> Path:
    """Resolve a folder bucket name or custom directory path for team scanning / capture."""
    key = (source or "accounts").strip()
    low = key.lower()
    if low in ("custom", "folder_custom"):
        fp_txt = (folder_path or "").strip()
        if not fp_txt:
            raise ValueError("กรุณาระบุ Path โฟลเดอร์ที่ต้องการ")
        p = Path(fp_txt).expanduser()
        if not p.is_dir():
            raise ValueError(f"ไม่พบโฟลเดอร์: {fp_txt}")
        return p
    if low.startswith("folder_"):
        low = low[len("folder_") :]
    elif low == "scan_accounts":
        low = "accounts"
    mapping = {
        "accounts": DEFAULT_OUTPUT_DIR,
        "gen": DEFAULT_GEN_DIR,
        "gacha_hit": DEFAULT_GACHA_HIT_DIR,
        "gacha_norandom": DEFAULT_GACHA_NORANDOM_DIR,
        "inbox": DEFAULT_INBOX_DIR,
        "pes-input": DEFAULT_PES_INPUT_DIR,
    }
    if low in mapping:
        return mapping[low]
    p = Path(key).expanduser()
    if p.is_dir():
        return p
    raise ValueError(f"ไม่พบโฟลเดอร์ต้นทาง: {source}")


_BRACKET_TAG_RE = re.compile(r"\[[^\]]*\]")
_PES_USER_CODE_RE = re.compile(r"[A-Z]{2,6}\d{6,14}")
_FOLDER_CODES_LOCK = threading.Lock()
_FOLDER_CODES_CACHE: Dict[str, Tuple[float, set[str], int]] = {}
_FOLDER_CODES_TTL_SEC = 15.0
_SCANNED_DIR_PATHS: Dict[str, Dict[str, Path]] = {}


def _record_scanned_dat_path(scan_root: Path, user_code: str, fp: Path) -> None:
    code = (user_code or "").strip().upper()
    if not code:
        return
    try:
        key = str(scan_root.resolve())
    except OSError:
        key = str(scan_root)
    with _FOLDER_CODES_LOCK:
        _SCANNED_DIR_PATHS.setdefault(key, {})[code] = fp
        cached = _FOLDER_CODES_CACHE.get(key)
        if cached is not None:
            cached[1].add(code)


def _extract_codes_from_dat_path(p: Path, allow_read: bool = False) -> List[str]:
    codes: List[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = val.strip().upper()
        if v and v not in seen and v != "ONLINE_USER_ID_DATA":
            seen.add(v)
            codes.append(v)

    stem_clean = _BRACKET_TAG_RE.sub("", p.stem).strip(" +-_.")
    if stem_clean and stem_clean.lower() != "online_user_id_data":
        up = stem_clean.upper()
        for m in _PES_USER_CODE_RE.findall(up):
            _add(m)
        plus_tail = stem_clean.split("+")[-1].strip(" +-_.")
        if plus_tail:
            _add(plus_tail)
            if "-" in plus_tail:
                _add(plus_tail.rsplit("-", 1)[-1])
        if "-" in stem_clean:
            _add(stem_clean.rsplit("-", 1)[-1])
        _add(stem_clean)
    elif allow_read:
        try:
            acc = PesDatAccount.from_file(p)
            if acc.user_code:
                _add(acc.user_code)
        except Exception:
            pass
    return codes


def build_dat_path_map(roots: List[Path]) -> Dict[str, Path]:
    """Build a single-pass ``user_code -> Path`` index across ``roots`` (earlier roots win)."""
    mapping: Dict[str, Path] = {}
    for target_root in roots:
        if not target_root or not target_root.is_dir():
            continue
        try:
            rkey = str(target_root.resolve())
        except OSError:
            rkey = str(target_root)
        with _FOLDER_CODES_LOCK:
            scanned = dict(_SCANNED_DIR_PATHS.get(rkey) or {})
        for c, fp in scanned.items():
            mapping.setdefault(c, fp)
        paths = iter_dat_files(target_root, recursive=True, sort=False)
        allow_read = len(paths) <= 1000
        for p in paths:
            for code in _extract_codes_from_dat_path(p, allow_read=allow_read):
                mapping.setdefault(code, p)
    return mapping


def collect_folder_user_codes(folder_dir: Path, force: bool = False) -> Tuple[set[str], int]:
    """Return ``(user_codes_set, total_dat_files)`` found inside ``folder_dir`` (briefly cached)."""
    if not folder_dir.is_dir():
        return set(), 0
    key = str(folder_dir.resolve())
    now = time.time()
    if not force:
        with _FOLDER_CODES_LOCK:
            cached = _FOLDER_CODES_CACHE.get(key)
            if cached and (now - cached[0]) < _FOLDER_CODES_TTL_SEC:
                extra = set((_SCANNED_DIR_PATHS.get(key) or {}).keys())
                return set(cached[1]) | extra, cached[2]

    paths = iter_dat_files(folder_dir, recursive=True, sort=False)
    allow_read = len(paths) <= 1500
    codes: set[str] = set()
    for p in paths:
        for c in _extract_codes_from_dat_path(p, allow_read=allow_read):
            codes.add(c)
    with _FOLDER_CODES_LOCK:
        extra = set((_SCANNED_DIR_PATHS.get(key) or {}).keys())
        codes |= extra
        _FOLDER_CODES_CACHE[key] = (time.time(), set(codes), len(paths))
    return codes, len(paths)


def export_matched_zip(
    user_codes: List[str],
    root: Optional[Path] = None,
    source: str = "",
    folder_path: str = "",
) -> bytes:
    """Create a ZIP archive in memory containing ``.dat`` files for the given ``user_codes``."""
    roots: List[Path] = []
    if root is not None:
        roots.append(root)
    else:
        if source or folder_path:
            try:
                roots.append(resolve_team_source_dir(source or "custom", folder_path))
            except ValueError:
                pass
        for r in (DEFAULT_OUTPUT_DIR, DEFAULT_GACHA_HIT_DIR, DEFAULT_GEN_DIR, DEFAULT_INBOX_DIR, DEFAULT_GACHA_NORANDOM_DIR):
            if r not in roots:
                roots.append(r)

    path_map = build_dat_path_map(roots)
    buf = io.BytesIO()
    seen = set()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for raw_code in user_codes:
            code = (raw_code or "").strip().upper()
            if not code or code in seen:
                continue
            seen.add(code)
            fp = path_map.get(code)
            if fp is not None and fp.is_file():
                zf.write(fp, arcname=fp.name)
    return buf.getvalue()


def list_accounts_with_teams(
    search: str = "",
    page: int = 1,
    page_size: int = 50,
    card_types: str = "",
    skip_empty: bool = False,
) -> Dict[str, Any]:
    """List ``.dat`` accounts from ``accounts/`` merged with cached team player lists."""
    with _TEAM_CACHE_LOCK:
        cache = _load_team_cache()

    allowed_types = [c.strip() for c in card_types.split(",") if c.strip()] if card_types else []
    q = (search or "").strip().lower()

    if allowed_types and skip_empty and cache:
        matched_codes = []
        for code, entry in cache.items():
            players = entry.get("players") or []
            if q and q not in code.lower() and not any(q in str(p.get("name") or "").lower() for p in players):
                continue
            filtered_p = filter_players_by_criteria(players, card_types=allowed_types)
            if filtered_p:
                matched_codes.append((code, filtered_p))
        matched_codes.sort(key=lambda x: max((int(p.get("ovr") or 0) for p in x[1]), default=0), reverse=True)
        total = len(matched_codes)
        start = max(0, (page - 1) * page_size)
        slice_items = matched_codes[start : start + page_size]
        enriched = []
        for code, filtered_p in slice_items:
            t = cache[code]
            enriched.append({
                "filename": f"{code}.dat",
                "user_code": code,
                "user_id": "",
                "team_cached": True,
                "coins": t.get("coins", 0),
                "gp": t.get("gp", 0),
                "total_players": t.get("total_players", 0),
                "special_count": t.get("special_count", 0),
                "players": filtered_p,
                "team_ts": t.get("ts", ""),
            })
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "cached_total": len(cache),
            "items": enriched,
        }

    offset = max(0, (page - 1) * page_size)
    vault = list_vault_items(bucket="accounts", search=search, limit=page_size, offset=offset)
    items = vault.get("items") or []

    if q and not items and cache:
        matched_codes = []
        for code, entry in cache.items():
            players = entry.get("players") or []
            if q in code.lower() or any(q in str(p.get("name") or "").lower() for p in players):
                matched_codes.append(code)
        if matched_codes:
            total = len(matched_codes)
            start = max(0, (page - 1) * page_size)
            slice_codes = matched_codes[start : start + page_size]
            items = [
                {
                    "filename": f"{c}.dat",
                    "user_code": c,
                    "user_id": "",
                    "coins": cache[c].get("coins", 0),
                }
                for c in slice_codes
            ]
            vault["total"] = total

    enriched = []
    for it in items:
        code = str(it.get("user_code") or "").strip().upper()
        t = cache.get(code)
        enriched.append({
            **it,
            "team_cached": t is not None,
            "coins": t.get("coins", it.get("coins", 0)) if t else it.get("coins", 0),
            "gp": t.get("gp", 0) if t else 0,
            "total_players": t.get("total_players", 0) if t else 0,
            "special_count": t.get("special_count", 0) if t else 0,
            "players": t.get("players", []) if t else [],
            "team_ts": t.get("ts", "") if t else "",
        })

    return {
        "total": vault.get("filtered_total", vault.get("total_files", len(enriched))),
        "page": page,
        "page_size": page_size,
        "cached_total": len(cache),
        "items": enriched,
    }


def find_dat_by_user_code(user_code: str, root: Optional[Path] = None) -> Optional[Path]:
    """Find a ``.dat`` file matching ``user_code`` inside ``root`` (or across vault buckets when ``root`` is None)."""
    code = (user_code or "").strip().upper()
    if not code:
        return None
    roots = [root] if root is not None else [
        DEFAULT_OUTPUT_DIR,
        DEFAULT_GACHA_HIT_DIR,
        DEFAULT_GEN_DIR,
        DEFAULT_INBOX_DIR_REF := (DEFAULT_OUTPUT_DIR.parent / "accounts_inbox"),
        DEFAULT_GACHA_NORANDOM_DIR,
    ]
    for target_root in roots:
        if not target_root.is_dir():
            continue
        exact = target_root / f"{code}.dat"
        if exact.is_file():
            return exact
        for p in iter_dat_files(target_root, recursive=True, sort=False):
            if code in p.stem.upper():
                return p
    return None


def check_single_team(
    user_code: str,
    use_proxy: bool = False,
    timeout_sec: int = 15,
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Check team players for one ``user_code`` in ``accounts/``."""
    target_root = root if root is not None else DEFAULT_OUTPUT_DIR
    fp = find_dat_by_user_code(user_code, root=target_root)
    if fp is None:
        raise FileNotFoundError(f"ไม่พบไฟล์ .dat ของ {user_code} ใน {target_root}")
    acc = PesDatAccount.from_file(fp)
    proxy: Optional[str] = None
    if use_proxy:
        pool = parse_proxy_lines(load_proxies_text())
        if pool:
            proxy = random.choice(pool)
    client = PesHttpClient(proxy=proxy, timeout=timeout_sec)
    res = client.get_team_players(acc)
    res["file_path"] = str(fp)
    _save_team_entry(res, flush_now=True)
    return res


class _ProxySelector:
    """Thread-safe round-robin proxy selector with temporary failure/throttle cooldown."""

    def __init__(self, proxies: List[str], max_cap: int = 6) -> None:
        self.rotate_proxies = [p for p in proxies if "p.webshare.io" in p]
        self.other_proxies = [p for p in proxies if "p.webshare.io" not in p]
        self.ordered_proxies = self.rotate_proxies + self.other_proxies
        self.max_attempts = min(max_cap, max(3, len(self.ordered_proxies))) if self.ordered_proxies else 1
        self._cooldown: Dict[str, float] = {}
        self._cursor: int = 0
        self._lock = threading.Lock()

    def pick(self, attempt: int) -> Optional[str]:
        if not self.ordered_proxies:
            return None
        n_ord = len(self.ordered_proxies)
        n_rot = len(self.rotate_proxies)
        now = time.time()
        if n_rot and attempt % 2 == 0:
            cand = self.rotate_proxies[attempt % n_rot]
            if self._cooldown.get(cand, 0.0) <= now:
                return cand
        with self._lock:
            for _ in range(n_ord):
                cand = self.ordered_proxies[self._cursor % n_ord]
                self._cursor += 1
                if self._cooldown.get(cand, 0.0) <= now:
                    return cand
            return min(self.ordered_proxies, key=lambda p: self._cooldown.get(p, 0.0))

    def mark_cooldown(self, proxy_url: Optional[str], err_msg: str) -> None:
        if not proxy_url:
            return
        is_rot = "p.webshare.io" in proxy_url
        is_throttle = "ERR_TEMP_UNAVAILABLE" in err_msg or "RATE_LIMIT" in err_msg or "TOO_MANY" in err_msg
        is_net = "ProxyError" in err_msg or "Tunnel connection failed" in err_msg or "ConnectTimeout" in err_msg
        if is_rot:
            sec = 2.0 if (is_throttle or is_net) else 0.5
        else:
            sec = 60.0 if is_throttle else (45.0 if is_net else 10.0)
        with self._lock:
            self._cooldown[proxy_url] = time.time() + sec


@dataclass
class TeamScanConfig:
    query: str = ""
    max_files: int = 0       # 0 = all
    min_stars: int = 0       # 0 = any stars
    card_types: List[str] = field(default_factory=list)
    target_ids: List[int] = field(default_factory=list)
    match_mode: str = "any"  # "any" or "all"
    skip_empty: bool = True
    only_uncached: bool = False
    workers: int = 16
    use_proxy: bool = True
    timeout_sec: int = 15
    source: str = "accounts"
    folder_path: str = ""


class TeamCheckManager:
    """Thread-safe batch scanner that inspects team players across ``accounts/``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()

        self.running: bool = False
        self.paused: bool = False
        self.scanning_files: bool = False
        self.started_at: float = 0.0
        self.config = TeamScanConfig()

        self.total_files: int = 0
        self.scanned_count: int = 0
        self.matched_count: int = 0
        self.fail_count: int = 0

        self.results: Deque[Dict[str, Any]] = deque(maxlen=150)
        self.matched_codes: List[str] = []
        self._matched_set: set[str] = set()
        self.logs: Deque[str] = deque(maxlen=120)
        self._thread: Optional[threading.Thread] = None

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self.logs.appendleft(f"[{ts}] {msg}")

    def start(self, cfg: TeamScanConfig) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("Team scan is already running")
            if not ProtocolConfig.load().is_ready:
                raise ValueError("protocol.json is not configured")
            src_dir = resolve_team_source_dir(cfg.source, cfg.folder_path)
            if not has_any_dat_file(src_dir, recursive=True):
                raise ValueError(f"ไม่พบไฟล์ .dat ใน {src_dir}")
            proxies = parse_proxy_lines(load_proxies_text()) if cfg.use_proxy else []
            if proxies:
                random.shuffle(proxies)

            self._stop_event.clear()
            self._pause_event.set()
            self.running = True
            self.paused = False
            self.scanning_files = True
            self.started_at = time.time()
            self.config = cfg
            self.total_files = 0
            self.scanned_count = 0
            self.matched_count = 0
            self.fail_count = 0
            self.results.clear()
            self.matched_codes.clear()
            self._matched_set.clear()
            self.logs.clear()

        self._log(f"เริ่มเช็คนักเตะในทีม ({src_dir.name}/) | คำค้น='{cfg.query or 'ทั้งหมด/ตัวแรร์'}' (กำลังรวบรวมไฟล์ .dat...)")
        self._thread = threading.Thread(target=self._run_loop, args=(cfg, proxies, src_dir), daemon=True)
        self._thread.start()

    def pause_toggle(self) -> bool:
        with self._lock:
            if not self.running:
                return False
            if self.paused:
                self.paused = False
                self._pause_event.set()
                self._log("ดำเนินการต่อ (Resumed)")
            else:
                self.paused = True
                self._pause_event.clear()
                self._log("พักชั่วคราว (Paused)")
            return self.paused

    def stop(self) -> None:
        with self._lock:
            if not self.running:
                return
            self._stop_event.set()
            self._pause_event.set()
            self._log("กำลังหยุดสแกน...")

    def _run_loop(self, cfg: TeamScanConfig, proxies: List[str], src_dir: Optional[Path] = None) -> None:
        terms = [t.strip().lower() for t in cfg.query.split(",") if t.strip()]
        idx = 0
        idx_lock = threading.Lock()
        w_count = max(1, min(256, cfg.workers))
        scan_root = src_dir or resolve_team_source_dir(cfg.source, cfg.folder_path)

        try:
            dat_files = iter_dat_files(scan_root, recursive=True, sort=False)
            if len(dat_files) <= 5000:
                dat_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            else:
                dat_files.sort(key=lambda p: str(p))
            if cfg.max_files > 0:
                dat_files = dat_files[: cfg.max_files]
            with self._lock:
                self.total_files = len(dat_files)
                self.scanning_files = False
            self._log(f"สแกนพบ {len(dat_files):,} ไฟล์ .dat | เริ่มรัน {w_count} workers")

            def _next_file() -> Optional[Path]:
                nonlocal idx
                with idx_lock:
                    if self._stop_event.is_set() or idx >= len(dat_files):
                        return None
                    p = dat_files[idx]
                    idx += 1
                    return p

            proxy_sel = _ProxySelector(proxies, max_cap=6)
            max_attempts = proxy_sel.max_attempts
            cached_snapshot: Dict[str, Dict[str, Any]] = {}
            if cfg.only_uncached:
                with _TEAM_CACHE_LOCK:
                    cached_snapshot = dict(_load_team_cache())

            def _worker(wid: int) -> None:
                while not self._stop_event.is_set():
                    self._pause_event.wait()
                    fp = _next_file()
                    if fp is None:
                        break
                    try:
                        acc = PesDatAccount.from_file(fp)
                        _record_scanned_dat_path(scan_root, acc.user_code, fp)
                    except Exception:
                        with self._lock:
                            self.scanned_count += 1
                            self.fail_count += 1
                        continue

                    if cfg.only_uncached:
                        cached_entry = cached_snapshot.get(acc.user_code.upper())
                        if cached_entry and cached_entry.get("players"):
                            players = cached_entry.get("players") or []
                            is_hit, matched, hit_cnt = match_account_players(
                                players,
                                terms=terms,
                                min_stars=cfg.min_stars,
                                card_types=cfg.card_types,
                                target_ids=cfg.target_ids,
                                match_mode=cfg.match_mode,
                            )
                            should_record = is_hit or not cfg.skip_empty
                            with self._lock:
                                self.scanned_count += 1
                                if is_hit:
                                    self.matched_count += 1
                                    uc_m = str(cached_entry.get("user_code") or acc.user_code).strip().upper()
                                    if uc_m and uc_m not in self._matched_set:
                                        self._matched_set.add(uc_m)
                                        self.matched_codes.append(uc_m)
                                if should_record:
                                    self.results.appendleft({
                                        "user_code": cached_entry.get("user_code") or acc.user_code,
                                        "coins": int(cached_entry.get("coins") or 0),
                                        "gp": int(cached_entry.get("gp") or 0),
                                        "total_players": int(cached_entry.get("total_players") or len(players)),
                                        "matched_players": matched[:12],
                                        "top_players": players[:10],
                                        "hit_count": hit_cnt,
                                        "ts": cached_entry.get("ts") or "",
                                    })
                            continue

                    ok = False
                    last_err = ""
                    for attempt in range(max_attempts):
                        if self._stop_event.is_set():
                            break
                        px = proxy_sel.pick(attempt)
                        try:
                            cli = PesHttpClient(proxy=px, timeout=cfg.timeout_sec)
                            info = cli.get_team_players(acc)
                            _save_team_entry(info)
                            players = info["players"]
                            is_hit, matched, hit_cnt = match_account_players(
                                players,
                                terms=terms,
                                min_stars=cfg.min_stars,
                                card_types=cfg.card_types,
                                target_ids=cfg.target_ids,
                                match_mode=cfg.match_mode,
                            )

                            should_record = is_hit or not cfg.skip_empty
                            with self._lock:
                                self.scanned_count += 1
                                if is_hit:
                                    self.matched_count += 1
                                    uc_m = str(info["user_code"] or "").strip().upper()
                                    if uc_m and uc_m not in self._matched_set:
                                        self._matched_set.add(uc_m)
                                        self.matched_codes.append(uc_m)
                                if should_record:
                                    self.results.appendleft({
                                        "user_code": info["user_code"],
                                        "coins": info["coins"],
                                        "gp": info["gp"],
                                        "total_players": info["total_players"],
                                        "matched_players": matched[:12],
                                        "top_players": players[:10],
                                        "hit_count": hit_cnt,
                                        "ts": time.strftime("%H:%M:%S"),
                                    })
                            if should_record:
                                show = matched[:4] if matched else players[:4]
                                names = ", ".join(f"{p['name']}({p['ovr']})" for p in show)
                                self._log(f"[W{wid + 1}] {info['user_code']} ({info['total_players']}คน): {names}")
                            ok = True
                            break
                        except PesApiError as exc:
                            last_err = str(exc)
                            if getattr(exc, "category", "") in ("permanent_account", "global_config", "account_invalid"):
                                break
                            proxy_sel.mark_cooldown(px, last_err)
                        except Exception as exc:
                            last_err = str(exc)
                            proxy_sel.mark_cooldown(px, last_err)

                        if attempt + 1 < max_attempts:
                            delay = min(2.0, 0.25 * (2 ** min(attempt, 3))) + random.uniform(0.05, 0.2)
                            if self._stop_event.wait(delay):
                                break

                    if not ok and not self._stop_event.is_set():
                        with self._lock:
                            self.scanned_count += 1
                            self.fail_count += 1
                        self._log(f"[W{wid + 1}] FAIL {acc.user_code}: {last_err[:90]}")

            with ThreadPoolExecutor(max_workers=w_count) as ex:
                futs = [ex.submit(_worker, i) for i in range(w_count)]
                for f in futs:
                    f.result()
        finally:
            _flush_team_cache(force=True)
            with self._lock:
                self.scanning_files = False
                self.running = False
                self.paused = False
            self._log(f"สแกนเสร็จสิ้น: {self.scanned_count}/{self.total_files} | เจอตรงเงื่อนไข {self.matched_count}")

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            elapsed = int(max(0.0, now - self.started_at)) if self.started_at else 0
            return {
                "running": self.running,
                "paused": self.paused,
                "scanning_files": self.scanning_files,
                "elapsed_sec": elapsed,
                "total_files": self.total_files,
                "scanned_count": self.scanned_count,
                "matched_count": self.matched_count,
                "fail_count": self.fail_count,
                "matched_codes": list(self.matched_codes),
                "results": list(self.results),
                "logs": list(self.logs)[:60],
            }
