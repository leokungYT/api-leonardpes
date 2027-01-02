# -*- coding: utf-8 -*-
"""FastAPI HTTP server for creating and managing PES IDs (``.dat`` accounts)."""
from __future__ import annotations

import base64
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

from . import __version__
from .adb_bridge import PesAdbBridge
from .client.pes_http import ProtocolConfig, ProtocolNotCapturedError, import_capture_to_protocol
from .flows.dat_vault import (
    DEFAULT_FAILED_DIR,
    DEFAULT_INBOX_DIR,
    FolderImportManager,
    build_vault_zip,
    delete_vault_items,
    get_cached_bucket_counts,
    get_vault_stats,
    import_dat_items,
    import_from_folder,
    import_zip_bytes,
    list_vault_items,
    pull_from_adb,
    resolve_vault_dir,
    resolve_vault_file,
    restore_failed_items,
)
from .flows.id_creator import DEFAULT_OUTPUT_DIR, DEFAULT_PES_INPUT_DIR, PesIdCreator
from .flows.reroll_runner import (
    DEFAULT_PROXY_FILE,
    DailyConfig,
    DailyManager,
    RerollConfig,
    RerollManager,
    count_accounts_dat,
    load_proxies_text,
    parse_proxy_lines,
    save_proxies_text,
)
from .models.dat_account import PesDatAccount, list_dat_accounts
from .flows.gacha_runner import (
    GachaManager,
    GachaRunConfig,
    clear_saved_gacha_config,
    fetch_live_agents_snapshot,
    load_saved_gacha_config,
    save_gacha_config,
)
from .flows.team_checker import (
    TeamCheckManager,
    TeamScanConfig,
    check_single_team,
    collect_folder_user_codes,
    export_matched_zip,
    list_accounts_with_teams,
    list_player_catalog,
    match_cached_teams,
    resolve_team_source_dir,
    sync_player_index_from_server,
)
from .flows.team_render import (
    CaptureBatchManager,
    get_team_entry_for_render,
    render_team_batch_images,
    render_team_showcase_png,
)
from .flows.tutorial_runner import TutorialRunConfig, TutorialSkipManager

WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"

app = FastAPI(
    title="PES ID API",
    version=__version__,
    description="Hybrid HTTP + ADB/MuMu API for generating and managing jp.konami.pesam .dat accounts",
)

creator = PesIdCreator()
reroll_manager = RerollManager()
daily_manager = DailyManager()
folder_import_manager = FolderImportManager()
team_manager = TeamCheckManager()
gacha_manager = GachaManager()
capture_batch_manager = CaptureBatchManager()
tutorial_manager = TutorialSkipManager()


class CreateIdRequest(BaseModel):
    count: int = Field(default=1, ge=1, le=100, description="Number of PES IDs to create")
    mode: str = Field(default="auto", description="'auto', 'adb', or 'http'")
    serial: Optional[str] = Field(default=None, description="ADB device serial (for mode='adb')")
    proxy: Optional[str] = Field(default=None, description="HTTP proxy URL (for mode='http')")
    timeout_sec: int = Field(default=90, ge=10, le=600)
    sync_to_pes_input: bool = Field(
        default=False,
        description="Copy created .dat files directly into pes/input-id/",
    )


class PushIdRequest(BaseModel):
    serial: str = Field(..., description="Target ADB device serial, e.g. 127.0.0.1:5555")
    user_code: str = Field(..., description="UID / user_code to push")
    source_dir: str = Field(default=str(DEFAULT_OUTPUT_DIR))
    relaunch: bool = Field(default=False, description="Force-stop and relaunch jp.konami.pesam after push")


class ImportCaptureRequest(BaseModel):
    flows_jsonl: str = Field(..., description="Path to captured flows.jsonl")


class RerollStartRequest(BaseModel):
    target_count: int = Field(default=0, ge=0, le=100000)
    workers: int = Field(default=32, ge=1, le=256)
    use_proxy: bool = Field(default=True)
    complete_tutorial: bool = Field(default=True)
    claim_presents: bool = Field(default=True)
    claim_ads: bool = Field(default=True)
    play_daily: bool = Field(default=True)
    sync_to_pes_input: bool = Field(default=False)
    timeout_sec: int = Field(default=12, ge=3, le=60)


class ProxySaveRequest(BaseModel):
    text: str = Field(default="")
    protocol: str = Field(default="http")


class ProtocolUpdateRequest(BaseModel):
    client_version: str = Field(..., min_length=1)
    app_hash: str = Field(..., min_length=1)


@app.get("/", response_class=HTMLResponse)
def dashboard():
    if not WEB_INDEX.is_file():
        return HTMLResponse("<h1>Dashboard not found</h1>", status_code=404)
    return HTMLResponse(
        WEB_INDEX.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.get("/api/reroll/state")
def reroll_state():
    snap = reroll_manager.snapshot()
    proxies = parse_proxy_lines(load_proxies_text())
    proto = ProtocolConfig.load()
    counts = get_cached_bucket_counts(DEFAULT_OUTPUT_DIR, DEFAULT_FAILED_DIR, DEFAULT_INBOX_DIR)
    snap["proxy_count"] = len(proxies)
    snap["client_version"] = proto.client_version
    snap["accounts_total"] = counts["accounts_total"]
    snap["failed_total"] = counts["failed_total"]
    snap["inbox_total"] = counts["inbox_total"]
    snap["gen_total"] = counts.get("gen_total", 0)
    snap["gacha_hit_total"] = counts.get("gacha_hit_total", 0)
    snap["gacha_norandom_total"] = counts.get("gacha_norandom_total", 0)
    snap["tutorial_total"] = counts.get("tutorial_total", 0)
    snap["vault_scanning"] = counts["scanning"]
    return snap


class DailyStartRequest(BaseModel):
    workers: int = Field(default=32, ge=1, le=256)
    use_proxy: bool = Field(default=True)
    claim_presents: bool = Field(default=True)
    claim_ads: bool = Field(default=True)
    play_daily: bool = Field(default=True)
    filter_invalid: bool = Field(default=True)
    filter_unknown_login_errors: bool = Field(default=True)
    source: str = Field(default="accounts")
    move_from_source: Optional[bool] = Field(default=None)
    timeout_sec: int = Field(default=12, ge=3, le=60)


@app.get("/api/daily/state")
def daily_state():
    snap = daily_manager.snapshot()
    proxies = parse_proxy_lines(load_proxies_text())
    proto = ProtocolConfig.load()
    counts = get_cached_bucket_counts(DEFAULT_OUTPUT_DIR, DEFAULT_FAILED_DIR, DEFAULT_INBOX_DIR)
    snap["proxy_count"] = len(proxies)
    snap["client_version"] = proto.client_version
    snap["accounts_total"] = counts["accounts_total"]
    snap["failed_total"] = counts["failed_total"]
    snap["inbox_total"] = counts["inbox_total"]
    snap["gen_total"] = counts.get("gen_total", 0)
    snap["gacha_hit_total"] = counts.get("gacha_hit_total", 0)
    snap["gacha_norandom_total"] = counts.get("gacha_norandom_total", 0)
    snap["tutorial_total"] = counts.get("tutorial_total", 0)
    snap["vault_scanning"] = counts["scanning"]
    return snap


@app.post("/api/daily/start")
def daily_start(req: DailyStartRequest):
    try:
        daily_manager.start(
            DailyConfig(
                workers=req.workers,
                use_proxy=req.use_proxy,
                claim_presents=req.claim_presents,
                claim_ads=req.claim_ads,
                play_daily=req.play_daily,
                filter_invalid=req.filter_invalid,
                filter_unknown_login_errors=req.filter_unknown_login_errors,
                source=req.source,
                move_from_source=req.move_from_source,
                timeout_sec=req.timeout_sec,
            )
        )
        return {"status": "started"}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/daily/pause")
def daily_pause():
    return {"paused": daily_manager.pause_toggle()}


@app.post("/api/daily/stop")
def daily_stop():
    daily_manager.stop()
    return {"status": "stopping"}


@app.post("/api/reroll/start")
def reroll_start(req: RerollStartRequest):
    try:
        reroll_manager.start(
            RerollConfig(
                target_count=req.target_count,
                workers=req.workers,
                use_proxy=req.use_proxy,
                complete_tutorial=req.complete_tutorial,
                claim_presents=req.claim_presents,
                claim_ads=req.claim_ads,
                play_daily=req.play_daily,
                sync_to_pes_input=req.sync_to_pes_input,
                timeout_sec=req.timeout_sec,
            )
        )
        return {"status": "started"}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/reroll/pause")
def reroll_pause():
    paused = reroll_manager.pause_toggle()
    return {"paused": paused}


@app.post("/api/reroll/stop")
def reroll_stop():
    reroll_manager.stop()
    return {"status": "stopping"}


@app.get("/api/proxy")
def get_proxies():
    text = load_proxies_text()
    proxies = parse_proxy_lines(text)
    return {
        "file": str(DEFAULT_PROXY_FILE),
        "count": len(proxies),
        "text": text,
    }


@app.post("/api/proxy")
def save_proxies(req: ProxySaveRequest):
    if not req.text.strip():
        cur_text = load_proxies_text()
        cur = parse_proxy_lines(cur_text)
        return {
            "file": str(DEFAULT_PROXY_FILE),
            "count": len(cur),
            "text": cur_text,
        }
    proxies = save_proxies_text(req.text, default_protocol=req.protocol)
    return {
        "file": str(DEFAULT_PROXY_FILE),
        "count": len(proxies),
        "text": "\n".join(proxies),
    }


@app.delete("/api/proxy")
def clear_proxies():
    save_proxies_text("")
    return {"file": str(DEFAULT_PROXY_FILE), "count": 0, "text": ""}


@app.get("/api/protocol")
def get_protocol():
    cfg = ProtocolConfig.load()
    return {
        "base_url": cfg.base_url,
        "register_path": cfg.register_path,
        "client_version": cfg.client_version,
        "app_hash": cfg.app_hash,
    }


@app.post("/api/protocol")
def update_protocol(req: ProtocolUpdateRequest):
    cfg = ProtocolConfig.load()
    cfg.client_version = req.client_version.strip()
    cfg.app_hash = req.app_hash.strip()
    cfg.save()
    return {"status": "updated", "client_version": cfg.client_version, "app_hash": cfg.app_hash}


class VaultImportItem(BaseModel):
    filename: str = Field(default="imported.dat")
    content_b64: Optional[str] = Field(default=None)
    text: Optional[str] = Field(default=None)


class VaultImportRequest(BaseModel):
    items: List[VaultImportItem] = Field(default_factory=list)
    raw_text: str = Field(default="")
    target_bucket: str = Field(default="accounts")
    deduplicate: bool = Field(default=True)
    route_corrupt_to_failed: bool = Field(default=True)


class VaultImportFolderRequest(BaseModel):
    folder_path: str = Field(..., min_length=1)
    target_bucket: str = Field(default="accounts")
    recursive: bool = Field(default=True)
    move_files: bool = Field(default=False)


class VaultPullAdbRequest(BaseModel):
    serials: Optional[List[str]] = Field(default=None)
    target_bucket: str = Field(default="accounts")


class VaultRestoreRequest(BaseModel):
    filenames: Optional[List[str]] = Field(default=None)
    target_bucket: str = Field(default="accounts")


class VaultDeleteRequest(BaseModel):
    bucket: str = Field(default="failed")
    filenames: Optional[List[str]] = Field(default=None)
    delete_all: bool = Field(default=False)


@app.get("/api/vault/stats")
def vault_stats(refresh: bool = False):
    return get_vault_stats(refresh=refresh)


@app.get("/api/vault/items")
def vault_items(
    bucket: str = "accounts",
    search: str = "",
    min_coin: Optional[int] = None,
    limit: int = 150,
    offset: int = 0,
):
    try:
        return list_vault_items(bucket=bucket, search=search, min_coin=min_coin, limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/vault/import")
def vault_import(req: VaultImportRequest):
    payloads = []
    for item in req.items:
        if item.content_b64:
            try:
                raw = base64.b64decode(item.content_b64)
            except Exception:
                raise HTTPException(status_code=400, detail=f"Invalid base64 in {item.filename}")
        elif item.text is not None:
            raw = item.text.encode("utf-8")
        else:
            continue
        payloads.append((Path(item.filename).name or "imported.dat", raw))

    if req.raw_text.strip():
        payloads.append(("pasted_accounts.txt", req.raw_text.encode("utf-8")))

    if not payloads:
        raise HTTPException(status_code=400, detail="ไม่มีข้อมูลไฟล์ .dat ที่จะนำเข้า")
    try:
        return import_dat_items(
            payloads,
            target_bucket=req.target_bucket,
            deduplicate=req.deduplicate,
            route_corrupt_to_failed=req.route_corrupt_to_failed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/vault/import-zip")
async def vault_import_zip(
    request: Request,
    target_bucket: str = "accounts",
    deduplicate: bool = True,
    route_corrupt_to_failed: bool = True,
):
    raw_zip = await request.body()
    if not raw_zip:
        raise HTTPException(status_code=400, detail="ไฟล์ ZIP ว่างเปล่า")
    try:
        return import_zip_bytes(
            raw_zip,
            target_bucket=target_bucket,
            deduplicate=deduplicate,
            route_corrupt_to_failed=route_corrupt_to_failed,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"อ่านไฟล์ ZIP ไม่ได้: {exc}")


@app.post("/api/vault/import-folder")
def vault_import_folder(req: VaultImportFolderRequest):
    try:
        return import_from_folder(
            folder_path=req.folder_path,
            target_bucket=req.target_bucket,
            recursive=req.recursive,
            move_files=req.move_files,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/vault/import-folder-bg")
def vault_import_folder_bg(req: VaultImportFolderRequest):
    try:
        folder_import_manager.start(
            folder_path=req.folder_path,
            target_bucket=req.target_bucket,
            recursive=req.recursive,
            move_files=req.move_files,
        )
        return {"status": "started", **folder_import_manager.snapshot()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/vault/import-job")
def vault_import_job():
    return folder_import_manager.snapshot()


@app.post("/api/vault/pull-adb")
def vault_pull_adb(req: VaultPullAdbRequest):
    try:
        return pull_from_adb(serials=req.serials, target_bucket=req.target_bucket)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/vault/restore")
def vault_restore(req: VaultRestoreRequest):
    try:
        return restore_failed_items(filenames=req.filenames, target_bucket=req.target_bucket)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/vault/delete")
def vault_delete(req: VaultDeleteRequest):
    try:
        return delete_vault_items(bucket=req.bucket, filenames=req.filenames, delete_all=req.delete_all)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/vault/download/{bucket}/{filename:path}")
def vault_download_single(bucket: str, filename: str):
    try:
        fp = resolve_vault_file(bucket, filename)
        if not fp.is_file():
            raise HTTPException(status_code=404, detail=f"ไม่พบไฟล์ {filename}")
        return Response(
            content=fp.read_bytes(),
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{fp.name}"'},
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/vault/export-zip")
def vault_export_zip(
    bucket: str = "accounts",
    search: str = "",
    min_coin: Optional[int] = None,
):
    try:
        zip_bytes, count = build_vault_zip(bucket=bucket, search=search, min_coin=min_coin)
        if count == 0:
            raise HTTPException(status_code=404, detail="ไม่มีไฟล์ .dat ที่ตรงเงื่อนไขสำหรับดาวน์โหลด")
        stamp = time.strftime("%Y%m%d_%H%M%S")
        fname = f"pes_{bucket}_{count}ids_{stamp}.zip"
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/health")
def health():
    proto = ProtocolConfig.load()
    return {
        "status": "ok",
        "version": __version__,
        "http_protocol_ready": proto.is_ready,
        "output_dir": str(DEFAULT_OUTPUT_DIR),
        "pes_input_dir": str(DEFAULT_PES_INPUT_DIR),
    }


@app.get("/devices")
def list_devices(connect: bool = False, check_dat: bool = False):
    try:
        bridge = PesAdbBridge()
        if connect:
            bridge.connect_known_ports()
        devices = bridge.list_devices(check_dat=check_dat)
        return {"devices": [d.__dict__ for d in devices]}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/accounts")
def get_accounts(source: str = "accounts", limit: int = 100):
    target_dir = resolve_vault_dir(source) if source in ("accounts", "failed", "inbox", "pes-input") else DEFAULT_OUTPUT_DIR
    safe_limit = max(1, min(1000, limit))
    accounts = list_dat_accounts(target_dir, limit=safe_limit)
    items = [
        {
            **acc.to_dict(),
            "coin": acc.coin,
            "file_path": acc.file_path,
        }
        for acc in accounts
    ]
    return {"source": str(target_dir), "total": len(items), "items": items}


@app.get("/accounts/{user_code}")
def get_account(user_code: str, source: str = "accounts"):
    target_dir = resolve_vault_dir(source) if source in ("accounts", "failed", "inbox", "pes-input") else DEFAULT_OUTPUT_DIR
    for acc in list_dat_accounts(target_dir):
        if acc.user_code == user_code:
            return {**acc.to_dict(), "coin": acc.coin, "file_path": acc.file_path}
    raise HTTPException(status_code=404, detail=f"Account {user_code} not found in {target_dir}")


@app.post("/ids/create")
def create_ids(req: CreateIdRequest):
    try:
        results = creator.create_batch(
            count=req.count,
            mode=req.mode,
            serial=req.serial,
            proxy=req.proxy,
            timeout_sec=req.timeout_sec,
            sync_to_pes_input=req.sync_to_pes_input,
        )
        return {
            "created": len(results),
            "items": [
                {
                    "mode": r.mode,
                    "user_code": r.account.user_code,
                    "user_id": r.account.user_id,
                    "auth_code": r.account.auth_code,
                    "version": r.account.version,
                    "saved_path": r.saved_path,
                    "synced_to_input": r.synced_to_input,
                    "elapsed_sec": r.elapsed_sec,
                }
                for r in results
            ],
        }
    except ProtocolNotCapturedError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/ids/push")
def push_id(req: PushIdRequest):
    found: Optional[PesDatAccount] = None
    for acc in list_dat_accounts(req.source_dir):
        if acc.user_code == req.user_code:
            found = acc
            break
    if not found:
        raise HTTPException(status_code=404, detail=f"Account {req.user_code} not found in {req.source_dir}")
    try:
        bridge = PesAdbBridge()
        bridge.force_stop_game(req.serial)
        bridge.push_auth_dat(req.serial, found.to_dat_bytes())
        if req.relaunch:
            bridge.launch_game(req.serial)
        return {"status": "pushed", "serial": req.serial, "user_code": found.user_code}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/capture/import")
def import_capture(req: ImportCaptureRequest):
    p = Path(req.flows_jsonl)
    if not p.is_file():
        raise HTTPException(status_code=404, detail=f"Capture file not found: {p}")
    try:
        return import_capture_to_protocol(p)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


class TeamCheckOneRequest(BaseModel):
    user_code: str = Field(..., min_length=1)
    use_proxy: bool = Field(default=False)


class TeamScanStartRequest(BaseModel):
    query: str = Field(default="")
    max_files: int = Field(default=0, ge=0, le=500000)
    min_stars: int = Field(default=0, ge=0, le=5)
    card_types: List[str] = Field(default_factory=list)
    target_ids: List[int] = Field(default_factory=list)
    match_mode: str = Field(default="any")
    skip_empty: bool = Field(default=True)
    only_uncached: bool = Field(default=False)
    workers: int = Field(default=16, ge=1, le=512)
    use_proxy: bool = Field(default=True)
    timeout_sec: int = Field(default=15, ge=5, le=60)
    source: str = Field(default="accounts")
    folder_path: str = Field(default="")


class TeamMatchCachedRequest(BaseModel):
    target_ids: List[int] = Field(default_factory=list)
    query: str = Field(default="")
    card_types: List[str] = Field(default_factory=list)
    match_mode: str = Field(default="any")
    min_stars: int = Field(default=0, ge=0, le=5)
    min_coins: int = Field(default=0, ge=0)
    skip_empty: bool = Field(default=True)
    source: str = Field(default="cached")  # cached | gacha_all | gacha_hit | folder_*
    folder_path: str = Field(default="")
    user_codes: Optional[List[str]] = Field(default=None)


class TeamExportZipRequest(BaseModel):
    user_codes: List[str] = Field(default_factory=list)
    source: str = Field(default="")
    folder_path: str = Field(default="")


@app.post("/api/pick-folder")
def pick_local_folder():
    """Open native OS folder picker dialog cleanly in a separate process."""
    script = (
        "import os, sys, tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        "p = filedialog.askdirectory(title='Select .dat Folder'); "
        "out = os.path.normpath(p) if p else ''; "
        "sys.stdout.buffer.write(out.encode('utf-8')); "
        "sys.stdout.buffer.flush(); r.destroy()"
    )
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    try:
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=120,
        )
        if proc.returncode != 0:
            raise HTTPException(status_code=500, detail=(proc.stderr or "เปิดหน้าต่างเลือกโฟลเดอร์ไม่สำเร็จ").strip())
        chosen = (proc.stdout or "").strip()
        return {"path": chosen, "cancelled": not bool(chosen)}
    except subprocess.TimeoutExpired:
        return {"path": "", "cancelled": True}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/team/catalog")
def team_catalog(card_types: str = "", search: str = "", include_standard: bool = False, sort_by: str = "newest"):
    return list_player_catalog(card_types=card_types, search=search, include_standard=include_standard, sort_by=sort_by)


@app.post("/api/team/sync-catalog")
def team_sync_catalog():
    try:
        return sync_player_index_from_server()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/team/match-cached")
def team_match_cached(req: TeamMatchCachedRequest):
    filter_codes = req.user_codes
    folder_info: dict = {}
    if filter_codes is None:
        if req.source in ("gacha_all", "gacha_hit"):
            last_g = gacha_manager.get_last_codes()
            filter_codes = last_g["hit_codes"] if req.source == "gacha_hit" else last_g["spun_codes"]
        elif req.source != "cached":
            try:
                src_dir = resolve_team_source_dir(req.source, req.folder_path)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            folder_codes, folder_files_total = collect_folder_user_codes(src_dir)
            filter_codes = list(folder_codes)
            folder_info = {
                "folder_dir": str(src_dir),
                "folder_files_total": folder_files_total,
            }
    res = match_cached_teams(
        target_ids=req.target_ids,
        query=req.query,
        card_types=req.card_types,
        match_mode=req.match_mode,
        min_stars=req.min_stars,
        min_coins=req.min_coins,
        skip_empty=req.skip_empty,
        user_codes=filter_codes,
    )
    if folder_info:
        res.update(folder_info)
    return res


@app.post("/api/team/export-hit-zip")
def team_export_hit_zip(req: TeamExportZipRequest):
    data = export_matched_zip(req.user_codes, source=req.source, folder_path=req.folder_path)
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="pes_matched_accounts.zip"'},
    )


class TeamCaptureBatchRequest(BaseModel):
    user_codes: List[str] = Field(default_factory=list)
    card_types: List[str] = Field(default_factory=list)
    target_ids: List[int] = Field(default_factory=list)
    max_cards: int = Field(default=8, ge=1, le=16)
    cols: int = Field(default=4, ge=1, le=6)
    mode: str = Field(default="zip")  # "zip" or "folder" or "bundle_zip"
    source: str = Field(default="")
    folder_path: str = Field(default="")


@app.get("/api/team/capture-one/{user_code}")
def team_capture_one(
    user_code: str,
    card_types: str = "",
    target_ids: str = "",
    max_cards: int = 8,
    cols: int = 4,
    download: bool = False,
    use_proxy: bool = False,
    source: str = "",
    folder_path: str = "",
):
    try:
        entry = get_team_entry_for_render(user_code, use_proxy=use_proxy, source=source, folder_path=folder_path)
        ct_list = [c.strip() for c in card_types.split(",") if c.strip()] if card_types else None
        tid_list = [int(x) for x in target_ids.split(",") if x.strip().isdigit()] if target_ids else None
        fname, png_bytes = render_team_showcase_png(
            entry,
            card_types=ct_list,
            target_ids=tid_list,
            max_cards=max_cards,
            cols=cols,
        )
        disp = "attachment" if download else "inline"
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Content-Disposition": f'{disp}; filename="{fname}"'},
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/team/capture-batch")
def team_capture_batch(req: TeamCaptureBatchRequest):
    if not req.user_codes:
        raise HTTPException(status_code=400, detail="No user_codes provided")
    res = render_team_batch_images(
        req.user_codes,
        card_types=req.card_types or None,
        target_ids=req.target_ids or None,
        max_cards=req.max_cards,
        cols=req.cols,
        mode=req.mode,
        source=req.source,
        folder_path=req.folder_path,
    )
    if req.mode == "folder":
        return res
    return Response(
        content=res["zip_bytes"],
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="pes_team_captures.zip"'},
    )


@app.post("/api/team/capture-job/start")
def team_capture_job_start(req: TeamCaptureBatchRequest):
    try:
        capture_batch_manager.start(
            req.user_codes,
            card_types=req.card_types or None,
            target_ids=req.target_ids or None,
            max_cards=req.max_cards,
            cols=req.cols,
            mode=req.mode,
            source=req.source,
            folder_path=req.folder_path,
        )
        return {"status": "started"}
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/team/capture-job/state")
def team_capture_job_state():
    return capture_batch_manager.snapshot()


@app.get("/api/team/capture-job/download")
def team_capture_job_download():
    try:
        zp, fname = capture_batch_manager.get_download_info()
        return FileResponse(
            path=str(zp),
            media_type="application/zip",
            filename=fname,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/team/accounts")
def team_accounts(search: str = "", page: int = 1, page_size: int = 50, card_types: str = "", skip_empty: bool = False):
    return list_accounts_with_teams(
        search=search,
        page=page,
        page_size=page_size,
        card_types=card_types,
        skip_empty=skip_empty,
    )


@app.post("/api/team/check-one")
def team_check_one(req: TeamCheckOneRequest):
    try:
        return check_single_team(req.user_code, use_proxy=req.use_proxy)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/team/state")
def team_state():
    return team_manager.snapshot()


@app.post("/api/team/start")
def team_start(req: TeamScanStartRequest):
    try:
        cfg = TeamScanConfig(
            query=req.query,
            max_files=req.max_files,
            min_stars=req.min_stars,
            card_types=req.card_types,
            target_ids=req.target_ids,
            match_mode=req.match_mode,
            skip_empty=req.skip_empty,
            only_uncached=req.only_uncached,
            workers=req.workers,
            use_proxy=req.use_proxy,
            timeout_sec=req.timeout_sec,
            source=req.source,
            folder_path=req.folder_path,
        )
        team_manager.start(cfg)
        return {"status": "started"}
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/team/pause")
def team_pause():
    paused = team_manager.pause_toggle()
    return {"paused": paused}


@app.post("/api/team/stop")
def team_stop():
    team_manager.stop()
    return {"status": "stopping"}


class GachaUploadItem(BaseModel):
    filename: str = Field(default="upload.dat")
    content_b64: Optional[str] = Field(default=None)
    text: Optional[str] = Field(default=None)


class GachaStartRequest(BaseModel):
    agent_id: int = Field(..., gt=0)
    source: str = Field(default="accounts")  # accounts | inbox | uploaded
    rounds: int = Field(default=1, ge=0, le=50)
    count_per_round: int = Field(default=1, ge=1, le=10)
    buy_type: str = Field(default="BUY_BY_COIN")
    min_coins: int = Field(default=0, ge=0)
    max_accounts: int = Field(default=0, ge=0, le=500000)
    workers: int = Field(default=8, ge=1, le=512)
    use_proxy: bool = Field(default=True)
    stop_on_hit: bool = Field(default=True)
    stop_card_types: List[str] = Field(default_factory=lambda: ["BIG_TIME", "EPIC", "SHOW_TIME"])
    stop_player_ids: List[int] = Field(default_factory=list)
    uploaded_items: List[GachaUploadItem] = Field(default_factory=list)


@app.get("/api/gacha/agents")
def gacha_agents(refresh: bool = False, use_proxy: bool = False, user_code: Optional[str] = None):
    try:
        return fetch_live_agents_snapshot(user_code=user_code, use_proxy=use_proxy, force=refresh)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


class GachaSavedConfigRequest(BaseModel):
    agent_id: int = Field(default=0, ge=0)
    agent_title: str = Field(default="")
    source: str = Field(default="accounts")
    rounds: int = Field(default=1, ge=0, le=50)
    count_per_round: int = Field(default=1, ge=1, le=10)
    buy_type: str = Field(default="BUY_BY_COIN")
    min_coins: int = Field(default=100, ge=0, le=100000)
    max_accounts: int = Field(default=0, ge=0, le=500000)
    workers: int = Field(default=8, ge=1, le=512)
    stop_on_hit: bool = Field(default=True)
    use_proxy: bool = Field(default=True)
    target_cards: List[dict] = Field(default_factory=list)


@app.get("/api/gacha/config")
def gacha_get_config():
    cfg = load_saved_gacha_config()
    return {"saved": cfg is not None, "config": cfg}


@app.post("/api/gacha/config")
def gacha_save_config(req: GachaSavedConfigRequest):
    saved = save_gacha_config(req.model_dump())
    return {"saved": True, "config": saved}


@app.delete("/api/gacha/config")
def gacha_delete_config():
    clear_saved_gacha_config()
    return {"saved": False, "config": None}


@app.get("/api/gacha/state")
def gacha_state():
    return gacha_manager.snapshot()


@app.get("/api/gacha/last-codes")
def gacha_last_codes():
    return gacha_manager.get_last_codes()


@app.post("/api/gacha/start")
def gacha_start(req: GachaStartRequest):
    try:
        cfg = GachaRunConfig(
            agent_id=req.agent_id,
            source=req.source,
            rounds=req.rounds,
            count_per_round=req.count_per_round,
            buy_type=req.buy_type,
            min_coins=req.min_coins,
            max_accounts=req.max_accounts,
            workers=req.workers,
            use_proxy=req.use_proxy,
            stop_on_hit=req.stop_on_hit,
            stop_card_types=req.stop_card_types,
            stop_player_ids=req.stop_player_ids,
            uploaded_items=[it.model_dump() for it in req.uploaded_items],
        )
        gacha_manager.start(cfg)
        return {"status": "started"}
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/gacha/pause")
def gacha_pause():
    return {"paused": gacha_manager.pause_toggle()}


@app.post("/api/gacha/stop")
def gacha_stop():
    gacha_manager.stop()
    return {"status": "stopping"}


@app.get("/api/gacha/export-hit-zip")
def gacha_export_hit_zip():
    data = gacha_manager.export_hit_zip_bytes()
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="pes_gacha_hits.zip"'},
    )


@app.get("/api/gacha/export-norandom-zip")
def gacha_export_norandom_zip():
    data = gacha_manager.export_norandom_zip_bytes()
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="pes_gacha_norandom.zip"'},
    )


@app.get("/api/gacha/export-hit-bundle-zip")
def gacha_export_hit_bundle_zip():
    codes, dat_files_map, hit_names_map = gacha_manager.get_hit_bundle_inputs()
    if not codes:
        raise HTTPException(status_code=404, detail="ยังไม่มีไอดีที่ได้ตัวแรร์ (HIT)")
    res = render_team_batch_images(
        codes,
        mode="bundle_zip",
        dat_bytes_map=dat_files_map,
        hit_names_map=hit_names_map,
    )
    return Response(
        content=res["zip_bytes"],
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="pes_gacha_hit_dat_png.zip"'},
    )


class TutorialStartRequest(BaseModel):
    source: str = Field(default="uploaded")  # uploaded | accounts | gen | inbox | custom
    folder_path: str = Field(default="")
    workers: int = Field(default=32, ge=1, le=512)
    use_proxy: bool = Field(default=True)
    move_from_source: bool = Field(default=True)
    claim_presents: bool = Field(default=False)
    claim_ads: bool = Field(default=False)
    play_daily: bool = Field(default=False)
    uploaded_items: List[GachaUploadItem] = Field(default_factory=list)
    timeout_sec: int = Field(default=15, ge=5, le=60)


@app.get("/api/tutorial/state")
def tutorial_state():
    return tutorial_manager.snapshot()


@app.post("/api/tutorial/start")
def tutorial_start(req: TutorialStartRequest):
    try:
        cfg = TutorialRunConfig(
            source=req.source,
            folder_path=req.folder_path,
            workers=req.workers,
            use_proxy=req.use_proxy,
            move_from_source=req.move_from_source,
            claim_presents=req.claim_presents,
            claim_ads=req.claim_ads,
            play_daily=req.play_daily,
            uploaded_items=[it.model_dump() for it in req.uploaded_items],
            timeout_sec=req.timeout_sec,
        )
        tutorial_manager.start(cfg)
        return {"status": "started"}
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/tutorial/pause")
def tutorial_pause():
    return {"paused": tutorial_manager.pause_toggle()}


@app.post("/api/tutorial/stop")
def tutorial_stop():
    tutorial_manager.stop()
    return {"status": "stopping"}


@app.get("/api/tutorial/export-zip")
def tutorial_export_zip():
    data = tutorial_manager.export_done_zip_bytes()
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="turtoral-dat.zip"'},
    )
