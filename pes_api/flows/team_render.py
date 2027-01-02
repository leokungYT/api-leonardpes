# -*- coding: utf-8 -*-
"""Render eFootball 'Players' PNGs (``C{coins}_{user_code}.png``) directly onto the real in-game template."""
from __future__ import annotations

import io
import os
import re
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFont

from .dat_vault import DEFAULT_GACHA_HIT_DIR, DEFAULT_GACHA_NORANDOM_DIR, DEFAULT_INBOX_DIR
from .id_creator import DEFAULT_GEN_DIR, DEFAULT_OUTPUT_DIR
from .team_checker import (
    _TEAM_CACHE_LOCK,
    _load_team_cache,
    build_dat_path_map,
    check_single_team,
    filter_players_by_criteria,
    find_dat_by_user_code,
    normalize_card_type,
    resolve_team_source_dir,
)

BASE_DIR = Path(__file__).resolve().parents[2]
TEMPLATE_PNG = Path(__file__).resolve().parents[1] / "assets" / "pes_players_template.png"
DEFAULT_CARD_IMG_CACHE = Path(__file__).resolve().parents[1] / "card_img_cache"
DEFAULT_EXPORT_IMG_DIR = BASE_DIR / "exports" / "team_cards"
_IMG_MEM_CACHE: Dict[int, Image.Image] = {}
_IMG_MISS_CACHE: Dict[int, float] = {}
_CARD_RESIZED_CACHE: Dict[Tuple[int, int], Image.Image] = {}
_IMG_LOCK = threading.Lock()
_TEMPLATE_LOCK = threading.Lock()
_TEMPLATE_CACHE: Optional[Image.Image] = None
_TEMPLATE_RGB_CACHE: Optional[Image.Image] = None
_HTTP_LOCAL = threading.local()
_SAFE_NAME_RE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_CARD_BG_RGB = (2, 4, 18)
_MISS_TTL_SEC = 1800.0

# Measured directly on pes_players_template.png (960x540)
_COL_X = (183, 337, 492, 647)
_CARD_W = 130
_CARD_H = 185
_ROW_Y = (53, 256, 461)
_BOTTOM_CLIP_Y = 483  # Leave original < Back / Action / Rotate bar completely untouched

_FONT_CANDIDATES_BOLD = [
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\tahomabd.ttf",
]
_FONT_CANDIDATES_REG = [
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\tahoma.ttf",
]


@lru_cache(maxsize=16)
def _load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _FONT_CANDIDATES_BOLD if bold else _FONT_CANDIDATES_REG
    for fp in candidates:
        if Path(fp).is_file():
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _get_template() -> Image.Image:
    global _TEMPLATE_CACHE, _TEMPLATE_RGB_CACHE
    with _TEMPLATE_LOCK:
        if _TEMPLATE_RGB_CACHE is None:
            if not TEMPLATE_PNG.is_file():
                raise FileNotFoundError(f"Template image not found: {TEMPLATE_PNG}")
            with Image.open(TEMPLATE_PNG) as im:
                _TEMPLATE_CACHE = im.convert("RGBA")
                _TEMPLATE_RGB_CACHE = _TEMPLATE_CACHE.convert("RGB")
        return _TEMPLATE_RGB_CACHE.copy()


def _get_http_session() -> requests.Session:
    sess = getattr(_HTTP_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update({"User-Agent": "Mozilla/5.0"})
        _HTTP_LOCAL.session = sess
    return sess


def _download_card_image(pid: int, cache_dir: Path = DEFAULT_CARD_IMG_CACHE, timeout: int = 3) -> Optional[Image.Image]:
    now = time.time()
    with _IMG_LOCK:
        if pid in _IMG_MEM_CACHE:
            return _IMG_MEM_CACHE[pid]
        miss_until = _IMG_MISS_CACHE.get(pid, 0.0)
        if miss_until > now:
            return None

    cache_dir.mkdir(parents=True, exist_ok=True)
    local_file = cache_dir / f"{pid}_l.png"
    img: Optional[Image.Image] = None

    if local_file.is_file() and local_file.stat().st_size > 200:
        try:
            with Image.open(local_file) as im:
                img = im.convert("RGBA")
        except Exception:
            img = None

    if img is None:
        url = f"https://efimg.com/efootballhub22/images/player_cards/{pid}_l.png"
        try:
            r = _get_http_session().get(url, timeout=timeout)
            if r.status_code == 200 and len(r.content) > 200:
                with Image.open(io.BytesIO(r.content)) as im:
                    img = im.convert("RGBA")
                fd, tmp_path = tempfile.mkstemp(dir=str(cache_dir), suffix=".tmp")
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(r.content)
                    os.replace(tmp_path, local_file)
                except BaseException:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
        except Exception:
            img = None

    with _IMG_LOCK:
        if img is not None:
            _IMG_MEM_CACHE[pid] = img
            _IMG_MISS_CACHE.pop(pid, None)
        else:
            _IMG_MISS_CACHE[pid] = time.time() + _MISS_TTL_SEC
    return img


def _flatten_card_rgb(card_rgba: Image.Image) -> Image.Image:
    if card_rgba.mode != "RGBA":
        card_rgba = card_rgba.convert("RGBA")
    bg = Image.new("RGB", card_rgba.size, _CARD_BG_RGB)
    bg.paste(card_rgba, (0, 0), card_rgba)
    return bg


def _get_resized_card(pid: int, max_h: int) -> Optional[Image.Image]:
    if pid <= 0 or max_h <= 0:
        return None
    key = (pid, max_h)
    now = time.time()
    with _IMG_LOCK:
        cached = _CARD_RESIZED_CACHE.get(key)
        if cached is not None:
            return cached
        if _IMG_MISS_CACHE.get(pid, 0.0) > now:
            return None
    base_im = _download_card_image(pid)
    if base_im is None:
        return None
    with _IMG_LOCK:
        full = _CARD_RESIZED_CACHE.get((pid, _CARD_H))
        if full is None:
            resized_rgba = base_im.resize((_CARD_W, _CARD_H), Image.Resampling.BILINEAR)
            full = _flatten_card_rgb(resized_rgba)
            _CARD_RESIZED_CACHE[(pid, _CARD_H)] = full
        if max_h < _CARD_H:
            cropped = full.crop((0, 0, _CARD_W, max_h))
            _CARD_RESIZED_CACHE[key] = cropped
            return cropped
        return full


def prefetch_card_images(pids: Iterable[int], max_workers: int = 32) -> None:
    unique = [int(p) for p in set(pids) if int(p) > 0]
    if not unique:
        return
    now = time.time()
    with _IMG_LOCK:
        missing = [p for p in unique if p not in _IMG_MEM_CACHE and _IMG_MISS_CACHE.get(p, 0.0) <= now]
    if not missing:
        return
    with ThreadPoolExecutor(max_workers=min(max_workers, len(missing))) as ex:
        list(ex.map(_download_card_image, missing))


def _draw_fallback_card(draw: ImageDraw.ImageDraw, x: int, y: int, cw: int, ch: int, player: Dict[str, Any]) -> None:
    draw.rectangle([x, y, x + cw, y + ch], fill=(64, 14, 18), outline=(100, 116, 139), width=1)
    name = str(player.get("name") or player.get("id") or "")[:16]
    draw.text((x + 8, y + ch - 42), name, font=_load_font(12, bold=True), fill=(243, 244, 246))


def _select_showcase_players(
    players: List[Dict[str, Any]],
    card_types: Optional[List[str]] = None,
    target_ids: Optional[List[int]] = None,
    max_cards: int = 12,
) -> List[Dict[str, Any]]:
    """Put matched/promo cards first, then fill up to 12 slots with the rest of the squad."""
    priority = {"BIG_TIME": 8, "EPIC": 7, "SHOW_TIME": 6, "LEGENDARY": 5, "HIGHLIGHT": 4, "TRENDING": 3, "FEATURED": 2, "STANDARD": 1}

    def _sort_key(p: Dict[str, Any]) -> Tuple[int, int, int]:
        ct = normalize_card_type(p.get("type"))
        return (priority.get(ct, 0), int(p.get("stars") or 0), int(p.get("ovr") or 0))

    sorted_all = sorted(players, key=_sort_key, reverse=True)
    if target_ids or card_types:
        matched = filter_players_by_criteria(players, card_types=card_types, target_ids=target_ids)
        if matched:
            matched.sort(key=_sort_key, reverse=True)
            seen = {id(p) for p in matched}
            rest = [p for p in sorted_all if id(p) not in seen]
            return (matched + rest)[:max_cards]

    return sorted_all[:max_cards]


def _sanitize_file_part(text: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", str(text or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-+")
    return cleaned


def _build_bundle_base_name(
    entry: Dict[str, Any],
    card_types: Optional[List[str]] = None,
    target_ids: Optional[List[int]] = None,
    hit_names_override: Optional[List[str]] = None,
) -> Tuple[str, str]:
    """Return ``(base_filename, matched_names_summary)`` for paired ``.dat`` + ``.png`` export."""
    code = str(entry.get("user_code") or "UNKNOWN").strip().upper()
    coins = int(entry.get("coins") or 0)
    players = entry.get("players") or []
    if hit_names_override:
        raw_names = [re.sub(r"\(\d+\)$", "", n).strip() for n in hit_names_override if n]
        summary_txt = ", ".join(hit_names_override)
    else:
        matched = filter_players_by_criteria(players, card_types=card_types, target_ids=target_ids) if (card_types or target_ids) else []
        if not matched:
            matched = _select_showcase_players(players, card_types=card_types, target_ids=target_ids, max_cards=4)
        raw_names = [str(p.get("name") or "").strip() for p in matched if str(p.get("name") or "").strip()]
        summary_txt = ", ".join(f"{p.get('name', '?')} ({p.get('ovr', 0)})" for p in matched[:6])

    seen: set[str] = set()
    clean_parts: List[str] = []
    for nm in raw_names:
        s = _sanitize_file_part(nm)
        if s and s.lower() not in seen:
            seen.add(s.lower())
            clean_parts.append(s[:32])
            if len(clean_parts) >= 4:
                break
    joined = "+".join(clean_parts)
    if len(joined) > 96:
        joined = joined[:96].rstrip(" ._-+")
    base = f"C{coins}_{joined}_{code}" if joined else f"C{coins}_{code}"
    return base, (summary_txt or "-")


def render_team_showcase_png(
    entry: Dict[str, Any],
    card_types: Optional[List[str]] = None,
    target_ids: Optional[List[int]] = None,
    max_cards: int = 12,
    cols: int = 4,
    skip_prefetch: bool = False,
    compress_level: int = 3,
) -> Tuple[str, bytes]:
    """Composite team cards, Coins, GP, and Capacity onto the exact eFootball template PNG."""
    code = str(entry.get("user_code") or "UNKNOWN").strip().upper()
    coins = int(entry.get("coins") or 0)
    gp = int(entry.get("gp") or 0)
    total_players = int(entry.get("total_players") or len(entry.get("players") or []))
    players = _select_showcase_players(
        entry.get("players") or [],
        card_types=card_types,
        target_ids=target_ids,
        max_cards=12,
    )

    if not skip_prefetch:
        prefetch_card_images(int(p.get("id") or 0) for p in players)

    canvas = _get_template()
    draw = ImageDraw.Draw(canvas)

    # 1) Replace Top HUD numbers cleanly on pure-black bar
    f_num = _load_font(17, bold=False)
    f_cap = _load_font(16, bold=False)

    draw.rectangle([58, 6, 195, 36], fill=(0, 0, 0))
    draw.text((61, 10), f"{coins:,}", font=f_num, fill=(242, 242, 242))

    draw.rectangle([254, 6, 460, 36], fill=(0, 0, 0))
    draw.text((257, 10), f"{gp:,}", font=f_num, fill=(242, 242, 242))

    draw.rectangle([718, 6, 882, 36], fill=(0, 0, 0))
    draw.text((726, 11), f"Capacity: {total_players}/500", font=f_cap, fill=(242, 242, 242))

    # 2) Clear empty card slots cleanly or paint each card into the exact template slots
    f_ovr = _load_font(22, bold=True)
    f_std_name = _load_font(11, bold=True)

    for idx in range(12):
        r_idx = idx // 4
        c_idx = idx % 4
        x = _COL_X[c_idx]
        y = _ROW_Y[r_idx]
        max_h = max(0, min(_CARD_H, _BOTTOM_CLIP_Y - y))
        if max_h <= 0:
            continue

        if idx >= len(players):
            draw.rectangle([x, y, x + _CARD_W, y + max_h], fill=_CARD_BG_RGB)
            continue

        pl = players[idx]
        pid = int(pl.get("id") or 0)
        card_im = _get_resized_card(pid, max_h) if pid > 0 else None
        if card_im is not None:
            canvas.paste(card_im, (x, y))
        else:
            _draw_fallback_card(draw, x, y, _CARD_W, max_h, pl)

        ovr_txt = str(pl.get("ovr") or "")
        if ovr_txt and max_h > 30:
            draw.text((x + 8, y + 6), ovr_txt, font=f_ovr, fill=(10, 10, 14))
            draw.text((x + 7, y + 5), ovr_txt, font=f_ovr, fill=(248, 250, 252))

        if max_h >= _CARD_H and normalize_card_type(pl.get("type")) == "STANDARD":
            nm = str(pl.get("name") or "")[:16]
            nw = int(draw.textlength(nm, font=f_std_name)) if hasattr(draw, "textlength") else len(nm) * 6
            nx = x + max(4, (_CARD_W - nw) // 2)
            draw.text((nx + 1, y + _CARD_H - 35), nm, font=f_std_name, fill=(10, 10, 14))
            draw.text((nx, y + _CARD_H - 36), nm, font=f_std_name, fill=(248, 250, 252))

        if max_h >= _CARD_H:
            if idx == 0:
                draw.rectangle([x, y, x + _CARD_W - 1, y + _CARD_H - 1], outline=(255, 255, 255), width=2)
            else:
                draw.rectangle([x, y, x + _CARD_W - 1, y + _CARD_H - 1], outline=(105, 112, 124), width=1)
        else:
            draw.line([(x, y), (x + _CARD_W - 1, y)], fill=(105, 112, 124), width=1)
            draw.line([(x, y), (x, y + max_h - 1)], fill=(105, 112, 124), width=1)
            draw.line([(x + _CARD_W - 1, y), (x + _CARD_W - 1, y + max_h - 1)], fill=(105, 112, 124), width=1)

    out = io.BytesIO()
    canvas.save(out, format="PNG", compress_level=compress_level)
    fname = f"C{coins}_{code}.png"
    return fname, out.getvalue()


def get_team_entry_for_render(
    user_code: str,
    use_proxy: bool = False,
    source: str = "",
    folder_path: str = "",
) -> Dict[str, Any]:
    code = (user_code or "").strip().upper()
    with _TEAM_CACHE_LOCK:
        cache = _load_team_cache()
        entry = cache.get(code)
    if entry and entry.get("players"):
        return entry
    root: Optional[Path] = None
    if source or folder_path:
        try:
            root = resolve_team_source_dir(source or "custom", folder_path)
        except ValueError:
            root = None
    return check_single_team(code, use_proxy=use_proxy, root=root)


def render_team_batch_images(
    user_codes: List[str],
    card_types: Optional[List[str]] = None,
    target_ids: Optional[List[int]] = None,
    max_cards: int = 12,
    cols: int = 4,
    mode: str = "zip",
    out_dir: Path = DEFAULT_EXPORT_IMG_DIR,
    zip_out_path: Optional[Path] = None,
    dat_bytes_map: Optional[Dict[str, Tuple[str, bytes]]] = None,
    hit_names_map: Optional[Dict[str, List[str]]] = None,
    on_progress: Optional[Callable[[int, int], None]] = None,
    source: str = "",
    folder_path: str = "",
) -> Dict[str, Any]:
    """Render showcase PNGs (or paired ``.dat`` + ``.png`` bundle) in parallel across worker threads."""
    with _TEAM_CACHE_LOCK:
        cache = _load_team_cache()

    clean_codes: List[str] = []
    seen = set()
    for raw in user_codes:
        c = (raw or "").strip().upper()
        if c and c not in seen:
            seen.add(c)
            clean_codes.append(c)

    entries: List[Dict[str, Any]] = []
    all_pids: List[int] = []
    for c in clean_codes:
        ent = cache.get(c)
        if not ent or not ent.get("players"):
            continue
        entries.append(ent)
        sel = _select_showcase_players(ent.get("players") or [], card_types=card_types, target_ids=target_ids, max_cards=12)
        all_pids.extend(int(p.get("id") or 0) for p in sel)

    prefetch_card_images(all_pids, max_workers=32)
    total = len(entries)
    workers = min(16, max(4, (os.cpu_count() or 4) * 2))

    if mode == "folder":
        out_dir.mkdir(parents=True, exist_ok=True)
        saved_files: List[str] = []
        lock = threading.Lock()
        done_cnt = 0

        def _do_folder(ent: Dict[str, Any]) -> str:
            fname, png_bytes = render_team_showcase_png(
                ent,
                card_types=card_types,
                target_ids=target_ids,
                max_cards=max_cards,
                cols=cols,
                skip_prefetch=True,
                compress_level=1,
            )
            (out_dir / fname).write_bytes(png_bytes)
            return fname

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_do_folder, ent) for ent in entries]
            for fut in as_completed(futs):
                fn = fut.result()
                with lock:
                    saved_files.append(fn)
                    done_cnt += 1
                    cur_done = done_cnt
                if on_progress:
                    on_progress(cur_done, total)

        return {
            "mode": "folder",
            "folder": str(out_dir),
            "count": len(saved_files),
            "files": saved_files[:50],
        }

    is_bundle = mode == "bundle_zip"
    dat_map = dat_bytes_map or {}
    hnames_map = hit_names_map or {}
    dat_path_map: Dict[str, Path] = {}
    if is_bundle:
        roots: List[Path] = []
        if source or folder_path:
            try:
                roots.append(resolve_team_source_dir(source or "custom", folder_path))
            except ValueError:
                pass
        for r in (DEFAULT_OUTPUT_DIR, DEFAULT_GACHA_HIT_DIR, DEFAULT_GEN_DIR, DEFAULT_INBOX_DIR, DEFAULT_GACHA_NORANDOM_DIR):
            if r not in roots:
                roots.append(r)
        dat_path_map = build_dat_path_map(roots)

    def _render_one(ent: Dict[str, Any]) -> Tuple[str, bytes, Optional[bytes], str]:
        code = str(ent.get("user_code") or "UNKNOWN").strip().upper()
        fname, png_bytes = render_team_showcase_png(
            ent,
            card_types=card_types,
            target_ids=target_ids,
            max_cards=max_cards,
            cols=cols,
            skip_prefetch=True,
            compress_level=1,
        )
        if not is_bundle:
            return fname, png_bytes, None, ""
        base, summary_txt = _build_bundle_base_name(
            ent,
            card_types=card_types,
            target_ids=target_ids,
            hit_names_override=hnames_map.get(code),
        )
        dat_raw: Optional[bytes] = None
        if code in dat_map:
            dat_raw = dat_map[code][1]
        else:
            fp = dat_path_map.get(code)
            if fp is not None and fp.is_file():
                dat_raw = fp.read_bytes()
        summary_line = f"{code} | Coins: {int(ent.get('coins') or 0)} | HIT: {summary_txt} | Folder: {base}/"
        return base, png_bytes, dat_raw, summary_line

    zbuf: Optional[io.BytesIO] = None
    if zip_out_path is not None:
        zip_out_path.parent.mkdir(parents=True, exist_ok=True)
        zf = zipfile.ZipFile(zip_out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1)
    else:
        zbuf = io.BytesIO()
        zf = zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1)

    done_cnt = 0
    summary_lines: List[str] = []
    chunk_size = 256
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for start_i in range(0, total, chunk_size):
                batch_ents = entries[start_i : start_i + chunk_size]
                futs = [ex.submit(_render_one, ent) for ent in batch_ents]
                for fut in as_completed(futs):
                    name_or_base, png_bytes, dat_raw, summary_line = fut.result()
                    if is_bundle:
                        zf.writestr(f"{name_or_base}/{name_or_base}.png", png_bytes, compress_type=zipfile.ZIP_STORED)
                        if dat_raw is not None:
                            zf.writestr(f"{name_or_base}/{name_or_base}.dat", dat_raw)
                        if summary_line:
                            summary_lines.append(summary_line)
                    else:
                        zf.writestr(name_or_base, png_bytes, compress_type=zipfile.ZIP_STORED)
                    done_cnt += 1
                    if on_progress:
                        on_progress(done_cnt, total)
        if is_bundle and summary_lines:
            zf.writestr("hits.txt", ("\n".join(sorted(summary_lines)) + "\n").encode("utf-8"))
    finally:
        zf.close()

    res: Dict[str, Any] = {
        "mode": mode,
        "count": total,
    }
    if zip_out_path is not None:
        res["zip_path"] = str(zip_out_path)
        res["zip_size"] = zip_out_path.stat().st_size if zip_out_path.is_file() else 0
    else:
        res["zip_bytes"] = zbuf.getvalue() if zbuf is not None else b""
    return res


class CaptureBatchManager:
    """Background batch PNG / (.dat + PNG) capture manager so 3,000+ IDs never time out HTTP."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running: bool = False
        self.mode: str = "zip"
        self.total: int = 0
        self.done: int = 0
        self.folder: str = ""
        self.zip_path: Optional[Path] = None
        self.zip_filename: str = "pes_team_captures.zip"
        self.zip_size: int = 0
        self.error: str = ""
        self.started_at: float = 0.0
        self.finished_at: float = 0.0

    def start(
        self,
        user_codes: List[str],
        card_types: Optional[List[str]] = None,
        target_ids: Optional[List[int]] = None,
        max_cards: int = 8,
        cols: int = 4,
        mode: str = "zip",
        source: str = "",
        folder_path: str = "",
    ) -> None:
        clean_codes = [c.strip().upper() for c in user_codes if (c or "").strip()]
        if not clean_codes:
            raise ValueError("No user_codes provided")
        with self._lock:
            if self.running:
                raise RuntimeError("กำลังแคปรูปอยู่ กรุณารอสักครู่")
            old_zip = self.zip_path
            self.running = True
            self.mode = mode
            self.total = len(clean_codes)
            self.done = 0
            self.folder = str(DEFAULT_EXPORT_IMG_DIR) if mode == "folder" else ""
            self.zip_path = None
            self.zip_filename = (
                f"pes_hit_dat_png_{len(clean_codes)}_ids.zip"
                if mode == "bundle_zip"
                else f"pes_team_png_{len(clean_codes)}_ids.zip"
            )
            self.zip_size = 0
            self.error = ""
            self.started_at = time.time()
            self.finished_at = 0.0
        if old_zip and old_zip.is_file():
            try:
                old_zip.unlink()
            except OSError:
                pass

        threading.Thread(
            target=self._run,
            args=(clean_codes, card_types, target_ids, max_cards, cols, mode, source, folder_path),
            daemon=True,
        ).start()

    def _run(
        self,
        user_codes: List[str],
        card_types: Optional[List[str]],
        target_ids: Optional[List[int]],
        max_cards: int,
        cols: int,
        mode: str,
        source: str = "",
        folder_path: str = "",
    ) -> None:
        tmp_zip: Optional[Path] = None
        try:
            if mode != "folder":
                fd, tmp_name = tempfile.mkstemp(prefix="pes_cap_", suffix=".zip")
                os.close(fd)
                tmp_zip = Path(tmp_name)

            def _on_prog(done: int, total: int) -> None:
                with self._lock:
                    self.done = done
                    self.total = total

            res = render_team_batch_images(
                user_codes,
                card_types=card_types,
                target_ids=target_ids,
                max_cards=max_cards,
                cols=cols,
                mode=mode,
                zip_out_path=tmp_zip,
                on_progress=_on_prog,
                source=source,
                folder_path=folder_path,
            )
            with self._lock:
                self.done = res.get("count", self.total)
                self.total = res.get("count", self.total)
                if tmp_zip is not None:
                    self.zip_path = tmp_zip
                    self.zip_size = int(res.get("zip_size") or 0)
                if res.get("folder"):
                    self.folder = str(res["folder"])
        except Exception as exc:
            if tmp_zip and tmp_zip.is_file():
                try:
                    tmp_zip.unlink()
                except OSError:
                    pass
            with self._lock:
                self.error = str(exc)
        finally:
            with self._lock:
                self.running = False
                self.finished_at = time.time()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "mode": self.mode,
                "done": self.done,
                "total": self.total,
                "folder": self.folder,
                "download_ready": bool(self.zip_path and self.zip_path.is_file() and not self.running and not self.error),
                "zip_filename": self.zip_filename,
                "zip_size": self.zip_size,
                "error": self.error,
                "elapsed_sec": int(max(0.0, (self.finished_at or time.time()) - self.started_at)) if self.started_at else 0,
            }

    def get_download_info(self) -> Tuple[Path, str]:
        with self._lock:
            if self.running or not self.zip_path or not self.zip_path.is_file():
                raise FileNotFoundError("ยังไม่มีไฟล์ ZIP ที่สร้างเสร็จพร้อมดาวน์โหลด")
            return self.zip_path, self.zip_filename
