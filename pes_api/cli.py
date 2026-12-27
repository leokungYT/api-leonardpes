# -*- coding: utf-8 -*-
"""CLI entry point for ``pes_api``."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import uvicorn

from .adb_bridge import PesAdbBridge
from .analysis.extract_endpoints import extract_from_apk
from .capture.run_capture import run_capture
from .client.pes_http import import_capture_to_protocol
from .flows.id_creator import DEFAULT_OUTPUT_DIR, DEFAULT_PES_INPUT_DIR, PesIdCreator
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
    p_acc.add_argument("--source", default="accounts", choices=("accounts", "pes-input"))
    p_acc.add_argument("--limit", type=int, default=50)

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
        target = DEFAULT_PES_INPUT_DIR if args.source == "pes-input" else DEFAULT_OUTPUT_DIR
        accs = list_dat_accounts(target)
        _print({
            "source": str(target),
            "total": len(accs),
            "items": [{**a.to_dict(), "coin": a.coin, "file_path": a.file_path} for a in accs[: args.limit]],
        })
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
