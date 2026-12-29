# -*- coding: utf-8 -*-
"""Player ID -> Name/OVR resolver with persistent local JSON cache."""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List

import requests

DEFAULT_PLAYER_CACHE = Path(__file__).resolve().parents[1] / "player_cache.json"
DEFAULT_PLAYER_INDEX = Path(__file__).resolve().parents[1] / "player_index.json"
EFHUB_PLAYER_INDEX_URL = "https://efhub.com/search/player-index.json"
_TITLE_RE = re.compile(r"<title>(.*?)\s*[—–-]\s*(\d+)\s*OVR\s*\|", re.I | re.S)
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
_MEM_CACHE: Optional[Dict[str, Dict[str, Any]]] = None
_INDEX_CACHE: Optional[Dict[str, Dict[str, Any]]] = None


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


def _get_index_cache(path: Path = DEFAULT_PLAYER_INDEX) -> Dict[str, Dict[str, Any]]:
    global _INDEX_CACHE
    if path == DEFAULT_PLAYER_INDEX and _INDEX_CACHE is not None:
        return _INDEX_CACHE
    data: Dict[str, Dict[str, Any]] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
        except Exception:
            data = {}
    if path == DEFAULT_PLAYER_INDEX:
        _INDEX_CACHE = data
    return data


def sync_player_index_from_server(
    url: str = EFHUB_PLAYER_INDEX_URL,
    path: Path = DEFAULT_PLAYER_INDEX,
    timeout: int = 20,
) -> Dict[str, Any]:
    """Download the full eFootball player catalog directly from the server into ``player_index.json``."""
    global _INDEX_CACHE
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
    r.raise_for_status()
    arr = r.json()
    if not isinstance(arr, list):
        raise ValueError("Unexpected player index payload")

    out: Dict[str, Dict[str, Any]] = {}
    counts: Dict[str, int] = {}
    for row in arr:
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

    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        if path == DEFAULT_PLAYER_INDEX:
            _INDEX_CACHE = out

    return {"total": len(out), "counts": counts}


def _get_mem_cache(path: Path = DEFAULT_PLAYER_CACHE) -> Dict[str, Dict[str, Any]]:
    global _MEM_CACHE
    if path != DEFAULT_PLAYER_CACHE:
        return _load_cache(path)
    if _MEM_CACHE is None:
        _MEM_CACHE = _load_cache(path)
    return _MEM_CACHE


def _load_cache(path: Path = DEFAULT_PLAYER_CACHE) -> Dict[str, Dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_cache(cache: Dict[str, Dict[str, Any]], path: Path = DEFAULT_PLAYER_CACHE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _fetch_efhub_player(pid: int, timeout: int = 6) -> Dict[str, Any]:
    url = f"https://efootballhub.net/efootball23/player/{int(pid)}"
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
    if r.status_code != 200:
        return {"name": f"Player #{pid}", "ovr": 0, "card_type": "STANDARD"}
    m = _TITLE_RE.search(r.text)
    pt_m = _PLAYER_TYPE_RE.search(r.text)
    pt_num = int(pt_m.group(1)) if pt_m else (1 if int(pid) < 10_000_000 else 6)
    card_type = _PLAYER_TYPE_MAP.get(pt_num, "STANDARD" if int(pid) < 10_000_000 else "HIGHLIGHT")
    if m:
        name = re.sub(r"\s+", " ", m.group(1)).strip()
        ovr = int(m.group(2))
        return {"name": name, "ovr": ovr, "card_type": card_type}
    return {"name": f"Player #{pid}", "ovr": 0, "card_type": card_type}


def resolve_players(player_ids: Iterable[int], cache_path: Path = DEFAULT_PLAYER_CACHE) -> Dict[int, Dict[str, Any]]:
    """Resolve eFootball ``gameplayer_id.id`` values to ``{name, ovr, card_type}`` using cache + server index + eFHUB."""
    unique_ids: List[int] = sorted({int(pid) for pid in player_ids if int(pid) > 0})
    with _LOCK:
        cache = _get_mem_cache(cache_path)
        idx_cache = _get_index_cache()
        missing = []
        updated_std = False
        for pid in unique_ids:
            key = str(pid)
            entry = cache.get(key)
            if entry is None:
                if key in idx_cache:
                    cache[key] = dict(idx_cache[key])
                    updated_std = True
                else:
                    missing.append(pid)
            elif not entry.get("card_type"):
                entry["card_type"] = infer_card_type_from_id(pid)
                updated_std = True
        if updated_std:
            _save_cache(cache, cache_path)

    if missing:
        fetched: Dict[str, Dict[str, Any]] = {}

        def _one(pid: int):
            try:
                return str(pid), _fetch_efhub_player(pid)
            except Exception:
                return str(pid), {"name": f"Player #{pid}", "ovr": 0, "card_type": infer_card_type_from_id(pid)}

        with ThreadPoolExecutor(max_workers=min(8, len(missing))) as ex:
            for k, v in ex.map(_one, missing):
                if v.get("ovr", 0) > 0 or not v["name"].startswith("Player #"):
                    fetched[k] = v

        if fetched:
            with _LOCK:
                cache = _get_mem_cache(cache_path)
                cache.update(fetched)
                _save_cache(cache, cache_path)

    with _LOCK:
        cache = _get_mem_cache(cache_path)
        return {
            pid: cache.get(str(pid), {"name": f"Player #{pid}", "ovr": 0, "card_type": infer_card_type_from_id(pid)})
            for pid in unique_ids
        }
