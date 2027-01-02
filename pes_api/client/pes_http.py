# -*- coding: utf-8 -*-
"""Headless HTTP client for PES (``jp.konami.pesam``).

Implements Konami's live ``pes22-game.cs.konami.net`` wire protocol recovered from
``libUE4.so`` + live mitmproxy capture:
  - Body serialization: MessagePack -> Zstandard (level 3) -> AES-256-CBC (random 16B IV + PKCS7)
  - Request authentication: ``Cookie: sign=<base64(HMAC-SHA256(key, body) + pack('<II', w24, w26))>``
    where ``key = f"Xrq-RtAF_91MAE82|{w26 ^ w24}"``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import secrets
import string
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import msgpack
import requests
import zstandard
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ..analysis.extract_endpoints import summarize_capture
from ..models.dat_account import DEFAULT_DAT_VERSION, PesDatAccount
from .entry_template import build_myclub_entry_payload
from .player_db import ensure_player_index_best_effort, resolve_players

DEFAULT_PROTOCOL_PATH = Path(__file__).resolve().parents[1] / "protocol.json"

PES_AES_KEY = bytes.fromhex("43740981523cdc171e71de2ccab1a5a9b86f4b833196c55facd4bd25846c33f5")
PES_SIGN_PREFIX = "Xrq-RtAF_91MAE82|"
PES_BASE_URL = "https://pes22-game.cs.konami.net"
PES_CREATE_USER_PATH = "/pes22/gate/gate_CMD_CREATE_USER.php"
PES_CLIENT_VERSION = "6.2.1"
PES_APP_VERSION = "11.2.1"
PES_APP_HASH = "097679ed613607ef3d17b04e51784568"
PES_S_KEYWORD = "\x02ZGx\\[hp"


class ProtocolNotCapturedError(RuntimeError):
    """Raised when headless HTTP ID creation is called without a ready protocol config."""


_GLOBAL_CONFIG_CODES = {
    "ERR_DEFCLIENTVER",
    "ERR_CLIENT_VERSION",
    "ERR_APP_VERSION",
    "ERR_VERSION",
    "ERR_HASH",
    "ERR_INVALID_HASH",
    "ERR_APP_HASH",
    "ERR_SIGN",
    "ERR_INVALID_SIGN",
    "ERR_MAINTENANCE",
    "ERR_UNDER_MAINTENANCE",
    "ERR_SERVER_MAINTENANCE",
}

_TRANSIENT_CODES = {
    "ERR_TEMP_UNAVAILABLE",
    "ERR_BUSY",
    "ERR_SERVER_BUSY",
    "ERR_TIMEOUT",
    "ERR_TRY_AGAIN",
    "ERR_TOO_MANY_REQUESTS",
    "ERR_ACCESS_LIMIT",
    "ERR_RATE_LIMIT",
    "ERR_OVER_ACCESS",
    "ERR_RETRY",
}

_PERMANENT_SUBSTRINGS = (
    "BAN",
    "SUSPEND",
    "DELETE",
    "WITHDRAW",
    "TRANSFER",
    "INHERIT",
    "MIGRAT",
    "NOT_FOUND",
    "NO_USER",
    "NOT_EXIST",
    "UNKNOWN_USER",
    "INVALID_USER",
    "INVALID_ACCOUNT",
    "AUTH",
    "LOCKED",
    "USER_ID",
)


def classify_konami_result(command: str, result: str) -> str:
    """Classify a Konami gate ``result`` code into permanent, transient, global_config, or unknown."""
    code = (result or "").strip().upper()
    if not code:
        return "transient"
    if code in _GLOBAL_CONFIG_CODES or "MAINTENANCE" in code or "DEFCLIENTVER" in code:
        return "global_config"
    if (
        code in _TRANSIENT_CODES
        or any(tok in code for tok in ("TEMP_UNAVAILABLE", "BUSY", "TIMEOUT", "TRY_AGAIN", "TOO_MANY", "RATE_LIMIT", "IP_BAN", "IP_BLOCK", "ACCESS_LIMIT"))
    ):
        return "transient"
    if any(tok in code for tok in _PERMANENT_SUBSTRINGS):
        return "permanent_account"
    if command in ("CMD_LOGIN", "CMD_GET_MAINMENU_INFO"):
        return "unknown_cmd_error"
    return "command_error"


class PesApiError(RuntimeError):
    """Structured error returned by a Konami PES gate command."""

    def __init__(self, command: str, result: str, category: Optional[str] = None, message: Optional[str] = None) -> None:
        self.command = command
        self.result = result
        self.category = category or classify_konami_result(command, result)
        super().__init__(message or f"{command} failed: result={result!r}")


def encrypt_pes_body(obj: Dict[str, Any], aes_key: bytes = PES_AES_KEY) -> bytes:
    """Pack ``obj`` as MessagePack -> Zstd -> AES-256-CBC (16B random IV + PKCS7)."""
    packed = msgpack.packb(obj, use_bin_type=True)
    comp = zstandard.ZstdCompressor(level=3).compress(packed)
    padder = padding.PKCS7(128).padder()
    padded = padder.update(comp) + padder.finalize()
    iv = os.urandom(16)
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    enc = cipher.encryptor()
    return iv + enc.update(padded) + enc.finalize()


def decrypt_pes_body(ct: bytes, aes_key: bytes = PES_AES_KEY) -> Dict[str, Any]:
    """Decrypt AES-256-CBC + Zstd + MessagePack response from Konami."""
    if len(ct) < 32:
        raise ValueError(f"Encrypted PES body too short ({len(ct)} bytes)")
    iv, body = ct[:16], ct[16:]
    cipher = Cipher(algorithms.AES(aes_key), modes.CBC(iv))
    dec = cipher.decryptor()
    padded = dec.update(body) + dec.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    raw = unpadder.update(padded) + unpadder.finalize()
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        raw = zstandard.ZstdDecompressor().decompress(raw)
    return msgpack.unpackb(raw, raw=False, strict_map_key=False)


def make_pes_sign_cookie(body: bytes) -> str:
    """Build Konami ``sign=`` cookie value over the encrypted request body."""
    w24 = secrets.randbits(32)
    w26 = secrets.randbits(32)
    n = w26 ^ w24
    key = f"{PES_SIGN_PREFIX}{n}".encode("utf-8")
    digest = hmac.new(key, body, hashlib.sha256).digest()
    return base64.b64encode(digest + struct.pack("<II", w24, w26)).decode("ascii")


@dataclass
class ProtocolConfig:
    base_url: str = PES_BASE_URL
    register_path: str = PES_CREATE_USER_PATH
    login_path: str = ""
    client_version: str = PES_CLIENT_VERSION
    app_version: str = PES_APP_VERSION
    app_hash: str = PES_APP_HASH
    s_keyword: str = PES_S_KEYWORD
    default_headers: Dict[str, str] = field(default_factory=dict)
    dat_version: str = DEFAULT_DAT_VERSION

    @property
    def is_ready(self) -> bool:
        return bool(self.base_url and self.register_path and self.app_hash)

    @classmethod
    def load(cls, path: Path = DEFAULT_PROTOCOL_PATH) -> "ProtocolConfig":
        if not path.is_file():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            base_url=str(data.get("base_url") or PES_BASE_URL),
            register_path=str(data.get("register_path") or PES_CREATE_USER_PATH),
            login_path=str(data.get("login_path") or ""),
            client_version=str(data.get("client_version") or PES_CLIENT_VERSION),
            app_version=str(data.get("app_version") or PES_APP_VERSION),
            app_hash=str(data.get("app_hash") or PES_APP_HASH),
            s_keyword=str(data.get("s_keyword") or PES_S_KEYWORD),
            default_headers=dict(data.get("default_headers") or {}),
            dat_version=str(data.get("dat_version") or DEFAULT_DAT_VERSION),
        )

    def save(self, path: Path = DEFAULT_PROTOCOL_PATH) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "base_url": self.base_url,
            "register_path": self.register_path,
            "login_path": self.login_path,
            "client_version": self.client_version,
            "app_version": self.app_version,
            "app_hash": self.app_hash,
            "s_keyword": self.s_keyword,
            "default_headers": self.default_headers,
            "dat_version": self.dat_version,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path


def import_capture_to_protocol(
    flows_jsonl: str | Path,
    out_path: Path = DEFAULT_PROTOCOL_PATH,
) -> Dict[str, Any]:
    """Inspect a captured ``flows.jsonl`` and update ``protocol.json``."""
    summary = summarize_capture(flows_jsonl)
    cfg = ProtocolConfig.load(out_path)
    endpoints = summary.get("endpoints") or []

    for ep in endpoints:
        path_lower = str(ep.get("path", "")).lower()
        host = str(ep.get("host", ""))
        if host and "konami" in host.lower():
            cfg.base_url = f"https://{host}"
        if "create_user" in path_lower or "register" in path_lower:
            cfg.register_path = ep["path"]
        elif "login" in path_lower:
            cfg.login_path = ep["path"]

    cfg.save(out_path)
    return {
        "protocol_path": str(out_path),
        "is_ready": cfg.is_ready,
        "hosts": summary.get("hosts", []),
        "endpoint_count": len(endpoints),
        "protocol": cfg.__dict__,
    }


class PesHttpClient:
    """Headless HTTP client for creating ``jp.konami.pesam`` IDs without MuMu."""

    def __init__(
        self,
        protocol_path: Path = DEFAULT_PROTOCOL_PATH,
        proxy: Optional[str] = None,
        timeout: int = 20,
    ) -> None:
        self.protocol_path = protocol_path
        self.config = ProtocolConfig.load(protocol_path)
        self.timeout = timeout
        self.session = requests.Session()
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

    def ensure_ready(self) -> None:
        if not self.config.is_ready:
            raise ProtocolNotCapturedError("Headless HTTP protocol is not configured.")

    def _build_create_user_payload(
        self,
        device_identifier: Optional[str] = None,
        user_name: Optional[str] = None,
        country_a3: str = "THA",
    ) -> Dict[str, Any]:
        rand_suffix = "".join(random.choices(string.ascii_letters + string.digits, k=10))
        return {
            "msgid": "CMD_CREATE_USER",
            "rqid": random.randint(1000000000, 3999999999),
            "user_id": 0,
            "session_id": "",
            "auth_code": "",
            "my_platform": "ANDROID",
            "s_keyword": self.config.s_keyword,
            "hash": self.config.app_hash,
            "client_version": self.config.client_version,
            "platform": "ANDROID",
            "device": {"device_identifier": device_identifier or secrets.token_hex(32)},
            "lang": "US",
            "region": "REGION_US",
            "pcspec": "NotImplement",
            "user_eula_season": "2025",
            "user_eula_info": {
                "eula_ip_country_a3": country_a3,
                "eula_select_country_a3": country_a3,
                "eula_ip_state": "NONE",
                "eula_select_state": "",
                "eula_version": {
                    "eula": "8.00",
                    "eula_privacy_notice": "4.00",
                    "eula_myclub": "6.00",
                    "eula_japan_version": "8.00",
                    "eula_myclub_japan": "7.00",
                },
                "eula_country_age_kind": "BIRTH_YEAR_MONTH",
                "eula_privacy_action": "CONFIRM",
            },
            "pes_user_info": {
                "user_id": 0,
                "user_name": user_name or f"efb__{rand_suffix}",
                "is_deleted": "NO",
                "platform": "ANDROID",
                "psn_user_id": {"account_id": "NotImplement", "online_id": "", "is_valid_cache": "NO"},
                "xuid": "NotImplement",
                "steamid": "NotImplement",
                "nsw_user_id": {"nsa_id": "NotImplement", "issuer_id": 0},
                "avatar": {
                    "is_already_set": "NO",
                    "player_id": 0,
                    "special_id": 0,
                    "background_id": 0,
                    "special_id_background": 0,
                    "is_enable_player": "YES",
                    "is_enable_background": "YES",
                    "material_key_player": "MATERIAL_KEY_NONE",
                    "material_key_background": "MATERIAL_KEY_NONE",
                },
                "fameIdList": [],
                "user_banner": {"banner_id": {"unique_id": 0}, "is_valid": "NO"},
            },
            "cross_platform_option": "NO",
            "age": "2000-01-31",
            "os_version": "12",
            "model_name": "SM-A5560",
            "gpu_name": "Adreno (TM) 640",
            "soc_name": "unknown",
            "survey_results": [
                {"survey_id": 35, "answer_id": 2},
                {"survey_id": 36, "answer_id": 2},
                {"survey_id": 37, "answer_id": 2},
            ],
            "user_age_kind": "ADULT",
            "is_rooting": "NO",
            "phy_mem_used_mib": 1154,
            "phy_mem_available_mib": 2973,
            "app_storage_used_mib": 5962,
            "app_storage_available_mib": 115458,
            "data_storage_used_mib": 5962,
            "data_storage_available_mib": 115458,
            "payment_store_link_send_info": {"country_code": ""},
            "kid_challenge_id": "",
            "is_savedata_existing": "NO",
        }

    def _post_gate(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        url = self.config.base_url.rstrip("/") + "/" + path.lstrip("/")
        body = encrypt_pes_body(payload)
        headers = {
            "Accept-Language": "jp",
            "User-Agent": (
                f"PES/1.0 (ANDROID 12; 0; SM-A5560; {int(time.time())}; "
                f"{self.config.client_version}; ; {self.config.app_version}; )"
            ),
            "pes-custom-encrypt": "AES256",
            "Accept-Encoding": "gzip",
            "Content-Encoding": "gzip",
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": f"sign={make_pes_sign_cookie(body)};",
        }
        resp = self.session.post(url, data=body, headers=headers, timeout=self.timeout)
        resp.raise_for_status()
        return decrypt_pes_body(resp.content)

    def get_mailbox(
        self,
        user_id: int,
        session_id: str,
        auth_code: str,
        rqid: Optional[int] = None,
        info_type: str = "PRESENT",
    ) -> Dict[str, Any]:
        """Fetch Inbox / Gift Box items via ``gate_CMD_GET_MAILBOX_INFO.php``."""
        return self._post_gate(
            "/pes22/gate/gate_CMD_GET_MAILBOX_INFO.php",
            {
                "msgid": "CMD_GET_MAILBOX_INFO",
                "rqid": rqid or random.randint(1000000000, 3999999999),
                "user_id": int(user_id),
                "session_id": session_id,
                "auth_code": auth_code,
                "my_platform": "ANDROID",
                "s_keyword": self.config.s_keyword,
                "info_type": info_type,
            },
        )

    def claim_presents(
        self,
        user_id: int,
        session_id: str,
        auth_code: str,
        rqid: Optional[int] = None,
        max_rounds: int = 3,
    ) -> Dict[str, Any]:
        """Claim all available Gift Box presents via ``gate_CMD_RECV_PRESENT.php``."""
        cur_rqid = rqid or random.randint(1000000000, 3999999999)
        claimed_ids = []
        for _ in range(max_rounds):
            mb = self.get_mailbox(user_id, session_id, auth_code, rqid=cur_rqid)
            cur_rqid += 1
            plist = mb.get("present_list") or []
            recv_items = [
                {
                    "present_id": int(x["present_id"]),
                    "breakdown_present_id": int(x.get("breakdown_present_id") or 0),
                }
                for x in plist
                if "present_id" in x
            ]
            if not recv_items:
                break
            res = self._post_gate(
                "/pes22/gate/gate_CMD_RECV_PRESENT.php",
                {
                    "msgid": "CMD_RECV_PRESENT",
                    "rqid": cur_rqid,
                    "user_id": int(user_id),
                    "session_id": session_id,
                    "auth_code": auth_code,
                    "my_platform": "ANDROID",
                    "s_keyword": self.config.s_keyword,
                    "present_list": recv_items,
                    "advertising_id": 0,
                },
            )
            cur_rqid += 1
            if res.get("result") != "NOERR":
                res_code = str(res.get("result") or "UNKNOWN")
                raise PesApiError("CMD_RECV_PRESENT", res_code, "command_error")
            claimed_ids.extend(item["present_id"] for item in recv_items)
        return {"claimed_count": len(claimed_ids), "claimed_ids": claimed_ids}

    def claim_ad_rewards(
        self,
        user_id: int,
        session_id: str,
        auth_code: str,
        rqid: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Claim all remaining Inbox Ad Rewards via ``CMD_RECV_PRESENT`` with ``advertising_id``."""
        cur_rqid = rqid or random.randint(1000000000, 3999999999)
        mb = self.get_mailbox(user_id, session_id, auth_code, rqid=cur_rqid)
        cur_rqid += 1
        ad_rw = mb.get("advertising_reward") or {}
        ad_id = int(ad_rw.get("advertising_id") or 0)
        rem = int(ad_rw.get("remaining_time") or 0)
        ad_coins = 0
        ad_gp = 0
        rounds = 0
        if ad_id <= 0 or rem <= 0:
            return {"ad_claimed": 0, "ad_coins": 0, "ad_gp": 0}

        for _ in range(rem):
            res = self._post_gate(
                "/pes22/gate/gate_CMD_RECV_PRESENT.php",
                {
                    "msgid": "CMD_RECV_PRESENT",
                    "rqid": cur_rqid,
                    "user_id": int(user_id),
                    "session_id": session_id,
                    "auth_code": auth_code,
                    "my_platform": "ANDROID",
                    "s_keyword": self.config.s_keyword,
                    "present_list": [],
                    "advertising_id": ad_id,
                },
            )
            cur_rqid += 1
            if res.get("result") != "NOERR":
                break
            rounds += 1
            for entry in res.get("receive_result_list") or []:
                item = entry.get("item") or {}
                ptype = item.get("present_type")
                cnt = int(item.get("count") or 0)
                if ptype == "COIN":
                    ad_coins += cnt
                elif ptype == "GP":
                    ad_gp += cnt
            if int(res.get("advertising_remaining_time") or 0) <= 0:
                break
        return {"ad_claimed": rounds, "ad_coins": ad_coins, "ad_gp": ad_gp}

    def play_daily_game(
        self,
        user_id: int,
        session_id: str,
        auth_code: str,
        rqid: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Play Daily Game (Sugoroku) via ``CMD_GET_SUGOROKU`` -> ``CMD_SET_SUGOROKU``."""
        cur_rqid = rqid or random.randint(1000000000, 3999999999)
        sug = self._post_gate(
            "/pes22/gate/gate_CMD_GET_SUGOROKU.php",
            {
                "msgid": "CMD_GET_SUGOROKU",
                "rqid": cur_rqid,
                "user_id": int(user_id),
                "session_id": session_id,
                "auth_code": auth_code,
                "my_platform": "ANDROID",
                "s_keyword": self.config.s_keyword,
            },
        )
        if sug.get("result") != "NOERR" or sug.get("is_sugoroku") != "YES":
            return {"daily_done": False}
        res = self._post_gate(
            "/pes22/gate/gate_CMD_SET_SUGOROKU.php",
            {
                "msgid": "CMD_SET_SUGOROKU",
                "rqid": cur_rqid + 1,
                "user_id": int(user_id),
                "session_id": session_id,
                "auth_code": auth_code,
                "my_platform": "ANDROID",
                "s_keyword": self.config.s_keyword,
                "sugoroku_result": "SUCCESS",
                "fail_reason": 0,
                "kind": int(sug.get("kind") or 0),
                "stage_id": 1,
            },
        )
        return {
            "daily_done": res.get("result") == "NOERR",
            "location": res.get("after_current_location"),
        }

    def get_mainmenu(
        self,
        user_id: int,
        session_id: str,
        auth_code: str,
        rqid: Optional[int] = None,
        is_first: str = "NO",
    ) -> Dict[str, Any]:
        return self._post_gate(
            "/pes22/gate/gate_CMD_GET_MAINMENU_INFO.php",
            {
                "msgid": "CMD_GET_MAINMENU_INFO",
                "rqid": rqid or random.randint(1000000000, 3999999999),
                "user_id": int(user_id),
                "session_id": session_id,
                "auth_code": auth_code,
                "my_platform": "ANDROID",
                "s_keyword": self.config.s_keyword,
                "is_skip": "NO",
                "is_back": "NO",
                "is_first": is_first,
            },
        )

    def create_id(
        self,
        device_uuid: Optional[str] = None,
        complete_tutorial: bool = True,
        claim_presents: bool = True,
        claim_ads: bool = True,
        play_daily: bool = True,
    ) -> PesDatAccount:
        self.ensure_ready()
        payload = self._build_create_user_payload(device_identifier=device_uuid)
        res = self._post_gate(self.config.register_path, payload)

        if res.get("result") != "NOERR":
            res_code = str(res.get("result") or "UNKNOWN")
            raise PesApiError("CMD_CREATE_USER", res_code)

        auth_code = str(res.get("auth_code") or "").strip()
        user_code = str(res.get("user_code") or "").strip()
        session_id = str(res.get("session_id") or "").strip()
        user_id = int((res.get("pes_user_info") or {}).get("user_id") or res.get("user_id") or 0)
        if not auth_code or not user_code:
            raise RuntimeError(f"Create user response missing auth_code/user_code: {res!r}")

        coins = 0
        gp = 0
        ad_coins = 0
        daily_done = False

        if complete_tutorial and session_id and user_id:
            rqid = int(payload["rqid"]) + 1
            entry_payload = build_myclub_entry_payload(
                user_id=user_id,
                session_id=session_id,
                auth_code=auth_code,
                rqid=rqid,
                s_keyword=self.config.s_keyword,
            )
            entry_res = self._post_gate("/pes22/gate/gate_CMD_SET_MYCLUB_ENTRY_INFO.php", entry_payload)
            if entry_res.get("result") != "NOERR":
                res_code = str(entry_res.get("result") or "UNKNOWN")
                raise PesApiError("CMD_SET_MYCLUB_ENTRY_INFO", res_code)

            menu_res = self.get_mainmenu(user_id, session_id, auth_code, rqid=rqid + 1, is_first="YES")
            if menu_res.get("result") != "NOERR":
                res_code = str(menu_res.get("result") or "UNKNOWN")
                raise PesApiError("CMD_GET_MAINMENU_INFO", res_code)

            cur_rqid = rqid + 2
            if play_daily:
                daily_res = self.play_daily_game(user_id, session_id, auth_code, rqid=cur_rqid)
                daily_done = bool(daily_res.get("daily_done"))
                cur_rqid += 2

            if claim_ads:
                ad_res = self.claim_ad_rewards(user_id, session_id, auth_code, rqid=cur_rqid)
                ad_coins = int(ad_res.get("ad_coins") or 0)
                cur_rqid += 5

            if claim_presents:
                self.claim_presents(user_id=user_id, session_id=session_id, auth_code=auth_code, rqid=cur_rqid)
                cur_rqid += 5

            final_menu = self.get_mainmenu(user_id, session_id, auth_code, rqid=cur_rqid, is_first="NO")
            coins = int((final_menu.get("coin_info") or {}).get("coin") or 0)
            gp = int(final_menu.get("gp") or 0)

        acc = PesDatAccount(
            auth_code=auth_code,
            user_code=user_code,
            user_id=user_id,
            version=self.config.dat_version,
            coin=coins,
        )
        acc.gp = gp  # type: ignore[attr-defined]
        acc.ad_coins = ad_coins  # type: ignore[attr-defined]
        acc.daily_done = daily_done  # type: ignore[attr-defined]
        return acc

    def login_and_claim_daily(
        self,
        account: PesDatAccount,
        claim_presents: bool = True,
        claim_ads: bool = True,
        play_daily: bool = True,
    ) -> Dict[str, Any]:
        """Login with an existing ``PesDatAccount`` and claim daily login/presents/ads/sugoroku."""
        self.ensure_ready()
        rqid = random.randint(1000000000, 3999999999)
        login_res = self._post_gate(
            self.config.login_path or "/pes22/gate/gate_CMD_LOGIN.php",
            {
                "msgid": "CMD_LOGIN",
                "rqid": rqid,
                "user_id": int(account.user_id),
                "session_id": "",
                "auth_code": account.auth_code,
                "my_platform": "ANDROID",
                "s_keyword": self.config.s_keyword,
                "hash": self.config.app_hash,
                "client_version": self.config.client_version,
                "platform": "ANDROID",
                "device": {"device_identifier": secrets.token_hex(32)},
                "lang": "US",
                "country_code": [],
                "region": "REGION_US",
                "pcspec": "NotImplement",
                "cross_platform_option": "NO",
                "is_disable_sharing": "NO",
                "os_version": "12",
                "model_name": "SM-A5560",
                "gpu_name": "Adreno (TM) 640",
                "soc_name": "unknown",
                "is_rooting": "NO",
                "phy_mem_used_mib": 1154,
                "phy_mem_available_mib": 2973,
                "app_storage_used_mib": 5962,
                "app_storage_available_mib": 115458,
                "data_storage_used_mib": 5962,
                "data_storage_available_mib": 115458,
                "payment_store_link_send_info": {"country_code": ""},
                "is_savedata_existing": "NO",
            },
        )
        if login_res.get("result") != "NOERR":
            res_code = str(login_res.get("result") or "UNKNOWN")
            raise PesApiError("CMD_LOGIN", res_code)

        session_id = str(login_res.get("session_id") or "").strip()
        if not session_id:
            raise PesApiError("CMD_LOGIN", "EMPTY_SESSION", "unknown_cmd_error", "CMD_LOGIN returned empty session_id")
        auth_code = str(login_res.get("auth_code") or account.auth_code).strip()
        resolved_uid = int(
            (login_res.get("pes_user_info") or {}).get("user_id")
            or login_res.get("user_id")
            or account.user_id
        )
        cur_rqid = rqid + 1

        menu1 = self.get_mainmenu(resolved_uid, session_id, auth_code, rqid=cur_rqid, is_first="YES")
        if menu1.get("result") != "NOERR":
            res_code = str(menu1.get("result") or "UNKNOWN")
            raise PesApiError("CMD_GET_MAINMENU_INFO", res_code)
        cur_rqid += 1

        daily_done = False
        if play_daily:
            d_res = self.play_daily_game(resolved_uid, session_id, auth_code, rqid=cur_rqid)
            daily_done = bool(d_res.get("daily_done"))
            cur_rqid += 2

        ad_coins = 0
        if claim_ads:
            a_res = self.claim_ad_rewards(resolved_uid, session_id, auth_code, rqid=cur_rqid)
            ad_coins = int(a_res.get("ad_coins") or 0)
            cur_rqid += 5

        presents_claimed = 0
        if claim_presents:
            p_res = self.claim_presents(resolved_uid, session_id, auth_code, rqid=cur_rqid)
            presents_claimed = int(p_res.get("claimed_count") or 0)
            cur_rqid += 5

        if play_daily or claim_ads or claim_presents or "coin_info" not in menu1:
            final_menu = self.get_mainmenu(resolved_uid, session_id, auth_code, rqid=cur_rqid, is_first="NO")
        else:
            final_menu = menu1
        coins = int((final_menu.get("coin_info") or menu1.get("coin_info") or {}).get("coin") or 0)
        gp = int(final_menu.get("gp") if final_menu.get("gp") is not None else (menu1.get("gp") or 0))

        updated = PesDatAccount(
            auth_code=auth_code,
            user_code=account.user_code,
            user_id=resolved_uid,
            version=account.version,
            file_path=account.file_path,
            coin=coins,
        )
        return {
            "account": updated,
            "coins": coins,
            "ad_coins": ad_coins,
            "gp": gp,
            "presents_claimed": presents_claimed,
            "daily_done": daily_done,
        }

    def skip_tutorial(
        self,
        account: PesDatAccount,
        claim_presents: bool = False,
        claim_ads: bool = False,
        play_daily: bool = False,
    ) -> Dict[str, Any]:
        """Login with an existing ``PesDatAccount`` and complete myClub entry / tutorial if not yet done."""
        sess = self._open_session(account)
        uid = sess["user_id"]
        sid = sess["session_id"]
        ac = sess["auth_code"]
        cur_rqid = sess["rqid"] + 1
        ei = sess["login_res"].get("entry_info") or {}
        menu1 = sess["menu_res"] or {}

        already_done = (
            menu1.get("is_already_myclub_entry") == "YES"
            or ei.get("is_exist_creative_team") == "YES"
            or bool(ei.get("squad_list"))
        )

        skipped_now = False
        if not already_done:
            entry_payload = build_myclub_entry_payload(
                user_id=uid,
                session_id=sid,
                auth_code=ac,
                rqid=cur_rqid,
                s_keyword=self.config.s_keyword,
            )
            entry_res = self._post_gate("/pes22/gate/gate_CMD_SET_MYCLUB_ENTRY_INFO.php", entry_payload)
            if entry_res.get("result") != "NOERR":
                raise PesApiError("CMD_SET_MYCLUB_ENTRY_INFO", str(entry_res.get("result") or "UNKNOWN"))
            cur_rqid += 1
            skipped_now = True

        daily_done = False
        if play_daily:
            d_res = self.play_daily_game(uid, sid, ac, rqid=cur_rqid)
            daily_done = bool(d_res.get("daily_done"))
            cur_rqid += 2

        ad_coins = 0
        if claim_ads:
            a_res = self.claim_ad_rewards(uid, sid, ac, rqid=cur_rqid)
            ad_coins = int(a_res.get("ad_coins") or 0)
            cur_rqid += 5

        presents_claimed = 0
        if claim_presents:
            p_res = self.claim_presents(user_id=uid, session_id=sid, auth_code=ac, rqid=cur_rqid)
            presents_claimed = int(p_res.get("claimed_count") or 0)
            cur_rqid += 5

        if skipped_now or play_daily or claim_ads or claim_presents:
            final_menu = self.get_mainmenu(uid, sid, ac, rqid=cur_rqid, is_first="YES" if skipped_now else "NO")
            if final_menu.get("result") != "NOERR":
                raise PesApiError("CMD_GET_MAINMENU_INFO", str(final_menu.get("result") or "UNKNOWN"))
            coins = int((final_menu.get("coin_info") or menu1.get("coin_info") or {}).get("coin") or 0)
            gp = int(final_menu.get("gp") if final_menu.get("gp") is not None else sess["gp"])
        else:
            coins = int(sess["coins"])
            gp = int(sess["gp"])

        updated = PesDatAccount(
            auth_code=ac,
            user_code=account.user_code,
            user_id=uid,
            version=account.version,
            file_path=account.file_path,
            coin=coins,
        )
        return {
            "account": updated,
            "user_code": account.user_code,
            "user_id": uid,
            "already_done": already_done,
            "skipped_now": skipped_now,
            "coins": coins,
            "ad_coins": ad_coins,
            "gp": gp,
            "presents_claimed": presents_claimed,
            "daily_done": daily_done,
        }

    def get_team_players(self, account: PesDatAccount) -> Dict[str, Any]:
        """Login with ``account`` and return resolved squad/club player list."""
        self.ensure_ready()
        rqid = random.randint(1000000000, 3999999999)
        login_res = self._post_gate(
            self.config.login_path or "/pes22/gate/gate_CMD_LOGIN.php",
            {
                "msgid": "CMD_LOGIN",
                "rqid": rqid,
                "user_id": int(account.user_id),
                "session_id": "",
                "auth_code": account.auth_code,
                "my_platform": "ANDROID",
                "s_keyword": self.config.s_keyword,
                "hash": self.config.app_hash,
                "client_version": self.config.client_version,
                "platform": "ANDROID",
                "device": {"device_identifier": secrets.token_hex(32)},
                "lang": "US",
                "country_code": [],
                "region": "REGION_US",
                "pcspec": "NotImplement",
                "cross_platform_option": "NO",
                "is_disable_sharing": "NO",
                "os_version": "12",
                "model_name": "SM-A5560",
                "gpu_name": "Adreno (TM) 640",
                "soc_name": "unknown",
                "is_rooting": "NO",
                "phy_mem_used_mib": 1154,
                "phy_mem_available_mib": 2973,
                "app_storage_used_mib": 5962,
                "app_storage_available_mib": 115458,
                "data_storage_used_mib": 5962,
                "data_storage_available_mib": 115458,
                "payment_store_link_send_info": {"country_code": ""},
                "is_savedata_existing": "NO",
            },
        )
        res_code = str(login_res.get("result") or "")
        if res_code != "NOERR":
            raise PesApiError("CMD_LOGIN", res_code)

        ei = login_res.get("entry_info") or {}
        gpl = ei.get("gameplayer_list") or []
        main_squad_id = ei.get("main_squad_id")
        main_serials = set()
        for sq in ei.get("squad_list") or []:
            if main_squad_id is None or sq.get("squad_id") == main_squad_id:
                for sp in (sq.get("squad_data") or {}).get("player_list") or []:
                    ser = (sp.get("gameplayer_id") or {}).get("serial")
                    if ser:
                        main_serials.add(int(ser))
                break

        pids = [int((p.get("gameplayer_id") or {}).get("id") or 0) for p in gpl]
        if pids:
            ensure_player_index_best_effort()
        resolved = resolve_players(pids)

        players: List[Dict[str, Any]] = []
        for p in gpl:
            gp_id = p.get("gameplayer_id") or {}
            pid = int(gp_id.get("id") or 0)
            serial = int(gp_id.get("serial") or 0)
            info = resolved.get(pid, {"name": f"Player #{pid}", "ovr": 0, "card_type": "STANDARD"})
            rarity = int(p.get("default_rarity") or 0)
            raw_type = str(p.get("type") or "NORMAL")
            card_type = info.get("card_type") or raw_type
            lvl = p.get("level_info") or {}
            players.append({
                "id": pid,
                "name": info["name"],
                "ovr": int(info.get("ovr") or 0),
                "stars": rarity + 1,
                "rarity": rarity,
                "type": card_type,
                "level": int(lvl.get("level") or 1),
                "level_limit": int(lvl.get("level_limit") or 1),
                "uniform_number": int(p.get("uniform_number") or 0),
                "in_main_squad": serial in main_serials,
                "is_lock": p.get("is_lock") == "YES",
            })

        players.sort(key=lambda x: (x["type"] not in ("NORMAL", "STANDARD"), x["rarity"], x["ovr"]), reverse=True)
        coins = int((login_res.get("coin_info") or {}).get("coin") or 0)
        gp = int(login_res.get("gp") or 0)
        special_count = sum(1 for x in players if x["rarity"] >= 3 or x["type"] not in ("NORMAL", "STANDARD"))

        return {
            "user_code": account.user_code,
            "user_id": int(account.user_id),
            "coins": coins,
            "gp": gp,
            "total_players": len(players),
            "special_count": special_count,
            "players": players,
        }

    def _open_session(self, account: PesDatAccount) -> Dict[str, Any]:
        """Perform ``CMD_LOGIN`` -> ``CMD_GET_MAINMENU_INFO`` and return active session state."""
        self.ensure_ready()
        rqid = random.randint(1000000000, 3999999999)
        login_res = self._post_gate(
            self.config.login_path or "/pes22/gate/gate_CMD_LOGIN.php",
            {
                "msgid": "CMD_LOGIN",
                "rqid": rqid,
                "user_id": int(account.user_id),
                "session_id": "",
                "auth_code": account.auth_code,
                "my_platform": "ANDROID",
                "s_keyword": self.config.s_keyword,
                "hash": self.config.app_hash,
                "client_version": self.config.client_version,
                "platform": "ANDROID",
                "device": {"device_identifier": secrets.token_hex(32)},
                "lang": "US",
                "country_code": [],
                "region": "REGION_US",
                "pcspec": "NotImplement",
                "cross_platform_option": "NO",
                "is_disable_sharing": "NO",
                "os_version": "12",
                "model_name": "SM-A5560",
                "gpu_name": "Adreno (TM) 640",
                "soc_name": "unknown",
                "is_rooting": "NO",
                "phy_mem_used_mib": 1154,
                "phy_mem_available_mib": 2973,
                "app_storage_used_mib": 5962,
                "app_storage_available_mib": 115458,
                "data_storage_used_mib": 5962,
                "data_storage_available_mib": 115458,
                "payment_store_link_send_info": {"country_code": ""},
                "is_savedata_existing": "NO",
            },
        )
        res_code = str(login_res.get("result") or "")
        if res_code != "NOERR":
            raise PesApiError("CMD_LOGIN", res_code)

        session_id = str(login_res.get("session_id") or "").strip()
        if not session_id:
            raise PesApiError("CMD_LOGIN", "EMPTY_SESSION", "unknown_cmd_error", "CMD_LOGIN returned empty session_id")
        auth_code = str(login_res.get("auth_code") or account.auth_code).strip()
        uid = int(
            (login_res.get("pes_user_info") or {}).get("user_id")
            or login_res.get("user_id")
            or account.user_id
        )
        rqid += 1
        menu_res = self.get_mainmenu(uid, session_id, auth_code, rqid=rqid, is_first="YES")
        if menu_res.get("result") != "NOERR":
            raise PesApiError("CMD_GET_MAINMENU_INFO", str(menu_res.get("result") or "UNKNOWN"))
        coins = int((menu_res.get("coin_info") or login_res.get("coin_info") or {}).get("coin") or 0)
        gp = int(menu_res.get("gp") if menu_res.get("gp") is not None else (login_res.get("gp") or 0))
        return {
            "user_id": uid,
            "session_id": session_id,
            "auth_code": auth_code,
            "rqid": rqid,
            "login_res": login_res,
            "menu_res": menu_res,
            "coins": coins,
            "gp": gp,
        }

    def get_live_agents(self, account: PesDatAccount) -> List[Dict[str, Any]]:
        """Fetch active gacha agents/packs directly from Konami ``CMD_GET_MYCLUB_AGENTLIST``."""
        sess = self._open_session(account)
        rqid = sess["rqid"] + 1
        res = self._post_gate(
            "/pes22/gate/gate_CMD_GET_MYCLUB_AGENTLIST.php",
            {
                "msgid": "CMD_GET_MYCLUB_AGENTLIST",
                "rqid": rqid,
                "user_id": sess["user_id"],
                "session_id": sess["session_id"],
                "auth_code": sess["auth_code"],
                "my_platform": "ANDROID",
                "s_keyword": self.config.s_keyword,
            },
        )
        if res.get("result") != "NOERR":
            raise PesApiError("CMD_GET_MYCLUB_AGENTLIST", str(res.get("result") or "UNKNOWN"))

        raw_agents = res.get("agent_list") or []
        price_by_id: Dict[int, List[Dict[str, Any]]] = {}
        for pr in res.get("agent_price_list") or []:
            aid = int(pr.get("agent_id") or 0)
            opts: List[Dict[str, Any]] = []
            for opt in pr.get("price_list") or []:
                pobj = opt.get("price") or {}
                opts.append({
                    "multiple_count": int(opt.get("multiple_count") or 1),
                    "can_use_coin": pobj.get("can_use_coin") == "YES",
                    "coin_price": int(pobj.get("coin_price") or 0),
                    "can_use_gp": pobj.get("can_use_gp") == "YES",
                    "gp_price": int(pobj.get("gp_price") or 0),
                })
            price_by_id[aid] = opts

        pickup_ids: List[int] = []
        for a in raw_agents:
            plist = a.get("pickup_list") or a.get("banner_a_pickup_list") or []
            for p in plist[:4]:
                pid = int((p.get("gameplayer_id") or {}).get("id") or 0)
                if pid > 0:
                    pickup_ids.append(pid)
        if pickup_ids:
            ensure_player_index_best_effort()
        resolved = resolve_players(pickup_ids) if pickup_ids else {}

        agents: List[Dict[str, Any]] = []
        for a in raw_agents:
            aid = int(a.get("agent_id") or 0)
            prices = price_by_id.get(aid, [])
            plist = a.get("pickup_list") or a.get("banner_a_pickup_list") or []
            pickups = []
            seen_p = set()
            for p in plist[:6]:
                pid = int((p.get("gameplayer_id") or {}).get("id") or 0)
                if pid > 0 and pid not in seen_p:
                    seen_p.add(pid)
                    info = resolved.get(pid, {"name": f"Player #{pid}", "ovr": 0, "card_type": "HIGHLIGHT"})
                    pickups.append({
                        "id": pid,
                        "name": info["name"],
                        "ovr": int(info.get("ovr") or 0),
                        "card_type": str(info.get("card_type") or "HIGHLIGHT"),
                    })
            rem = a.get("remaining_player_count")
            rem_total = sum(int(x) for x in rem) if isinstance(rem, list) else None
            base_c = a.get("base_player_count")
            base_total = sum(int(x) for x in base_c) if isinstance(base_c, list) else int(a.get("player_list_total") or 0)
            agents.append({
                "agent_id": aid,
                "title": str(a.get("title") or f"Agent #{aid}"),
                "subcategory": str(a.get("subcategory") or ""),
                "agent_type": str(a.get("agent_type") or ""),
                "limit_count": int(a.get("limit_count") or 0),
                "use_count": int(a.get("use_count") or 0),
                "remaining_total": rem_total,
                "base_total": base_total,
                "can_reset": a.get("can_reset") == "YES",
                "expiration_date": int(a.get("expiration_date") or 0),
                "prices": prices,
                "pickups": pickups,
            })
        return agents

    def use_myclub_agent_multi(
        self,
        account: PesDatAccount,
        agent_id: int,
        rounds: int = 1,
        count_per_round: int = 1,
        buy_type: str = "BUY_BY_COIN",
        stop_card_types: Optional[List[str]] = None,
        stop_player_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """Login with ``account`` and spin ``agent_id`` for ``rounds`` (0 = until empty/out of funds)."""
        sess = self._open_session(account)
        uid = sess["user_id"]
        sid = sess["session_id"]
        ac = sess["auth_code"]
        rqid = sess["rqid"]
        coins = sess["coins"]
        gp = sess["gp"]

        # Parse initial entry_info players so we can merge newly pulled players into team_cache cleanly
        ei = sess["login_res"].get("entry_info") or {}
        existing_gpl = ei.get("gameplayer_list") or []
        main_squad_id = ei.get("main_squad_id")
        main_serials = set()
        for sq in ei.get("squad_list") or []:
            if main_squad_id is None or sq.get("squad_id") == main_squad_id:
                for sp in (sq.get("squad_data") or {}).get("player_list") or []:
                    ser = (sp.get("gameplayer_id") or {}).get("serial")
                    if ser:
                        main_serials.add(int(ser))
                break

        max_loops = max(1, min(30, rounds)) if rounds > 0 else 25
        stop_ct_set = {c.upper() for c in (stop_card_types or []) if c}
        stop_pid_set = {int(x) for x in (stop_player_ids or []) if int(x) > 0}

        pulled_raw: List[Dict[str, Any]] = []
        spins_done = 0
        stop_reason = "completed"
        insufficient_or_limit = {
            "ERR_INSUFFICIENT_COIN",
            "ERR_INSUFFICIENT_GP",
            "ERR_NOT_ENOUGH_TICKET",
            "ERR_LIMIT_OVER",
            "ERR_PURCHASE_LIMIT",
            "ERR_NO_TICKET",
            "ERR_OUT_OF_STOCK",
            "ERR_AGENT_LIMIT",
        }

        if buy_type == "BUY_BY_COIN" and coins <= 0:
            stop_reason = "ERR_INSUFFICIENT_COIN"
            max_loops = 0
        elif buy_type == "BUY_BY_GP" and gp <= 0:
            stop_reason = "ERR_INSUFFICIENT_GP"
            max_loops = 0

        for _ in range(max_loops):
            rqid += 1
            res = self._post_gate(
                "/pes22/gate/gate_CMD_USE_MYCLUB_AGENT.php",
                {
                    "msgid": "CMD_USE_MYCLUB_AGENT",
                    "rqid": rqid,
                    "user_id": uid,
                    "session_id": sid,
                    "auth_code": ac,
                    "my_platform": "ANDROID",
                    "s_keyword": self.config.s_keyword,
                    "agent_id": int(agent_id),
                    "buy_type": buy_type,
                    "gameplayer_id": {"id": 0, "serial": 0},
                    "draft_id": 0,
                    "count": int(count_per_round),
                    "void_player_ticket_id": 0,
                    "advertising_id": 0,
                },
            )
            rc = str(res.get("result") or "UNKNOWN")
            if rc != "NOERR":
                if spins_done == 0 and rc not in insufficient_or_limit:
                    raise PesApiError("CMD_USE_MYCLUB_AGENT", rc)
                stop_reason = rc
                break

            spins_done += 1
            if res.get("coin_info") and res["coin_info"].get("coin") is not None:
                coins = int(res["coin_info"]["coin"])
            if res.get("gp") is not None:
                gp = int(res["gp"])

            batch_raw = [it.get("gameplayer") or it for it in (res.get("gameplayer_list") or [])]
            pulled_raw.extend(batch_raw)

            if stop_ct_set or stop_pid_set:
                batch_pids = [int((gp_obj.get("gameplayer_id") or {}).get("id") or 0) for gp_obj in batch_raw]
                if batch_pids:
                    ensure_player_index_best_effort()
                batch_info = resolve_players(batch_pids)
                hit_here = False
                for pid in batch_pids:
                    inf = batch_info.get(pid, {})
                    ct = str(inf.get("card_type") or "").upper()
                    if (stop_pid_set and pid in stop_pid_set) or (stop_ct_set and ct in stop_ct_set):
                        hit_here = True
                        break
                if hit_here:
                    stop_reason = "hit_target"
                    break

        all_raw = existing_gpl + pulled_raw
        all_pids = [int((p.get("gameplayer_id") or {}).get("id") or 0) for p in all_raw]
        resolved = resolve_players(all_pids)

        def _fmt_player(p: Dict[str, Any]) -> Dict[str, Any]:
            gp_id = p.get("gameplayer_id") or {}
            pid = int(gp_id.get("id") or 0)
            ser = int(gp_id.get("serial") or 0)
            inf = resolved.get(pid, {"name": f"Player #{pid}", "ovr": 0, "card_type": "STANDARD"})
            rarity = int(p.get("default_rarity") or 0)
            lvl = p.get("level_info") or {}
            return {
                "id": pid,
                "name": inf["name"],
                "ovr": int(inf.get("ovr") or 0),
                "stars": rarity + 1,
                "rarity": rarity,
                "type": inf.get("card_type") or str(p.get("type") or "NORMAL"),
                "level": int(lvl.get("level") or 1),
                "level_limit": int(lvl.get("level_limit") or 1),
                "uniform_number": int(p.get("uniform_number") or 0),
                "in_main_squad": ser in main_serials,
                "is_lock": p.get("is_lock") == "YES",
            }

        pulled_players = [_fmt_player(p) for p in pulled_raw]
        pulled_players.sort(key=lambda x: (x["type"] not in ("NORMAL", "STANDARD"), x["rarity"], x["ovr"]), reverse=True)

        full_players = [_fmt_player(p) for p in all_raw]
        full_players.sort(key=lambda x: (x["type"] not in ("NORMAL", "STANDARD"), x["rarity"], x["ovr"]), reverse=True)
        special_count = sum(1 for x in full_players if x["rarity"] >= 3 or x["type"] not in ("NORMAL", "STANDARD"))

        updated_acc = PesDatAccount(
            auth_code=ac,
            user_code=account.user_code,
            user_id=uid,
            version=account.version,
            file_path=account.file_path,
            coin=coins,
        )
        return {
            "account": updated_acc,
            "user_code": account.user_code,
            "user_id": uid,
            "coins": coins,
            "gp": gp,
            "spins_done": spins_done,
            "stop_reason": stop_reason,
            "pulled_players": pulled_players,
            "total_players": len(full_players),
            "special_count": special_count,
            "players": full_players,
        }
