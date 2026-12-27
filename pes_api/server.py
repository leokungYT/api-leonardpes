# -*- coding: utf-8 -*-
"""FastAPI HTTP server for creating and managing PES IDs (``.dat`` accounts)."""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import __version__
from .adb_bridge import PesAdbBridge
from .client.pes_http import ProtocolConfig, ProtocolNotCapturedError, import_capture_to_protocol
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

WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"

app = FastAPI(
    title="PES ID API",
    version=__version__,
    description="Hybrid HTTP + ADB/MuMu API for generating and managing jp.konami.pesam .dat accounts",
)

creator = PesIdCreator()
reroll_manager = RerollManager()
daily_manager = DailyManager()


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
    return HTMLResponse(WEB_INDEX.read_text(encoding="utf-8"))


@app.get("/api/reroll/state")
def reroll_state():
    snap = reroll_manager.snapshot()
    proxies = parse_proxy_lines(load_proxies_text())
    proto = ProtocolConfig.load()
    snap["proxy_count"] = len(proxies)
    snap["client_version"] = proto.client_version
    snap["accounts_total"] = count_accounts_dat()
    return snap


class DailyStartRequest(BaseModel):
    workers: int = Field(default=32, ge=1, le=256)
    use_proxy: bool = Field(default=True)
    claim_presents: bool = Field(default=True)
    claim_ads: bool = Field(default=True)
    play_daily: bool = Field(default=True)
    timeout_sec: int = Field(default=12, ge=3, le=60)


@app.get("/api/daily/state")
def daily_state():
    snap = daily_manager.snapshot()
    proxies = parse_proxy_lines(load_proxies_text())
    proto = ProtocolConfig.load()
    snap["proxy_count"] = len(proxies)
    snap["client_version"] = proto.client_version
    snap["accounts_total"] = count_accounts_dat()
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
    target_dir = DEFAULT_PES_INPUT_DIR if source == "pes-input" else DEFAULT_OUTPUT_DIR
    accounts = list_dat_accounts(target_dir)
    items = [
        {
            **acc.to_dict(),
            "coin": acc.coin,
            "file_path": acc.file_path,
        }
        for acc in accounts[: max(1, limit)]
    ]
    return {"source": str(target_dir), "total": len(accounts), "items": items}


@app.get("/accounts/{user_code}")
def get_account(user_code: str, source: str = "accounts"):
    target_dir = DEFAULT_PES_INPUT_DIR if source == "pes-input" else DEFAULT_OUTPUT_DIR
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
