# -*- coding: utf-8 -*-
"""Render eFootball 'Players' PNGs (``C{coins}_{user_code}.png``) directly onto the real in-game template."""
from __future__ import annotations

import io
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFont

from .team_checker import (
    _TEAM_CACHE_LOCK,
    _load_team_cache,
    check_single_team,
    filter_players_by_criteria,
    normalize_card_type,
)

BASE_DIR = Path(__file__).resolve().parents[2]
TEMPLATE_PNG = Path(__file__).resolve().parents[1] / "assets" / "pes_players_template.png"
DEFAULT_CARD_IMG_CACHE = Path(__file__).resolve().parents[1] / "card_img_cache"
DEFAULT_EXPORT_IMG_DIR = BASE_DIR / "exports" / "team_cards"
_IMG_MEM_CACHE: Dict[int, Optional[Image.Image]] = {}
_IMG_LOCK = threading.Lock()
_TEMPLATE_CACHE: Optional[Image.Image] = None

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
    global _TEMPLATE_CACHE
    if _TEMPLATE_CACHE is None:
        if not TEMPLATE_PNG.is_file():
            raise FileNotFoundError(f"Template image not found: {TEMPLATE_PNG}")
        with Image.open(TEMPLATE_PNG) as im:
            _TEMPLATE_CACHE = im.convert("RGBA")
    return _TEMPLATE_CACHE.copy()


def _download_card_image(pid: int, cache_dir: Path = DEFAULT_CARD_IMG_CACHE, timeout: int = 8) -> Optional[Image.Image]:
    with _IMG_LOCK:
        if pid in _IMG_MEM_CACHE:
            return _IMG_MEM_CACHE[pid]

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
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
            if r.status_code == 200 and len(r.content) > 200:
                with Image.open(io.BytesIO(r.content)) as im:
                    img = im.convert("RGBA")
                tmp = local_file.with_suffix(".tmp")
                tmp.write_bytes(r.content)
                tmp.replace(local_file)
        except Exception:
            img = None

    with _IMG_LOCK:
        _IMG_MEM_CACHE[pid] = img
    return img


def prefetch_card_images(pids: Iterable[int], max_workers: int = 12) -> None:
    unique = [int(p) for p in set(pids) if int(p) > 0]
    if not unique:
        return
    with _IMG_LOCK:
        missing = [p for p in unique if p not in _IMG_MEM_CACHE]
    if not missing:
        return
    with ThreadPoolExecutor(max_workers=min(max_workers, len(missing))) as ex:
        list(ex.map(_download_card_image, missing))


def _draw_fallback_card(canvas: Image.Image, x: int, y: int, cw: int, ch: int, player: Dict[str, Any]) -> None:
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([x, y, x + cw, y + ch], fill=(64, 14, 18, 255), outline=(100, 116, 139, 200), width=1)
    name = str(player.get("name") or player.get("id") or "")[:16]
    draw.text((x + 8, y + ch - 42), name, font=_load_font(12, bold=True), fill=(243, 244, 246, 255))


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


def render_team_showcase_png(
    entry: Dict[str, Any],
    card_types: Optional[List[str]] = None,
    target_ids: Optional[List[int]] = None,
    max_cards: int = 12,
    cols: int = 4,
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

    prefetch_card_images(int(p.get("id") or 0) for p in players)

    canvas = _get_template()
    draw = ImageDraw.Draw(canvas)

    # 1) Replace Top HUD numbers cleanly on pure-black bar
    f_num = _load_font(17, bold=False)
    f_cap = _load_font(16, bold=False)

    # Erase template Coins ("0") and draw live Coins
    draw.rectangle([58, 6, 195, 36], fill=(0, 0, 0, 255))
    draw.text((61, 10), f"{coins:,}", font=f_num, fill=(242, 242, 242, 255))

    # Erase template GP ("20,000") and draw live GP
    draw.rectangle([254, 6, 460, 36], fill=(0, 0, 0, 255))
    draw.text((257, 10), f"{gp:,}", font=f_num, fill=(242, 242, 242, 255))

    # Erase template Capacity ("Capacity: 24/500") and draw live Capacity
    draw.rectangle([718, 6, 882, 36], fill=(0, 0, 0, 255))
    draw.text((726, 11), f"Capacity: {total_players}/500", font=f_cap, fill=(242, 242, 242, 255))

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
            # Cover unused template placeholder card with dark bg match
            draw.rectangle([x, y, x + _CARD_W, y + max_h], fill=(2, 4, 18, 255))
            continue

        pl = players[idx]
        pid = int(pl.get("id") or 0)
        card_im = _download_card_image(pid) if pid > 0 else None
        if card_im is not None:
            resized = card_im.resize((_CARD_W, _CARD_H), Image.Resampling.LANCZOS)
            if max_h < _CARD_H:
                resized = resized.crop((0, 0, _CARD_W, max_h))
            canvas.alpha_composite(resized, (x, y))
        else:
            _draw_fallback_card(canvas, x, y, _CARD_W, max_h, pl)

        d_card = ImageDraw.Draw(canvas)
        ovr_txt = str(pl.get("ovr") or "")
        if ovr_txt and max_h > 30:
            d_card.text((x + 8, y + 6), ovr_txt, font=f_ovr, fill=(0, 0, 0, 185))
            d_card.text((x + 7, y + 5), ovr_txt, font=f_ovr, fill=(248, 250, 252, 255))

        if max_h >= _CARD_H and normalize_card_type(pl.get("type")) == "STANDARD":
            nm = str(pl.get("name") or "")[:16]
            nw = int(d_card.textlength(nm, font=f_std_name)) if hasattr(d_card, "textlength") else len(nm) * 6
            nx = x + max(4, (_CARD_W - nw) // 2)
            d_card.text((nx + 1, y + _CARD_H - 35), nm, font=f_std_name, fill=(0, 0, 0, 190))
            d_card.text((nx, y + _CARD_H - 36), nm, font=f_std_name, fill=(248, 250, 252, 255))

        # Keep exact border style (white highlight on card 0, gray on cards 1+)
        if max_h >= _CARD_H:
            if idx == 0:
                d_card.rectangle([x, y, x + _CARD_W - 1, y + _CARD_H - 1], outline=(255, 255, 255, 255), width=2)
            else:
                d_card.rectangle([x, y, x + _CARD_W - 1, y + _CARD_H - 1], outline=(105, 112, 124, 180), width=1)
        else:
            # Top/side borders for row 2 peek
            d_card.line([(x, y), (x + _CARD_W - 1, y)], fill=(105, 112, 124, 180), width=1)
            d_card.line([(x, y), (x, y + max_h - 1)], fill=(105, 112, 124, 180), width=1)
            d_card.line([(x + _CARD_W - 1, y), (x + _CARD_W - 1, y + max_h - 1)], fill=(105, 112, 124, 180), width=1)

    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    fname = f"C{coins}_{code}.png"
    return fname, out.getvalue()


def get_team_entry_for_render(user_code: str, use_proxy: bool = False) -> Dict[str, Any]:
    code = (user_code or "").strip().upper()
    with _TEAM_CACHE_LOCK:
        cache = _load_team_cache()
        entry = cache.get(code)
    if entry and entry.get("players"):
        return entry
    return check_single_team(code, use_proxy=use_proxy)


def render_team_batch_images(
    user_codes: List[str],
    card_types: Optional[List[str]] = None,
    target_ids: Optional[List[int]] = None,
    max_cards: int = 12,
    cols: int = 4,
    mode: str = "zip",
    out_dir: Path = DEFAULT_EXPORT_IMG_DIR,
) -> Dict[str, Any]:
    """Render showcase PNGs for ``user_codes`` either as a ZIP buffer or saved folder files."""
    with _TEAM_CACHE_LOCK:
        cache = _load_team_cache()

    clean_codes = []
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

    prefetch_card_images(all_pids, max_workers=16)

    if mode == "folder":
        out_dir.mkdir(parents=True, exist_ok=True)
        saved_files: List[str] = []
        for ent in entries:
            fname, png_bytes = render_team_showcase_png(
                ent,
                card_types=card_types,
                target_ids=target_ids,
                max_cards=max_cards,
                cols=cols,
            )
            fp = out_dir / fname
            fp.write_bytes(png_bytes)
            saved_files.append(fname)
        return {
            "mode": "folder",
            "folder": str(out_dir),
            "count": len(saved_files),
            "files": saved_files[:50],
        }

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for ent in entries:
            fname, png_bytes = render_team_showcase_png(
                ent,
                card_types=card_types,
                target_ids=target_ids,
                max_cards=max_cards,
                cols=cols,
            )
            zf.writestr(fname, png_bytes)
    return {
        "mode": "zip",
        "count": len(entries),
        "zip_bytes": zbuf.getvalue(),
    }
