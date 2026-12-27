# -*- coding: utf-8 -*-
"""ADB & MuMu Player bridge for ``jp.konami.pesam`` (derived from ``pes/login.py``)."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

PES_PACKAGE = "jp.konami.pesam"
PES_AUTH_DIR = f"/data/data/{PES_PACKAGE}/files/SaveData/AUTH"
PES_DAT_REMOTE = f"{PES_AUTH_DIR}/online_user_id_data.dat"
DEFAULT_MUMU_MANAGER = r"C:\Program Files\Netease\MuMuPlayer\nx_main\MuMuManager.exe"
DEFAULT_PORTS = [5555 + i * 2 for i in range(40)]


def find_adb_executable(pes_dir: Optional[str | Path] = None) -> str:
    """Locate ``adb.exe`` from ``pes/adb/``, ``PATH``, or common locations."""
    candidates: List[str] = []
    if pes_dir:
        candidates.append(str(Path(pes_dir) / "adb" / "adb.exe"))
    here = Path(__file__).resolve().parents[2]
    candidates.append(str(here / "pes" / "adb" / "adb.exe"))
    candidates.append(r"C:\Users\leoku\Downloads\api-pes\pes\adb\adb.exe")
    which = shutil.which("adb")
    if which:
        candidates.append(which)
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    raise FileNotFoundError("adb.exe not found; provide pes_dir or add adb to PATH")


@dataclass
class AdbDeviceInfo:
    serial: str
    state: str
    has_dat: bool = False


class PesAdbBridge:
    """Lightweight ADB wrapper for managing PES ``.dat`` files on MuMu/Android."""

    def __init__(
        self,
        adb_path: Optional[str] = None,
        mumu_manager: str = DEFAULT_MUMU_MANAGER,
        use_su: bool = True,
    ) -> None:
        self.adb = adb_path or find_adb_executable()
        self.mumu_manager = mumu_manager
        self.use_su = use_su

    def _run(self, args: List[str], timeout: int = 20) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.adb, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def _run_bytes(self, args: List[str], timeout: int = 20) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.adb, *args],
            capture_output=True,
            timeout=timeout,
        )

    def shell(self, serial: str, cmd: str, as_root: bool = False, timeout: int = 20) -> str:
        if as_root and self.use_su:
            wrapped = f"su -c '{cmd}'"
        else:
            wrapped = cmd
        res = self._run(["-s", serial, "shell", wrapped], timeout=timeout)
        return (res.stdout or "").strip()

    def connect_known_ports(self, ports: Optional[List[int]] = None) -> List[str]:
        connected: List[str] = []
        for port in ports or DEFAULT_PORTS:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.05):
                    pass
            except OSError:
                continue
            target = f"127.0.0.1:{port}"
            try:
                res = self._run(["connect", target], timeout=3)
                out = (res.stdout or "").lower()
                if "connected" in out or "already connected" in out:
                    connected.append(target)
            except subprocess.TimeoutExpired:
                continue
        return connected

    def list_devices(self, check_dat: bool = False) -> List[AdbDeviceInfo]:
        res = self._run(["devices"], timeout=10)
        devices: List[AdbDeviceInfo] = []
        for line in (res.stdout or "").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2:
                serial, state = parts[0], parts[1]
                has_dat = False
                if check_dat and state == "device":
                    has_dat = self.has_auth_dat(serial)
                devices.append(AdbDeviceInfo(serial=serial, state=state, has_dat=has_dat))
        return devices

    def has_auth_dat(self, serial: str) -> bool:
        out = self.shell(serial, f"[ -f {PES_DAT_REMOTE} ] && echo YES || echo NO", as_root=True)
        return "YES" in out

    def pull_auth_dat(self, serial: str) -> bytes:
        """Read ``online_user_id_data.dat`` directly over ``adb exec-out`` without temp files."""
        cmd = f"su -c 'cat {PES_DAT_REMOTE}'" if self.use_su else f"cat {PES_DAT_REMOTE}"
        res = self._run_bytes(["-s", serial, "exec-out", cmd], timeout=15)
        if res.returncode != 0 or not res.stdout:
            raise RuntimeError(f"Failed to pull {PES_DAT_REMOTE} from {serial}: {res.stderr!r}")
        return res.stdout

    def push_auth_dat(self, serial: str, dat_bytes: bytes) -> None:
        """Push ``online_user_id_data.dat`` to device and fix ownership/permissions."""
        tmp_remote = "/data/local/tmp/_pes_push.dat"
        p = subprocess.run(
            [self.adb, "-s", serial, "shell", f"cat > {tmp_remote}"],
            input=dat_bytes,
            capture_output=True,
            timeout=15,
        )
        if p.returncode != 0:
            raise RuntimeError(f"Failed staging dat on {serial}: {p.stderr!r}")
        self.shell(serial, f"mkdir -p {PES_AUTH_DIR} && chmod 777 {PES_AUTH_DIR}", as_root=True)
        self.shell(serial, f"cp {tmp_remote} {PES_DAT_REMOTE}", as_root=True)
        self.shell(serial, f"chmod 666 {PES_DAT_REMOTE}", as_root=True)
        self.shell(serial, f"rm -f {tmp_remote} && sync", as_root=False)

    def clear_auth_dat(self, serial: str) -> None:
        self.shell(serial, f"rm -rf {PES_AUTH_DIR}/*", as_root=True)

    def force_stop_game(self, serial: str) -> None:
        self.shell(serial, f"am force-stop {PES_PACKAGE}", as_root=False)

    def launch_game(self, serial: str) -> None:
        self.shell(
            serial,
            f"monkey -p {PES_PACKAGE} -c android.intent.category.LAUNCHER 1",
            as_root=False,
        )

    def wait_for_auth_dat(
        self,
        serial: str,
        timeout_sec: int = 90,
        poll_interval: float = 2.0,
    ) -> bytes:
        """Poll until ``online_user_id_data.dat`` appears and is non-empty valid JSON."""
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            if self.has_auth_dat(serial):
                try:
                    raw = self.pull_auth_dat(serial)
                    if b"user_code" in raw and b"auth_code" in raw:
                        return raw
                except Exception:
                    pass
            time.sleep(poll_interval)
        raise TimeoutError(f"Timed out waiting for {PES_DAT_REMOTE} on {serial} after {timeout_sec}s")
