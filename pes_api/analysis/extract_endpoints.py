# -*- coding: utf-8 -*-
"""Extract Konami/PES URLs, endpoints, and auth/crypto strings from APK or extracted binaries."""
from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path
from typing import Dict, List, Set

URL_RE = re.compile(rb"https?://[A-Za-z0-9._:/?&=+%~#-]{8,180}")
PATH_RE = re.compile(rb"/(?:api|v\d+(?:\.\d+)?|auth|user|login|register|account|gacha|present|box)/[A-Za-z0-9._/-]{2,100}")
KEY_HINT_RE = re.compile(rb"(?:auth_code|user_code|user_id|online_user_id_data|konami|pesam)[A-Za-z0-9_.-]{0,60}")


def scan_bytes(blob: bytes) -> Dict[str, List[str]]:
    urls: Set[str] = {m.decode("ascii", errors="ignore") for m in URL_RE.findall(blob)}
    paths: Set[str] = {m.decode("ascii", errors="ignore") for m in PATH_RE.findall(blob)}
    hints: Set[str] = {m.decode("ascii", errors="ignore") for m in KEY_HINT_RE.findall(blob)}
    return {
        "urls": sorted(urls),
        "paths": sorted(paths),
        "hints": sorted(hints),
    }


def extract_from_apk(apk_path: str | Path) -> Dict[str, List[str]]:
    p = Path(apk_path)
    urls: Set[str] = set()
    paths: Set[str] = set()
    hints: Set[str] = set()

    with zipfile.ZipFile(p, "r") as zf:
        for info in zf.infolist():
            if info.file_size > 120 * 1024 * 1024:
                continue
            if info.filename.endswith((".so", ".dex", ".json", ".xml", ".txt", ".bin")):
                data = zf.read(info.filename)
                res = scan_bytes(data)
                urls.update(res["urls"])
                paths.update(res["paths"])
                hints.update(res["hints"])

    return {
        "urls": sorted(urls),
        "paths": sorted(paths),
        "hints": sorted(hints),
    }


def summarize_capture(flows_jsonl: str | Path) -> Dict[str, object]:
    """Summarize a captured ``flows.jsonl`` into hosts and endpoint candidates."""
    p = Path(flows_jsonl)
    hosts: Set[str] = set()
    endpoints: List[Dict[str, object]] = []
    seen = set()

    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        host = item.get("host", "")
        method = item.get("method", "")
        path = item.get("path", "")
        status = item.get("status_code")
        hosts.add(host)
        key = (method, host, path.split("?")[0])
        if key not in seen:
            seen.add(key)
            endpoints.append({
                "method": method,
                "host": host,
                "path": path.split("?")[0],
                "status_code": status,
                "req_headers": dict((item.get("request") or {}).get("headers") or []),
            })

    return {"hosts": sorted(hosts), "endpoints": endpoints}
