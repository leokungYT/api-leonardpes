# -*- coding: utf-8 -*-
"""Team / Player Checker for ``accounts/*.dat`` (single-ID inspection & batch player scan)."""
from __future__ import annotations

import io
import json
import random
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
from ..models.dat_account import PesDatAccount
from .dat_vault import list_vault_items
from .id_creator import DEFAULT_OUTPUT_DIR
from .reroll_runner import load_proxies_text, parse_proxy_lines

DEFAULT_TEAM_CACHE = Path(__file__).resolve().parents[1] / "team_cache.json"
_TEAM_CACHE_LOCK = threading.Lock()
_TEAM_MEM_CACHE: Optional[Dict[str, Dict[str, Any]]] = None
_TEAM_LAST_FLUSH: float = 0.0
_TEAM_DIRTY: bool = False


def _overlay_card_types(data: Dict[str, Dict[str, Any]]) -> None:
    pc = _get_mem_cache(DEFAULT_PLAYER_CACHE)
    if not pc:
        return
    for entry in data.values():
        players = entry.get("players") or []
        for pl in players:
            pid_str = str(pl.get("id") or "")
            info = pc.get(pid_str)
            if info and info.get("card_type") and str(pl.get("type") or "NORMAL") in ("NORMAL", "STANDARD", ""):
                pl["type"] = info["card_type"]


def _load_team_cache(cache_path: Path = DEFAULT_TEAM_CACHE) -> Dict[str, Dict[str, Any]]:
    global _TEAM_MEM_CACHE
    if cache_path == DEFAULT_TEAM_CACHE and _TEAM_MEM_CACHE is not None:
        return _TEAM_MEM_CACHE
    data: Dict[str, Dict[str, Any]] = {}
    if cache_path.is_file():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    _overlay_card_types(data)
    if cache_path == DEFAULT_TEAM_CACHE:
        _TEAM_MEM_CACHE = data
    return data


def _flush_team_cache(force: bool = False, cache_path: Path = DEFAULT_TEAM_CACHE) -> None:
    global _TEAM_LAST_FLUSH, _TEAM_DIRTY
    with _TEAM_CACHE_LOCK:
        if not _TEAM_DIRTY or _TEAM_MEM_CACHE is None:
            return
        now = time.time()
        if not force and (now - _TEAM_LAST_FLUSH) < 3.0:
            return
        try:
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(_TEAM_MEM_CACHE, ensure_ascii=False), encoding="utf-8")
            tmp.replace(cache_path)
            _TEAM_LAST_FLUSH = now
            _TEAM_DIRTY = False
        except Exception:
            pass


def _save_team_entry(info: Dict[str, Any], cache_path: Path = DEFAULT_TEAM_CACHE, flush_now: bool = False) -> None:
    global _TEAM_DIRTY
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
    with _TEAM_CACHE_LOCK:
        cache = _load_team_cache(cache_path)
        cache[code] = entry
        _TEAM_DIRTY = True
    _flush_team_cache(force=flush_now, cache_path=cache_path)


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


def list_player_catalog(
    card_types: str = "",
    search: str = "",
    include_standard: bool = False,
) -> Dict[str, Any]:
    """List known players from ``player_index.json`` + ``player_cache.json`` + ownership counts from ``team_cache.json``."""
    pc = _get_mem_cache(DEFAULT_PLAYER_CACHE)
    idx_cache = _get_index_cache()
    with _TEAM_CACHE_LOCK:
        tc = _load_team_cache()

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
        items.append({
            "id": pid,
            "name": name,
            "ovr": ovr,
            "card_type": ct,
            "owned_count": int(owned_counts.get(pid, 0)),
        })

    items.sort(key=lambda x: (x["owned_count"] > 0, priority.get(x["card_type"], 0), x["ovr"], x["owned_count"]), reverse=True)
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
) -> Dict[str, Any]:
    """Instantly match already-cached teams in ``team_cache.json`` without network calls."""
    with _TEAM_CACHE_LOCK:
        cache = _load_team_cache()

    terms = [t.strip().lower() for t in (query or "").split(",") if t.strip()]
    results: List[Dict[str, Any]] = []
    for code, entry in cache.items():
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
        "cached_total": len(cache),
        "matched_total": len(results),
        "items": results[:300],
        "matched_codes": [r["user_code"] for r in results],
    }


def export_matched_zip(user_codes: List[str], root: Path = DEFAULT_OUTPUT_DIR) -> bytes:
    """Create a ZIP archive in memory containing ``.dat`` files for the given ``user_codes``."""
    buf = io.BytesIO()
    seen = set()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for raw_code in user_codes:
            code = (raw_code or "").strip().upper()
            if not code or code in seen:
                continue
            seen.add(code)
            fp = find_dat_by_user_code(code, root=root)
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


def find_dat_by_user_code(user_code: str, root: Path = DEFAULT_OUTPUT_DIR) -> Optional[Path]:
    """Find a ``.dat`` file matching ``user_code`` inside ``root`` (recursive)."""
    code = (user_code or "").strip().upper()
    if not code or not root.is_dir():
        return None
    exact = root / f"{code}.dat"
    if exact.is_file():
        return exact
    for p in root.rglob("*.dat"):
        if code in p.stem.upper():
            return p
    return None


def check_single_team(
    user_code: str,
    use_proxy: bool = False,
    timeout_sec: int = 15,
    root: Path = DEFAULT_OUTPUT_DIR,
) -> Dict[str, Any]:
    """Check team players for one ``user_code`` in ``accounts/``."""
    fp = find_dat_by_user_code(user_code, root=root)
    if fp is None:
        raise FileNotFoundError(f"ไม่พบไฟล์ .dat ของ {user_code} ใน {root}")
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


@dataclass
class TeamScanConfig:
    query: str = ""
    max_files: int = 0       # 0 = all
    min_stars: int = 0       # 0 = any stars
    card_types: List[str] = field(default_factory=list)
    target_ids: List[int] = field(default_factory=list)
    match_mode: str = "any"  # "any" or "all"
    skip_empty: bool = True
    workers: int = 16
    use_proxy: bool = True
    timeout_sec: int = 15


class TeamCheckManager:
    """Thread-safe batch scanner that inspects team players across ``accounts/``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()

        self.running: bool = False
        self.paused: bool = False
        self.started_at: float = 0.0
        self.config = TeamScanConfig()

        self.total_files: int = 0
        self.scanned_count: int = 0
        self.matched_count: int = 0
        self.fail_count: int = 0

        self.results: Deque[Dict[str, Any]] = deque(maxlen=150)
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
            proxies = parse_proxy_lines(load_proxies_text()) if cfg.use_proxy else []
            if proxies:
                random.shuffle(proxies)

            dat_files = sorted(
                (p for p in DEFAULT_OUTPUT_DIR.rglob("*.dat") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            ) if DEFAULT_OUTPUT_DIR.is_dir() else []
            if cfg.max_files > 0:
                dat_files = dat_files[: cfg.max_files]
            if not dat_files:
                raise ValueError(f"ไม่พบไฟล์ .dat ใน {DEFAULT_OUTPUT_DIR}")

            self._stop_event.clear()
            self._pause_event.set()
            self.running = True
            self.paused = False
            self.started_at = time.time()
            self.config = cfg
            self.total_files = len(dat_files)
            self.scanned_count = 0
            self.matched_count = 0
            self.fail_count = 0
            self.results.clear()
            self.logs.clear()

        self._log(f"เริ่มเช็คนักเตะในทีม: {len(dat_files)} ไฟล์ | คำค้น='{cfg.query or 'ทั้งหมด/ตัวแรร์'}'")
        self._thread = threading.Thread(target=self._run_loop, args=(cfg, dat_files, proxies), daemon=True)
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

    def _run_loop(self, cfg: TeamScanConfig, dat_files: List[Path], proxies: List[str]) -> None:
        terms = [t.strip().lower() for t in cfg.query.split(",") if t.strip()]
        idx = 0
        idx_lock = threading.Lock()
        w_count = max(1, min(64, cfg.workers))

        def _next_file() -> Optional[Path]:
            nonlocal idx
            with idx_lock:
                if self._stop_event.is_set() or idx >= len(dat_files):
                    return None
                p = dat_files[idx]
                idx += 1
                return p

        bad_proxies: set = set()
        bad_lock = threading.Lock()
        rotate_proxies = [p for p in proxies if "p.webshare.io" in p]
        other_proxies = [p for p in proxies if "p.webshare.io" not in p]
        ordered_proxies = rotate_proxies + other_proxies
        max_attempts = 8 if ordered_proxies else 1

        def _worker(wid: int) -> None:
            cursor = wid
            n_ord = len(ordered_proxies)
            n_rot = len(rotate_proxies)

            while not self._stop_event.is_set():
                self._pause_event.wait()
                fp = _next_file()
                if fp is None:
                    break
                try:
                    acc = PesDatAccount.from_file(fp)
                except Exception:
                    with self._lock:
                        self.scanned_count += 1
                        self.fail_count += 1
                    continue

                ok = False
                last_err = ""
                for attempt in range(max_attempts):
                    if self._stop_event.is_set():
                        break
                    px: Optional[str] = None
                    if n_rot and attempt % 2 == 0:
                        px = rotate_proxies[attempt % n_rot]
                    elif n_ord:
                        for step in range(min(8, n_ord)):
                            cand = ordered_proxies[(cursor + attempt + step) % n_ord]
                            if cand not in bad_proxies:
                                px = cand
                                break
                        if px is None:
                            px = rotate_proxies[0] if n_rot else ordered_proxies[(cursor + attempt) % n_ord]
                    cursor += w_count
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
                        if getattr(exc, "category", "") == "account_invalid":
                            break
                    except Exception as exc:
                        last_err = str(exc)
                        if px and "p.webshare.io" not in px and ("ProxyError" in last_err or "Tunnel connection failed" in last_err or "ConnectTimeout" in last_err):
                            with bad_lock:
                                bad_proxies.add(px)

                if not ok and not self._stop_event.is_set():
                    with self._lock:
                        self.scanned_count += 1
                        self.fail_count += 1
                    self._log(f"[W{wid + 1}] FAIL {acc.user_code}: {last_err[:90]}")

        try:
            with ThreadPoolExecutor(max_workers=w_count) as ex:
                futs = [ex.submit(_worker, i) for i in range(w_count)]
                for f in futs:
                    f.result()
        finally:
            _flush_team_cache(force=True)
            with self._lock:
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
                "elapsed_sec": elapsed,
                "total_files": self.total_files,
                "scanned_count": self.scanned_count,
                "matched_count": self.matched_count,
                "fail_count": self.fail_count,
                "results": list(self.results),
                "logs": list(self.logs)[:60],
            }
