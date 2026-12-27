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
from ..models.dat_account import PesDatAccount, iter_dat_files
from .id_creator import DEFAULT_OUTPUT_DIR, DEFAULT_PES_INPUT_DIR

DEFAULT_FAILED_DIR = DEFAULT_OUTPUT_DIR.parent / "accounts_failed"
DEFAULT_INBOX_DIR = DEFAULT_OUTPUT_DIR.parent / "accounts_inbox"
MANIFEST_FILENAME = "failed_manifest.json"
MAX_DAT_IMPORT_BYTES = 1024 * 1024

_MANIFEST_LOCK = threading.Lock()
_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def resolve_vault_dir(bucket: str) -> Path:
    """Resolve a named vault bucket (``accounts``, ``failed``, ``inbox``, ``pes-input``)."""
    key = (bucket or "accounts").strip().lower()
    mapping = {
        "accounts": DEFAULT_OUTPUT_DIR,
        "failed": DEFAULT_FAILED_DIR,
        "inbox": DEFAULT_INBOX_DIR,
        "pes-input": DEFAULT_PES_INPUT_DIR,
    }
    if key not in mapping:
        raise ValueError(f"Unsupported vault bucket '{bucket}'")
    return mapping[key]


def resolve_source_dir(source: str) -> Path:
    """Resolve a login/daily source bucket name or custom directory path."""
    key = (source or "accounts").strip().lower()
    if key in ("accounts", "failed", "inbox", "pes-input"):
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
    manifest_path = fdir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return {}
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8", errors="replace"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_failed_manifest(manifest: Dict[str, Dict[str, Any]], failed_dir: Optional[Path] = None) -> None:
    fdir = failed_dir or DEFAULT_FAILED_DIR
    manifest_path = fdir / MANIFEST_FILENAME
    payload = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write_bytes(manifest_path, payload)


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
        manifest = _load_failed_manifest(failed_dir)
        # If the same user_code existed under another failed filename, drop stale manifest keys
        if account is not None:
            for k in list(manifest.keys()):
                if k != target_name and manifest[k].get("user_code") == account.user_code:
                    old_f = failed_dir / k
                    if old_f.is_file():
                        try:
                            old_f.unlink()
                        except OSError:
                            pass
                    manifest.pop(k, None)
        manifest[target_name] = entry
        _save_failed_manifest(manifest, failed_dir)

    return target_path


def collect_valid_dat(
    account: PesDatAccount,
    target_dir: Optional[Path] = None,
    source_path: Optional[Path] = None,
    remove_source: bool = True,
    stale_paths: Optional[Iterable[Path]] = None,
    source_root: Optional[Path] = None,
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

    return new_path


def build_user_code_index(directory: Path, recursive: bool = True) -> Dict[str, List[Path]]:
    """Index existing valid ``.dat`` files in ``directory`` by ``user_code``."""
    index: Dict[str, List[Path]] = {}
    if not directory.is_dir():
        return index
    for entry in iter_dat_files(directory, recursive=recursive):
        try:
            acc = PesDatAccount.from_file(entry)
            index.setdefault(acc.user_code, []).append(entry)
        except Exception:
            continue
    return index


def _inspect_dat_dir(
    directory: Path,
    manifest: Optional[Dict[str, Dict[str, Any]]] = None,
    recursive: bool = True,
) -> Dict[str, Any]:
    """Read all ``.dat`` files in a directory tree and return parsed records plus aggregate metrics."""
    if not directory.is_dir():
        return {"items": [], "total_files": 0, "total_coins": 0, "max_coin": 0, "corrupt_count": 0}

    items: List[Dict[str, Any]] = []
    total_coins = 0
    max_coin = 0
    corrupt_count = 0

    for entry in iter_dat_files(directory, recursive=recursive):
        stat = entry.stat()
        rel_name = entry.relative_to(directory).as_posix()
        meta = (manifest or {}).get(rel_name) or (manifest or {}).get(entry.name) or {}
        try:
            acc = PesDatAccount.from_file(entry)
            coin_val = int(acc.coin or 0)
            total_coins += coin_val
            if coin_val > max_coin:
                max_coin = coin_val
            items.append({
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
            })
        except Exception as exc:
            corrupt_count += 1
            items.append({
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
            })

    return {
        "items": items,
        "total_files": len(items),
        "total_coins": total_coins,
        "max_coin": max_coin,
        "corrupt_count": corrupt_count,
    }


def get_vault_stats(
    accounts_dir: Optional[Path] = None,
    failed_dir: Optional[Path] = None,
    inbox_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return summary counts and coin statistics across vault buckets."""
    accounts_dir = accounts_dir or DEFAULT_OUTPUT_DIR
    failed_dir = failed_dir or DEFAULT_FAILED_DIR
    inbox_dir = inbox_dir or DEFAULT_INBOX_DIR
    acc_info = _inspect_dat_dir(accounts_dir)
    with _MANIFEST_LOCK:
        manifest = _load_failed_manifest(failed_dir)
    fail_info = _inspect_dat_dir(failed_dir, manifest=manifest)
    inbox_info = _inspect_dat_dir(inbox_dir)

    reason_counts: Dict[str, int] = {}
    for item in fail_info["items"]:
        code = item.get("reason_code") or "LOGIN_FAILED"
        reason_counts[code] = reason_counts.get(code, 0) + 1

    return {
        "accounts_dir": str(accounts_dir),
        "failed_dir": str(failed_dir),
        "inbox_dir": str(inbox_dir),
        "accounts_total": acc_info["total_files"],
        "accounts_coins": acc_info["total_coins"],
        "accounts_max_coin": acc_info["max_coin"],
        "accounts_corrupt": acc_info["corrupt_count"],
        "failed_total": fail_info["total_files"],
        "failed_reasons": reason_counts,
        "inbox_total": inbox_info["total_files"],
        "inbox_coins": inbox_info["total_coins"],
    }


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
    """List and filter ``.dat`` items in a vault bucket."""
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
        ),
        reverse=True,
    )
    total_filtered = len(items)
    safe_offset = max(0, offset)
    safe_limit = max(1, min(1000, limit))
    return {
        "bucket": bucket,
        "directory": str(target_dir),
        "total_files": info["total_files"],
        "total_coins": info["total_coins"],
        "max_coin": info["max_coin"],
        "corrupt_count": info["corrupt_count"],
        "filtered_total": total_filtered,
        "items": items[safe_offset : safe_offset + safe_limit],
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
    if target_bucket not in ("accounts", "inbox"):
        raise ValueError("target_bucket must be 'accounts' or 'inbox'")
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
                new_path = collect_valid_dat(acc, target_dir=target_dir, stale_paths=stale)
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
                    )
                if len(errors) < 50:
                    errors.append({"filename": fname, "error": err_msg[:200]})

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
    return res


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
    if not norm or norm == MANIFEST_FILENAME:
        raise ValueError(f"Invalid filename: {rel_path}")
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts) or parts[-1] == MANIFEST_FILENAME:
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
    if target_bucket not in ("accounts", "inbox"):
        raise ValueError("target_bucket must be 'accounts' or 'inbox'")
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
                rel_key = fp.relative_to(failed_dir.resolve()).as_posix()
                manifest.pop(rel_key, None)
                manifest.pop(fp.name, None)
                restored += 1
            except Exception:
                unparseable += 1
        _save_failed_manifest(manifest, failed_dir)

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
            fp = _safe_resolve_child(target_dir, item["filename"])
            if fp.is_file():
                paths.append((fp, item["filename"]))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fp, arcname in paths:
            zf.write(fp, arcname=arcname)
    return buf.getvalue(), len(paths)
