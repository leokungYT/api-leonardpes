# -*- coding: utf-8 -*-
"""Player ID -> Name/OVR resolver with persistent local JSON cache."""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import requests

DEFAULT_PLAYER_CACHE = Path(__file__).resolve().parents[1] / "player_cache.json"
DEFAULT_PLAYER_INDEX = Path(__file__).resolve().parents[1] / "player_index.json"
EFHUB_PLAYER_INDEX_URL = "https://efhub.com/search/player-index.json"
# Bounded single-line <title> match first to avoid O(N^2) DOTALL backtracking on large non-player HTML pages.
_TITLE_TAG_RE = re.compile(r"<title[^>]*>([^<]{1,256})</title>", re.I)
_TITLE_OVR_RE = re.compile(r"^\s*([^—–|\r\n]{1,120}?)\s*[—–-]\s*(\d{1,3})\s*OVR\b", re.I)
_PLAYER_TYPE_RE = re.compile(r'\\?"playerType\\?"\s*:\s*(\d+)')
_PLAYER_TYPE_MAP = {
    1: "STANDARD",
    2: "FEATURED",
    3: "TRENDING",
    4: "LEGENDARY",
    5: "EPIC",
    6: "HIGHLIGHT",
    7: "BIG_TIME",
    8: "SHOW_TIME",
}
_LOCK = threading.Lock()
_SAVE_LOCK = threading.Lock()
_INDEX_SYNC_LOCK = threading.Lock()
_MEM_CACHE: Optional[Dict[str, Dict[str, Any]]] = None
_INDEX_CACHE: Optional[Dict[str, Dict[str, Any]]] = None

# Shared bounded executor + single-flight dedup + circuit breaker to prevent 16x8=128 thread storms.
_EFHUB_EXECUTOR_LOCK = threading.Lock()
_EFHUB_EXECUTOR: Optional[ThreadPoolExecutor] = None
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT: Dict[int, Future] = {}
_NEG_CACHE: Dict[int, float] = {}
_EFHUB_COOLDOWN_UNTIL: float = 0.0
_EFHUB_FAIL_STREAK: int = 0
_INDEX_SYNC_COOLDOWN_UNTIL: float = 0.0


def infer_card_type_from_id(pid: int) -> str:
    """Infer card type directly from Konami's 64-bit ``gameplayer_id.id`` bitfield."""
    val = int(pid or 0)
    if val < 10_000_000:
        return "STANDARD"
    b40 = val >> 40
    if b40 == 0:
        return "STANDARD"
    if b40 == 0x10:
        return "LEGENDARY"
    if 0x30 <= b40 <= 0x3F:
        return "TRENDING"
    if b40 == 0x50:
        return "EPIC"
    if b40 == 0x51:
        return "BIG_TIME"
    if b40 == 0x60:
        return "HIGHLIGHT"
    if b40 == 0x61:
        return "SHOW_TIME"
    return "FEATURED"


def _get_index_cache(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    global _INDEX_CACHE
    target = path if path is not None else DEFAULT_PLAYER_INDEX
    if target == DEFAULT_PLAYER_INDEX and _INDEX_CACHE is not None:
        return _INDEX_CACHE
    data: Dict[str, Dict[str, Any]] = {}
    if target.is_file():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    if target == DEFAULT_PLAYER_INDEX:
        _INDEX_CACHE = data
    return data


def sync_player_index_from_server(
    url: str = EFHUB_PLAYER_INDEX_URL,
    path: Optional[Path] = None,
    timeout: int = 20,
) -> Dict[str, Any]:
    """Download the full eFootball player catalog directly from the server into ``player_index.json``."""
    global _INDEX_CACHE
    target = path if path is not None else DEFAULT_PLAYER_INDEX
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
    r.raise_for_status()
    payload = r.json()

    out: Dict[str, Dict[str, Any]] = {}
    counts: Dict[str, int] = {}

    if isinstance(payload, list):
        for row in payload:
            if not isinstance(row, dict):
                continue
            pid = int(row.get("i") or 0)
            if pid <= 0:
                continue
            ct = infer_card_type_from_id(pid)
            counts[ct] = counts.get(ct, 0) + 1
            out[str(pid)] = {
                "name": str(row.get("e") or f"Player #{pid}"),
                "ovr": int(row.get("o") or 0),
                "card_type": ct,
            }
    elif isinstance(payload, dict) and isinstance(payload.get("i"), list):
        ids_arr = payload.get("i") or []
        names_arr = payload.get("e") or []
        ovrs_arr = payload.get("o") or []
        name_idx_arr = payload.get("n")
        seq = 0
        n_names = len(names_arr)
        for k, raw_pid in enumerate(ids_arr):
            try:
                pid = int(raw_pid or 0)
            except (TypeError, ValueError):
                continue
            if pid <= 0:
                continue
            name_val = ""
            if isinstance(name_idx_arr, list) and k < len(name_idx_arr):
                n_ref = int(name_idx_arr[k])
                if n_ref < 0:
                    if seq < n_names:
                        name_val = str(names_arr[seq] or "")
                    seq += 1
                elif n_ref < n_names:
                    name_val = str(names_arr[n_ref] or "")
            elif k < n_names:
                name_val = str(names_arr[k] or "")
            ovr_val = 0
            if isinstance(ovrs_arr, list) and k < len(ovrs_arr):
                try:
                    ovr_val = int(ovrs_arr[k] or 0)
                except (TypeError, ValueError):
                    ovr_val = 0
            ct = infer_card_type_from_id(pid)
            counts[ct] = counts.get(ct, 0) + 1
            out[str(pid)] = {
                "name": name_val or f"Player #{pid}",
                "ovr": ovr_val,
                "card_type": ct,
            }
    else:
        raise ValueError("Unexpected player index payload")

    with _LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(target)
        if target == DEFAULT_PLAYER_INDEX:
            _INDEX_CACHE = out

    return {"total": len(out), "counts": counts}


def _get_mem_cache(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    global _MEM_CACHE
    target = path if path is not None else DEFAULT_PLAYER_CACHE
    if target != DEFAULT_PLAYER_CACHE:
        return _load_cache(target)
    if _MEM_CACHE is None:
        _MEM_CACHE = _load_cache(target)
    return _MEM_CACHE


def _load_cache(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    target = path if path is not None else DEFAULT_PLAYER_CACHE
    if not target.is_file():
        return {}
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(cache: Dict[str, Dict[str, Any]], path: Optional[Path] = None) -> None:
    target = path if path is not None else DEFAULT_PLAYER_CACHE
    snapshot = dict(cache)
    with _SAVE_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(target)


def _get_efhub_executor() -> ThreadPoolExecutor:
    global _EFHUB_EXECUTOR
    with _EFHUB_EXECUTOR_LOCK:
        if _EFHUB_EXECUTOR is None:
            _EFHUB_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="efhub")
        return _EFHUB_EXECUTOR


def ensure_player_index_best_effort(timeout: int = 5) -> bool:
    """Populate ``player_index.json`` once on demand so live scans resolve locally instead of scraping."""
    global _INDEX_SYNC_COOLDOWN_UNTIL
    if _INDEX_CACHE:
        return True
    with _INDEX_SYNC_LOCK:
        if _get_index_cache():
            return True
        now = time.time()
        if now < _INDEX_SYNC_COOLDOWN_UNTIL:
            return False
        try:
            sync_player_index_from_server(timeout=timeout)
            return bool(_INDEX_CACHE)
        except Exception:
            _INDEX_SYNC_COOLDOWN_UNTIL = now + 300.0
            return False


def _fallback_player(pid: int) -> Dict[str, Any]:
    return {"name": f"Player #{pid}", "ovr": 0, "card_type": infer_card_type_from_id(pid)}


def _record_efhub_failure(severe: bool = False) -> None:
    global _EFHUB_FAIL_STREAK, _EFHUB_COOLDOWN_UNTIL
    _EFHUB_FAIL_STREAK += 2 if severe else 1
    if _EFHUB_FAIL_STREAK >= 4:
        _EFHUB_COOLDOWN_UNTIL = time.time() + 60.0


def _fetch_efhub_player(pid: int, timeout: int = 5) -> Dict[str, Any]:
    global _EFHUB_FAIL_STREAK
    now = time.time()
    if now < _EFHUB_COOLDOWN_UNTIL:
        return _fallback_player(pid)

    url = f"https://efootballhub.net/efootball23/player/{int(pid)}"
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
    except Exception:
        _record_efhub_failure(severe=False)
        return _fallback_player(pid)

    if r.status_code != 200:
        _record_efhub_failure(severe=r.status_code in (403, 429, 503))
        return _fallback_player(pid)

    text = r.text or ""
    head = text[:16384]
    if "Just a moment" in head or "cf-browser-verification" in head:
        _record_efhub_failure(severe=True)
        return _fallback_player(pid)

    tag_m = _TITLE_TAG_RE.search(head)
    title_str = tag_m.group(1) if tag_m else ""
    ovr_m = _TITLE_OVR_RE.search(title_str) if title_str else None
    if not ovr_m:
        _record_efhub_failure(severe=False)
        return _fallback_player(pid)

    _EFHUB_FAIL_STREAK = 0
    name = re.sub(r"\s+", " ", ovr_m.group(1)).strip()
    ovr = int(ovr_m.group(2))
    pt_m = _PLAYER_TYPE_RE.search(text[:250000])
    pt_num = int(pt_m.group(1)) if pt_m else (1 if int(pid) < 10_000_000 else 6)
    card_type = _PLAYER_TYPE_MAP.get(pt_num, infer_card_type_from_id(pid))
    return {"name": name, "ovr": ovr, "card_type": card_type}


def resolve_players(player_ids: Iterable[int], cache_path: Optional[Path] = None) -> Dict[int, Dict[str, Any]]:
    """Resolve eFootball ``gameplayer_id.id`` values to ``{name, ovr, card_type}`` using cache + server index + eFHUB."""
    target_cache = cache_path if cache_path is not None else DEFAULT_PLAYER_CACHE
    unique_ids: List[int] = sorted({int(pid) for pid in player_ids if int(pid) > 0})
    if not unique_ids:
        return {}

    now = time.time()
    snapshot_to_save: Optional[Dict[str, Dict[str, Any]]] = None
    with _LOCK:
        cache = _get_mem_cache(target_cache)
        idx_cache = _get_index_cache()
        missing: List[int] = []
        updated_std = False
        for pid in unique_ids:
            key = str(pid)
            entry = cache.get(key)
            if entry is None:
                if key in idx_cache:
                    cache[key] = dict(idx_cache[key])
                    updated_std = True
                elif now >= _NEG_CACHE.get(pid, 0.0):
                    missing.append(pid)
            elif not entry.get("card_type"):
                entry["card_type"] = infer_card_type_from_id(pid)
                updated_std = True
        if updated_std:
            snapshot_to_save = dict(cache)

    if snapshot_to_save is not None:
        _save_cache(snapshot_to_save, target_cache)

    if missing and time.time() >= _EFHUB_COOLDOWN_UNTIL:
        ex = _get_efhub_executor()
        futs: Dict[int, Future] = {}

        def _fetch_one(pid: int) -> Dict[str, Any]:
            try:
                return _fetch_efhub_player(pid)
            except Exception:
                return _fallback_player(pid)
            finally:
                with _INFLIGHT_LOCK:
                    _INFLIGHT.pop(pid, None)

        with _INFLIGHT_LOCK:
            for pid in missing:
                fut = _INFLIGHT.get(pid)
                if fut is None:
                    fut = ex.submit(_fetch_one, pid)
                    _INFLIGHT[pid] = fut
                futs[pid] = fut

        fetched: Dict[str, Dict[str, Any]] = {}
        neg_now = time.time()
        neg_updates: List[int] = []
        for pid, fut in futs.items():
            try:
                v = fut.result(timeout=12)
            except Exception:
                v = _fallback_player(pid)
            if v.get("ovr", 0) > 0 or not str(v.get("name", "")).startswith("Player #"):
                fetched[str(pid)] = v
            else:
                neg_updates.append(pid)

        save_after: Optional[Dict[str, Dict[str, Any]]] = None
        with _LOCK:
            if neg_updates:
                exp = neg_now + 180.0
                for pid in neg_updates:
                    _NEG_CACHE[pid] = exp
                if len(_NEG_CACHE) > 20000:
                    _NEG_CACHE.clear()
            if fetched:
                cache = _get_mem_cache(target_cache)
                cache.update(fetched)
                save_after = dict(cache)

        if save_after is not None:
            _save_cache(save_after, target_cache)

    with _LOCK:
        cache = _get_mem_cache(target_cache)
        return {
            pid: dict(cache[str(pid)]) if str(pid) in cache else _fallback_player(pid)
            for pid in unique_ids
        }
