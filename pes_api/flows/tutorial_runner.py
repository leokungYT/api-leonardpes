# -*- coding: utf-8 -*-
"""Batch Tutorial-Skip runner for ``.dat`` accounts (outputs completed IDs to ``turtoral-dat/``)."""
from __future__ import annotations

import io
import random
import threading
import time
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from ..client.pes_http import PesApiError, PesHttpClient, ProtocolConfig
from ..models.dat_account import PesDatAccount, count_dat_files_fast, has_any_dat_file, iter_dat_files
from .dat_vault import (
    DEFAULT_INBOX_DIR,
    DEFAULT_TUTORIAL_DIR,
    _prune_empty_parents,
    invalidate_vault_cache,
)
from .gacha_runner import decode_uploaded_accounts
from .id_creator import DEFAULT_GEN_DIR, DEFAULT_OUTPUT_DIR
from .reroll_runner import load_proxies_text, parse_proxy_lines
from .team_checker import _ProxySelector


def resolve_tutorial_source_dir(source: str, folder_path: str = "") -> Path:
    """Resolve input directory for tutorial skipping."""
    key = (source or "accounts").strip().lower()
    if key == "custom":
        fp_txt = (folder_path or "").strip()
        if not fp_txt:
            raise ValueError("กรุณาระบุหรือเลือก Path โฟลเดอร์ก่อน")
        p = Path(fp_txt).expanduser()
        if not p.is_dir():
            raise ValueError(f"ไม่พบโฟลเดอร์: {fp_txt}")
        return p
    mapping = {
        "accounts": DEFAULT_OUTPUT_DIR,
        "gen": DEFAULT_GEN_DIR,
        "inbox": DEFAULT_INBOX_DIR,
    }
    if key in mapping:
        return mapping[key]
    p = Path(source).expanduser()
    if p.is_dir():
        return p
    raise ValueError(f"ไม่พบโฟลเดอร์ต้นทาง: {source}")


@dataclass
class TutorialRunConfig:
    source: str = "uploaded"  # uploaded | accounts | gen | inbox | custom
    folder_path: str = ""
    workers: int = 32
    use_proxy: bool = True
    move_from_source: bool = True
    claim_presents: bool = False
    claim_ads: bool = False
    play_daily: bool = False
    uploaded_items: List[Dict[str, Any]] = field(default_factory=list)
    timeout_sec: int = 15


class TutorialSkipManager:
    """Multi-worker manager that skips myClub tutorial/entry and writes ready ``.dat`` files to ``turtoral-dat/``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()

        self.running: bool = False
        self.paused: bool = False
        self.scanning_files: bool = False
        self.started_at: float = 0.0
        self.config: Optional[TutorialRunConfig] = None

        self.total_accounts: int = 0
        self.processed_count: int = 0
        self.skipped_count: int = 0
        self.already_done_count: int = 0
        self.fail_count: int = 0

        self.results: Deque[Dict[str, Any]] = deque(maxlen=200)
        self.done_codes: List[str] = []
        self._done_set: set[str] = set()
        self.done_dat_files: Dict[str, Tuple[str, bytes]] = {}
        self.logs: Deque[str] = deque(maxlen=150)
        self._thread: Optional[threading.Thread] = None

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self.logs.appendleft(f"[{ts}] {msg}")

    def start(self, cfg: TutorialRunConfig) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("ระบบข้ามสอนเล่นกำลังทำงานอยู่")
            if not ProtocolConfig.load().is_ready:
                raise ValueError("protocol.json is not configured")

            uploaded_accs: Optional[List[PesDatAccount]] = None
            src_dir: Optional[Path] = None
            if cfg.source == "uploaded":
                uploaded_accs = decode_uploaded_accounts(cfg.uploaded_items)
                if not uploaded_accs:
                    raise ValueError("ไม่พบไฟล์ .dat ที่ใช้งานได้ในไฟล์ที่โยนลงมา")
            else:
                src_dir = resolve_tutorial_source_dir(cfg.source, cfg.folder_path)
                if not has_any_dat_file(src_dir, recursive=True):
                    raise ValueError(f"ไม่พบไฟล์ .dat ใน {src_dir}")

            proxies = parse_proxy_lines(load_proxies_text()) if cfg.use_proxy else []
            if proxies:
                random.shuffle(proxies)

            self._stop_event.clear()
            self._pause_event.set()
            self.running = True
            self.paused = False
            self.scanning_files = uploaded_accs is None
            self.started_at = time.time()
            self.config = cfg
            self.total_accounts = len(uploaded_accs) if uploaded_accs is not None else 0
            self.processed_count = 0
            self.skipped_count = 0
            self.already_done_count = 0
            self.fail_count = 0
            self.results.clear()
            self.done_codes.clear()
            self._done_set.clear()
            self.done_dat_files.clear()
            self.logs.clear()

        src_lbl = f"{len(uploaded_accs)} ไอดีที่โยนลงมา" if uploaded_accs is not None else f"กำลังสแกนไฟล์ใน {src_dir}"
        self._log(f"เริ่มข้ามสอนเล่น: {src_lbl} | ปลายทาง: {DEFAULT_TUTORIAL_DIR}")
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(cfg, uploaded_accs, src_dir, proxies),
            daemon=True,
        )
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
            self._log("กำลังหยุดข้ามสอนเล่น...")

    def _run_loop(
        self,
        cfg: TutorialRunConfig,
        uploaded_accs: Optional[List[PesDatAccount]],
        src_dir: Optional[Path],
        proxies: List[str],
    ) -> None:
        idx = 0
        idx_lock = threading.Lock()
        proxy_sel = _ProxySelector(proxies, max_cap=6)
        w_count = max(1, min(512, cfg.workers))
        max_attempts = proxy_sel.max_attempts
        out_dir = DEFAULT_TUTORIAL_DIR
        out_dir.mkdir(parents=True, exist_ok=True)

        try:
            items: List[Any] = list(uploaded_accs) if uploaded_accs is not None else []
            if uploaded_accs is None and src_dir is not None:
                items = iter_dat_files(src_dir, recursive=True, sort=False)
                with self._lock:
                    self.total_accounts = len(items)
                    self.scanning_files = False
                self._log(f"พบ {len(items):,} ไฟล์ .dat | เริ่มรัน {w_count} workers")

            def _next_item() -> Optional[Any]:
                nonlocal idx
                with idx_lock:
                    if self._stop_event.is_set() or idx >= len(items):
                        return None
                    it = items[idx]
                    idx += 1
                    return it

            def _worker(wid: int) -> None:
                while not self._stop_event.is_set():
                    self._pause_event.wait()
                    it = _next_item()
                    if it is None:
                        break
                    try:
                        acc = it if isinstance(it, PesDatAccount) else PesDatAccount.from_file(it)
                    except Exception as exc:
                        with self._lock:
                            self.processed_count += 1
                            self.fail_count += 1
                        self._log(f"[W{wid + 1}] อ่านไฟล์ไม่ได้: {str(exc)[:80]}")
                        continue

                    ok = False
                    last_err = ""
                    for attempt in range(max_attempts):
                        if self._stop_event.is_set():
                            break
                        px = proxy_sel.pick(attempt)
                        try:
                            cli = PesHttpClient(proxy=px, timeout=cfg.timeout_sec)
                            res = cli.skip_tutorial(
                                acc,
                                claim_presents=cfg.claim_presents,
                                claim_ads=cfg.claim_ads,
                                play_daily=cfg.play_daily,
                            )
                            updated_acc: PesDatAccount = res["account"]
                            saved_path = Path(updated_acc.save(out_dir))
                            if cfg.move_from_source and isinstance(it, Path) and it.is_file():
                                try:
                                    if saved_path.resolve() != it.resolve():
                                        it.unlink(missing_ok=True)
                                        _prune_empty_parents(it, src_dir)
                                except OSError:
                                    pass
                            invalidate_vault_cache()

                            uc = str(res["user_code"] or "").strip().upper()
                            dat_bytes = updated_acc.to_dat_bytes()
                            with self._lock:
                                self.processed_count += 1
                                if res["skipped_now"]:
                                    self.skipped_count += 1
                                else:
                                    self.already_done_count += 1
                                if uc and uc not in self._done_set:
                                    self._done_set.add(uc)
                                    self.done_codes.append(uc)
                                if uc:
                                    self.done_dat_files[uc] = (saved_path.name, dat_bytes)
                                self.results.appendleft({
                                    "user_code": res["user_code"],
                                    "coins": res["coins"],
                                    "gp": res["gp"],
                                    "skipped_now": res["skipped_now"],
                                    "already_done": res["already_done"],
                                    "filename": saved_path.name,
                                    "ts": time.strftime("%H:%M:%S"),
                                })
                            tag = "ข้ามสอนเล่นสำเร็จ" if res["skipped_now"] else "ผ่านอยู่แล้ว"
                            self._log(f"[W{wid + 1}] {uc}: {tag} -> {saved_path.name} ({res['coins']}C)")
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
                            self.processed_count += 1
                            self.fail_count += 1
                        self._log(f"[W{wid + 1}] FAIL {acc.user_code}: {last_err[:90]}")

            if items:
                with ThreadPoolExecutor(max_workers=w_count) as ex:
                    futs = [ex.submit(_worker, i) for i in range(w_count)]
                    for f in futs:
                        f.result()
        finally:
            invalidate_vault_cache()
            with self._lock:
                self.scanning_files = False
                self.running = False
                self.paused = False
            self._log(
                f"จบงานข้ามสอนเล่น: {self.processed_count}/{self.total_accounts} | "
                f"ข้ามใหม่ {self.skipped_count} | ผ่านอยู่แล้ว {self.already_done_count} | พลาด {self.fail_count}"
            )

    def export_done_zip_bytes(self) -> bytes:
        buf = io.BytesIO()
        with self._lock:
            entries = list(self.done_dat_files.values())
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if entries:
                for fname, raw in entries:
                    zf.writestr(fname, raw)
            elif DEFAULT_TUTORIAL_DIR.is_dir():
                for fp in iter_dat_files(DEFAULT_TUTORIAL_DIR, recursive=True, sort=False):
                    zf.write(fp, arcname=fp.name)
        return buf.getvalue()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            elapsed = int(max(0.0, now - self.started_at)) if self.started_at else 0
            return {
                "running": self.running,
                "paused": self.paused,
                "scanning_files": self.scanning_files,
                "elapsed_sec": elapsed,
                "output_dir": str(DEFAULT_TUTORIAL_DIR),
                "saved_total": count_dat_files_fast(DEFAULT_TUTORIAL_DIR, recursive=True),
                "total_accounts": self.total_accounts,
                "processed_count": self.processed_count,
                "skipped_count": self.skipped_count,
                "already_done_count": self.already_done_count,
                "fail_count": self.fail_count,
                "done_count": len(self.done_codes),
                "results": list(self.results),
                "logs": list(self.logs)[:60],
            }
