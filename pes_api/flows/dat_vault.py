# -*- coding: utf-8 -*-
"""Vault, quarantine, deduplication, and batch import/export for PES ``.dat`` accounts."""
from __future__ import annotations

import io
import json
import os
import re
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..adb_bridge import PesAdbBridge
from ..models.dat_account import (
    PesDatAccount,
    count_dat_files_fast,
    extract_coin_tag,
    extract_user_code_from_filename,
    iter_dat_files,
)
from .id_creator import DEFAULT_GEN_DIR, DEFAULT_OUTPUT_DIR, DEFAULT_PES_INPUT_DIR

DEFAULT_FAILED_DIR = DEFAULT_OUTPUT_DIR.parent / "accounts_failed"
DEFAULT_INBOX_DIR = DEFAULT_OUTPUT_DIR.parent / "accounts_inbox"
DEFAULT_GACHA_HIT_DIR = DEFAULT_OUTPUT_DIR.parent / "accounts_gacha_hit"
DEFAULT_GACHA_NORANDOM_DIR = DEFAULT_OUTPUT_DIR.parent / "accounts_gacha_norandom"
DEFAULT_TUTORIAL_DIR = DEFAULT_OUTPUT_DIR.parent / "turtoral-dat"
MANIFEST_FILENAME = "failed_manifest.json"
MANIFEST_EVENTS_FILENAME = "failed_events.jsonl"
MAX_DAT_IMPORT_BYTES = 1024 * 1024
FAST_SCAN_THRESHOLD = 2000
COUNTS_CACHE_TTL_SEC = 15.0

_MANIFEST_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_COUNTS_CACHE: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_COUNTS_IN_FLIGHT: set[Tuple[str, str, str]] = set()
_STATS_CACHE: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def invalidate_vault_cache() -> None:
    """Clear cached vault counts and statistics after any file mutation."""
    with _CACHE_LOCK:
        _COUNTS_CACHE.clear()
        _STATS_CACHE.clear()


def get_cached_bucket_counts(
    accounts_dir: Optional[Path] = None,
    failed_dir: Optional[Path] = None,
    inbox_dir: Optional[Path] = None,
    refresh: bool = False,
    wait_sec: float = 0.25,
) -> Dict[str, Any]:
    """Return cached ``accounts`` / ``failed`` / ``inbox`` counts without blocking HTTP polling."""
    acc_dir = accounts_dir or DEFAULT_OUTPUT_DIR
    fail_dir = failed_dir or DEFAULT_FAILED_DIR
    inb_dir = inbox_dir or DEFAULT_INBOX_DIR
    key = (
        str(acc_dir.resolve()),
        str(fail_dir.resolve()),
        str(inb_dir.resolve()),
        str(DEFAULT_GEN_DIR.resolve()),
        str(DEFAULT_GACHA_HIT_DIR.resolve()),
        str(DEFAULT_GACHA_NORANDOM_DIR.resolve()),
        str(DEFAULT_TUTORIAL_DIR.resolve()),
    )
    now = time.time()

    with _CACHE_LOCK:
        cached = _COUNTS_CACHE.get(key)
        if cached and not refresh and (now - cached["ts"]) < COUNTS_CACHE_TTL_SEC:
            return {
                "accounts_total": cached["accounts_total"],
                "failed_total": cached["failed_total"],
                "inbox_total": cached["inbox_total"],
                "gen_total": cached.get("gen_total", 0),
                "gacha_hit_total": cached.get("gacha_hit_total", 0),
                "gacha_norandom_total": cached.get("gacha_norandom_total", 0),
                "tutorial_total": cached.get("tutorial_total", 0),
                "scanning": key in _COUNTS_IN_FLIGHT,
            }
        already_running = key in _COUNTS_IN_FLIGHT
        if not already_running:
            _COUNTS_IN_FLIGHT.add(key)

    done_evt = threading.Event()

    def _compute() -> None:
        try:
            a_cnt = count_dat_files_fast(acc_dir, recursive=True)
            f_cnt = count_dat_files_fast(fail_dir, recursive=True)
            i_cnt = count_dat_files_fast(inb_dir, recursive=True)
            g_cnt = count_dat_files_fast(DEFAULT_GEN_DIR, recursive=True)
            gh_cnt = count_dat_files_fast(DEFAULT_GACHA_HIT_DIR, recursive=True)
            gn_cnt = count_dat_files_fast(DEFAULT_GACHA_NORANDOM_DIR, recursive=True)
            tut_cnt = count_dat_files_fast(DEFAULT_TUTORIAL_DIR, recursive=True)
            with _CACHE_LOCK:
                _COUNTS_CACHE[key] = {
                    "accounts_total": a_cnt,
                    "failed_total": f_cnt,
                    "inbox_total": i_cnt,
                    "gen_total": g_cnt,
                    "gacha_hit_total": gh_cnt,
                    "gacha_norandom_total": gn_cnt,
                    "tutorial_total": tut_cnt,
                    "ts": time.time(),
                }
        finally:
            with _CACHE_LOCK:
                _COUNTS_IN_FLIGHT.discard(key)
            done_evt.set()

    if not already_running:
        threading.Thread(target=_compute, daemon=True).start()
        if wait_sec > 0:
            done_evt.wait(timeout=wait_sec)

    with _CACHE_LOCK:
        latest = _COUNTS_CACHE.get(key)
        scanning = key in _COUNTS_IN_FLIGHT
        if latest:
            return {
                "accounts_total": latest["accounts_total"],
                "failed_total": latest["failed_total"],
                "inbox_total": latest["inbox_total"],
                "gen_total": latest.get("gen_total", 0),
                "gacha_hit_total": latest.get("gacha_hit_total", 0),
                "gacha_norandom_total": latest.get("gacha_norandom_total", 0),
                "tutorial_total": latest.get("tutorial_total", 0),
                "scanning": scanning,
            }
    return {
        "accounts_total": 0,
        "failed_total": 0,
        "inbox_total": 0,
        "gen_total": 0,
        "gacha_hit_total": 0,
        "gacha_norandom_total": 0,
        "tutorial_total": 0,
        "scanning": True,
    }


def resolve_vault_dir(bucket: str) -> Path:
    """Resolve a named vault bucket (``accounts``, ``gen``, ``failed``, ``inbox``, ``gacha_hit``, ``gacha_norandom``, ``tutorial``, ``pes-input``)."""
    key = (bucket or "accounts").strip().lower()
    mapping = {
        "accounts": DEFAULT_OUTPUT_DIR,
        "gen": DEFAULT_GEN_DIR,
        "failed": DEFAULT_FAILED_DIR,
        "inbox": DEFAULT_INBOX_DIR,
        "gacha_hit": DEFAULT_GACHA_HIT_DIR,
        "gacha_norandom": DEFAULT_GACHA_NORANDOM_DIR,
        "tutorial": DEFAULT_TUTORIAL_DIR,
        "pes-input": DEFAULT_PES_INPUT_DIR,
    }
    if key not in mapping:
        raise ValueError(f"Unsupported vault bucket '{bucket}'")
    return mapping[key]


def resolve_source_dir(source: str) -> Path:
    """Resolve a login/daily source bucket name or custom directory path."""
    key = (source or "accounts").strip().lower()
    if key in ("accounts", "gen", "failed", "inbox", "gacha_hit", "gacha_norandom", "tutorial", "pes-input"):
        return resolve_vault_dir(key)
    p = Path(source).expanduser()
    if not p.is_dir():
        raise ValueError(f"ไม่พบโฟลเดอร์ต้นทาง: {source}")
    return p


def sanitize_reason_tag(reason: str) -> str:
    """Build a filesystem-safe failure tag that cannot be mistaken for a ``[coin]`` tag."""
    cleaned = _SAFE_TAG_RE.sub("_", (reason or "").strip()).strip("_.-")
    if not cleaned:
        cleaned = "LOGIN_FAILED"
    if cleaned.isdigit():
        cleaned = f"ERR_{cleaned}"
    return cleaned[:40]


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        raise


def _load_failed_manifest(failed_dir: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    fdir = failed_dir or DEFAULT_FAILED_DIR
    manifest: Dict[str, Dict[str, Any]] = {}
    manifest_path = fdir / MANIFEST_FILENAME
    if manifest_path.is_file():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                manifest.update(raw)
        except Exception:
            pass
    events_path = fdir / MANIFEST_EVENTS_FILENAME
    if events_path.is_file():
        try:
            with events_path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    ln = line.strip()
                    if not ln:
                        continue
                    try:
                        rec = json.loads(ln)
                        if isinstance(rec, dict) and rec.get("filename"):
                            if rec.get("_deleted"):
                                manifest.pop(rec["filename"], None)
                            else:
                                manifest[rec["filename"]] = rec
                    except Exception:
                        continue
        except OSError:
            pass
    return manifest


def _save_failed_manifest(manifest: Dict[str, Dict[str, Any]], failed_dir: Optional[Path] = None) -> None:
    fdir = failed_dir or DEFAULT_FAILED_DIR
    manifest_path = fdir / MANIFEST_FILENAME
    payload = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(manifest_path, payload)
    events_path = fdir / MANIFEST_EVENTS_FILENAME
    if events_path.is_file():
        try:
            events_path.unlink()
        except OSError:
            pass


def _append_failed_event(entry: Dict[str, Any], failed_dir: Optional[Path] = None) -> None:
    fdir = failed_dir or DEFAULT_FAILED_DIR
    events_path = fdir / MANIFEST_EVENTS_FILENAME
    events_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with events_path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def _unique_target_path(directory: Path, stem: str, ext: str = ".dat") -> Path:
    candidate = directory / f"{stem}{ext}"
    if not candidate.exists():
        return candidate
    idx = 2
    while True:
        alt = directory / f"{stem}-{idx}{ext}"
        if not alt.exists():
            return alt
        idx += 1


def _prune_empty_parents(file_path: Path, stop_at: Optional[Path]) -> None:
    """Remove empty parent directories up to (but excluding) ``stop_at``."""
    if stop_at is None:
        return
    try:
        stop_resolved = stop_at.resolve()
        cur = file_path.resolve().parent
        while cur != stop_resolved and cur.is_relative_to(stop_resolved):
            if any(cur.iterdir()):
                break
            cur.rmdir()
            cur = cur.parent
    except OSError:
        pass


def quarantine_failed_dat(
    reason_code: str,
    error_detail: str = "",
    source_path: Optional[Path] = None,
    raw_bytes: Optional[bytes] = None,
    original_name: Optional[str] = None,
    account: Optional[PesDatAccount] = None,
    failed_dir: Optional[Path] = None,
    source_bucket: str = "accounts",
    remove_source: bool = True,
    source_root: Optional[Path] = None,
    invalidate_cache: bool = True,
) -> Path:
    """Move or store an un-loginable/corrupt ``.dat`` into ``accounts_failed/`` with manifest metadata."""
    failed_dir = failed_dir or DEFAULT_FAILED_DIR
    failed_dir.mkdir(parents=True, exist_ok=True)
    tag = sanitize_reason_tag(reason_code)
    orig_name = original_name or (source_path.name if source_path else "unknown.dat")

    if raw_bytes is None:
        if source_path is not None and source_path.is_file():
            raw_bytes = source_path.read_bytes()
        elif account is not None:
            raw_bytes = account.to_dat_bytes()
        else:
            raw_bytes = b""

    if account is not None:
        target_name = f"[{tag}]-{account.user_code}.dat"
        target_path = failed_dir / target_name
    else:
        stem = _SAFE_TAG_RE.sub("_", Path(orig_name).stem).strip("_.-") or "corrupt"
        target_path = _unique_target_path(failed_dir, f"[{tag}]-{stem}")
        target_name = target_path.name

    _atomic_write_bytes(target_path, raw_bytes)

    if remove_source and source_path is not None and source_path.exists():
        try:
            if source_path.resolve() != target_path.resolve():
                source_path.unlink()
                _prune_empty_parents(source_path, source_root)
        except OSError:
            pass

    entry = {
        "filename": target_name,
        "original_name": orig_name,
        "user_code": account.user_code if account else "",
        "user_id": int(account.user_id) if account else 0,
        "coin": account.coin if account else None,
        "reason_code": tag,
        "error_detail": (error_detail or tag)[:300],
        "failed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "failed_ts": time.time(),
        "source_bucket": source_bucket,
    }
    with _MANIFEST_LOCK:
        _append_failed_event(entry, failed_dir)

    if invalidate_cache:
        invalidate_vault_cache()
    return target_path


def collect_valid_dat(
    account: PesDatAccount,
    target_dir: Optional[Path] = None,
    source_path: Optional[Path] = None,
    remove_source: bool = True,
    stale_paths: Optional[Iterable[Path]] = None,
    source_root: Optional[Path] = None,
    invalidate_cache: bool = True,
) -> Path:
    """Save a verified ``PesDatAccount`` atomically into ``target_dir`` and remove stale duplicates."""
    target_dir = target_dir or DEFAULT_OUTPUT_DIR
    new_path = Path(account.save(target_dir))
    new_resolved = new_path.resolve()

    if remove_source and source_path is not None and source_path.exists():
        try:
            if source_path.resolve() != new_resolved:
                source_path.unlink()
                _prune_empty_parents(source_path, source_root)
        except OSError:
            pass

    if stale_paths:
        for sp in stale_paths:
            try:
                if sp.exists() and sp.resolve() != new_resolved:
                    sp.unlink()
                    _prune_empty_parents(sp, target_dir)
            except OSError:
                pass

    if invalidate_cache:
        invalidate_vault_cache()
    return new_path


def build_user_code_index(
    directory: Path,
    recursive: bool = True,
    precomputed_paths: Optional[List[Path]] = None,
) -> Dict[str, List[Path]]:
    """Index existing valid ``.dat`` files in ``directory`` by ``user_code``."""
    index: Dict[str, List[Path]] = {}
    if not directory.is_dir():
        return index
    paths = precomputed_paths if precomputed_paths is not None else iter_dat_files(directory, recursive=recursive, sort=False)
    if len(paths) > 5000:
        for entry in paths:
            code = extract_user_code_from_filename(entry.name)
            if code and code != "online_user_id_data":
                index.setdefault(code, []).append(entry)
        return index

    for entry in paths:
        try:
            acc = PesDatAccount.from_file(entry)
            index.setdefault(acc.user_code, []).append(entry)
        except Exception:
            continue
    return index


def _parse_single_entry(directory: Path, entry: Path, manifest: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    stat = entry.stat()
    rel_name = entry.relative_to(directory).as_posix()
    meta = (manifest or {}).get(rel_name) or (manifest or {}).get(entry.name) or {}
    try:
        acc = PesDatAccount.from_file(entry)
        return {
            "filename": rel_name,
            "basename": entry.name,
            "user_code": acc.user_code,
            "user_id": int(acc.user_id),
            "version": acc.version,
            "coin": acc.coin,
            "corrupt": False,
            "reason_code": meta.get("reason_code", ""),
            "error_detail": meta.get("error_detail", ""),
            "failed_at": meta.get("failed_at", ""),
            "original_name": meta.get("original_name", entry.name),
            "mtime": stat.st_mtime,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
            "size_bytes": stat.st_size,
        }
    except Exception as exc:
        return {
            "filename": rel_name,
            "basename": entry.name,
            "user_code": meta.get("user_code", ""),
            "user_id": int(meta.get("user_id") or 0),
            "version": "",
            "coin": meta.get("coin"),
            "corrupt": True,
            "reason_code": meta.get("reason_code", "BAD_FILE"),
            "error_detail": meta.get("error_detail") or str(exc)[:200],
            "failed_at": meta.get("failed_at", ""),
            "original_name": meta.get("original_name", entry.name),
            "mtime": stat.st_mtime,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
            "size_bytes": stat.st_size,
        }


def _extract_reason_from_filename(filename: str) -> str:
    if filename.startswith("[") and "]-" in filename:
        tag = filename[1 : filename.index("]-")]
        if not tag.isdigit():
            return tag
    return "LOGIN_FAILED"


def _inspect_dat_dir(
    directory: Path,
    manifest: Optional[Dict[str, Dict[str, Any]]] = None,
    recursive: bool = True,
) -> Dict[str, Any]:
    """Read ``.dat`` files in a directory tree (uses fast filename scan above ``FAST_SCAN_THRESHOLD``)."""
    if not directory.is_dir():
        return {"items": [], "total_files": 0, "total_coins": 0, "max_coin": 0, "corrupt_count": 0, "fast_mode": False}

    paths = iter_dat_files(directory, recursive=recursive, sort=False)
    total_files = len(paths)
    total_coins = 0
    max_coin = 0
    corrupt_count = 0

    if total_files <= FAST_SCAN_THRESHOLD:
        paths.sort(key=lambda p: str(p))
        items: List[Dict[str, Any]] = []
        for entry in paths:
            rec = _parse_single_entry(directory, entry, manifest=manifest)
            items.append(rec)
            if rec["corrupt"]:
                corrupt_count += 1
            else:
                cval = int(rec["coin"] or 0)
                total_coins += cval
                if cval > max_coin:
                    max_coin = cval
        return {
            "items": items,
            "total_files": total_files,
            "total_coins": total_coins,
            "max_coin": max_coin,
            "corrupt_count": corrupt_count,
            "fast_mode": False,
        }

    # Large vault fast path (supports 300k+ files with zero per-file open/stat syscalls)
    light_items: List[Dict[str, Any]] = []
    for entry in paths:
        rel_name = entry.relative_to(directory).as_posix()
        meta = (manifest or {}).get(rel_name) or (manifest or {}).get(entry.name) or {}
        coin_val = extract_coin_tag(entry.name)
        if coin_val is not None:
            total_coins += coin_val
            if coin_val > max_coin:
                max_coin = coin_val
        reason_code = meta.get("reason_code") or (_extract_reason_from_filename(entry.name) if manifest is not None else "")
        if reason_code == "BAD_FILE":
            corrupt_count += 1
        light_items.append({
            "filename": rel_name,
            "basename": entry.name,
            "user_code": meta.get("user_code") or extract_user_code_from_filename(entry.name),
            "user_id": int(meta.get("user_id") or 0),
            "coin": coin_val if coin_val is not None else meta.get("coin"),
            "corrupt": reason_code == "BAD_FILE",
            "reason_code": reason_code,
            "error_detail": meta.get("error_detail", ""),
            "failed_at": meta.get("failed_at", ""),
            "_path": entry,
        })

    return {
        "items": light_items,
        "total_files": total_files,
        "total_coins": total_coins,
        "max_coin": max_coin,
        "corrupt_count": corrupt_count,
        "fast_mode": True,
    }


def get_vault_stats(
    accounts_dir: Optional[Path] = None,
    failed_dir: Optional[Path] = None,
    inbox_dir: Optional[Path] = None,
    refresh: bool = False,
) -> Dict[str, Any]:
    """Return summary counts and coin statistics across vault buckets (TTL cached)."""
    accounts_dir = accounts_dir or DEFAULT_OUTPUT_DIR
    failed_dir = failed_dir or DEFAULT_FAILED_DIR
    inbox_dir = inbox_dir or DEFAULT_INBOX_DIR
    key = (
        str(accounts_dir.resolve()),
        str(failed_dir.resolve()),
        str(inbox_dir.resolve()),
        str(DEFAULT_GEN_DIR.resolve()),
        str(DEFAULT_GACHA_HIT_DIR.resolve()),
        str(DEFAULT_GACHA_NORANDOM_DIR.resolve()),
        str(DEFAULT_TUTORIAL_DIR.resolve()),
    )
    now = time.time()

    if not refresh:
        with _CACHE_LOCK:
            cached = _STATS_CACHE.get(key)
            if cached and (now - cached["_ts"]) < COUNTS_CACHE_TTL_SEC:
                return {k: v for k, v in cached.items() if k != "_ts"}

    acc_info = _inspect_dat_dir(accounts_dir)
    gen_info = _inspect_dat_dir(DEFAULT_GEN_DIR)
    with _MANIFEST_LOCK:
        manifest = _load_failed_manifest(failed_dir)
    fail_info = _inspect_dat_dir(failed_dir, manifest=manifest)
    inbox_info = _inspect_dat_dir(inbox_dir)
    gacha_hit_info = _inspect_dat_dir(DEFAULT_GACHA_HIT_DIR)
    gacha_norandom_info = _inspect_dat_dir(DEFAULT_GACHA_NORANDOM_DIR)
    tutorial_info = _inspect_dat_dir(DEFAULT_TUTORIAL_DIR)

    reason_counts: Dict[str, int] = {}
    for item in fail_info["items"]:
        code = item.get("reason_code") or "LOGIN_FAILED"
        reason_counts[code] = reason_counts.get(code, 0) + 1

    res = {
        "accounts_dir": str(accounts_dir),
        "gen_dir": str(DEFAULT_GEN_DIR),
        "failed_dir": str(failed_dir),
        "inbox_dir": str(inbox_dir),
        "gacha_hit_dir": str(DEFAULT_GACHA_HIT_DIR),
        "gacha_norandom_dir": str(DEFAULT_GACHA_NORANDOM_DIR),
        "tutorial_dir": str(DEFAULT_TUTORIAL_DIR),
        "accounts_total": acc_info["total_files"],
        "accounts_coins": acc_info["total_coins"],
        "accounts_max_coin": acc_info["max_coin"],
        "accounts_corrupt": acc_info["corrupt_count"],
        "gen_total": gen_info["total_files"],
        "gen_coins": gen_info["total_coins"],
        "failed_total": fail_info["total_files"],
        "failed_reasons": reason_counts,
        "inbox_total": inbox_info["total_files"],
        "inbox_coins": inbox_info["total_coins"],
        "gacha_hit_total": gacha_hit_info["total_files"],
        "gacha_norandom_total": gacha_norandom_info["total_files"],
        "gacha_norandom_coins": gacha_norandom_info["total_coins"],
        "tutorial_total": tutorial_info["total_files"],
        "tutorial_coins": tutorial_info["total_coins"],
        "fast_mode": acc_info.get("fast_mode", False) or fail_info.get("fast_mode", False),
    }
    with _CACHE_LOCK:
        _STATS_CACHE[key] = {**res, "_ts": time.time()}
        _COUNTS_CACHE[key] = {
            "accounts_total": res["accounts_total"],
            "failed_total": res["failed_total"],
            "inbox_total": res["inbox_total"],
            "gen_total": res["gen_total"],
            "gacha_hit_total": res["gacha_hit_total"],
            "gacha_norandom_total": res["gacha_norandom_total"],
            "tutorial_total": res["tutorial_total"],
            "ts": time.time(),
        }
    return res


def _filter_vault_items(
    items: List[Dict[str, Any]],
    search: str = "",
    min_coin: Optional[int] = None,
) -> List[Dict[str, Any]]:
    q = (search or "").strip().lower()
    filtered: List[Dict[str, Any]] = []
    for item in items:
        if min_coin is not None and (item.get("coin") is None or int(item["coin"]) < min_coin):
            continue
        if q:
            hay = " ".join([
                str(item.get("filename") or ""),
                str(item.get("user_code") or ""),
                str(item.get("user_id") or ""),
                str(item.get("reason_code") or ""),
                str(item.get("error_detail") or ""),
            ]).lower()
            if q not in hay:
                continue
        filtered.append(item)
    return filtered


def list_vault_items(
    bucket: str = "accounts",
    search: str = "",
    min_coin: Optional[int] = None,
    limit: int = 150,
    offset: int = 0,
) -> Dict[str, Any]:
    """List, filter, and paginate ``.dat`` items (only opens files on the visible page in fast mode)."""
    target_dir = resolve_vault_dir(bucket)
    manifest = None
    if bucket == "failed":
        with _MANIFEST_LOCK:
            manifest = _load_failed_manifest(target_dir)

    info = _inspect_dat_dir(target_dir, manifest=manifest)
    items = _filter_vault_items(info["items"], search=search, min_coin=min_coin)
    items.sort(
        key=lambda x: (
            int(x["coin"]) if x.get("coin") is not None else -1,
            float(x.get("mtime") or 0.0),
            str(x.get("filename") or ""),
        ),
        reverse=True,
    )
    total_filtered = len(items)
    safe_offset = max(0, offset)
    safe_limit = max(1, min(1000, limit))
    page_items = items[safe_offset : safe_offset + safe_limit]

    if info.get("fast_mode"):
        hydrated: List[Dict[str, Any]] = []
        for raw_it in page_items:
            p = raw_it.get("_path")
            if p is not None and p.is_file():
                hydrated.append(_parse_single_entry(target_dir, p, manifest=manifest))
        page_items = hydrated

    return {
        "bucket": bucket,
        "directory": str(target_dir),
        "total_files": info["total_files"],
        "total_coins": info["total_coins"],
        "max_coin": info["max_coin"],
        "corrupt_count": info["corrupt_count"],
        "fast_mode": info.get("fast_mode", False),
        "filtered_total": total_filtered,
        "offset": safe_offset,
        "limit": safe_limit,
        "items": page_items,
    }


def _parse_single_or_multiline(filename: str, raw_bytes: bytes) -> List[Tuple[str, bytes]]:
    """Expand multi-line JSON text blobs into per-account payloads when applicable."""
    try:
        PesDatAccount.from_bytes(raw_bytes, file_path=filename)
        return [(filename, raw_bytes)]
    except Exception:
        text = raw_bytes.decode("utf-8", errors="replace")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) > 1:
            expanded: List[Tuple[str, bytes]] = []
            for idx, ln in enumerate(lines, start=1):
                expanded.append((f"{Path(filename).stem}_line{idx}.dat", ln.encode("utf-8")))
            return expanded
        return [(filename, raw_bytes)]


def import_dat_items(
    items: Iterable[Tuple[str, bytes]],
    target_bucket: str = "accounts",
    deduplicate: bool = True,
    route_corrupt_to_failed: bool = True,
    failed_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Validate, deduplicate, and collect a batch of ``(filename, bytes)`` into a vault bucket."""
    failed_dir = failed_dir or DEFAULT_FAILED_DIR
    if target_bucket not in ("accounts", "gen", "inbox"):
        raise ValueError("target_bucket must be 'accounts', 'gen', or 'inbox'")
    target_dir = resolve_vault_dir(target_bucket)
    target_dir.mkdir(parents=True, exist_ok=True)

    existing_index = build_user_code_index(target_dir) if deduplicate else {}

    imported_count = 0
    updated_count = 0
    invalid_count = 0
    saved_paths: List[str] = []
    errors: List[Dict[str, str]] = []

    for orig_name, raw in items:
        for fname, payload_bytes in _parse_single_or_multiline(orig_name, raw):
            try:
                acc = PesDatAccount.from_bytes(payload_bytes, file_path=fname)
                stale = existing_index.get(acc.user_code) if deduplicate else None
                was_existing = bool(stale)
                new_path = collect_valid_dat(acc, target_dir=target_dir, stale_paths=stale, invalidate_cache=False)
                if deduplicate:
                    existing_index[acc.user_code] = [new_path]
                if was_existing:
                    updated_count += 1
                else:
                    imported_count += 1
                saved_paths.append(str(new_path))
            except Exception as exc:
                invalid_count += 1
                err_msg = str(exc)
                if route_corrupt_to_failed:
                    quarantine_failed_dat(
                        reason_code="BAD_FILE",
                        error_detail=err_msg,
                        raw_bytes=payload_bytes,
                        original_name=fname,
                        failed_dir=failed_dir,
                        source_bucket=target_bucket,
                        remove_source=False,
                        invalidate_cache=False,
                    )
                if len(errors) < 50:
                    errors.append({"filename": fname, "error": err_msg[:200]})

    invalidate_vault_cache()
    return {
        "target_bucket": target_bucket,
        "target_dir": str(target_dir),
        "imported": imported_count,
        "updated": updated_count,
        "invalid": invalid_count,
        "total_collected": imported_count + updated_count,
        "saved_paths": saved_paths[:100],
        "errors": errors,
    }


def import_zip_bytes(
    zip_bytes: bytes,
    target_bucket: str = "accounts",
    deduplicate: bool = True,
    route_corrupt_to_failed: bool = True,
    failed_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Extract ``.dat`` files from an uploaded ZIP archive and collect them."""
    failed_dir = failed_dir or DEFAULT_FAILED_DIR
    extracted: List[Tuple[str, bytes]] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            norm = info.filename.replace("\\", "/")
            if "__MACOSX" in norm or ".." in norm.split("/"):
                continue
            if not norm.lower().endswith(".dat"):
                continue
            if info.file_size > MAX_DAT_IMPORT_BYTES:
                continue
            extracted.append((Path(norm).name, zf.read(info.filename)))
    res = import_dat_items(
        extracted,
        target_bucket=target_bucket,
        deduplicate=deduplicate,
        route_corrupt_to_failed=route_corrupt_to_failed,
        failed_dir=failed_dir,
    )
    res["archive_entries"] = len(extracted)
    return res


def import_from_folder(
    folder_path: str | Path,
    target_bucket: str = "accounts",
    recursive: bool = True,
    move_files: bool = False,
    deduplicate: bool = True,
    route_corrupt_to_failed: bool = True,
    failed_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Scan a local directory for ``.dat`` files and collect them into ``target_bucket``."""
    failed_dir = failed_dir or DEFAULT_FAILED_DIR
    src_dir = Path(folder_path).expanduser()
    if not src_dir.is_dir():
        raise ValueError(f"ไม่พบโฟลเดอร์: {folder_path}")

    target_dir = resolve_vault_dir(target_bucket)
    if src_dir.resolve() == target_dir.resolve():
        raise ValueError("โฟลเดอร์ต้นทางและปลายทางเป็นโฟลเดอร์เดียวกัน")

    files = iter_dat_files(src_dir, recursive=recursive)
    payloads: List[Tuple[str, bytes]] = []
    for p in files:
        if p.stat().st_size > MAX_DAT_IMPORT_BYTES:
            continue
        payloads.append((p.name, p.read_bytes()))

    res = import_dat_items(
        payloads,
        target_bucket=target_bucket,
        deduplicate=deduplicate,
        route_corrupt_to_failed=route_corrupt_to_failed,
        failed_dir=failed_dir,
    )
    if move_files:
        moved_src = 0
        for p in files:
            try:
                p.unlink()
                _prune_empty_parents(p, src_dir)
                moved_src += 1
            except OSError:
                pass
        res["source_removed"] = moved_src
    res["scanned_files"] = len(files)
    invalidate_vault_cache()
    return res


class FolderImportManager:
    """Background folder importer so 300k-file folder scans never time out HTTP requests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running: bool = False
        self.folder_path: str = ""
        self.target_bucket: str = "accounts"
        self.scanned_files: int = 0
        self.processed: int = 0
        self.imported: int = 0
        self.updated: int = 0
        self.invalid: int = 0
        self.error: str = ""
        self.started_at: float = 0.0
        self.finished_at: float = 0.0

    def start(
        self,
        folder_path: str,
        target_bucket: str = "accounts",
        recursive: bool = True,
        move_files: bool = False,
    ) -> None:
        src_dir = Path(folder_path).expanduser()
        if not src_dir.is_dir():
            raise ValueError(f"ไม่พบโฟลเดอร์: {folder_path}")
        if target_bucket not in ("accounts", "gen", "inbox"):
            raise ValueError("target_bucket must be 'accounts', 'gen', or 'inbox'")
        target_dir = resolve_vault_dir(target_bucket)
        if src_dir.resolve() == target_dir.resolve():
            raise ValueError("โฟลเดอร์ต้นทางและปลายทางเป็นโฟลเดอร์เดียวกัน")

        with self._lock:
            if self.running:
                raise RuntimeError("กำลังนำเข้าโฟลเดอร์อยู่แล้ว กรุณารอสักครู่")
            self.running = True
            self.folder_path = str(src_dir)
            self.target_bucket = target_bucket
            self.scanned_files = 0
            self.processed = 0
            self.imported = 0
            self.updated = 0
            self.invalid = 0
            self.error = ""
            self.started_at = time.time()
            self.finished_at = 0.0

        threading.Thread(
            target=self._run,
            args=(src_dir, target_bucket, target_dir, recursive, move_files),
            daemon=True,
        ).start()

    def _run(
        self,
        src_dir: Path,
        target_bucket: str,
        target_dir: Path,
        recursive: bool,
        move_files: bool,
    ) -> None:
        try:
            files = iter_dat_files(src_dir, recursive=recursive, sort=False)
            with self._lock:
                self.scanned_files = len(files)

            target_dir.mkdir(parents=True, exist_ok=True)
            existing_index = build_user_code_index(target_dir)

            for p in files:
                try:
                    raw = p.read_bytes()
                    if len(raw) > MAX_DAT_IMPORT_BYTES:
                        with self._lock:
                            self.processed += 1
                        continue
                    for fname, payload_bytes in _parse_single_or_multiline(p.name, raw):
                        try:
                            acc = PesDatAccount.from_bytes(payload_bytes, file_path=fname)
                            stale = existing_index.get(acc.user_code)
                            was_existing = bool(stale)
                            new_path = collect_valid_dat(acc, target_dir=target_dir, stale_paths=stale, invalidate_cache=False)
                            existing_index[acc.user_code] = [new_path]
                            with self._lock:
                                if was_existing:
                                    self.updated += 1
                                else:
                                    self.imported += 1
                        except Exception as exc:
                            quarantine_failed_dat(
                                reason_code="BAD_FILE",
                                error_detail=str(exc),
                                raw_bytes=payload_bytes,
                                original_name=fname,
                                failed_dir=DEFAULT_FAILED_DIR,
                                source_bucket=target_bucket,
                                remove_source=False,
                                invalidate_cache=False,
                            )
                            with self._lock:
                                self.invalid += 1
                    if move_files:
                        try:
                            p.unlink()
                            _prune_empty_parents(p, src_dir)
                        except OSError:
                            pass
                except OSError:
                    pass
                with self._lock:
                    self.processed += 1
        except Exception as exc:
            with self._lock:
                self.error = str(exc)
        finally:
            invalidate_vault_cache()
            with self._lock:
                self.running = False
                self.finished_at = time.time()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "folder_path": self.folder_path,
                "target_bucket": self.target_bucket,
                "scanned_files": self.scanned_files,
                "processed": self.processed,
                "imported": self.imported,
                "updated": self.updated,
                "invalid": self.invalid,
                "error": self.error,
                "elapsed_sec": round((self.finished_at or time.time()) - self.started_at, 1) if self.started_at else 0.0,
            }


def pull_from_adb(
    serials: Optional[List[str]] = None,
    target_bucket: str = "accounts",
    bridge: Optional[PesAdbBridge] = None,
) -> Dict[str, Any]:
    """Pull ``online_user_id_data.dat`` from connected ADB/MuMu devices and collect into vault."""
    adb = bridge or PesAdbBridge()
    if not serials:
        devices = [d for d in adb.list_devices() if d.state == "device"]
        if not devices:
            adb.connect_known_ports()
            devices = [d for d in adb.list_devices() if d.state == "device"]
        target_serials = [d.serial for d in devices]
    else:
        target_serials = list(serials)

    if not target_serials:
        raise RuntimeError("ไม่พบเครื่อง ADB/MuMu ที่เชื่อมต่ออยู่")

    pulled_items: List[Tuple[str, bytes]] = []
    device_results: List[Dict[str, Any]] = []

    for ser in target_serials:
        try:
            if not adb.has_auth_dat(ser):
                device_results.append({"serial": ser, "status": "no_dat"})
                continue
            raw = adb.pull_auth_dat(ser)
            acc = PesDatAccount.from_bytes(raw)
            pulled_items.append((f"{acc.user_code}.dat", raw))
            device_results.append({"serial": ser, "status": "pulled", "user_code": acc.user_code, "user_id": acc.user_id})
        except Exception as exc:
            device_results.append({"serial": ser, "status": "error", "error": str(exc)[:180]})

    summary = import_dat_items(pulled_items, target_bucket=target_bucket, deduplicate=True)
    summary["devices"] = device_results
    return summary


def _safe_resolve_child(directory: Path, rel_path: str) -> Path:
    norm = (rel_path or "").replace("\\", "/").strip("/")
    if not norm or norm in (MANIFEST_FILENAME, MANIFEST_EVENTS_FILENAME):
        raise ValueError(f"Invalid filename: {rel_path}")
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts) or parts[-1] in (MANIFEST_FILENAME, MANIFEST_EVENTS_FILENAME):
        raise ValueError(f"Invalid path traversal: {rel_path}")
    dir_resolved = directory.resolve()
    target = (directory / Path(*parts)).resolve()
    if target == dir_resolved or not target.is_relative_to(dir_resolved):
        raise ValueError(f"Invalid path traversal: {rel_path}")
    return target


def resolve_vault_file(bucket: str, rel_path: str) -> Path:
    """Safely resolve a file path inside a vault bucket."""
    return _safe_resolve_child(resolve_vault_dir(bucket), rel_path)


def restore_failed_items(
    filenames: Optional[List[str]] = None,
    target_bucket: str = "accounts",
    failed_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Restore quarantined ``.dat`` files from ``accounts_failed/`` back into ``accounts`` or ``inbox``."""
    failed_dir = failed_dir or DEFAULT_FAILED_DIR
    if target_bucket not in ("accounts", "gen", "inbox"):
        raise ValueError("target_bucket must be 'accounts', 'gen', or 'inbox'")
    target_dir = resolve_vault_dir(target_bucket)
    if not failed_dir.is_dir():
        return {"restored": 0, "unparseable": 0, "target_bucket": target_bucket}

    if filenames:
        candidates = [_safe_resolve_child(failed_dir, fn) for fn in filenames]
    else:
        candidates = iter_dat_files(failed_dir, recursive=True)

    existing_index = build_user_code_index(target_dir)
    restored = 0
    unparseable = 0

    with _MANIFEST_LOCK:
        manifest = _load_failed_manifest(failed_dir)
        for fp in candidates:
            if not fp.is_file():
                continue
            try:
                acc = PesDatAccount.from_file(fp)
                stale = existing_index.get(acc.user_code)
                new_path = collect_valid_dat(
                    acc,
                    target_dir=target_dir,
                    source_path=fp,
                    remove_source=True,
                    stale_paths=stale,
                    source_root=failed_dir,
                )
                existing_index[acc.user_code] = [new_path]
                rel_key = fp.resolve().relative_to(failed_dir.resolve()).as_posix()
                manifest.pop(rel_key, None)
                manifest.pop(fp.name, None)
                restored += 1
            except Exception:
                unparseable += 1
        _save_failed_manifest(manifest, failed_dir)

    invalidate_vault_cache()
    return {"restored": restored, "unparseable": unparseable, "target_bucket": target_bucket}


def delete_vault_items(
    bucket: str,
    filenames: Optional[List[str]] = None,
    delete_all: bool = False,
) -> Dict[str, Any]:
    """Delete selected or all ``.dat`` files from a vault bucket."""
    target_dir = resolve_vault_dir(bucket)
    if not target_dir.is_dir():
        return {"deleted": 0, "bucket": bucket}

    if delete_all:
        candidates = iter_dat_files(target_dir, recursive=True)
    elif filenames:
        candidates = [_safe_resolve_child(target_dir, fn) for fn in filenames]
    else:
        candidates = []

    deleted = 0
    deleted_keys: List[str] = []
    dir_resolved = target_dir.resolve()
    for fp in candidates:
        if fp.is_file() and fp.suffix.lower() == ".dat":
            try:
                rel_key = fp.resolve().relative_to(dir_resolved).as_posix()
                fp.unlink()
                _prune_empty_parents(fp, target_dir)
                deleted += 1
                deleted_keys.append(rel_key)
                deleted_keys.append(fp.name)
            except OSError:
                pass

    if bucket == "failed" and deleted_keys:
        with _MANIFEST_LOCK:
            manifest = _load_failed_manifest(target_dir)
            if delete_all:
                manifest.clear()
            else:
                for key in deleted_keys:
                    manifest.pop(key, None)
            _save_failed_manifest(manifest, target_dir)

    invalidate_vault_cache()
    return {"deleted": deleted, "bucket": bucket}


def build_vault_zip(
    bucket: str = "accounts",
    search: str = "",
    min_coin: Optional[int] = None,
    filenames: Optional[List[str]] = None,
) -> Tuple[bytes, int]:
    """Pack matching ``.dat`` files in ``bucket`` into an in-memory ZIP archive."""
    target_dir = resolve_vault_dir(bucket)
    if not target_dir.is_dir():
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED):
            pass
        return buf.getvalue(), 0

    dir_resolved = target_dir.resolve()
    if filenames:
        selected = [_safe_resolve_child(target_dir, fn) for fn in filenames]
        paths = [(p, p.relative_to(dir_resolved).as_posix()) for p in selected if p.is_file() and p.suffix.lower() == ".dat"]
    else:
        manifest = None
        if bucket == "failed":
            with _MANIFEST_LOCK:
                manifest = _load_failed_manifest(target_dir)
        info = _inspect_dat_dir(target_dir, manifest=manifest)
        filtered = _filter_vault_items(info["items"], search=search, min_coin=min_coin)
        paths = []
        for item in filtered:
            fp = item.get("_path") or _safe_resolve_child(target_dir, item["filename"])
            if fp.is_file():
                paths.append((fp, item["filename"]))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fp, arcname in paths:
            zf.write(fp, arcname=arcname)
    return buf.getvalue(), len(paths)
