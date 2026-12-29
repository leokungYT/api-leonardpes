# -*- coding: utf-8 -*-
"""Gacha / Pack Auto-Spinner for live Konami agents (drag-drop ``.dat`` or ``accounts/``)."""
from __future__ import annotations

import base64
import io
import random
import threading
import time
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

from ..client.pes_http import PesApiError, PesHttpClient, ProtocolConfig
from ..models.dat_account import PesDatAccount
from .dat_vault import DEFAULT_INBOX_DIR, _parse_single_or_multiline, invalidate_vault_cache
from .id_creator import DEFAULT_OUTPUT_DIR
from .reroll_runner import load_proxies_text, parse_proxy_lines
from .team_checker import _flush_team_cache, _save_team_entry, find_dat_by_user_code, normalize_card_type

_AGENTS_LOCK = threading.Lock()
_AGENTS_CACHE: List[Dict[str, Any]] = []
_AGENTS_UPDATED_AT: float = 0.0


def fetch_live_agents_snapshot(
    user_code: Optional[str] = None,
    use_proxy: bool = False,
    force: bool = False,
) -> Dict[str, Any]:
    """Fetch active packs/agents directly from Konami server (with brief memory cache)."""
    global _AGENTS_CACHE, _AGENTS_UPDATED_AT
    with _AGENTS_LOCK:
        if not force and _AGENTS_CACHE and (time.time() - _AGENTS_UPDATED_AT) < 180:
            return {
                "agents": _AGENTS_CACHE,
                "count": len(_AGENTS_CACHE),
                "updated_at": int(_AGENTS_UPDATED_AT),
            }

    acc: Optional[PesDatAccount] = None
    if user_code:
        fp = find_dat_by_user_code(user_code)
        if fp is not None:
            acc = PesDatAccount.from_file(fp)
    if acc is None and DEFAULT_OUTPUT_DIR.is_dir():
        for p in DEFAULT_OUTPUT_DIR.rglob("*.dat"):
            if p.is_file():
                try:
                    acc = PesDatAccount.from_file(p)
                    break
                except Exception:
                    continue
    if acc is None:
        raise FileNotFoundError("ไม่พบไฟล์ .dat ใน accounts/ สำหรับดึงข้อมูลตู้จากเซิร์ฟเวอร์")

    px: Optional[str] = None
    if use_proxy:
        pool = parse_proxy_lines(load_proxies_text())
        if pool:
            rot = [p for p in pool if "p.webshare.io" in p]
            px = rot[0] if rot else random.choice(pool)

    cli = PesHttpClient(proxy=px, timeout=15)
    agents = cli.get_live_agents(acc)
    with _AGENTS_LOCK:
        _AGENTS_CACHE = agents
        _AGENTS_UPDATED_AT = time.time()
    return {
        "agents": agents,
        "count": len(agents),
        "updated_at": int(_AGENTS_UPDATED_AT),
    }


def decode_uploaded_accounts(uploaded_items: List[Dict[str, Any]]) -> List[PesDatAccount]:
    """Decode drag-and-drop ``.dat`` / ``.json`` / multi-line items into ``PesDatAccount`` list."""
    out: List[PesDatAccount] = []
    seen = set()
    for item in uploaded_items:
        fname = str(item.get("filename") or "upload.dat")
        raw_bytes = b""
        if item.get("content_b64"):
            raw_bytes = base64.b64decode(item["content_b64"])
        elif item.get("text"):
            raw_bytes = str(item["text"]).encode("utf-8")
        if not raw_bytes:
            continue
        for sub_name, sub_bytes in _parse_single_or_multiline(fname, raw_bytes):
            try:
                acc = PesDatAccount.from_bytes(sub_bytes, file_path=sub_name)
                if acc.user_code not in seen:
                    seen.add(acc.user_code)
                    out.append(acc)
            except Exception:
                continue
    return out


@dataclass
class GachaRunConfig:
    agent_id: int
    source: str = "accounts"  # "accounts", "inbox", "uploaded"
    rounds: int = 1           # 0 = all-in until empty / out of coin
    count_per_round: int = 1
    buy_type: str = "BUY_BY_COIN"
    min_coins: int = 0
    max_accounts: int = 0     # 0 = all
    workers: int = 8
    use_proxy: bool = True
    stop_on_hit: bool = True
    stop_card_types: List[str] = field(default_factory=lambda: ["BIG_TIME", "EPIC", "SHOW_TIME"])
    stop_player_ids: List[int] = field(default_factory=list)
    uploaded_items: List[Dict[str, Any]] = field(default_factory=list)
    timeout_sec: int = 15


class GachaManager:
    """Multi-worker live gacha pull manager across uploaded or stored ``.dat`` accounts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._pause_event.set()

        self.running: bool = False
        self.paused: bool = False
        self.started_at: float = 0.0
        self.config: Optional[GachaRunConfig] = None

        self.total_accounts: int = 0
        self.processed_count: int = 0
        self.spins_total: int = 0
        self.hit_count: int = 0
        self.fail_count: int = 0

        self.results: Deque[Dict[str, Any]] = deque(maxlen=200)
        self.hit_codes: List[str] = []
        self.hit_dat_bytes: Dict[str, bytes] = {}
        self.logs: Deque[str] = deque(maxlen=150)
        self._thread: Optional[threading.Thread] = None

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self.logs.appendleft(f"[{ts}] {msg}")

    def start(self, cfg: GachaRunConfig) -> None:
        with self._lock:
            if self.running:
                raise RuntimeError("ระบบสุ่มกาชากำลังทำงานอยู่")
            if not ProtocolConfig.load().is_ready:
                raise ValueError("protocol.json is not configured")

            accounts_queue: List[Any] = []  # PesDatAccount or Path
            if cfg.source == "uploaded":
                accounts_queue = decode_uploaded_accounts(cfg.uploaded_items)
                if not accounts_queue:
                    raise ValueError("ไม่พบไฟล์ .dat ที่ใช้งานได้ในไฟล์ที่ลากลงมา")
            else:
                src_dir = DEFAULT_INBOX_DIR if cfg.source == "inbox" else DEFAULT_OUTPUT_DIR
                files = sorted(
                    (p for p in src_dir.rglob("*.dat") if p.is_file()),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                ) if src_dir.is_dir() else []
                if cfg.min_coins > 0:
                    # Fast filename pre-filter when _C{coins}_ marker exists; others still parsed cleanly
                    filtered_files: List[Path] = []
                    for p in files:
                        try:
                            acc = PesDatAccount.from_file(p)
                            if acc.coin is not None and acc.coin < cfg.min_coins:
                                continue
                            filtered_files.append(p)
                        except Exception:
                            continue
                        if cfg.max_accounts > 0 and len(filtered_files) >= cfg.max_accounts:
                            break
                    accounts_queue = filtered_files
                else:
                    accounts_queue = files[: cfg.max_accounts] if cfg.max_accounts > 0 else files
                if not accounts_queue:
                    raise ValueError(f"ไม่พบไฟล์ .dat ที่ตรงเงื่อนไขใน {src_dir}")

            if cfg.source == "uploaded" and cfg.max_accounts > 0:
                accounts_queue = accounts_queue[: cfg.max_accounts]

            proxies = parse_proxy_lines(load_proxies_text()) if cfg.use_proxy else []
            if proxies:
                random.shuffle(proxies)

            self._stop_event.clear()
            self._pause_event.set()
            self.running = True
            self.paused = False
            self.started_at = time.time()
            self.config = cfg
            self.total_accounts = len(accounts_queue)
            self.processed_count = 0
            self.spins_total = 0
            self.hit_count = 0
            self.fail_count = 0
            self.results.clear()
            self.hit_codes.clear()
            self.hit_dat_bytes.clear()
            self.logs.clear()

        self._log(
            f"เริ่มสุ่มตู้ #{cfg.agent_id}: {len(accounts_queue)} ไอดี | รอบ={'All-in' if cfg.rounds == 0 else cfg.rounds} | "
            f"ต่อรอบ=x{cfg.count_per_round} | {cfg.buy_type}"
        )
        self._thread = threading.Thread(target=self._run_loop, args=(cfg, accounts_queue, proxies), daemon=True)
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
            self._log("กำลังหยุดสุ่ม...")

    def _run_loop(self, cfg: GachaRunConfig, items: List[Any], proxies: List[str]) -> None:
        idx = 0
        idx_lock = threading.Lock()
        bad_proxies: set = set()
        bad_lock = threading.Lock()
        rotate_proxies = [p for p in proxies if "p.webshare.io" in p]
        other_proxies = [p for p in proxies if "p.webshare.io" not in p]
        ordered_proxies = rotate_proxies + other_proxies
        w_count = max(1, min(32, cfg.workers))
        max_attempts = 6 if ordered_proxies else 1
        hit_ct_set = {normalize_card_type(c) for c in (cfg.stop_card_types or ["BIG_TIME", "EPIC", "SHOW_TIME"]) if c}

        def _next_item() -> Optional[Any]:
            nonlocal idx
            with idx_lock:
                if self._stop_event.is_set() or idx >= len(items):
                    return None
                it = items[idx]
                idx += 1
                return it

        def _worker(wid: int) -> None:
            cursor = wid
            n_ord = len(ordered_proxies)
            n_rot = len(rotate_proxies)

            while not self._stop_event.is_set():
                self._pause_event.wait()
                it = _next_item()
                if it is None:
                    break
                try:
                    acc = it if isinstance(it, PesDatAccount) else PesDatAccount.from_file(it)
                except Exception:
                    with self._lock:
                        self.processed_count += 1
                        self.fail_count += 1
                    continue

                ok = False
                last_err = ""
                for attempt in range(max_attempts):
                    if self._stop_event.is_set():
                        break
                    px: Optional[str] = None
                    if n_rot and attempt % 2 == 0:
                        px = rotate_proxies[attempt % n_rot]
                    elif n_ord:
                        for step in range(min(6, n_ord)):
                            cand = ordered_proxies[(cursor + attempt + step) % n_ord]
                            if cand not in bad_proxies:
                                px = cand
                                break
                        if px is None:
                            px = rotate_proxies[0] if n_rot else ordered_proxies[(cursor + attempt) % n_ord]
                    cursor += w_count

                    try:
                        cli = PesHttpClient(proxy=px, timeout=cfg.timeout_sec)
                        res = cli.use_myclub_agent_multi(
                            acc,
                            agent_id=cfg.agent_id,
                            rounds=cfg.rounds,
                            count_per_round=cfg.count_per_round,
                            buy_type=cfg.buy_type,
                            stop_card_types=list(hit_ct_set) if cfg.stop_on_hit else None,
                            stop_player_ids=cfg.stop_player_ids if cfg.stop_on_hit else None,
                        )
                        # Persist updated coins/auth_code if backed by a file on disk
                        if isinstance(it, Path) and it.is_file():
                            try:
                                res["account"].save(it)
                                invalidate_vault_cache()
                            except Exception:
                                pass
                        _save_team_entry(res)

                        pulled = res["pulled_players"]
                        hits = [p for p in pulled if normalize_card_type(p.get("type")) in hit_ct_set]
                        is_hit = bool(hits)
                        with self._lock:
                            self.processed_count += 1
                            self.spins_total += int(res.get("spins_done") or 0)
                            if is_hit:
                                self.hit_count += 1
                                self.hit_codes.append(res["user_code"])
                                try:
                                    self.hit_dat_bytes[res["user_code"]] = res["account"].to_dat_bytes()
                                except Exception:
                                    pass
                            self.results.appendleft({
                                "user_code": res["user_code"],
                                "coins": res["coins"],
                                "gp": res["gp"],
                                "spins_done": res["spins_done"],
                                "stop_reason": res["stop_reason"],
                                "is_hit": is_hit,
                                "pulled_players": pulled[:12],
                                "ts": time.strftime("%H:%M:%S"),
                            })
                        top_txt = ", ".join(f"{p['name']}({p['ovr']})" for p in (hits or pulled)[:4])
                        self._log(f"[W{wid + 1}] {res['user_code']} x{res['spins_done']} ({res['coins']}C): {top_txt}")
                        ok = True
                        break
                    except PesApiError as exc:
                        last_err = str(exc)
                        if exc.command == "CMD_USE_MYCLUB_AGENT" or getattr(exc, "category", "") == "account_invalid":
                            break
                    except Exception as exc:
                        last_err = str(exc)
                        if px and "p.webshare.io" not in px and ("ProxyError" in last_err or "Tunnel connection failed" in last_err or "ConnectTimeout" in last_err):
                            with bad_lock:
                                bad_proxies.add(px)

                if not ok and not self._stop_event.is_set():
                    with self._lock:
                        self.processed_count += 1
                        self.fail_count += 1
                    self._log(f"[W{wid + 1}] {acc.user_code}: {last_err[:90]}")

        try:
            with ThreadPoolExecutor(max_workers=w_count) as ex:
                futs = [ex.submit(_worker, i) for i in range(w_count)]
                for f in futs:
                    f.result()
        finally:
            _flush_team_cache(force=True)
            with self._lock:
                self.running = False
                self.paused = False
            self._log(f"สุ่มเสร็จสิ้น: {self.processed_count}/{self.total_accounts} ไอดี | ยิงไป {self.spins_total} รอบ | เจอแรร์ {self.hit_count}")

    def export_hit_zip_bytes(self) -> bytes:
        buf = io.BytesIO()
        with self._lock:
            entries = list(self.hit_dat_bytes.items())
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for code, raw in entries:
                zf.writestr(f"{code}.dat", raw)
        return buf.getvalue()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            elapsed = int(max(0.0, now - self.started_at)) if self.started_at else 0
            return {
                "running": self.running,
                "paused": self.paused,
                "elapsed_sec": elapsed,
                "total_accounts": self.total_accounts,
                "processed_count": self.processed_count,
                "spins_total": self.spins_total,
                "hit_count": self.hit_count,
                "fail_count": self.fail_count,
                "hit_codes": list(self.hit_codes),
                "results": list(self.results),
                "logs": list(self.logs)[:60],
            }
