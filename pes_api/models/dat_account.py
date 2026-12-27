# -*- coding: utf-8 -*-
"""Data model, parser, and atomic writer for PES ``online_user_id_data.dat`` files."""
from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_DAT_VERSION = "2.0.0"
_COIN_TAG_RE = re.compile(r"\[(\d+)\]")


@dataclass
class PesDatAccount:
    """Represents ``/data/data/jp.konami.pesam/files/SaveData/AUTH/online_user_id_data.dat``."""

    auth_code: str
    user_code: str
    user_id: int
    version: str = DEFAULT_DAT_VERSION
    file_path: Optional[str] = None
    coin: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "auth_code": self.auth_code,
            "user_code": self.user_code,
            "user_id": int(self.user_id),
            "version": self.version,
        }

    def to_dat_bytes(self) -> bytes:
        """Serialize in the exact compact JSON + CRLF format used by ``jp.konami.pesam``."""
        payload = json.dumps(self.to_dict(), separators=(",", ":"), ensure_ascii=False)
        return (payload + "\r\n").encode("utf-8")

    @classmethod
    def from_bytes(cls, raw: bytes, file_path: Optional[str] = None) -> "PesDatAccount":
        text = raw.decode("utf-8", errors="strict").strip()
        data = json.loads(text)
        auth_code = str(data.get("auth_code") or "").strip()
        user_code = str(data.get("user_code") or "").strip()
        if not auth_code or not user_code:
            raise ValueError("Invalid .dat payload: missing auth_code or user_code")
        user_id = int(data.get("user_id") or 0)
        version = str(data.get("version") or DEFAULT_DAT_VERSION)
        coin = extract_coin_tag(os.path.basename(file_path)) if file_path else None
        return cls(
            auth_code=auth_code,
            user_code=user_code,
            user_id=user_id,
            version=version,
            file_path=file_path,
            coin=coin,
        )

    @classmethod
    def from_file(cls, path: str | Path) -> "PesDatAccount":
        p = Path(path)
        return cls.from_bytes(p.read_bytes(), file_path=str(p))

    def export_filename(self, prefix: str = "", coin: Optional[int] = None) -> str:
        """Build export filename matching ``pes/login.py`` conventions."""
        parts: List[str] = []
        if coin is not None:
            parts.append(f"[{int(coin)}]")
        if prefix:
            parts.append(prefix)
        base = "-".join(parts) + f"-{self.user_code}" if parts and prefix == "" and coin is not None else (
            "+".join(parts + [self.user_code]) if parts else self.user_code
        )
        return f"{base}.dat"

    def save(self, directory: str | Path, filename: Optional[str] = None) -> str:
        """Atomically write ``.dat`` file to ``directory``."""
        out_dir = Path(directory)
        out_dir.mkdir(parents=True, exist_ok=True)
        fname = filename or self.export_filename(coin=self.coin)
        target = out_dir / fname
        fd, tmp = tempfile.mkstemp(dir=str(out_dir), suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(self.to_dat_bytes())
            os.replace(tmp, target)
        except BaseException:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            raise
        self.file_path = str(target)
        return str(target)


def extract_coin_tag(filename: str) -> Optional[int]:
    m = _COIN_TAG_RE.search(filename)
    return int(m.group(1)) if m else None


def iter_dat_files(directory: str | Path, recursive: bool = True) -> List[Path]:
    """Return sorted ``.dat`` file paths inside ``directory`` (recursively by default)."""
    root = Path(directory)
    if not root.is_dir():
        return []
    if not recursive:
        return sorted(
            p for p in root.iterdir()
            if p.is_file() and p.suffix.lower() == ".dat"
        )
    found: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if not d.startswith(".") and d != "__pycache__" and not d.startswith("backup_")
        )
        dp = Path(dirpath)
        for fn in sorted(filenames):
            if fn.lower().endswith(".dat"):
                p = dp / fn
                if p.is_file():
                    found.append(p)
    return found


def list_dat_accounts(directory: str | Path, recursive: bool = True) -> List[PesDatAccount]:
    accounts: List[PesDatAccount] = []
    for entry in iter_dat_files(directory, recursive=recursive):
        try:
            accounts.append(PesDatAccount.from_file(entry))
        except Exception:
            continue
    return accounts
