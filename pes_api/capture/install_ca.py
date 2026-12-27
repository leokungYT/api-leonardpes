# -*- coding: utf-8 -*-
"""Install mitmproxy Root CA into Android's system trust store via tmpfs (no /system remount needed)."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from ..adb_bridge import PesAdbBridge

ANDROID_CACERTS = "/system/etc/security/cacerts"


def mitm_ca_pem_path() -> Path:
    return Path.home() / ".mitmproxy" / "mitmproxy-ca-cert.pem"


def android_cert_hash_name(pem_path: Path) -> str:
    """Compute OpenSSL ``-subject_hash_old`` (MD5 of DER-encoded subject, little-endian 32-bit)."""
    cert = x509.load_pem_x509_certificate(pem_path.read_bytes())
    subject_der = cert.subject.public_bytes()
    digest = hashlib.md5(subject_der).digest()
    val = int.from_bytes(digest[:4], "little")
    return f"{val:08x}.0"


def install_ca(serial: str, bridge: PesAdbBridge | None = None) -> str:
    bridge = bridge or PesAdbBridge()
    pem = mitm_ca_pem_path()
    if not pem.is_file():
        raise FileNotFoundError(f"mitmproxy CA not found at {pem}; run mitmdump once first")

    cert_name = android_cert_hash_name(pem)
    target = f"{ANDROID_CACERTS}/{cert_name}"
    exists = bridge.shell(serial, f"[ -f {target} ] && echo YES || echo NO", as_root=True)
    if "YES" in exists:
        return target

    tmp_cert = f"/data/local/tmp/{cert_name}"
    subprocess.run([bridge.adb, "-s", serial, "push", str(pem), tmp_cert], check=True)

    # Copy existing certs to tmp dir, mount tmpfs over /system/etc/security/cacerts, restore + add CA
    script = (
        f"mkdir -p /data/local/tmp/cacerts_bak && "
        f"cp {ANDROID_CACERTS}/* /data/local/tmp/cacerts_bak/ && "
        f"mount -t tmpfs tmpfs {ANDROID_CACERTS} && "
        f"cp /data/local/tmp/cacerts_bak/* {ANDROID_CACERTS}/ && "
        f"cp {tmp_cert} {target} && "
        f"chown root:root {ANDROID_CACERTS}/* && "
        f"chmod 644 {ANDROID_CACERTS}/* && "
        f"chcon u:object_r:system_file:s0 {ANDROID_CACERTS}/* 2>/dev/null || true && "
        f"rm -rf /data/local/tmp/cacerts_bak {tmp_cert}"
    )
    bridge.shell(serial, script, as_root=True, timeout=30)

    verify = bridge.shell(serial, f"[ -f {target} ] && echo YES || echo NO", as_root=True)
    if "YES" not in verify:
        raise RuntimeError(f"Failed to install CA at {target} on {serial}")
    return target
