# -*- coding: utf-8 -*-
"""Orchestrate mitmdump capture for ``jp.konami.pesam`` on MuMu/Android."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from ..adb_bridge import PES_PACKAGE, PesAdbBridge


def run_capture(
    serial: Optional[str] = None,
    port: int = 8080,
    duration: int = 120,
    route: str = "proxy",
    launch: bool = True,
    out_dir: Optional[str] = None,
) -> Path:
    bridge = PesAdbBridge()
    if not serial:
        devices = [d for d in bridge.list_devices() if d.state == "device"]
        if not devices:
            bridge.connect_known_ports()
            devices = [d for d in bridge.list_devices() if d.state == "device"]
        if not devices:
            raise RuntimeError("No online ADB devices found for capture")
        serial = devices[0].serial

    capture_root = Path(out_dir or Path(__file__).resolve().parents[1] / "_captures")
    capture_root.mkdir(parents=True, exist_ok=True)
    addon_path = Path(__file__).resolve().parent / "addon.py"

    mitm_args = [
        "-p",
        str(port),
        "-s",
        str(addon_path),
        "--set",
        f"pes_out={capture_root}",
    ]
    if route == "iptables":
        mitm_args.extend(["--mode", "transparent"])

    cmd = [
        sys.executable,
        "-c",
        f"import sys; from mitmproxy.tools.main import mitmdump; sys.exit(mitmdump({mitm_args!r}))",
    ]

    proc = subprocess.Popen(cmd)
    try:
        subprocess.run([bridge.adb, "-s", serial, "reverse", f"tcp:{port}", f"tcp:{port}"], check=False)
        if route == "iptables":
            bridge.shell(serial, f"iptables -t nat -A OUTPUT -p tcp --dport 443 -j REDIRECT --to-ports {port}", as_root=True)
            bridge.shell(serial, f"iptables -t nat -A OUTPUT -p tcp --dport 80 -j REDIRECT --to-ports {port}", as_root=True)
        else:
            bridge.shell(serial, f"settings put global http_proxy 127.0.0.1:{port}", as_root=False)

        if launch:
            bridge.force_stop_game(serial)
            time.sleep(0.5)
            bridge.launch_game(serial)

        deadline = time.time() + max(5, duration)
        while time.time() < deadline and proc.poll() is None:
            time.sleep(1.0)
    finally:
        if route == "iptables":
            bridge.shell(serial, "iptables -t nat -F OUTPUT", as_root=True)
        else:
            bridge.shell(serial, "settings put global http_proxy :0", as_root=False)
        subprocess.run([bridge.adb, "-s", serial, "reverse", "--remove-all"], check=False)
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    runs = sorted(capture_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
    return runs[0] if runs else capture_root
