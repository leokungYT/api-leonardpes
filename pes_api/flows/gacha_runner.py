# -*- coding: utf-8 -*-
"""Gacha / Pack Auto-Spinner for live Konami agents (drag-drop ``.dat`` or ``accounts/``)."""
from __future__ import annotations

import base64
import io
import json
import os
import random
import re
import threading
import time
import zipfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from ..client.pes_http import PesApiError, PesHttpClient, ProtocolConfig
from ..models.dat_account import PesDatAccount, extract_coin_tag, has_any_dat_file, iter_dat_files
from .dat_vault import (
    DEFAULT_GACHA_HIT_DIR,
    DEFAULT_GACHA_NORANDOM_DIR,
    DEFAULT_INBOX_DIR,
    _parse_single_or_multiline,
    invalidate_vault_cache,
)
from .id_creator import DEFAULT_GEN_DIR, DEFAULT_OUTPUT_DIR
from .reroll_runner import load_proxies_text, parse_proxy_lines
from .team_checker import _ProxySelector, _flush_team_cache, _save_team_entry, find_dat_by_user_code, normalize_card_type

_AGENTS_LOCK = threading.Lock()
_HIT_LOG_LOCK = threading.Lock()
_AGENTS_CACHE: List[Dict[str, Any]] = []
_AGENTS_UPDATED_AT: float = 0.0
DEFAULT_GACHA_LAST_RUN = Path(__file__).resolve().parents[1] / "gacha_last_run.json"
DEFAULT_GACHA_CONFIG = Path(__file__).resolve().parents[1] / "gacha_config.json"
_SAFE_HIT_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _sanitize_hit_part(text: str) -> str:
    cleaned = _SAFE_HIT_NAME_RE.sub("_", str(text or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-+")
    return cleaned


def build_hit_dat_filename(user_code: str, coins: int, hit_names: List[str]) -> str:
    """Build ``[{coins}]-{hit_names}-{user_code}.dat`` filename with safe HIT player names."""
    code = (user_code or "UNKNOWN").strip().upper()
    seen: set[str] = set()
    clean_names: List[str] = []
    for raw in hit_names:
        nm = _sanitize_hit_part(raw)
        if nm and nm.lower() not in seen:
            seen.add(nm.lower())
            clean_names.append(nm[:36])
    joined = "+".join(clean_names)
    if len(joined) > 110:
        joined = joined[:110].rstrip(" ._-+")
    if joined:
        return f"[{int(coins)}]-{joined}-{code}.dat"
    return f"[{int(coins)}]-{code}.dat"


def _append_hit_log(hit_dir: Path, user_code: str, coins: int, hits: List[Dict[str, Any]], filename: str) -> None:
    """Append a readable HIT record into ``{hit_dir}/hits.txt``."""
    hit_txt = ", ".join(f"{p.get('name', '?')} ({p.get('ovr', 0)})" for p in hits)
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {user_code} | Coins: {int(coins)} | HIT: {hit_txt} | File: {filename}\n"
    try:
        hit_dir.mkdir(parents=True, exist_ok=True)
        with _HIT_LOG_LOCK:
            with (hit_dir / "hits.txt").open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception:
        pass


def normalize_gacha_config(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize saved gacha preset fields into a consistent JSON-serializable dict."""
    src = str(raw.get("source") or "accounts").strip()
    if src not in ("accounts", "gen", "inbox", "gacha_norandom", "uploaded"):
        src = "accounts"
    buy_type = str(raw.get("buy_type") or "BUY_BY_COIN").strip()
    if buy_type not in ("BUY_BY_COIN", "BUY_BY_GP", "BUY_BY_TICKET"):
        buy_type = "BUY_BY_COIN"
    cards_out: List[Dict[str, Any]] = []
    seen_pids = set()
    for c in raw.get("target_cards") or []:
        if not isinstance(c, dict):
            continue
        try:
            pid = int(c.get("id") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid <= 0 or pid in seen_pids:
            continue
        seen_pids.add(pid)
        cards_out.append({
            "id": pid,
            "name": str(c.get("name") or f"Player #{pid}"),
            "ovr": int(c.get("ovr") or 0),
            "card_type": str(c.get("card_type") or "STANDARD"),
        })
    try:
        agent_id = max(0, int(raw.get("agent_id") or 0))
    except (TypeError, ValueError):
        agent_id = 0
    try:
        rounds = max(0, min(50, int(raw.get("rounds") if raw.get("rounds") is not None else 1)))
    except (TypeError, ValueError):
        rounds = 1
    try:
        count_per_round = max(1, min(10, int(raw.get("count_per_round") or 1)))
    except (TypeError, ValueError):
        count_per_round = 1
    try:
        min_coins = max(0, min(100000, int(raw.get("min_coins") if raw.get("min_coins") is not None else 100)))
    except (TypeError, ValueError):
        min_coins = 100
    try:
        max_accounts = max(0, min(500000, int(raw.get("max_accounts") or 0)))
    except (TypeError, ValueError):
        max_accounts = 0
    try:
        workers = max(1, min(512, int(raw.get("workers") or 8)))
    except (TypeError, ValueError):
        workers = 8
    return {
        "agent_id": agent_id,
        "agent_title": str(raw.get("agent_title") or ""),
        "source": src,
        "rounds": rounds,
        "count_per_round": count_per_round,
        "buy_type": buy_type,
        "min_coins": min_coins,
        "max_accounts": max_accounts,
        "workers": workers,
        "stop_on_hit": bool(raw.get("stop_on_hit", True)),
        "use_proxy": bool(raw.get("use_proxy", True)),
        "target_cards": cards_out,
        "updated_at": str(raw.get("updated_at") or time.strftime("%Y-%m-%d %H:%M:%S")),
    }


def load_saved_gacha_config() -> Optional[Dict[str, Any]]:
    """Return persisted gacha box/runner config from disk, or ``None`` if absent."""
    if not DEFAULT_GACHA_CONFIG.is_file():
        return None
    try:
        raw = json.loads(DEFAULT_GACHA_CONFIG.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return normalize_gacha_config(raw)
    except Exception:
        pass
    return None


def save_gacha_config(data: Dict[str, Any]) -> Dict[str, Any]:
    """Persist gacha box/runner config atomically to ``DEFAULT_GACHA_CONFIG``."""
    payload = normalize_gacha_config({**data, "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    DEFAULT_GACHA_CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = DEFAULT_GACHA_CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DEFAULT_GACHA_CONFIG)
    return payload


def clear_saved_gacha_config() -> bool:
    """Remove saved gacha config file from disk."""
    DEFAULT_GACHA_CONFIG.unlink(missing_ok=True)
    return True


def get_cached_live_pickup_order() -> Dict[int, int]:
    """Return ``{player_id: order_idx}`` from already-fetched live Konami agents (no network)."""
    with _AGENTS_LOCK:
        agents = list(_AGENTS_CACHE)
    out: Dict[int, int] = {}
    idx = 0
    for ag in agents:
        for pk in ag.get("pickups") or []:
            try:
                pid = int(pk.get("id") or 0)
            except (TypeError, ValueError):
                pid = 0
            if pid > 0 and pid not in out:
                out[pid] = idx
                idx += 1
    return out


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
    if acc is None:
        search_dirs = [DEFAULT_OUTPUT_DIR, DEFAULT_GEN_DIR, DEFAULT_INBOX_DIR, DEFAULT_GACHA_HIT_DIR, DEFAULT_GACHA_NORANDOM_DIR]
        for sdir in search_dirs:
            if acc is not None or not sdir.is_dir():
                continue
            stack = [str(sdir)]
            while stack and acc is None:
                cur = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            name = entry.name
                            if entry.is_dir(follow_symlinks=False):
                                if not name.startswith(".") and name != "__pycache__" and not name.startswith("backup_"):
                                    stack.append(entry.path)
                            elif name.lower().endswith(".dat") and entry.is_file(follow_symlinks=False):
                                try:
                                    acc = PesDatAccount.from_file(entry.path)
                                    break
                                except Exception:
                                    continue
                except OSError:
                    continue
    if acc is None:
        raise FileNotFoundError("ไม่พบไฟล์ .dat ใน accounts/ หรือ accounts_gen/ สำหรับดึงข้อมูลตู้จากเซิร์ฟเวอร์")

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
    """Decode drag-and-drop ``.dat`` / ``.zip`` / ``.json`` / multi-line items into ``PesDatAccount`` list."""
    out: List[PesDatAccount] = []
    seen = set()

    def _consume_payload(fname: str, raw_bytes: bytes) -> None:
        if not raw_bytes:
            return
        if fname.lower().endswith(".zip") or raw_bytes[:2] == b"PK":
            try:
                with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        norm = info.filename.replace("\\", "/")
                        if "__MACOSX" in norm or ".." in norm.split("/"):
                            continue
                        low = norm.lower()
                        if not (low.endswith(".dat") or low.endswith(".json") or low.endswith(".txt")):
                            continue
                        if info.file_size > 1024 * 1024:
                            continue
                        _consume_payload(Path(norm).name, zf.read(info.filename))
                return
            except Exception:
                return
        for sub_name, sub_bytes in _parse_single_or_multiline(fname, raw_bytes):
            try:
                acc = PesDatAccount.from_bytes(sub_bytes, file_path=sub_name)
                if acc.user_code not in seen:
                    seen.add(acc.user_code)
                    out.append(acc)
            except Exception:
                continue

    for item in uploaded_items:
        fname = str(item.get("filename") or "upload.dat")
        raw_bytes = b""
        if item.get("content_b64"):
            raw_bytes = base64.b64decode(item["content_b64"])
        elif item.get("text"):
            raw_bytes = str(item["text"]).encode("utf-8")
        _consume_payload(fname, raw_bytes)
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
        self.scanning_files: bool = False
        self.started_at: float = 0.0
        self.config: Optional[GachaRunConfig] = None

        self.total_accounts: int = 0
        self.processed_count: int = 0
        self.spins_total: int = 0
        self.hit_count: int = 0
        self.skip_count: int = 0
        self.norandom_count: int = 0
        self.fail_count: int = 0

        self.results: Deque[Dict[str, Any]] = deque(maxlen=200)
        self.spun_codes: List[str] = []
        self._spun_set: set[str] = set()
        self.hit_codes: List[str] = []
        self.hit_dat_bytes: Dict[str, bytes] = {}
        self.hit_dat_files: Dict[str, Tuple[str, bytes]] = {}
        self.hit_names_map: Dict[str, List[str]] = {}
        self.norandom_codes: List[str] = []
        self.norandom_dat_files: Dict[str, Tuple[str, bytes]] = {}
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

            accounts_queue: Optional[List[Any]] = None  # non-None when source == "uploaded"
            src_dir: Optional[Path] = None
            if cfg.source == "uploaded":
                accounts_queue = decode_uploaded_accounts(cfg.uploaded_items)
                if not accounts_queue:
                    raise ValueError("ไม่พบไฟล์ .dat ที่ใช้งานได้ในไฟล์ที่ลากลงมา")
                if cfg.max_accounts > 0:
                    accounts_queue = accounts_queue[: cfg.max_accounts]
            else:
                if cfg.source == "inbox":
                    src_dir = DEFAULT_INBOX_DIR
                elif cfg.source == "gen":
                    src_dir = DEFAULT_GEN_DIR
                elif cfg.source == "gacha_norandom":
                    src_dir = DEFAULT_GACHA_NORANDOM_DIR
                else:
                    src_dir = DEFAULT_OUTPUT_DIR
                if not has_any_dat_file(src_dir, recursive=True):
                    raise ValueError(f"ไม่พบไฟล์ .dat ใน {src_dir}")

            proxies = parse_proxy_lines(load_proxies_text()) if cfg.use_proxy else []
            if proxies:
                random.shuffle(proxies)

            self._stop_event.clear()
            self._pause_event.set()
            self.running = True
            self.paused = False
            self.scanning_files = accounts_queue is None
            self.started_at = time.time()
            self.config = cfg
            self.total_accounts = len(accounts_queue) if accounts_queue is not None else 0
            self.processed_count = 0
            self.spins_total = 0
            self.hit_count = 0
            self.skip_count = 0
            self.norandom_count = 0
            self.fail_count = 0
            self.results.clear()
            self.spun_codes.clear()
            self._spun_set.clear()
            self.hit_codes.clear()
            self.hit_dat_bytes.clear()
            self.hit_dat_files.clear()
            self.hit_names_map.clear()
            self.norandom_codes.clear()
            self.norandom_dat_files.clear()
            self.logs.clear()

        count_lbl = f"{len(accounts_queue)} ไอดี" if accounts_queue is not None else "กำลังรวบรวมไฟล์ .dat..."
        self._log(
            f"เริ่มสุ่มตู้ #{cfg.agent_id}: {count_lbl} | รอบ={'All-in' if cfg.rounds == 0 else cfg.rounds} | "
            f"ต่อรอบ=x{cfg.count_per_round} | {cfg.buy_type}"
        )
        self._thread = threading.Thread(
            target=self._run_loop,
            args=(cfg, accounts_queue, src_dir, proxies),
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
            self._log("กำลังหยุดสุ่ม...")

    def _run_loop(
        self,
        cfg: GachaRunConfig,
        uploaded_items: Optional[List[Any]],
        src_dir: Optional[Path],
        proxies: List[str],
    ) -> None:
        idx = 0
        idx_lock = threading.Lock()
        proxy_sel = _ProxySelector(proxies, max_cap=6)
        w_count = max(1, min(256, cfg.workers))
        max_attempts = proxy_sel.max_attempts
        hit_ct_set = {normalize_card_type(c) for c in (cfg.stop_card_types or ["BIG_TIME", "EPIC", "SHOW_TIME"]) if c}
        stop_pid_set = {int(x) for x in (cfg.stop_player_ids or []) if int(x) > 0}

        try:
            items: List[Any] = list(uploaded_items) if uploaded_items is not None else []
            if uploaded_items is None and src_dir is not None:
                files = iter_dat_files(src_dir, recursive=True, sort=False)
                if len(files) <= 5000:
                    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                else:
                    files.sort(key=lambda p: str(p))
                if cfg.min_coins > 0:
                    filtered_files: List[Path] = []
                    for p in files:
                        if self._stop_event.is_set():
                            break
                        tag_coin = extract_coin_tag(p.name)
                        if tag_coin is not None and tag_coin < cfg.min_coins:
                            continue
                        if tag_coin is None:
                            try:
                                acc = PesDatAccount.from_file(p)
                                if acc.coin is not None and acc.coin < cfg.min_coins:
                                    continue
                            except Exception:
                                continue
                        filtered_files.append(p)
                        if cfg.max_accounts > 0 and len(filtered_files) >= cfg.max_accounts:
                            break
                    items = filtered_files
                else:
                    items = files[: cfg.max_accounts] if cfg.max_accounts > 0 else files
                with self._lock:
                    self.total_accounts = len(items)
                    self.scanning_files = False
                self._log(f"สแกนพบ {len(items):,} ไอดีที่ตรงเงื่อนไข | เริ่มรัน {w_count} workers")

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
                        px = proxy_sel.pick(attempt)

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
                            # Persist updated coins/auth_code back to the account's folder (not file path)
                            if isinstance(it, Path) and it.is_file():
                                try:
                                    saved_path = Path(res["account"].save(it.parent))
                                    if saved_path.resolve() != it.resolve() and it.is_file():
                                        it.unlink(missing_ok=True)
                                    invalidate_vault_cache()
                                except Exception:
                                    pass
                            _save_team_entry(res)

                            spins_done_here = int(res.get("spins_done") or 0)
                            pulled = res["pulled_players"]
                            if stop_pid_set:
                                hits = [p for p in pulled if int(p.get("id") or 0) in stop_pid_set]
                            else:
                                hits = [p for p in pulled if normalize_card_type(p.get("type")) in hit_ct_set]
                            is_hit = bool(hits)
                            uc_norm = str(res["user_code"] or "").strip().upper()
                            coins_left = int(res.get("coins") or 0)

                            hit_player_names = [str(p.get("name") or "").strip() for p in hits if str(p.get("name") or "").strip()]
                            hit_detail_labels = [f"{p.get('name', '?')} ({p.get('ovr', 0)})" for p in hits]
                            hit_fname = build_hit_dat_filename(uc_norm or res["user_code"], coins_left, hit_player_names)
                            norandom_fname = res["account"].export_filename(coin=coins_left)

                            # Route files into separated folders:
                            # - HIT -> accounts_gacha_hit/[{coins}]-{hit_names}-{code}.dat + hits.txt
                            # - norandom (spins_done == 0) -> accounts_gacha_norandom/[{coins}]-{code}.dat
                            # - normal spun -> updated in source folder
                            if spins_done_here == 0:
                                try:
                                    saved_path = Path(res["account"].save(DEFAULT_GACHA_NORANDOM_DIR, filename=norandom_fname))
                                    if isinstance(it, Path) and it.is_file() and saved_path.resolve() != it.resolve():
                                        it.unlink(missing_ok=True)
                                    invalidate_vault_cache()
                                except Exception:
                                    pass
                            elif is_hit:
                                try:
                                    saved_path = Path(res["account"].save(DEFAULT_GACHA_HIT_DIR, filename=hit_fname))
                                    if isinstance(it, Path) and it.is_file() and saved_path.resolve() != it.resolve():
                                        it.unlink(missing_ok=True)
                                    invalidate_vault_cache()
                                except Exception:
                                    pass
                                _append_hit_log(DEFAULT_GACHA_HIT_DIR, uc_norm or res["user_code"], coins_left, hits, hit_fname)
                            elif isinstance(it, Path) and it.is_file():
                                try:
                                    saved_path = Path(res["account"].save(it.parent))
                                    if saved_path.resolve() != it.resolve() and it.is_file():
                                        it.unlink(missing_ok=True)
                                    invalidate_vault_cache()
                                except Exception:
                                    pass

                            _save_team_entry(res)

                            with self._lock:
                                self.processed_count += 1
                                self.spins_total += spins_done_here
                                if spins_done_here == 0:
                                    self.skip_count += 1
                                    self.norandom_count += 1
                                    if uc_norm and uc_norm not in self.norandom_codes:
                                        self.norandom_codes.append(uc_norm)
                                    try:
                                        self.norandom_dat_files[uc_norm or res["user_code"]] = (norandom_fname, res["account"].to_dat_bytes())
                                    except Exception:
                                        pass
                                    self.results.appendleft({
                                        "user_code": res["user_code"],
                                        "coins": coins_left,
                                        "gp": res["gp"],
                                        "spins_done": 0,
                                        "stop_reason": res["stop_reason"],
                                        "is_hit": False,
                                        "status": "NORANDOM",
                                        "hit_names": [],
                                        "pulled_players": [],
                                        "ts": time.strftime("%H:%M:%S"),
                                    })
                                else:
                                    if uc_norm and uc_norm not in self._spun_set:
                                        self._spun_set.add(uc_norm)
                                        self.spun_codes.append(uc_norm)
                                    if is_hit:
                                        self.hit_count += 1
                                        if uc_norm and uc_norm not in self.hit_codes:
                                            self.hit_codes.append(uc_norm)
                                        self.hit_names_map[uc_norm or res["user_code"]] = hit_detail_labels
                                        try:
                                            dat_b = res["account"].to_dat_bytes()
                                            self.hit_dat_bytes[uc_norm or res["user_code"]] = dat_b
                                            self.hit_dat_files[uc_norm or res["user_code"]] = (hit_fname, dat_b)
                                        except Exception:
                                            pass
                                    self.results.appendleft({
                                        "user_code": res["user_code"],
                                        "coins": coins_left,
                                        "gp": res["gp"],
                                        "spins_done": spins_done_here,
                                        "stop_reason": res["stop_reason"],
                                        "is_hit": is_hit,
                                        "status": "HIT" if is_hit else "SPIN",
                                        "hit_names": hit_detail_labels if is_hit else [],
                                        "pulled_players": pulled[:12],
                                        "ts": time.strftime("%H:%M:%S"),
                                    })
                            if spins_done_here > 0:
                                top_txt = ", ".join(f"{p['name']}({p['ovr']})" for p in (hits or pulled)[:4])
                                prefix = "🎯 HIT " if is_hit else ""
                                self._log(f"[W{wid + 1}] {prefix}{res['user_code']} x{spins_done_here} ({coins_left}C): {top_txt}")
                            else:
                                self._log(f"[W{wid + 1}] ⏭️ norandom {res['user_code']} (เหลือ {coins_left}C): {res.get('stop_reason') or 'ไม่มีเหรียญ/สิทธิ์'}")
                            ok = True
                            break
                        except PesApiError as exc:
                            last_err = str(exc)
                            if exc.command == "CMD_USE_MYCLUB_AGENT" or getattr(exc, "category", "") in (
                                "permanent_account",
                                "global_config",
                                "account_invalid",
                            ):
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
                        self._log(f"[W{wid + 1}] {acc.user_code}: {last_err[:90]}")

            if items:
                with ThreadPoolExecutor(max_workers=w_count) as ex:
                    futs = [ex.submit(_worker, i) for i in range(w_count)]
                    for f in futs:
                        f.result()
        finally:
            _flush_team_cache(force=True)
            self._persist_last_run(cfg.agent_id)
            with self._lock:
                self.scanning_files = False
                self.running = False
                self.paused = False
            self._log(f"สุ่มเสร็จสิ้น: {self.processed_count}/{self.total_accounts} ไอดี | ยิงไป {self.spins_total} รอบ | เจอแรร์ {self.hit_count} | ข้าม(หมดสิทธิ์/เหรียญ) {self.skip_count}")

    def _persist_last_run(self, agent_id: int = 0) -> None:
        with self._lock:
            payload = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "agent_id": int(agent_id or (self.config.agent_id if self.config else 0)),
                "spun_codes": list(self.spun_codes),
                "hit_codes": list(self.hit_codes),
                "norandom_codes": list(self.norandom_codes),
                "hit_names_map": dict(self.hit_names_map),
            }
        try:
            DEFAULT_GACHA_LAST_RUN.parent.mkdir(parents=True, exist_ok=True)
            tmp = DEFAULT_GACHA_LAST_RUN.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(DEFAULT_GACHA_LAST_RUN)
        except Exception:
            pass

    def get_last_codes(self) -> Dict[str, Any]:
        with self._lock:
            if self.spun_codes or self.hit_codes or self.norandom_codes:
                return {
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "agent_id": int(self.config.agent_id if self.config else 0),
                    "spun_codes": list(self.spun_codes),
                    "hit_codes": list(self.hit_codes),
                    "norandom_codes": list(self.norandom_codes),
                    "hit_names_map": dict(self.hit_names_map),
                }
        if DEFAULT_GACHA_LAST_RUN.is_file():
            try:
                raw = json.loads(DEFAULT_GACHA_LAST_RUN.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return {
                        "ts": str(raw.get("ts") or ""),
                        "agent_id": int(raw.get("agent_id") or 0),
                        "spun_codes": [str(c).strip().upper() for c in (raw.get("spun_codes") or []) if str(c).strip()],
                        "hit_codes": [str(c).strip().upper() for c in (raw.get("hit_codes") or []) if str(c).strip()],
                        "norandom_codes": [str(c).strip().upper() for c in (raw.get("norandom_codes") or []) if str(c).strip()],
                        "hit_names_map": dict(raw.get("hit_names_map") or {}),
                    }
            except Exception:
                pass
        return {"ts": "", "agent_id": 0, "spun_codes": [], "hit_codes": [], "norandom_codes": [], "hit_names_map": {}}

    def export_hit_zip_bytes(self) -> bytes:
        buf = io.BytesIO()
        with self._lock:
            files_map = dict(self.hit_dat_files)
            raw_map = dict(self.hit_dat_bytes)
            names_map = dict(self.hit_names_map)
        summary_lines: List[str] = []
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            codes = list(files_map.keys()) or list(raw_map.keys())
            for code in codes:
                if code in files_map:
                    fname, raw = files_map[code]
                else:
                    fname, raw = f"{code}.dat", raw_map[code]
                zf.writestr(fname, raw)
                hit_txt = ", ".join(names_map.get(code, [])) or "-"
                summary_lines.append(f"{code} | HIT: {hit_txt} | File: {fname}")
            if summary_lines:
                zf.writestr("hits.txt", ("\n".join(summary_lines) + "\n").encode("utf-8"))
        return buf.getvalue()

    def export_norandom_zip_bytes(self) -> bytes:
        buf = io.BytesIO()
        with self._lock:
            entries = list(self.norandom_dat_files.items())
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for _code, (fname, raw) in entries:
                zf.writestr(fname, raw)
        return buf.getvalue()

    def get_hit_bundle_inputs(self) -> Tuple[List[str], Dict[str, Tuple[str, bytes]], Dict[str, List[str]]]:
        with self._lock:
            codes = list(self.hit_codes)
            files_map = dict(self.hit_dat_files)
            names_map = dict(self.hit_names_map)
        if not codes:
            last = self.get_last_codes()
            codes = list(last.get("hit_codes") or [])
            names_map = dict(last.get("hit_names_map") or {})
        return codes, files_map, names_map

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            elapsed = int(max(0.0, now - self.started_at)) if self.started_at else 0
            return {
                "running": self.running,
                "paused": self.paused,
                "scanning_files": self.scanning_files,
                "elapsed_sec": elapsed,
                "total_accounts": self.total_accounts,
                "processed_count": self.processed_count,
                "spins_total": self.spins_total,
                "hit_count": self.hit_count,
                "skip_count": self.skip_count,
                "norandom_count": self.norandom_count,
                "fail_count": self.fail_count,
                "spun_count": len(self.spun_codes),
                "spun_codes": list(self.spun_codes),
                "hit_codes": list(self.hit_codes),
                "norandom_codes": list(self.norandom_codes),
                "results": list(self.results),
                "logs": list(self.logs)[:60],
            }
