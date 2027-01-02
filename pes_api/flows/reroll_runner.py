# -*- coding: utf-8 -*-
"""Background Reroll / ID-Creation Runner & Proxy Pool Manager for the Web Dashboard."""
from __future__ import annotations

import random
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from ..client.pes_http import PesApiError, PesHttpClient, ProtocolConfig
from ..models.dat_account import PesDatAccount, count_dat_files_fast, has_any_dat_file, iter_dat_files
from .dat_vault import (
    DEFAULT_FAILED_DIR,
    DEFAULT_INBOX_DIR,
    build_user_code_index,
    collect_valid_dat,
    invalidate_vault_cache,
    quarantine_failed_dat,
    resolve_source_dir,
)
from .id_creator import DEFAULT_GEN_DIR, DEFAULT_OUTPUT_DIR, DEFAULT_PES_INPUT_DIR, PesIdCreator

DEFAULT_PROXY_FILE = Path(__file__).resolve().parents[2] / "bin" / "proxy.txt"


def count_accounts_dat(directory: Optional[Path] = None) -> int:
    directory = directory or DEFAULT_OUTPUT_DIR
    return count_dat_files_fast(directory, recursive=True)


def normalize_proxy_line(line: str, default_protocol: str = "http") -> str:
    raw = line.strip()
    if not raw or raw.startswith(("#", ";")):
        return ""
    if "://" in raw:
        return raw
    proto = (default_protocol or "http").lower().rstrip(":/")
    parts = raw.split(":")
    if len(parts) == 4:
        host, port, user, pwd = parts
        return f"{proto}://{user}:{pwd}@{host}:{port}"
    return f"{proto}://{raw}"


def load_proxies_text(path: Optional[Path] = None) -> str:
    path = path or DEFAULT_PROXY_FILE
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def parse_proxy_lines(text: str, default_protocol: str = "http") -> List[str]:
    out: List[str] = []
    for line in text.splitlines():
        norm = normalize_proxy_line(line, default_protocol=default_protocol)
        if norm:
            out.append(norm)
    return out


def save_proxies_text(text: str, default_protocol: str = "http", path: Optional[Path] = None) -> List[str]:
    path = path or DEFAULT_PROXY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    proxies = parse_proxy_lines(text, default_protocol=default_protocol)
    path.write_text("\n".join(proxies) + ("\n" if proxies else ""), encoding="utf-8")
    return proxies


@dataclass
class RerollConfig:
    target_count: int = 0          # 0 = unlimited
    workers: int = 32
    use_proxy: bool = True
    complete_tutorial: bool = True
    claim_presents: bool = True
    claim_ads: bool = True
    play_daily: bool = True
    sync_to_pes_input: bool = False
    max_retries: int = 8
    timeout_sec: int = 12
    throttle_cooldown_sec: int = 900


class RerollManager:
    """Thread-safe controller for live multi-worker PES ID creation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()  # set = running, clear = paused

        self.running: bool = False
        self.paused: bool = False
        self.scanning_files: bool = False
        self.started_at: float = 0.0
        self.config = RerollConfig()

        self.success_count: int = 0
        self.fail_count: int = 0
        self.retry_count: int = 0
        self.peak_rate: float = 0.0

        self.worker_states: Dict[int, str] = {}   # worker_idx -> idle|working|success|retry|fail
        self.recent_ids: Deque[Dict[str, Any]] = deque(maxlen=50)
        self.logs: Deque[str] = deque(maxlen=200)
        self._sec_buckets: Dict[int, int] = {}
        self._proxy_cooldown: Dict[str, float] = {}
        self._proxy_cursor: int = 0
        self._thread: Optional[threading.Thread] = None

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self.logs.appendleft(f"[{ts}] {msg}")

    def start(self, cfg: RerollConfig) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("Reroll job is already running")
            proxies = parse_proxy_lines(load_proxies_text()) if cfg.use_proxy else []
            if cfg.use_proxy and not proxies:
                raise ValueError("ยังไม่มี Proxy ใน bin/proxy.txt — กรุณากรอก Proxy หรือปิดโหมดใช้ Proxy")
            if not ProtocolConfig.load().is_ready:
                raise ValueError("protocol.json is not configured")
            if proxies:
                random.shuffle(proxies)
            if proxies:
                random.shuffle(proxies)

            self._stop_event.clear()
            self._pause_event.set()
            self.running = True
            self.paused = False
            self.started_at = time.time()
            self.config = cfg
            self.success_count = 0
            self.fail_count = 0
            self.retry_count = 0
            self.peak_rate = 0.0
            self.recent_ids.clear()
            self.logs.clear()
            self._sec_buckets.clear()
            self._proxy_cooldown.clear()
            self._proxy_cursor = 0
            w_count = max(1, min(256, cfg.workers))
            self.worker_states = {i: "idle" for i in range(w_count)}

        self._log(f"เริ่มทำงาน: workers={w_count}, target={'ไม่จำกัด' if cfg.target_count == 0 else cfg.target_count}, proxies={len(proxies)}")
        self._thread = threading.Thread(target=self._run_loop, args=(cfg, proxies), daemon=True)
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
                self._log("พักการทำงานชั่วคราว (Paused)")
            return self.paused

    def stop(self) -> None:
        with self._lock:
            if not self.running:
                return
            self._stop_event.set()
            self._pause_event.set()
            self._log("กำลังหยุดการทำงาน...")

    def _run_loop(self, cfg: RerollConfig, proxies: List[str]) -> None:
        w_count = max(1, min(256, cfg.workers))
        creator = PesIdCreator(output_dir=DEFAULT_GEN_DIR, pes_input_dir=DEFAULT_PES_INPUT_DIR)
        next_task_idx = 0
        idx_lock = threading.Lock()

        def _claim_task() -> Optional[int]:
            nonlocal next_task_idx
            with idx_lock:
                if self._stop_event.is_set():
                    return None
                if cfg.target_count > 0 and next_task_idx >= cfg.target_count:
                    return None
                cur = next_task_idx
                next_task_idx += 1
                return cur

        def _pick_proxy() -> Optional[str]:
            if not proxies:
                return None
            now = time.time()
            with idx_lock:
                n = len(proxies)
                for _ in range(n):
                    p = proxies[self._proxy_cursor % n]
                    self._proxy_cursor += 1
                    if self._proxy_cooldown.get(p, 0.0) <= now:
                        return p
                # All proxies are on cooldown — pick the one whose cooldown expires soonest
                best = min(proxies, key=lambda p: self._proxy_cooldown.get(p, 0.0))
            time.sleep(0.5)
            return best

        def _mark_proxy_cooldown(proxy_url: Optional[str], err_msg: str) -> None:
            if not proxy_url or "p.webshare.io" in proxy_url:
                return
            sec = cfg.throttle_cooldown_sec if "ERR_TEMP_UNAVAILABLE" in err_msg else 30
            with idx_lock:
                self._proxy_cooldown[proxy_url] = time.time() + sec

        def _worker_fn(worker_id: int) -> None:
            while not self._stop_event.is_set():
                self._pause_event.wait()
                if self._stop_event.is_set():
                    break
                task_idx = _claim_task()
                if task_idx is None:
                    break

                with self._lock:
                    self.worker_states[worker_id] = "working"

                ok = False
                last_err = ""
                attempts = max(1, cfg.max_retries if proxies else 1)
                for attempt in range(attempts):
                    if self._stop_event.is_set():
                        break
                    self._pause_event.wait()
                    proxy = _pick_proxy()
                    try:
                        client = PesHttpClient(proxy=proxy, timeout=cfg.timeout_sec)
                        acc = client.create_id(
                            complete_tutorial=cfg.complete_tutorial,
                            claim_presents=cfg.claim_presents,
                            claim_ads=cfg.claim_ads,
                            play_daily=cfg.play_daily,
                        )
                        saved_path = acc.save(creator.output_dir)
                        if cfg.sync_to_pes_input:
                            creator.pes_input_dir.mkdir(parents=True, exist_ok=True)
                            (creator.pes_input_dir / Path(saved_path).name).write_bytes(acc.to_dat_bytes())
                        now_sec = int(time.time())
                        coins = int(acc.coin or 0)
                        ad_coins = int(getattr(acc, "ad_coins", 0) or 0)
                        gp = int(getattr(acc, "gp", 0) or 0)
                        daily_done = bool(getattr(acc, "daily_done", False))
                        with self._lock:
                            self.success_count += 1
                            self.worker_states[worker_id] = "success"
                            self._sec_buckets[now_sec] = self._sec_buckets.get(now_sec, 0) + 1
                            self.recent_ids.appendleft({
                                "worker": f"W{worker_id + 1}",
                                "user_code": acc.user_code,
                                "user_id": acc.user_id,
                                "coins": coins,
                                "ad_coins": ad_coins,
                                "gp": gp,
                                "daily_done": daily_done,
                                "ts": time.strftime("%H:%M:%S"),
                            })
                        self._log(
                            f"[W{worker_id + 1}] OK {acc.user_code} · เหรียญ {coins} (+{ad_coins} Ads) · เกมประจำวัน{'✓' if daily_done else '-'} · GP {gp}"
                        )
                        ok = True
                        break
                    except Exception as exc:
                        last_err = str(exc)
                        _mark_proxy_cooldown(proxy, last_err)
                        if attempt + 1 < attempts:
                            with self._lock:
                                self.retry_count += 1
                                self.worker_states[worker_id] = "retry"

                if not ok and not self._stop_event.is_set():
                    with self._lock:
                        self.fail_count += 1
                        self.worker_states[worker_id] = "fail"
                    self._log(f"[W{worker_id + 1}] FAIL {last_err[:120]}")

            with self._lock:
                if not self.running:
                    self.worker_states[worker_id] = "idle"

        try:
            with ThreadPoolExecutor(max_workers=w_count) as ex:
                futs = [ex.submit(_worker_fn, i) for i in range(w_count)]
                for f in futs:
                    f.result()
        finally:
            invalidate_vault_cache()
            with self._lock:
                self.running = False
                self.paused = False
                self.scanning_files = False
                for k in list(self.worker_states.keys()):
                    if self.worker_states[k] == "working":
                        self.worker_states[k] = "idle"
            self._log(f"จบการทำงาน: สำเร็จ {self.success_count} | พลาด {self.fail_count}")

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            now_sec = int(now)
            elapsed = max(0.0, now - self.started_at) if self.started_at else 0.0
            total_attempts = self.success_count + self.fail_count
            success_rate = round((self.success_count / total_attempts) * 100, 1) if total_attempts else 0.0

            speed_60s = [self._sec_buckets.get(now_sec - (59 - i), 0) for i in range(60)]
            recent_5s = sum(speed_60s[-5:]) / 5.0
            if recent_5s > self.peak_rate:
                self.peak_rate = recent_5s

            counts = {"working": 0, "success": 0, "retry": 0, "fail": 0, "idle": 0}
            for st in self.worker_states.values():
                counts[st] = counts.get(st, 0) + 1

            return {
                "running": self.running,
                "paused": self.paused,
                "scanning_files": self.scanning_files,
                "elapsed_sec": int(elapsed),
                "success_count": self.success_count,
                "fail_count": self.fail_count,
                "retry_count": self.retry_count,
                "total_attempts": total_attempts,
                "success_rate": success_rate,
                "rate_per_sec": round(recent_5s, 1),
                "peak_rate": round(self.peak_rate, 1),
                "speed_60s": speed_60s,
                "workers_total": len(self.worker_states),
                "worker_counts": counts,
                "worker_states": [self.worker_states[i] for i in sorted(self.worker_states.keys())],
                "recent_ids": list(self.recent_ids),
                "logs": list(self.logs)[:60],
                "config": {
                    "target_count": self.config.target_count,
                    "workers": self.config.workers,
                    "use_proxy": self.config.use_proxy,
                    "complete_tutorial": self.config.complete_tutorial,
                    "claim_presents": self.config.claim_presents,
                    "claim_ads": self.config.claim_ads,
                    "play_daily": self.config.play_daily,
                    "sync_to_pes_input": self.config.sync_to_pes_input,
                },
            }


@dataclass
class DailyConfig:
    workers: int = 32
    use_proxy: bool = True
    claim_presents: bool = True
    claim_ads: bool = True
    play_daily: bool = True
    filter_invalid: bool = True
    filter_unknown_login_errors: bool = True
    source: str = "accounts"
    move_from_source: Optional[bool] = None
    max_retries: int = 6
    timeout_sec: int = 12


class DailyManager:
    """Thread-safe controller for login verification, failed-ID filtering, daily claims, and ``.dat`` collection."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()

        self.running: bool = False
        self.paused: bool = False
        self.scanning_files: bool = False
        self.started_at: float = 0.0
        self.config = DailyConfig()

        self.total_files: int = 0
        self.success_count: int = 0
        self.fail_count: int = 0
        self.filtered_count: int = 0
        self.network_fail_count: int = 0
        self.total_coins_collected: int = 0
        self.retry_count: int = 0
        self.peak_rate: float = 0.0

        self.worker_states: Dict[int, str] = {}
        self.recent_ids: Deque[Dict[str, Any]] = deque(maxlen=50)
        self.recent_failed: Deque[Dict[str, Any]] = deque(maxlen=50)
        self.logs: Deque[str] = deque(maxlen=200)
        self._sec_buckets: Dict[int, int] = {}
        self._proxy_cooldown: Dict[str, float] = {}
        self._proxy_cursor: int = 0
        self._thread: Optional[threading.Thread] = None

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self.logs.appendleft(f"[{ts}] {msg}")

    def start(self, cfg: DailyConfig) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("Daily job is already running")
            proxies = parse_proxy_lines(load_proxies_text()) if cfg.use_proxy else []
            if cfg.use_proxy and not proxies:
                raise ValueError("ยังไม่มี Proxy ใน bin/proxy.txt — กรุณากรอก Proxy หรือปิดโหมดใช้ Proxy")
            if not ProtocolConfig.load().is_ready:
                raise ValueError("protocol.json is not configured")
            if proxies:
                random.shuffle(proxies)

            src_dir = resolve_source_dir(cfg.source)
            if not has_any_dat_file(src_dir, recursive=True):
                raise ValueError(f"ไม่พบไฟล์ .dat ใน {src_dir}")

            self._stop_event.clear()
            self._pause_event.set()
            self.running = True
            self.paused = False
            self.scanning_files = True
            self.started_at = time.time()
            self.config = cfg
            self.total_files = 0
            self.success_count = 0
            self.fail_count = 0
            self.filtered_count = 0
            self.network_fail_count = 0
            self.total_coins_collected = 0
            self.retry_count = 0
            self.peak_rate = 0.0
            self.recent_ids.clear()
            self.recent_failed.clear()
            self.logs.clear()
            self._sec_buckets.clear()
            self._proxy_cooldown.clear()
            self._proxy_cursor = 0
            w_count = max(1, min(256, cfg.workers))
            self.worker_states = {i: "idle" for i in range(w_count)}

        filter_lbl = "คัดออกอัตโนมัติ" if cfg.filter_invalid else "ปิดการคัดออก"
        self._log(
            f"เริ่ม Login & คัดไอดี: กำลังสแกน .dat จาก {cfg.source} · {filter_lbl} · workers={w_count}, proxies={len(proxies)}"
        )
        self._thread = threading.Thread(target=self._run_loop, args=(cfg, proxies, src_dir), daemon=True)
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
                self._log("พักการทำงานชั่วคราว (Paused)")
            return self.paused

    def stop(self) -> None:
        with self._lock:
            if not self.running:
                return
            self._stop_event.set()
            self._pause_event.set()
            self._log("กำลังหยุดการทำงาน...")

    def _run_loop(self, cfg: DailyConfig, proxies: List[str], src_dir: Path) -> None:
        w_count = max(1, min(256, cfg.workers))
        file_idx = 0
        idx_lock = threading.Lock()
        vault_lock = threading.Lock()
        active_codes: set[str] = set()
        DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

        dat_files = iter_dat_files(src_dir, recursive=True, sort=False)
        if len(dat_files) <= 5000:
            dat_files.sort(key=lambda p: p.stat().st_mtime)
        else:
            dat_files.sort(key=lambda p: str(p))
        with self._lock:
            self.total_files = len(dat_files)
            self.scanning_files = False
        self._log(f"สแกนพบ {len(dat_files):,} ไฟล์ .dat — เริ่มรัน workers...")

        same_dir = src_dir.resolve() == DEFAULT_OUTPUT_DIR.resolve()
        existing_index = build_user_code_index(
            DEFAULT_OUTPUT_DIR,
            precomputed_paths=dat_files if same_dir else None,
        )
        should_remove_source = (
            cfg.move_from_source
            if cfg.move_from_source is not None
            else (cfg.source or "accounts").strip().lower() in ("accounts", "inbox")
        )
        prune_root = src_dir if should_remove_source else None

        def _claim_file() -> Optional[Path]:
            nonlocal file_idx
            with idx_lock:
                if self._stop_event.is_set() or file_idx >= len(dat_files):
                    return None
                p = dat_files[file_idx]
                file_idx += 1
                return p

        def _pick_proxy() -> Optional[str]:
            if not proxies:
                return None
            now = time.time()
            with idx_lock:
                n = len(proxies)
                for _ in range(n):
                    p = proxies[self._proxy_cursor % n]
                    self._proxy_cursor += 1
                    if self._proxy_cooldown.get(p, 0.0) <= now:
                        return p
                return min(proxies, key=lambda p: self._proxy_cooldown.get(p, 0.0))

        def _record_quarantine(
            reason_code: str,
            error_detail: str,
            fp: Path,
            acc: Optional[PesDatAccount],
            worker_id: int,
        ) -> None:
            quarantine_failed_dat(
                reason_code=reason_code,
                error_detail=error_detail,
                source_path=fp,
                account=acc,
                failed_dir=DEFAULT_FAILED_DIR,
                source_bucket=cfg.source,
                remove_source=should_remove_source,
                source_root=prune_root,
                invalidate_cache=False,
            )
            label = acc.user_code if acc else fp.name
            with self._lock:
                self.fail_count += 1
                self.filtered_count += 1
                self.worker_states[worker_id] = "fail"
                self.recent_failed.appendleft({
                    "worker": f"W{worker_id + 1}",
                    "user_code": acc.user_code if acc else fp.stem,
                    "filename": fp.name,
                    "reason": reason_code,
                    "error": error_detail[:120],
                    "ts": time.strftime("%H:%M:%S"),
                })
            self._log(f"[W{worker_id + 1}] คัดออก {label} ({reason_code}) -> accounts_failed/")

        def _worker_fn(worker_id: int) -> None:
            while not self._stop_event.is_set():
                self._pause_event.wait()
                if self._stop_event.is_set():
                    break
                fp = _claim_file()
                if fp is None:
                    break

                if not fp.is_file():
                    continue

                with self._lock:
                    self.worker_states[worker_id] = "working"

                try:
                    acc = PesDatAccount.from_file(fp)
                except FileNotFoundError:
                    continue
                except Exception as exc:
                    if cfg.filter_invalid:
                        _record_quarantine("BAD_FILE", str(exc), fp, None, worker_id)
                    else:
                        with self._lock:
                            self.fail_count += 1
                            self.network_fail_count += 1
                            self.worker_states[worker_id] = "fail"
                        self._log(f"[W{worker_id + 1}] BAD FILE {fp.name}: {exc}")
                    continue

                with idx_lock:
                    if acc.user_code in active_codes:
                        continue
                    active_codes.add(acc.user_code)

                ok = False
                last_err = ""
                permanent_reason = ""
                unknown_cmd_hits = 0
                attempts = max(1, cfg.max_retries if proxies else 1)
                for attempt in range(attempts):
                    if self._stop_event.is_set():
                        break
                    self._pause_event.wait()
                    proxy = _pick_proxy()
                    try:
                        client = PesHttpClient(proxy=proxy, timeout=cfg.timeout_sec)
                        res = client.login_and_claim_daily(
                            acc,
                            claim_presents=cfg.claim_presents,
                            claim_ads=cfg.claim_ads,
                            play_daily=cfg.play_daily,
                        )
                        updated: PesDatAccount = res["account"]
                        with vault_lock:
                            stale = existing_index.get(updated.user_code)
                            new_path = collect_valid_dat(
                                updated,
                                target_dir=DEFAULT_OUTPUT_DIR,
                                source_path=fp,
                                remove_source=should_remove_source,
                                stale_paths=stale,
                                source_root=prune_root,
                                invalidate_cache=False,
                            )
                            existing_index[updated.user_code] = [new_path]

                        now_sec = int(time.time())
                        coins = res["coins"]
                        ad_coins = res["ad_coins"]
                        gp = res["gp"]
                        p_cnt = res["presents_claimed"]
                        daily_done = res["daily_done"]
                        with self._lock:
                            self.success_count += 1
                            self.total_coins_collected += int(coins or 0)
                            self.worker_states[worker_id] = "success"
                            self._sec_buckets[now_sec] = self._sec_buckets.get(now_sec, 0) + 1
                            self.recent_ids.appendleft({
                                "worker": f"W{worker_id + 1}",
                                "user_code": updated.user_code,
                                "presents_claimed": p_cnt,
                                "coins": coins,
                                "ad_coins": ad_coins,
                                "gp": gp,
                                "daily_done": daily_done,
                                "ts": time.strftime("%H:%M:%S"),
                            })
                        self._log(
                            f"[W{worker_id + 1}] {updated.user_code} ✓ · รับ {p_cnt} · เหรียญ {coins} (+{ad_coins} Ads) · เกมประจำวัน{'✓' if daily_done else '-'} · GP {gp}"
                        )
                        ok = True
                        break
                    except PesApiError as exc:
                        last_err = str(exc)
                        if exc.category == "permanent_account":
                            permanent_reason = exc.result
                            break
                        if exc.category == "global_config":
                            break
                        if exc.category == "command_error":
                            # CMD_LOGIN already succeeded; avoid quarantining valid accounts
                            break
                        if exc.category == "unknown_cmd_error":
                            unknown_cmd_hits += 1
                            if (
                                cfg.filter_unknown_login_errors
                                and exc.command == "CMD_LOGIN"
                                and (unknown_cmd_hits >= 2 or not proxies)
                            ):
                                permanent_reason = exc.result
                                break

                        if proxy and "p.webshare.io" not in proxy:
                            with idx_lock:
                                self._proxy_cooldown[proxy] = time.time() + (
                                    180 if "ERR_TEMP_UNAVAILABLE" in last_err else 20
                                )
                        if attempt + 1 < attempts:
                            with self._lock:
                                self.retry_count += 1
                                self.worker_states[worker_id] = "retry"
                    except Exception as exc:
                        last_err = str(exc)
                        if proxy and "p.webshare.io" not in proxy:
                            with idx_lock:
                                self._proxy_cooldown[proxy] = time.time() + 20
                        if attempt + 1 < attempts:
                            with self._lock:
                                self.retry_count += 1
                                self.worker_states[worker_id] = "retry"

                if not ok and not self._stop_event.is_set():
                    if permanent_reason and cfg.filter_invalid:
                        _record_quarantine(permanent_reason, last_err, fp, acc, worker_id)
                    else:
                        with self._lock:
                            self.fail_count += 1
                            self.network_fail_count += 1
                            self.worker_states[worker_id] = "fail"
                        self._log(f"[W{worker_id + 1}] FAIL {acc.user_code}: {last_err[:100]}")

            with self._lock:
                if not self.running:
                    self.worker_states[worker_id] = "idle"

        try:
            with ThreadPoolExecutor(max_workers=w_count) as ex:
                futs = [ex.submit(_worker_fn, i) for i in range(w_count)]
                for f in futs:
                    f.result()
        finally:
            invalidate_vault_cache()
            with self._lock:
                self.running = False
                self.paused = False
                self.scanning_files = False
                for k in list(self.worker_states.keys()):
                    if self.worker_states[k] == "working":
                        self.worker_states[k] = "idle"
            self._log(
                f"จบ Login: เข้าได้ {self.success_count} | คัดออก {self.filtered_count} | เน็ต/Proxyพลาด {self.network_fail_count}"
            )

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            now_sec = int(now)
            elapsed = max(0.0, now - self.started_at) if self.started_at else 0.0
            total_attempts = self.success_count + self.fail_count
            success_rate = round((self.success_count / total_attempts) * 100, 1) if total_attempts else 0.0
            speed_60s = [self._sec_buckets.get(now_sec - (59 - i), 0) for i in range(60)]
            recent_5s = sum(speed_60s[-5:]) / 5.0
            if recent_5s > self.peak_rate:
                self.peak_rate = recent_5s
            counts = {"working": 0, "success": 0, "retry": 0, "fail": 0, "idle": 0}
            for st in self.worker_states.values():
                counts[st] = counts.get(st, 0) + 1
            return {
                "running": self.running,
                "paused": self.paused,
                "scanning_files": self.scanning_files,
                "elapsed_sec": int(elapsed),
                "total_files": self.total_files,
                "success_count": self.success_count,
                "fail_count": self.fail_count,
                "filtered_count": self.filtered_count,
                "network_fail_count": self.network_fail_count,
                "total_coins_collected": self.total_coins_collected,
                "retry_count": self.retry_count,
                "total_attempts": total_attempts,
                "success_rate": success_rate,
                "rate_per_sec": round(recent_5s, 1),
                "peak_rate": round(self.peak_rate, 1),
                "speed_60s": speed_60s,
                "workers_total": len(self.worker_states),
                "worker_counts": counts,
                "worker_states": [self.worker_states[i] for i in sorted(self.worker_states.keys())],
                "recent_ids": list(self.recent_ids),
                "recent_failed": list(self.recent_failed),
                "logs": list(self.logs)[:60],
                "config": {
                    "workers": self.config.workers,
                    "use_proxy": self.config.use_proxy,
                    "claim_presents": self.config.claim_presents,
                    "claim_ads": self.config.claim_ads,
                    "play_daily": self.config.play_daily,
                    "filter_invalid": self.config.filter_invalid,
                    "source": self.config.source,
                },
            }
