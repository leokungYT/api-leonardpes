# -*- coding: utf-8 -*-
"""PES ID Creation flow supporting both headless HTTP (when captured) and ADB/MuMu."""
from __future__ import annotations

import random
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from ..adb_bridge import PesAdbBridge
from ..client.pes_http import PesHttpClient, ProtocolConfig
from ..models.dat_account import PesDatAccount

DEFAULT_OUTPUT_DIR = Path(__file__).resolve().parents[2] / "accounts"
DEFAULT_GEN_DIR = Path(__file__).resolve().parents[2] / "accounts_gen"
DEFAULT_PES_INPUT_DIR = Path(r"C:\Users\leoku\Downloads\api-pes\pes\input-id")


@dataclass
class IdCreationResult:
    mode: str
    account: PesDatAccount
    saved_path: str
    synced_to_input: Optional[str] = None
    elapsed_sec: float = 0.0


class PesIdCreator:
    """Unified ID generator for ``jp.konami.pesam``."""

    def __init__(
        self,
        output_dir: str | Path = DEFAULT_OUTPUT_DIR,
        pes_input_dir: str | Path = DEFAULT_PES_INPUT_DIR,
        adb_bridge: Optional[PesAdbBridge] = None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.pes_input_dir = Path(pes_input_dir)
        self._adb = adb_bridge

    @property
    def adb(self) -> PesAdbBridge:
        if self._adb is None:
            self._adb = PesAdbBridge()
        return self._adb

    def resolve_mode(self, mode: str) -> str:
        mode = (mode or "auto").lower()
        if mode == "auto":
            return "http" if ProtocolConfig.load().is_ready else "adb"
        if mode not in ("adb", "http"):
            raise ValueError(f"Unsupported mode '{mode}'; use 'auto', 'adb', or 'http'")
        return mode

    def create_one(
        self,
        mode: str = "auto",
        serial: Optional[str] = None,
        proxy: Optional[str] = None,
        timeout_sec: int = 90,
        sync_to_pes_input: bool = False,
        clear_before: bool = True,
        claim_presents: bool = True,
    ) -> IdCreationResult:
        t0 = time.time()
        chosen = self.resolve_mode(mode)

        if chosen == "http":
            client = PesHttpClient(proxy=proxy, timeout=min(timeout_sec, 15))
            account = client.create_id(claim_presents=claim_presents)
        else:
            account = self._create_via_adb(
                serial=serial,
                timeout_sec=timeout_sec,
                clear_before=clear_before,
            )

        saved_path = account.save(self.output_dir)
        synced_path: Optional[str] = None
        if sync_to_pes_input:
            self.pes_input_dir.mkdir(parents=True, exist_ok=True)
            dst = self.pes_input_dir / Path(saved_path).name
            shutil.copy2(saved_path, dst)
            synced_path = str(dst)

        return IdCreationResult(
            mode=chosen,
            account=account,
            saved_path=saved_path,
            synced_to_input=synced_path,
            elapsed_sec=round(time.time() - t0, 2),
        )

    def create_batch(
        self,
        count: int = 1,
        mode: str = "auto",
        serial: Optional[str] = None,
        proxy: Optional[str] = None,
        proxy_file: Optional[str] = None,
        timeout_sec: int = 90,
        sync_to_pes_input: bool = False,
        workers: int = 8,
        max_retries: int = 4,
        on_progress: Optional[Callable[[int, int, Optional[IdCreationResult], Optional[Exception]], None]] = None,
    ) -> List[IdCreationResult]:
        pool: List[str] = load_proxy_pool(proxy_file) if proxy_file else []
        total = max(1, count)
        chosen_mode = self.resolve_mode(mode)

        if chosen_mode != "http" or total == 1:
            results: List[IdCreationResult] = []
            for idx in range(total):
                p = proxy or (pool[idx % len(pool)] if pool else None)
                r = self.create_one(
                    mode=chosen_mode,
                    serial=serial,
                    proxy=p,
                    timeout_sec=timeout_sec,
                    sync_to_pes_input=sync_to_pes_input,
                )
                results.append(r)
                if on_progress:
                    on_progress(idx + 1, total, r, None)
            return results

        def _worker(idx: int) -> IdCreationResult:
            last_err: Optional[Exception] = None
            attempts = max(1, max_retries if pool else 1)
            for attempt in range(attempts):
                p = proxy or (pool[(idx + attempt * 7) % len(pool)] if pool else None)
                try:
                    return self.create_one(
                        mode="http",
                        serial=serial,
                        proxy=p,
                        timeout_sec=10,
                        sync_to_pes_input=sync_to_pes_input,
                    )
                except Exception as exc:
                    last_err = exc
            raise last_err  # type: ignore[misc]

        results: List[IdCreationResult] = []
        done = 0
        with ThreadPoolExecutor(max_workers=max(1, min(workers, total))) as ex:
            futs = [ex.submit(_worker, i) for i in range(total)]
            for fut in as_completed(futs):
                done += 1
                try:
                    r = fut.result()
                    results.append(r)
                    if on_progress:
                        on_progress(done, total, r, None)
                except Exception as exc:
                    if on_progress:
                        on_progress(done, total, None, exc)
        return results

    def _create_via_adb(
        self,
        serial: Optional[str],
        timeout_sec: int,
        clear_before: bool,
    ) -> PesDatAccount:
        if not serial:
            online = [d for d in self.adb.list_devices() if d.state == "device"]
            if not online:
                self.adb.connect_known_ports()
                online = [d for d in self.adb.list_devices() if d.state == "device"]
            if not online:
                raise RuntimeError("No online ADB/MuMu devices found. Start MuMu or pass serial.")
            serial = online[0].serial

        self.adb.force_stop_game(serial)
        if clear_before:
            self.adb.clear_auth_dat(serial)
        time.sleep(0.5)
        self.adb.launch_game(serial)
        raw = self.adb.wait_for_auth_dat(serial, timeout_sec=timeout_sec)
        return PesDatAccount.from_bytes(raw)


def load_proxy_pool(path: str | Path) -> List[str]:
    """Load proxies from file (supports ``ip:port:user:pass`` and ``http://...``)."""
    pool: List[str] = []
    for raw in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if "://" not in line:
            parts = line.split(":")
            if len(parts) == 4:
                line = f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
            else:
                line = f"http://{line}"
        pool.append(line)
    random.shuffle(pool)
    return pool
