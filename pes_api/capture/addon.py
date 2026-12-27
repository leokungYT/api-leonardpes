# -*- coding: utf-8 -*-
"""mitmproxy addon: capture eFootball/PES (jp.konami.pesam) API traffic.

Adapted from ``api-meoz/lgrgs_api/capture/addon.py``.
Run via ``python -m pes_api capture`` or directly:

    mitmdump -p 8080 -s pes_api/capture/addon.py --set pes_out=pes_api/_captures
"""
from __future__ import annotations

import base64
import json
import os
import re
import time

from mitmproxy import ctx

INTEREST = re.compile(
    r"(konami|pesam|efootball|pes|kcs|konami-net|amazonaws|cloudfront|akamaized|fastly)",
    re.I,
)
NOISE = re.compile(
    r"(googleapis\.com|gstatic\.com|google\.com|doubleclick\.net|crashlytics|app-measurement|facebook\.com|adjust\.com|appsflyer)",
    re.I,
)
INLINE_LIMIT = 4096
MAX_BODY_BYTES = 8 * 1024 * 1024


def _decode(content: bytes):
    if not content:
        return "", "utf-8"
    try:
        return content.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    try:
        return content.decode("utf-16"), "utf-16"
    except UnicodeDecodeError:
        return None, None


def _headers(message):
    return [[k, v] for k, v in message.headers.items()]


class PesCapture:
    def __init__(self):
        self.out_dir = None
        self.index_path = None
        self.seq = 0

    def load(self, loader):
        loader.add_option(
            "pes_out",
            str,
            os.path.join("pes_api", "_captures"),
            "Directory for captured PES flows",
        )

    def running(self):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.out_dir = os.path.join(ctx.options.pes_out, stamp)
        os.makedirs(self.out_dir, exist_ok=True)
        self.index_path = os.path.join(self.out_dir, "flows.jsonl")
        ctx.log.info(f"[pes_api] capturing -> {os.path.abspath(self.out_dir)}")

    def _save_body(self, kind: str, seq: int, host: str, path: str, content: bytes):
        if not content:
            return None
        if len(content) > MAX_BODY_BYTES:
            content = content[:MAX_BODY_BYTES]
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{host}{path}")[:80]
        name = f"{seq:04d}_{kind}_{safe}.bin"
        with open(os.path.join(self.out_dir, name), "wb") as fh:
            fh.write(content)
        return name

    def _serialize_msg(self, kind: str, seq: int, host: str, path: str, msg):
        raw = msg.raw_content or b""
        text, enc = _decode(raw)
        record = {
            "headers": _headers(msg),
            "size": len(raw),
        }
        if len(raw) <= INLINE_LIMIT and text is not None:
            record["text"] = text
            record["encoding"] = enc
        elif len(raw) <= INLINE_LIMIT:
            record["b64"] = base64.b64encode(raw).decode("ascii")
        else:
            record["body_file"] = self._save_body(kind, seq, host, path, raw)
        return record

    def response(self, flow):
        host = flow.request.pretty_host or ""
        if NOISE.search(host) and not INTEREST.search(host):
            return
        self.seq += 1
        entry = {
            "seq": self.seq,
            "ts": time.time(),
            "method": flow.request.method,
            "scheme": flow.request.scheme,
            "host": host,
            "port": flow.request.port,
            "path": flow.request.path,
            "url": flow.request.pretty_url,
            "status_code": flow.response.status_code if flow.response else None,
            "request": self._serialize_msg("req", self.seq, host, flow.request.path, flow.request),
            "response": self._serialize_msg("res", self.seq, host, flow.request.path, flow.response)
            if flow.response
            else None,
        }
        with open(self.index_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


addons = [PesCapture()]
