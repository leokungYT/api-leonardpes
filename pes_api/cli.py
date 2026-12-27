# -*- coding: utf-8 -*-
"""CLI entry point for ``pes_api``."""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import uvicorn

from .adb_bridge import PesAdbBridge
from .analysis.extract_endpoints import extract_from_apk
from .capture.run_capture import run_capture
from .client.pes_http import import_capture_to_protocol
from .flows.dat_vault import (
    DEFAULT_FAILED_DIR,
    get_vault_stats,
    import_from_folder,
    import_zip_bytes,
    pull_from_adb,
    resolve_vault_dir,
)
from .flows.id_creator import DEFAULT_OUTPUT_DIR, DEFAULT_PES_INPUT_DIR, PesIdCreator
from .flows.reroll_runner import DailyConfig, DailyManager
from .models.dat_account import list_dat_accounts


def _print(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="pes_api", description="PES ID & Protocol API")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_srv = sub.add_parser("serve", help="Start FastAPI HTTP server")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)

    p_create = sub.add_parser("create-id", help="Create 1 or more PES IDs (.dat)")
    p_create.add_argument("--count", type=int, default=1)
    p_create.add_argument("--mode", default="auto", choices=("auto", "adb", "http"))
    p_create.add_argument("--serial", default=None)
    p_create.add_argument("--proxy", default=None)
    p_create.add_argument("--proxy-file", default=None, help="Rotate proxies from file (ip:port:user:pass or URL)")
    p_create.add_argument("--workers", type=int, default=8, help="Concurrent HTTP workers (default: 8)")
    p_create.add_argument("--timeout", type=int, default=90)
    p_create.add_argument("--sync-input", action="store_true", help="Copy created .dat into pes/input-id/")

    p_dev = sub.add_parser("devices", help="List ADB/MuMu devices")
    p_dev.add_argument("--connect", action="store_true")
    p_dev.add_argument("--check-dat", action="store_true")

    p_acc = sub.add_parser("accounts", help="List .dat accounts")
    p_acc.add_argument("--source", default="accounts", choices=("accounts", "pes-input", "failed", "inbox"))
    p_acc.add_argument("--limit", type=int, default=50)

    p_login = sub.add_parser("check-login", help="Login check / claim daily and filter un-loginable .dat IDs")
    p_login.add_argument("--source", default="accounts", help="accounts | inbox | pes-input | folder path")
    p_login.add_argument("--workers", type=int, default=16)
    p_login.add_argument("--no-proxy", action="store_true")
    p_login.add_argument("--no-filter", action="store_true", help="Keep failed IDs in place instead of moving to accounts_failed/")
    p_login.add_argument("--login-only", action="store_true", help="Only verify login & refresh .dat (skip presents/ads/daily)")
    p_login.add_argument("--timeout", type=int, default=12)

    p_collect = sub.add_parser("collect-dat", help="Import & collect .dat files into vault")
    p_collect.add_argument("--target", default="accounts", choices=("accounts", "inbox"))
    p_collect.add_argument("--from-folder", default=None)
    p_collect.add_argument("--no-recursive", action="store_true")
    p_collect.add_argument("--move", action="store_true")
    p_collect.add_argument("--from-zip", default=None)
    p_collect.add_argument("--from-adb", action="store_true")
    p_collect.add_argument("--serials", nargs="*", default=None)

    p_cap = sub.add_parser("capture", help="Capture live jp.konami.pesam traffic via mitmdump")
    p_cap.add_argument("--serial", default=None)
    p_cap.add_argument("--port", type=int, default=8080)
    p_cap.add_argument("--duration", type=int, default=120)
    p_cap.add_argument("--route", default="proxy", choices=("proxy", "iptables"))
    p_cap.add_argument("--no-launch", action="store_true")

    p_imp = sub.add_parser("import-capture", help="Import flows.jsonl into protocol.json")
    p_imp.add_argument("--flows", required=True)

    p_apk = sub.add_parser("extract-apk", help="Extract URLs/paths from a PES APK")
    p_apk.add_argument("apk")

    args = parser.parse_args(argv)

    if args.cmd == "serve":
        uvicorn.run("pes_api.server:app", host=args.host, port=args.port, reload=False)
        return 0

    if args.cmd == "create-id":
        creator = PesIdCreator()

        def _prog(done: int, total: int, res, err):
            if res is not None:
                print(
                    f"[{done}/{total}] OK {res.account.user_code} (id={res.account.user_id}) {res.elapsed_sec}s",
                    flush=True,
                )
            else:
                print(f"[{done}/{total}] FAIL {err}", flush=True)

        results = creator.create_batch(
            count=args.count,
            mode=args.mode,
            serial=args.serial,
            proxy=args.proxy,
            proxy_file=args.proxy_file,
            timeout_sec=args.timeout,
            sync_to_pes_input=args.sync_input,
            workers=args.workers,
            on_progress=_prog,
        )
        print(f"Done: {len(results)}/{args.count} created -> {DEFAULT_OUTPUT_DIR}")
        return 0

    if args.cmd == "devices":
        bridge = PesAdbBridge()
        if args.connect:
            bridge.connect_known_ports()
        _print([d.__dict__ for d in bridge.list_devices(check_dat=args.check_dat)])
        return 0

    if args.cmd == "accounts":
        target = resolve_vault_dir(args.source)
        accs = list_dat_accounts(target)
        _print({
            "source": str(target),
            "total": len(accs),
            "items": [{**a.to_dict(), "coin": a.coin, "file_path": a.file_path} for a in accs[: args.limit]],
        })
        return 0

    if args.cmd == "check-login":
        mgr = DailyManager()
        mgr.start(
            DailyConfig(
                workers=args.workers,
                use_proxy=not args.no_proxy,
                claim_presents=not args.login_only,
                claim_ads=not args.login_only,
                play_daily=not args.login_only,
                filter_invalid=not args.no_filter,
                source=args.source,
                timeout_sec=args.timeout,
            )
        )
        while mgr.running:
            time.sleep(0.5)
        snap = mgr.snapshot()
        _print({
            "total_files": snap["total_files"],
            "success_count": snap["success_count"],
            "filtered_count": snap["filtered_count"],
            "network_fail_count": snap["network_fail_count"],
            "failed_dir": str(DEFAULT_FAILED_DIR),
            "vault": get_vault_stats(),
        })
        return 0

    if args.cmd == "collect-dat":
        if args.from_folder:
            _print(
                import_from_folder(
                    args.from_folder,
                    target_bucket=args.target,
                    recursive=not args.no_recursive,
                    move_files=args.move,
                )
            )
            return 0
        if args.from_zip:
            _print(import_zip_bytes(Path(args.from_zip).read_bytes(), target_bucket=args.target))
            return 0
        if args.from_adb:
            _print(pull_from_adb(serials=args.serials, target_bucket=args.target))
            return 0
        _print(get_vault_stats())
        return 0

    if args.cmd == "capture":
        out = run_capture(
            serial=args.serial,
            port=args.port,
            duration=args.duration,
            route=args.route,
            launch=not args.no_launch,
        )
        print(str(out))
        return 0

    if args.cmd == "import-capture":
        _print(import_capture_to_protocol(args.flows))
        return 0

    if args.cmd == "extract-apk":
        _print(extract_from_apk(args.apk))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
