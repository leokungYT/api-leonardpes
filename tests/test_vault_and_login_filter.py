# -*- coding: utf-8 -*-
"""Comprehensive tests for login ID filtering and .dat vault collection."""
from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from pes_api import cli, server
from pes_api.client import pes_http, player_db
from pes_api.client.pes_http import PesApiError, PesHttpClient, ProtocolConfig, classify_konami_result
from pes_api.flows import dat_vault, gacha_runner, reroll_runner, team_checker, team_render, tutorial_runner
from pes_api.flows.gacha_runner import GachaManager, GachaRunConfig
from pes_api.flows.reroll_runner import DailyConfig, DailyManager, RerollConfig, RerollManager
from pes_api.flows.team_checker import TeamCheckManager, TeamScanConfig
from pes_api.flows.tutorial_runner import TutorialSkipManager
from pes_api.models.dat_account import PesDatAccount


def _make_dat(user_code: str, user_id: int, auth_code: str = "auth-1", coin: int | None = None) -> tuple[PesDatAccount, bytes]:
    acc = PesDatAccount(auth_code=auth_code, user_code=user_code, user_id=user_id, coin=coin)
    return acc, acc.to_dat_bytes()


class TestErrorClassification(unittest.TestCase):
    def test_classify_konami_result(self) -> None:
        self.assertEqual(classify_konami_result("CMD_LOGIN", "ERR_BANNED"), "permanent_account")
        self.assertEqual(classify_konami_result("CMD_LOGIN", "ERR_INVALID_AUTH"), "permanent_account")
        self.assertEqual(classify_konami_result("CMD_LOGIN", "ERR_USER_NOT_FOUND"), "permanent_account")
        self.assertEqual(classify_konami_result("CMD_LOGIN", "ERR_TRANSFERRED"), "permanent_account")
        self.assertEqual(classify_konami_result("CMD_LOGIN", "ERR_DEFCLIENTVER"), "global_config")
        self.assertEqual(classify_konami_result("CMD_LOGIN", "ERR_MAINTENANCE"), "global_config")
        self.assertEqual(classify_konami_result("CMD_LOGIN", "ERR_TEMP_UNAVAILABLE"), "transient")
        self.assertEqual(classify_konami_result("CMD_LOGIN", "ERR_IP_BAN"), "transient")
        self.assertEqual(classify_konami_result("CMD_LOGIN", "ERR_CUSTOM_XYZ"), "unknown_cmd_error")
        self.assertEqual(classify_konami_result("CMD_RECV_PRESENT", "ERR_EXPIRED"), "command_error")

    def test_login_only_skips_extra_mainmenu_when_coin_present(self) -> None:
        acc, _ = _make_dat("U001", 1001)
        client = PesHttpClient()
        calls: list[str] = []

        def fake_post(path: str, payload: dict) -> dict:
            calls.append(payload["msgid"])
            if payload["msgid"] == "CMD_LOGIN":
                return {"result": "NOERR", "session_id": "sess-1", "auth_code": "auth-2"}
            if payload["msgid"] == "CMD_GET_MAINMENU_INFO":
                return {"result": "NOERR", "coin_info": {"coin": 350}, "gp": 12000}
            raise AssertionError(f"Unexpected call: {payload['msgid']}")

        with patch.object(client, "_post_gate", side_effect=fake_post):
            res = client.login_and_claim_daily(acc, claim_presents=False, claim_ads=False, play_daily=False)

        self.assertEqual(calls, ["CMD_LOGIN", "CMD_GET_MAINMENU_INFO"])
        self.assertEqual(res["coins"], 350)
        self.assertEqual(res["gp"], 12000)
        self.assertEqual(res["account"].auth_code, "auth-2")


class TestDatVaultAndFiltering(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.accounts_dir = self.base / "accounts"
        self.gen_dir = self.base / "accounts_gen"
        self.gacha_hit_dir = self.base / "accounts_gacha_hit"
        self.gacha_norandom_dir = self.base / "accounts_gacha_norandom"
        self.tutorial_dir = self.base / "turtoral-dat"
        self.failed_dir = self.base / "accounts_failed"
        self.inbox_dir = self.base / "accounts_inbox"
        self.pes_input_dir = self.base / "pes_input"
        self.proxy_file = self.base / "proxy.txt"
        self.proxy_file.write_text("127.0.0.1:8080:u:p\n127.0.0.2:8080:u:p\n", encoding="utf-8")

        self.patches = [
            patch.object(dat_vault, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
            patch.object(dat_vault, "DEFAULT_GEN_DIR", self.gen_dir),
            patch.object(dat_vault, "DEFAULT_GACHA_HIT_DIR", self.gacha_hit_dir),
            patch.object(dat_vault, "DEFAULT_GACHA_NORANDOM_DIR", self.gacha_norandom_dir),
            patch.object(dat_vault, "DEFAULT_TUTORIAL_DIR", self.tutorial_dir),
            patch.object(dat_vault, "DEFAULT_FAILED_DIR", self.failed_dir),
            patch.object(dat_vault, "DEFAULT_INBOX_DIR", self.inbox_dir),
            patch.object(dat_vault, "DEFAULT_PES_INPUT_DIR", self.pes_input_dir),
            patch.object(reroll_runner, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
            patch.object(reroll_runner, "DEFAULT_GEN_DIR", self.gen_dir),
            patch.object(reroll_runner, "DEFAULT_FAILED_DIR", self.failed_dir),
            patch.object(reroll_runner, "DEFAULT_INBOX_DIR", self.inbox_dir),
            patch.object(reroll_runner, "DEFAULT_PES_INPUT_DIR", self.pes_input_dir),
            patch.object(reroll_runner, "DEFAULT_PROXY_FILE", self.proxy_file),
            patch.object(server, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
            patch.object(server, "DEFAULT_FAILED_DIR", self.failed_dir),
            patch.object(server, "DEFAULT_INBOX_DIR", self.inbox_dir),
            patch.object(server, "DEFAULT_PES_INPUT_DIR", self.pes_input_dir),
            patch.object(server, "DEFAULT_PROXY_FILE", self.proxy_file),
            patch.object(cli, "DEFAULT_FAILED_DIR", self.failed_dir),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_import_zip_folder_dedup_export_restore_delete(self) -> None:
        _, b1 = _make_dat("CODEAAA", 101, auth_code="old")
        _, b1_new = _make_dat("CODEAAA", 101, auth_code="new")
        _, b2 = _make_dat("CODEBBB", 102)

        # Build ZIP with duplicate user_code, coin tags in filenames, __MACOSX, zip-slip, and corrupt .dat
        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("online_user_id_data.dat", b1)
            zf.writestr("nested/[250]-CODEAAA.dat", b1_new)
            zf.writestr("sub/[500]-CODEBBB.dat", b2)
            zf.writestr("__MACOSX/._junk.dat", b"ignored")
            zf.writestr("../escape.dat", b"ignored")
            zf.writestr("broken.dat", b"{bad json")

        res = dat_vault.import_zip_bytes(zbuf.getvalue(), target_bucket="accounts")
        self.assertEqual(res["imported"], 2)
        self.assertEqual(res["updated"], 1)
        self.assertEqual(res["invalid"], 1)

        stats = dat_vault.get_vault_stats()
        self.assertEqual(stats["accounts_total"], 2)
        self.assertEqual(stats["accounts_coins"], 750)
        self.assertEqual(stats["accounts_max_coin"], 500)
        self.assertEqual(stats["failed_total"], 1)
        self.assertIn("BAD_FILE", stats["failed_reasons"])

        # Filter by min_coin
        filtered = dat_vault.list_vault_items(bucket="accounts", min_coin=300)
        self.assertEqual(filtered["filtered_total"], 1)
        self.assertEqual(filtered["items"][0]["user_code"], "CODEBBB")

        # Export ZIP
        out_zip, cnt = dat_vault.build_vault_zip(bucket="accounts", min_coin=200)
        self.assertEqual(cnt, 2)
        with zipfile.ZipFile(io.BytesIO(out_zip), "r") as zf:
            self.assertEqual(len(zf.namelist()), 2)

        # Import from folder
        ext_dir = self.base / "external"
        (ext_dir / "emu1").mkdir(parents=True)
        _, b3 = _make_dat("CODECCC", 103)
        (ext_dir / "emu1" / "online_user_id_data.dat").write_bytes(b3)
        fres = dat_vault.import_from_folder(ext_dir, target_bucket="inbox", recursive=True, move_files=True)
        self.assertEqual(fres["imported"], 1)
        self.assertFalse((ext_dir / "emu1" / "online_user_id_data.dat").exists())
        self.assertEqual(dat_vault.get_vault_stats()["inbox_total"], 1)

    def test_pull_from_adb(self) -> None:
        _, raw_dev = _make_dat("ADBUSER1", 888)
        mock_bridge = MagicMock()
        mock_bridge.list_devices.return_value = [MagicMock(serial="127.0.0.1:5555", state="device")]
        mock_bridge.has_auth_dat.return_value = True
        mock_bridge.pull_auth_dat.return_value = raw_dev

        res = dat_vault.pull_from_adb(target_bucket="accounts", bridge=mock_bridge)
        self.assertEqual(res["imported"], 1)
        self.assertEqual(res["devices"][0]["user_code"], "ADBUSER1")
        self.assertTrue((self.accounts_dir / "ADBUSER1.dat").is_file())

    def test_daily_manager_filters_unloginable_and_keeps_transient(self) -> None:
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        self.inbox_dir.mkdir(parents=True, exist_ok=True)

        a_good, _ = _make_dat("GOOD1", 1, auth_code="a1", coin=50)
        a_good.save(self.accounts_dir, "[50]-GOOD1.dat")
        a_good_dup, _ = _make_dat("GOOD1", 1, auth_code="a1", coin=10)
        a_good_dup.save(self.accounts_dir, "[10]-GOOD1.dat")

        for code, uid in [("BANNED1", 2), ("BADAUTH1", 3), ("MYSTERY1", 4), ("TEMP1", 5), ("DEFVER1", 6)]:
            acc, _ = _make_dat(code, uid, coin=100)
            acc.save(self.accounts_dir)

        (self.accounts_dir / "corrupt.dat").write_bytes(b"not json at all")

        def fake_login(self_client, account: PesDatAccount, **_kwargs):
            if account.user_code == "GOOD1":
                updated = PesDatAccount(
                    auth_code="refreshed-auth",
                    user_code="GOOD1",
                    user_id=1,
                    version=account.version,
                    coin=300,
                )
                return {
                    "account": updated,
                    "coins": 300,
                    "ad_coins": 50,
                    "gp": 5000,
                    "presents_claimed": 2,
                    "daily_done": True,
                }
            if account.user_code == "BANNED1":
                raise PesApiError("CMD_LOGIN", "ERR_BANNED")
            if account.user_code == "BADAUTH1":
                raise PesApiError("CMD_LOGIN", "ERR_INVALID_AUTH")
            if account.user_code == "MYSTERY1":
                raise PesApiError("CMD_LOGIN", "ERR_MYSTERY_REJECT")
            if account.user_code == "TEMP1":
                raise PesApiError("CMD_LOGIN", "ERR_TEMP_UNAVAILABLE")
            if account.user_code == "DEFVER1":
                raise PesApiError("CMD_LOGIN", "ERR_DEFCLIENTVER")
            raise AssertionError(f"Unexpected account {account.user_code}")

        mgr = DailyManager()
        with patch.object(PesHttpClient, "login_and_claim_daily", fake_login):
            mgr.start(DailyConfig(workers=4, use_proxy=True, filter_invalid=True, max_retries=3, timeout_sec=5))
            deadline = time.time() + 10
            while mgr.running and time.time() < deadline:
                time.sleep(0.05)

        snap = mgr.snapshot()
        self.assertFalse(snap["running"])
        self.assertEqual(snap["success_count"], 1)
        self.assertEqual(snap["filtered_count"], 4)  # BANNED1, BADAUTH1, MYSTERY1, corrupt.dat
        self.assertEqual(snap["network_fail_count"], 2)  # TEMP1, DEFVER1

        remaining = {a["user_code"]: a for a in dat_vault.list_vault_items("accounts")["items"]}
        self.assertEqual(set(remaining.keys()), {"GOOD1", "TEMP1", "DEFVER1"})
        self.assertEqual(remaining["GOOD1"]["coin"], 300)
        self.assertFalse((self.accounts_dir / "[50]-GOOD1.dat").exists())
        self.assertTrue((self.accounts_dir / "[300]-GOOD1.dat").is_file())

        failed_items = dat_vault.list_vault_items("failed")["items"]
        self.assertEqual(len(failed_items), 4)
        reasons = {it["user_code"] or it["original_name"]: it["reason_code"] for it in failed_items}
        self.assertEqual(reasons["BANNED1"], "ERR_BANNED")
        self.assertEqual(reasons["BADAUTH1"], "ERR_INVALID_AUTH")
        self.assertEqual(reasons["MYSTERY1"], "ERR_MYSTERY_REJECT")
        self.assertEqual(reasons["corrupt.dat"], "BAD_FILE")

        # Restore BANNED1 back to accounts/ and delete rest of failed
        rres = dat_vault.restore_failed_items(filenames=["[ERR_BANNED]-BANNED1.dat"], target_bucket="accounts")
        self.assertEqual(rres["restored"], 1)
        self.assertEqual(dat_vault.get_vault_stats()["accounts_total"], 4)
        dres = dat_vault.delete_vault_items("failed", delete_all=True)
        self.assertEqual(dres["deleted"], 3)

    def test_inbox_collect_to_accounts(self) -> None:
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        a_in, _ = _make_dat("INBOX1", 77, coin=0)
        a_in.save(self.inbox_dir, "online_user_id_data.dat")
        a_bad, _ = _make_dat("INBOXBAD", 88, coin=0)
        a_bad.save(self.inbox_dir, "bad.dat")

        def fake_login(_self, account: PesDatAccount, **_kwargs):
            if account.user_code == "INBOX1":
                return {
                    "account": PesDatAccount(auth_code="ok", user_code="INBOX1", user_id=77, coin=200),
                    "coins": 200,
                    "ad_coins": 0,
                    "gp": 1000,
                    "presents_claimed": 0,
                    "daily_done": False,
                }
            raise PesApiError("CMD_LOGIN", "ERR_DELETED")

        mgr = DailyManager()
        with patch.object(PesHttpClient, "login_and_claim_daily", fake_login):
            mgr.start(
                DailyConfig(
                    workers=2,
                    use_proxy=False,
                    claim_presents=False,
                    claim_ads=False,
                    play_daily=False,
                    source="inbox",
                    filter_invalid=True,
                )
            )
            while mgr.running:
                time.sleep(0.05)

        self.assertEqual(dat_vault.get_vault_stats()["inbox_total"], 0)
        self.assertEqual(dat_vault.get_vault_stats()["accounts_total"], 1)
        self.assertEqual(dat_vault.get_vault_stats()["failed_total"], 1)
        self.assertTrue((self.accounts_dir / "[200]-INBOX1.dat").is_file())
        self.assertTrue((self.failed_dir / "[ERR_DELETED]-INBOXBAD.dat").is_file())

    def test_fastapi_vault_and_state_endpoints(self) -> None:
        client = TestClient(server.app)

        r = client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("คลังสะสม .dat", r.text)
        self.assertIn("คัด ID เข้าไม่ได้", r.text)

        _, raw1 = _make_dat("API001", 901)
        _, raw2 = _make_dat("API002", 902)
        imp = client.post(
            "/api/vault/import",
            json={
                "items": [
                    {"filename": "[400]-API001.dat", "content_b64": base64.b64encode(raw1).decode("ascii")},
                    {"filename": "online_user_id_data.dat", "content_b64": base64.b64encode(raw2).decode("ascii")},
                    {"filename": "bad.dat", "text": "broken"},
                ],
                "target_bucket": "accounts",
            },
        )
        self.assertEqual(imp.status_code, 200)
        self.assertEqual(imp.json()["imported"], 2)
        self.assertEqual(imp.json()["invalid"], 1)

        st = client.get("/api/vault/stats").json()
        self.assertEqual(st["accounts_total"], 2)
        self.assertEqual(st["accounts_coins"], 400)
        self.assertEqual(st["failed_total"], 1)

        ds = client.get("/api/daily/state").json()
        self.assertEqual(ds["accounts_total"], 2)
        self.assertEqual(ds["failed_total"], 1)

        dl = client.get("/api/vault/download/accounts/[400]-API001.dat")
        self.assertEqual(dl.status_code, 200)
        self.assertIn(b"API001", dl.content)

        dl2 = client.get("/api/vault/download/accounts/API002.dat")
        self.assertEqual(dl2.status_code, 200)
        self.assertIn(b"API002", dl2.content)

        z = client.get("/api/vault/export-zip?bucket=accounts")
        self.assertEqual(z.status_code, 200)
        self.assertEqual(z.headers["content-type"], "application/zip")

        bad_path = client.post("/api/vault/delete", json={"bucket": "accounts", "filenames": ["../secret.dat"]})
        self.assertEqual(bad_path.status_code, 400)

    def test_cli_collect_and_check_login(self) -> None:
        ext_dir = self.base / "cli_src"
        ext_dir.mkdir(parents=True, exist_ok=True)
        _, raw_ok = _make_dat("CLIOK1", 501)
        _, raw_bad = _make_dat("CLIBAD1", 502)
        (ext_dir / "a.dat").write_bytes(raw_ok)
        (ext_dir / "b.dat").write_bytes(raw_bad)

        rc_collect = cli.main(["collect-dat", "--from-folder", str(ext_dir), "--target", "inbox"])
        self.assertEqual(rc_collect, 0)
        self.assertEqual(dat_vault.get_vault_stats()["inbox_total"], 2)

        def fake_login(_self, account: PesDatAccount, **_kwargs):
            if account.user_code == "CLIOK1":
                return {
                    "account": PesDatAccount(auth_code="new-cli", user_code="CLIOK1", user_id=501, coin=120),
                    "coins": 120,
                    "ad_coins": 0,
                    "gp": 500,
                    "presents_claimed": 0,
                    "daily_done": False,
                }
            raise PesApiError("CMD_LOGIN", "ERR_BANNED")

        with patch.object(PesHttpClient, "login_and_claim_daily", fake_login):
            rc_check = cli.main(["check-login", "--source", "inbox", "--no-proxy", "--login-only", "--workers", "2"])
        self.assertEqual(rc_check, 0)
        stats = dat_vault.get_vault_stats()
        self.assertEqual(stats["inbox_total"], 0)
        self.assertEqual(stats["accounts_total"], 1)
        self.assertEqual(stats["failed_total"], 1)

    def test_nested_subfolders_in_accounts_and_login_cleanup(self) -> None:
        # Simulate user dropping nested folders: accounts/xx/xx/... and accounts/xx/z/...
        (self.accounts_dir / "xx" / "xx").mkdir(parents=True)
        (self.accounts_dir / "xx" / "z").mkdir(parents=True)
        (self.accounts_dir / "z").mkdir(parents=True)

        _, raw_n1 = _make_dat("NEST1", 601)
        _, raw_n2 = _make_dat("NEST2", 602)
        _, raw_n3 = _make_dat("NESTBAD", 603)
        (self.accounts_dir / "xx" / "xx" / "online_user_id_data.dat").write_bytes(raw_n1)
        (self.accounts_dir / "xx" / "z" / "[150]-NEST2.dat").write_bytes(raw_n2)
        (self.accounts_dir / "z" / "online_user_id_data.dat").write_bytes(raw_n3)
        (self.accounts_dir / "xx" / "z" / "corrupt_nested.dat").write_bytes(b"bad-bytes")

        self.assertEqual(reroll_runner.count_accounts_dat(self.accounts_dir), 4)
        stats = dat_vault.get_vault_stats()
        self.assertEqual(stats["accounts_total"], 4)
        self.assertEqual(stats["accounts_coins"], 150)
        self.assertEqual(stats["accounts_corrupt"], 1)

        listed = dat_vault.list_vault_items("accounts")
        rel_names = {it["filename"] for it in listed["items"]}
        self.assertEqual(
            rel_names,
            {
                "xx/xx/online_user_id_data.dat",
                "xx/z/[150]-NEST2.dat",
                "z/online_user_id_data.dat",
                "xx/z/corrupt_nested.dat",
            },
        )

        # Nested ZIP export keeps unique relative paths without collisions
        zbytes, cnt = dat_vault.build_vault_zip("accounts")
        self.assertEqual(cnt, 4)
        with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
            self.assertEqual(set(zf.namelist()), rel_names)

        # FastAPI nested download supports both raw slash and %2F encoded slash
        client = TestClient(server.app)
        dl_raw = client.get("/api/vault/download/accounts/xx/xx/online_user_id_data.dat")
        self.assertEqual(dl_raw.status_code, 200)
        self.assertIn(b"NEST1", dl_raw.content)
        dl_enc = client.get("/api/vault/download/accounts/xx%2Fz%2F%5B150%5D-NEST2.dat")
        self.assertEqual(dl_enc.status_code, 200)
        self.assertIn(b"NEST2", dl_enc.content)
        bad_trav = client.get("/api/vault/download/accounts/..%2Fserver.py")
        self.assertEqual(bad_trav.status_code, 400)

        # DailyManager drills into nested subfolders, updates valid ones, quarantines bad/banned, prunes empty dirs
        def fake_login(_self, account: PesDatAccount, **_kwargs):
            if account.user_code in ("NEST1", "NEST2"):
                new_c = 250 if account.user_code == "NEST1" else 350
                return {
                    "account": PesDatAccount(auth_code="ok", user_code=account.user_code, user_id=account.user_id, coin=new_c),
                    "coins": new_c,
                    "ad_coins": 0,
                    "gp": 1000,
                    "presents_claimed": 0,
                    "daily_done": False,
                }
            raise PesApiError("CMD_LOGIN", "ERR_BANNED")

        mgr = DailyManager()
        with patch.object(PesHttpClient, "login_and_claim_daily", fake_login):
            mgr.start(DailyConfig(workers=2, use_proxy=False, claim_presents=False, claim_ads=False, play_daily=False))
            while mgr.running:
                time.sleep(0.05)

        snap = mgr.snapshot()
        self.assertEqual(snap["success_count"], 2)
        self.assertEqual(snap["filtered_count"], 2)
        self.assertTrue((self.accounts_dir / "[250]-NEST1.dat").is_file())
        self.assertTrue((self.accounts_dir / "[350]-NEST2.dat").is_file())
        self.assertFalse((self.accounts_dir / "xx").exists())
        self.assertFalse((self.accounts_dir / "z").exists())
        self.assertTrue((self.failed_dir / "[ERR_BANNED]-NESTBAD.dat").is_file())
        self.assertTrue((self.failed_dir / "[BAD_FILE]-corrupt_nested.dat").is_file())

    def test_fast_scan_pagination_cache_and_bg_import(self) -> None:
        # Simulate large-vault mode (> FAST_SCAN_THRESHOLD) and verify paginated hydration + caching + bg import
        src_bulk = self.base / "bulk_src"
        (src_bulk / "sub1").mkdir(parents=True)
        for i in range(12):
            acc, raw = _make_dat(f"BULK{i:03d}", 1000 + i)
            (src_bulk / "sub1" / f"[{i * 10}]-BULK{i:03d}.dat").write_bytes(raw)

        client = TestClient(server.app)
        bg = client.post(
            "/api/vault/import-folder-bg",
            json={"folder_path": str(src_bulk), "target_bucket": "accounts", "recursive": True, "move_files": False},
        )
        self.assertEqual(bg.status_code, 200)
        deadline = time.time() + 5
        while time.time() < deadline:
            job = client.get("/api/vault/import-job").json()
            if not job["running"]:
                break
            time.sleep(0.05)
        self.assertFalse(job["running"])
        self.assertEqual(job["imported"], 12)

        with patch.object(dat_vault, "FAST_SCAN_THRESHOLD", 5):
            dat_vault.invalidate_vault_cache()
            stats = dat_vault.get_vault_stats(refresh=True)
            self.assertEqual(stats["accounts_total"], 12)
            self.assertEqual(stats["accounts_coins"], sum(i * 10 for i in range(12)))
            self.assertEqual(stats["accounts_max_coin"], 110)
            self.assertTrue(stats["fast_mode"])

            # Only the 4 paginated items should be parsed/hydrated
            page1 = client.get("/api/vault/items?bucket=accounts&limit=4&offset=0").json()
            self.assertTrue(page1["fast_mode"])
            self.assertEqual(page1["filtered_total"], 12)
            self.assertEqual(len(page1["items"]), 4)
            self.assertEqual(page1["items"][0]["coin"], 110)
            self.assertEqual(page1["items"][0]["user_code"], "BULK011")

            page2 = client.get("/api/vault/items?bucket=accounts&limit=4&offset=4&min_coin=50").json()
            self.assertEqual(page2["filtered_total"], 7)  # 50..110
            self.assertEqual(len(page2["items"]), 3)

            zbytes, zcnt = dat_vault.build_vault_zip("accounts", min_coin=80)
            self.assertEqual(zcnt, 4)  # 80, 90, 100, 110

            counts = dat_vault.get_cached_bucket_counts(self.accounts_dir, self.failed_dir, self.inbox_dir, refresh=True)
            self.assertEqual(counts["accounts_total"], 12)

    def test_html_dom_refs_valid(self) -> None:
        import re
        import shutil
        import subprocess
        from collections import Counter

        html = (ROOT / "pes_api" / "web" / "index.html").read_text(encoding="utf-8")
        html_body = html.split("<script>")[0]
        raw_ids = re.findall(r'\bid="([^"]+)"', html_body)
        dups = {k: v for k, v in Counter(raw_ids).items() if v > 1}
        self.assertEqual(dups, {})
        ids = set(raw_ids)
        js = html.split("<script>")[1].split("</script>")[0]
        refs = set(re.findall(r"\$\('([^']+)'\)", js))
        self.assertEqual(sorted(refs - ids), [])

        top_decls = re.findall(r"^(?:let|const|function)\s+([A-Za-z_$][A-Za-z0-9_$]*)\b", js, re.M)
        dup_js = {k: v for k, v in Counter(top_decls).items() if v > 1}
        self.assertEqual(dup_js, {})

        node_bin = shutil.which("node")
        if node_bin:
            js_tmp = self.base / "check_index.js"
            js_tmp.write_text(js, encoding="utf-8")
            proc = subprocess.run([node_bin, "--check", str(js_tmp)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


class TestTeamAndPlayerDbFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.accounts_dir = self.base / "accounts"
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        self.gen_dir = self.base / "accounts_gen"
        self.inbox_dir = self.base / "accounts_inbox"
        self.gacha_hit_dir = self.base / "accounts_gacha_hit"
        self.gacha_norandom_dir = self.base / "accounts_gacha_norandom"
        self.tutorial_dir = self.base / "turtoral-dat"
        self.proxy_file = self.base / "proxy.txt"
        self.proxy_file.write_text("127.0.0.1:8081:u:p\n127.0.0.2:8082:u:p\n127.0.0.3:8083:u:p\n", encoding="utf-8")
        self.team_cache = self.base / "team_cache.json"
        self.player_cache = self.base / "player_cache.json"
        self.player_index = self.base / "player_index.json"

        self.patches = [
            patch.object(reroll_runner, "DEFAULT_PROXY_FILE", self.proxy_file),
            patch.object(reroll_runner, "DEFAULT_GEN_DIR", self.gen_dir),
            patch.object(dat_vault, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
            patch.object(dat_vault, "DEFAULT_GEN_DIR", self.gen_dir),
            patch.object(dat_vault, "DEFAULT_INBOX_DIR", self.inbox_dir),
            patch.object(dat_vault, "DEFAULT_GACHA_HIT_DIR", self.gacha_hit_dir),
            patch.object(dat_vault, "DEFAULT_GACHA_NORANDOM_DIR", self.gacha_norandom_dir),
            patch.object(dat_vault, "DEFAULT_TUTORIAL_DIR", self.tutorial_dir),
            patch.object(tutorial_runner, "DEFAULT_TUTORIAL_DIR", self.tutorial_dir),
            patch.object(tutorial_runner, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
            patch.object(tutorial_runner, "DEFAULT_GEN_DIR", self.gen_dir),
            patch.object(tutorial_runner, "DEFAULT_INBOX_DIR", self.inbox_dir),
            patch.object(team_checker, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
            patch.object(team_checker, "DEFAULT_GEN_DIR", self.gen_dir),
            patch.object(team_checker, "DEFAULT_INBOX_DIR", self.inbox_dir),
            patch.object(team_checker, "DEFAULT_GACHA_HIT_DIR", self.gacha_hit_dir),
            patch.object(team_checker, "DEFAULT_GACHA_NORANDOM_DIR", self.gacha_norandom_dir),
            patch.object(team_render, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
            patch.object(team_render, "DEFAULT_GEN_DIR", self.gen_dir),
            patch.object(team_render, "DEFAULT_INBOX_DIR", self.inbox_dir),
            patch.object(team_render, "DEFAULT_GACHA_HIT_DIR", self.gacha_hit_dir),
            patch.object(team_render, "DEFAULT_GACHA_NORANDOM_DIR", self.gacha_norandom_dir),
            patch.object(team_checker, "DEFAULT_TEAM_CACHE", self.team_cache),
            patch.object(team_checker, "_TEAM_MEM_CACHE", None),
            patch.object(team_checker, "_TEAM_DIRTY", False),
            patch.object(team_checker, "_TEAM_LAST_FLUSH", 0.0),
            patch.object(gacha_runner, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
            patch.object(gacha_runner, "DEFAULT_GEN_DIR", self.gen_dir),
            patch.object(gacha_runner, "DEFAULT_INBOX_DIR", self.inbox_dir),
            patch.object(gacha_runner, "DEFAULT_GACHA_HIT_DIR", self.gacha_hit_dir),
            patch.object(gacha_runner, "DEFAULT_GACHA_NORANDOM_DIR", self.gacha_norandom_dir),
            patch.object(gacha_runner, "DEFAULT_GACHA_LAST_RUN", self.base / "gacha_last_run.json"),
            patch.object(player_db, "DEFAULT_PLAYER_CACHE", self.player_cache),
            patch.object(player_db, "DEFAULT_PLAYER_INDEX", self.player_index),
            patch.object(player_db, "_MEM_CACHE", None),
            patch.object(player_db, "_INDEX_CACHE", {}),
            patch.object(player_db, "_NEG_CACHE", {}),
            patch.object(player_db, "_EFHUB_COOLDOWN_UNTIL", 0.0),
            patch.object(player_db, "_EFHUB_FAIL_STREAK", 0),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_player_db_no_backtracking_singleflight_and_circuit_breaker(self) -> None:
        import threading

        # 1. Adversarial huge HTML that previously triggered O(N^2) DOTALL regex backtracking must finish fast.
        adversarial = "<title>Just a moment - Test - Foo Bar</title>" + ("   " * 20000) + "---" + ("x " * 30000)
        ok_html = '<title>Lionel Messi — 105 OVR | eFootball Hub</title><div>{"playerType":7}</div>'

        calls: dict[int, int] = {}
        call_lock = threading.Lock()

        def fake_get(url: str, headers=None, timeout=5):
            pid = int(url.rstrip("/").split("/")[-1])
            with call_lock:
                calls[pid] = calls.get(pid, 0) + 1
            resp = MagicMock()
            if pid == 999:
                resp.status_code = 200
                resp.text = adversarial
            elif pid in (4031, 4032):
                resp.status_code = 403
                resp.text = "Forbidden"
            else:
                time.sleep(0.05)
                resp.status_code = 200
                resp.text = ok_html
            return resp

        with patch.object(player_db.requests, "get", side_effect=fake_get):
            t0 = time.perf_counter()
            res_adv = player_db.resolve_players([999], cache_path=self.player_cache)
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.5)
            self.assertEqual(res_adv[999]["ovr"], 0)
            self.assertEqual(res_adv[999]["name"], "Player #999")

            # 2. Concurrent threads requesting the same PIDs perform single-flight dedup (only 1 request per PID).
            results_list = []
            errs = []

            def _worker():
                try:
                    results_list.append(player_db.resolve_players([101, 102], cache_path=self.player_cache))
                except Exception as exc:
                    errs.append(exc)

            threads = [threading.Thread(target=_worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errs, [])
            self.assertEqual(len(results_list), 8)
            self.assertEqual(calls[101], 1)
            self.assertEqual(calls[102], 1)
            self.assertEqual(results_list[0][101]["name"], "Lionel Messi")
            self.assertEqual(results_list[0][101]["ovr"], 105)
            self.assertEqual(results_list[0][101]["card_type"], "BIG_TIME")
            self.assertTrue(self.player_cache.is_file())

            # 3. Repeated 403 opens circuit breaker so subsequent unknown PID does not hit HTTP.
            player_db.resolve_players([4031, 4032], cache_path=self.player_cache)
            calls_before = sum(calls.values())
            player_db.resolve_players([4033], cache_path=self.player_cache)
            self.assertEqual(sum(calls.values()), calls_before)

    def test_team_check_and_gacha_stop_on_permanent_error(self) -> None:
        acc_ok, _ = _make_dat("TEAMOK", 11, coin=250)
        acc_ok.save(self.accounts_dir, "[250]-TEAMOK.dat")
        acc_ban, _ = _make_dat("TEAMBAN", 12, coin=50)
        acc_ban.save(self.accounts_dir, "[50]-TEAMBAN.dat")

        team_calls: dict[str, int] = {}

        def fake_get_team(_self, account: PesDatAccount):
            team_calls[account.user_code] = team_calls.get(account.user_code, 0) + 1
            if account.user_code == "TEAMBAN":
                raise PesApiError("CMD_LOGIN", "ERR_BANNED")
            return {
                "user_code": "TEAMOK",
                "user_id": 11,
                "coins": 250,
                "gp": 9000,
                "total_players": 1,
                "special_count": 1,
                "players": [
                    {
                        "id": 89000000000001,
                        "name": "Zico",
                        "ovr": 102,
                        "stars": 5,
                        "rarity": 4,
                        "type": "EPIC",
                        "level": 1,
                        "level_limit": 30,
                        "uniform_number": 10,
                        "in_main_squad": True,
                        "is_lock": False,
                    }
                ],
            }

        mgr = TeamCheckManager()
        with (
            patch.object(ProtocolConfig, "load", return_value=MagicMock(is_ready=True)),
            patch.object(PesHttpClient, "get_team_players", fake_get_team),
        ):
            mgr.start(TeamScanConfig(card_types=["EPIC"], workers=2, use_proxy=True, timeout_sec=5))
            deadline = time.time() + 10
            while mgr.running and time.time() < deadline:
                time.sleep(0.05)

        snap = mgr.snapshot()
        self.assertFalse(snap["running"])
        self.assertEqual(snap["total_files"], 2)
        self.assertEqual(snap["scanned_count"], 2)
        self.assertEqual(snap["matched_count"], 1)
        self.assertEqual(snap["fail_count"], 1)
        # Banned account broke immediately after 1 attempt (not retried 6/8 times across proxies).
        self.assertEqual(team_calls["TEAMBAN"], 1)
        self.assertTrue(self.team_cache.is_file())
        cached = json.loads(self.team_cache.read_text(encoding="utf-8"))
        self.assertIn("TEAMOK", cached)

        # GachaManager respects min_coins filter via extract_coin_tag and skips TEAMBAN (< 100 coins).
        gacha_calls: list[str] = []

        def fake_spin(_self, account: PesDatAccount, **_kwargs):
            gacha_calls.append(account.user_code)
            raise PesApiError("CMD_LOGIN", "ERR_INVALID_AUTH")

        gmgr = GachaManager()
        with (
            patch.object(ProtocolConfig, "load", return_value=MagicMock(is_ready=True)),
            patch.object(PesHttpClient, "use_myclub_agent_multi", fake_spin),
        ):
            gmgr.start(GachaRunConfig(agent_id=999, source="accounts", min_coins=100, workers=2, use_proxy=True))
            deadline = time.time() + 10
            while gmgr.running and time.time() < deadline:
                time.sleep(0.05)

        gsnap = gmgr.snapshot()
        self.assertFalse(gsnap["running"])
        self.assertEqual(gsnap["total_accounts"], 1)
        self.assertEqual(gacha_calls, ["TEAMOK"])

    def test_gacha_last_codes_and_capture_match_source_filter(self) -> None:
        acc_hit, _ = _make_dat("GACHIT", 201, coin=100)
        acc_hit.save(self.accounts_dir, "[100]-GACHIT.dat")
        acc_miss, _ = _make_dat("GACMISS", 202, coin=100)
        acc_miss.save(self.accounts_dir, "[100]-GACMISS.dat")
        acc_other, _ = _make_dat("OTHERID", 203, coin=0)
        acc_other.save(self.accounts_dir, "[0]-OTHERID.dat")

        # Seed OTHERID into team_cache (not spun in gacha)
        team_checker._save_team_entry({
            "user_code": "OTHERID",
            "coins": 100,
            "gp": 5000,
            "total_players": 1,
            "special_count": 1,
            "players": [{"id": 777, "name": "Other Epic", "ovr": 100, "stars": 5, "type": "EPIC"}],
        }, flush_now=True)

        def fake_spin(_self, account: PesDatAccount, **_kwargs):
            if account.user_code == "GACHIT":
                pl = {"id": 888, "name": "Target Legend", "ovr": 103, "stars": 5, "type": "EPIC"}
            else:
                pl = {"id": 999, "name": "Normal Guy", "ovr": 75, "stars": 3, "type": "STANDARD"}
            return {
                "account": account,
                "user_code": account.user_code,
                "user_id": account.user_id,
                "coins": 0,
                "gp": 1000,
                "spins_done": 1,
                "stop_reason": "completed",
                "pulled_players": [pl],
                "total_players": 1,
                "special_count": 1 if pl["type"] == "EPIC" else 0,
                "players": [pl],
            }

        with (
            patch.object(ProtocolConfig, "load", return_value=MagicMock(is_ready=True)),
            patch.object(PesHttpClient, "use_myclub_agent_multi", fake_spin),
            patch.object(server, "gacha_manager", GachaManager()),
        ):
            server.gacha_manager.start(GachaRunConfig(
                agent_id=100,
                source="accounts",
                min_coins=50,
                workers=2,
                use_proxy=False,
                stop_player_ids=[888],
            ))
            deadline = time.time() + 10
            while server.gacha_manager.running and time.time() < deadline:
                time.sleep(0.05)

            last = server.gacha_manager.get_last_codes()
            self.assertEqual(set(last["spun_codes"]), {"GACHIT", "GACMISS"})
            self.assertEqual(last["hit_codes"], ["GACHIT"])

            client = TestClient(server.app)
            # Match only gacha_hit + target_ids=[888] -> must return GACHIT only (not OTHERID)
            r_hit = client.post("/api/team/match-cached", json={
                "source": "gacha_hit",
                "target_ids": [888],
                "match_mode": "any",
                "skip_empty": True,
            })
            self.assertEqual(r_hit.status_code, 200)
            d_hit = r_hit.json()
            self.assertEqual(d_hit["matched_codes"], ["GACHIT"])

            # Check only_uncached skips network calls for already-cached IDs
            scan_calls = []

            def fake_team(_self, account: PesDatAccount):
                scan_calls.append(account.user_code)
                raise AssertionError("Should not call network for already-cached IDs")

            tmgr = TeamCheckManager()
            with patch.object(PesHttpClient, "get_team_players", fake_team):
                tmgr.start(TeamScanConfig(card_types=["EPIC"], only_uncached=True, workers=2, use_proxy=False))
                deadline = time.time() + 10
                while tmgr.running and time.time() < deadline:
                    time.sleep(0.05)

            self.assertEqual(scan_calls, [])
            # GACHIT was separated into accounts_gacha_hit/, leaving OTHERID (EPIC) + GACMISS (NORMAL) in accounts/
            self.assertEqual(tmgr.snapshot()["matched_count"], 1)
            self.assertEqual(len(list(self.gacha_hit_dir.glob("*-GACHIT.dat"))), 1)
            with patch.object(team_render, "_download_card_image", return_value=None):
                r_bundle = client.get("/api/gacha/export-hit-bundle-zip")
                self.assertEqual(r_bundle.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(r_bundle.content), "r") as zf_b:
                    b_names = set(zf_b.namelist())
                    self.assertIn("hits.txt", b_names)
                    self.assertTrue(any(n.endswith("GACHIT/C0_Target Legend_GACHIT.png") or (n.endswith("GACHIT.png") and "/" in n) for n in b_names))
                    self.assertTrue(any(n.endswith("GACHIT.dat") and "/" in n for n in b_names))

    def test_sync_player_index_supports_columnar_and_list_payloads(self) -> None:
        columnar_payload = {
            "e": ["Lionel Messi", "Pele"],
            "n": [-1, -1, 0],
            "i": [89138556575063, 88040387119495, 89136409091415],
            "o": [107, 106, 106],
        }
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = columnar_payload

        with patch.object(player_db.requests, "get", return_value=resp):
            res = player_db.sync_player_index_from_server(path=self.player_index)
        self.assertEqual(res["total"], 3)
        saved = json.loads(self.player_index.read_text(encoding="utf-8"))
        self.assertEqual(saved["89138556575063"]["name"], "Lionel Messi")
        self.assertEqual(saved["89138556575063"]["card_type"], "BIG_TIME")
        self.assertEqual(saved["88040387119495"]["name"], "Pele")
        self.assertEqual(saved["88040387119495"]["card_type"], "EPIC")
        self.assertEqual(saved["89136409091415"]["name"], "Lionel Messi")
        self.assertEqual(saved["89136409091415"]["ovr"], 106)

    def test_catalog_sort_by_newest_pack_series(self) -> None:
        # Older Big Time (0x51110...) vs newest Epic (0x50143...) vs AI dummy Big Time (0x51fb1...)
        old_bt = 0x511100001000
        new_epic = 0x501430001001
        dummy_bt = 0x51FB1000E213
        self.player_index.write_text(
            json.dumps({
                str(old_bt): {"name": "Old Zico", "ovr": 102, "card_type": "BIG_TIME"},
                str(new_epic): {"name": "Wayne Rooney", "ovr": 105, "card_type": "EPIC"},
                str(dummy_bt): {"name": "AI Dummy", "ovr": 94, "card_type": "BIG_TIME"},
            }),
            encoding="utf-8",
        )
        # Seed Old Zico as owned in team_cache so old "owned" sort would put it first,
        # while "newest" sort must put Wayne Rooney / newest pack ahead of dummy and older packs.
        team_checker._save_team_entry({
            "user_code": "OWN1",
            "coins": 100,
            "gp": 1000,
            "total_players": 1,
            "special_count": 1,
            "players": [{"id": old_bt, "name": "Old Zico", "ovr": 102, "type": "BIG_TIME"}],
        }, flush_now=True)

        # Put new_epic in a newer series vs an older epic
        old_epic = 0x501100001002
        idx = json.loads(self.player_index.read_text(encoding="utf-8"))
        idx[str(old_epic)] = {"name": "Old Epic", "ovr": 106, "card_type": "EPIC"}
        self.player_index.write_text(json.dumps(idx), encoding="utf-8")

        with patch.object(player_db, "_INDEX_CACHE", None):
            res_new = team_checker.list_player_catalog(card_types="EPIC", sort_by="newest")
            self.assertEqual([it["name"] for it in res_new["items"]], ["Wayne Rooney", "Old Epic"])

            res_all = team_checker.list_player_catalog(sort_by="newest")
            self.assertEqual(res_all["items"][-1]["name"], "AI Dummy")

    def test_gacha_start_accepts_500_workers(self) -> None:
        acc, _ = _make_dat("W500", 301, coin=100)
        acc.save(self.accounts_dir, "[100]-W500.dat")
        client = TestClient(server.app)
        with (
            patch.object(ProtocolConfig, "load", return_value=MagicMock(is_ready=True)),
            patch.object(server, "gacha_manager", GachaManager()),
            patch.object(server.gacha_manager, "start") as mock_start,
        ):
            r = client.post("/api/gacha/start", json={
                "agent_id": 9981,
                "source": "accounts",
                "rounds": 0,
                "buy_type": "BUY_BY_TICKET",
                "workers": 500,
                "use_proxy": True,
                "stop_on_hit": False,
                "stop_player_ids": [1, 2, 3],
            })
            self.assertEqual(r.status_code, 200)
            mock_start.assert_called_once()
            self.assertEqual(mock_start.call_args[0][0].workers, 500)

    def test_gacha_insufficient_coin_skips_cleanly_and_saves_updated_dat(self) -> None:
        acc_skip, _ = _make_dat("SKIP01", 401, auth_code="old-auth", coin=100)
        old_path = Path(acc_skip.save(self.accounts_dir, "[100]-SKIP01.dat"))
        acc_spin, _ = _make_dat("SPIN02", 402, auth_code="old-auth2", coin=100)
        old_spin_path = Path(acc_spin.save(self.accounts_dir, "[100]-SPIN02.dat"))

        client = PesHttpClient()

        def fake_post(_path: str, payload: dict) -> dict:
            if payload["msgid"] == "CMD_LOGIN":
                uid = payload["user_id"]
                return {
                    "result": "NOERR",
                    "session_id": f"s-{uid}",
                    "auth_code": f"new-auth-{uid}",
                    "entry_info": {
                        "coin_info": {"coin": 0 if uid == 401 else 100},
                        "gp": 5000,
                        "gameplayer_list": [],
                        "squad_list": [],
                    },
                }
            if payload["msgid"] == "CMD_GET_MAINMENU_INFO":
                uid = payload["user_id"]
                return {
                    "result": "NOERR",
                    "coin_info": {"coin": 0 if uid == 401 else 100},
                    "gp": 5000,
                }
            if payload["msgid"] == "CMD_USE_MYCLUB_AGENT":
                if payload["user_id"] == 401:
                    return {"result": "ERR_INSUFFICIENT_COIN"}
                return {
                    "result": "NOERR",
                    "coin_info": {"coin": 0},
                    "gp": 5000,
                    "gameplayer_list": [{"gameplayer": {"gameplayer_id": {"id": 89138556575063, "serial": 1}, "default_rarity": 4}}],
                }
            raise AssertionError(f"Unexpected call: {payload['msgid']}")

        with patch.object(client, "_post_gate", side_effect=fake_post):
            res_skip = client.use_myclub_agent_multi(acc_skip, agent_id=9981, rounds=1, buy_type="BUY_BY_TICKET")
        self.assertEqual(res_skip["spins_done"], 0)
        self.assertEqual(res_skip["stop_reason"], "ERR_INSUFFICIENT_COIN")
        self.assertEqual(res_skip["account"].auth_code, "new-auth-401")

        # Run full GachaManager and verify stale [100] files are replaced cleanly by [0] files and skip_count == 1
        gmgr = GachaManager()
        with (
            patch.object(ProtocolConfig, "load", return_value=MagicMock(is_ready=True)),
            patch.object(PesHttpClient, "_post_gate", side_effect=fake_post),
        ):
            gmgr.start(GachaRunConfig(agent_id=9981, source="accounts", rounds=1, buy_type="BUY_BY_TICKET", workers=2, use_proxy=False))
            deadline = time.time() + 10
            while gmgr.running and time.time() < deadline:
                time.sleep(0.05)

        snap = gmgr.snapshot()
        self.assertEqual(snap["fail_count"], 0)
        self.assertEqual(snap["skip_count"], 1)
        self.assertEqual(snap["norandom_count"], 1)
        self.assertEqual(snap["norandom_codes"], ["SKIP01"])
        self.assertEqual(snap["spins_total"], 1)
        self.assertEqual(snap["spun_codes"], ["SPIN02"])
        self.assertEqual(snap["hit_codes"], ["SPIN02"])
        self.assertFalse(old_path.exists())
        self.assertFalse(old_spin_path.exists())
        # SKIP01 (0 spins) moved to accounts_gacha_norandom/[0]-SKIP01.dat
        self.assertTrue((self.gacha_norandom_dir / "[0]-SKIP01.dat").is_file())
        # SPIN02 (HIT) moved to accounts_gacha_hit/[0]-...-SPIN02.dat + hits.txt
        hit_files = list(self.gacha_hit_dir.glob("*-SPIN02.dat"))
        self.assertEqual(len(hit_files), 1)
        self.assertTrue((self.gacha_hit_dir / "hits.txt").is_file())
        hits_txt = (self.gacha_hit_dir / "hits.txt").read_text(encoding="utf-8")
        self.assertIn("SPIN02", hits_txt)

        # Verify norandom ZIP & HIT ZIP exports
        with zipfile.ZipFile(io.BytesIO(gmgr.export_norandom_zip_bytes()), "r") as zf_nr:
            self.assertEqual(zf_nr.namelist(), ["[0]-SKIP01.dat"])
        with zipfile.ZipFile(io.BytesIO(gmgr.export_hit_zip_bytes()), "r") as zf_hit:
            self.assertIn("hits.txt", zf_hit.namelist())
            self.assertTrue(any(n.endswith("-SPIN02.dat") for n in zf_hit.namelist()))

    def test_gacha_saved_config_lifecycle(self) -> None:
        cfg_file = self.base / "gacha_config.json"
        with patch.object(gacha_runner, "DEFAULT_GACHA_CONFIG", cfg_file):
            client = TestClient(server.app)

            r_empty = client.get("/api/gacha/config")
            self.assertEqual(r_empty.status_code, 200)
            self.assertEqual(r_empty.json(), {"saved": False, "config": None})

            payload = {
                "agent_id": 1483,
                "agent_title": "World Classic All-Stars",
                "source": "inbox",
                "rounds": 3,
                "count_per_round": 10,
                "buy_type": "BUY_BY_COIN",
                "min_coins": 500,
                "max_accounts": 50,
                "workers": 16,
                "stop_on_hit": False,
                "use_proxy": True,
                "target_cards": [
                    {"id": 88045755960768, "name": "Test Legend", "ovr": 102, "card_type": "BIG_TIME"},
                ],
            }
            r_save = client.post("/api/gacha/config", json=payload)
            self.assertEqual(r_save.status_code, 200)
            saved_body = r_save.json()
            self.assertTrue(saved_body["saved"])
            self.assertEqual(saved_body["config"]["agent_id"], 1483)
            self.assertEqual(saved_body["config"]["count_per_round"], 10)
            self.assertEqual(saved_body["config"]["workers"], 16)
            self.assertFalse(saved_body["config"]["stop_on_hit"])
            self.assertEqual(len(saved_body["config"]["target_cards"]), 1)
            self.assertTrue(cfg_file.is_file())

            r_get = client.get("/api/gacha/config")
            self.assertEqual(r_get.status_code, 200)
            self.assertTrue(r_get.json()["saved"])
            self.assertEqual(r_get.json()["config"]["agent_title"], "World Classic All-Stars")
            self.assertEqual(r_get.json()["config"]["min_coins"], 500)

            r_del = client.delete("/api/gacha/config")
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(r_del.json(), {"saved": False, "config": None})
            self.assertFalse(cfg_file.is_file())

            r_after = client.get("/api/gacha/config")
            self.assertEqual(r_after.status_code, 200)
            self.assertEqual(r_after.json(), {"saved": False, "config": None})

    def test_reroll_saves_to_accounts_gen_and_capture_bundle_job(self) -> None:
        # 1) RerollManager must save created IDs into accounts_gen/ (not accounts/)
        acc_gen = PesDatAccount(auth_code="gen-auth-1", user_code="GEN001", user_id=701, coin=150)
        rmgr = RerollManager()
        with (
            patch.object(ProtocolConfig, "load", return_value=MagicMock(is_ready=True)),
            patch.object(PesHttpClient, "create_id", return_value=acc_gen),
        ):
            rmgr.start(RerollConfig(target_count=1, workers=1, use_proxy=False))
            deadline = time.time() + 10
            while rmgr.running and time.time() < deadline:
                time.sleep(0.05)

        self.assertEqual(rmgr.snapshot()["success_count"], 1)
        self.assertTrue((self.gen_dir / "[150]-GEN001.dat").is_file())
        self.assertFalse((self.accounts_dir / "[150]-GEN001.dat").exists())
        self.assertEqual(dat_vault.resolve_vault_dir("gen"), self.gen_dir)

        # 2) CaptureBatchManager bundle_zip produces paired .dat + .png + hits.txt without hanging
        team_checker._save_team_entry({
            "user_code": "GEN001",
            "coins": 150,
            "gp": 20000,
            "total_players": 1,
            "special_count": 1,
            "players": [{"id": 89138556575063, "name": "Lionel Messi", "ovr": 107, "stars": 5, "type": "BIG_TIME"}],
        }, flush_now=True)

        with (
            patch.object(team_render, "_download_card_image", return_value=None),
            patch.object(server, "capture_batch_manager", team_render.CaptureBatchManager()),
        ):
            client = TestClient(server.app)
            r_start = client.post("/api/team/capture-job/start", json={
                "user_codes": ["GEN001"],
                "card_types": ["BIG_TIME"],
                "mode": "bundle_zip",
            })
            self.assertEqual(r_start.status_code, 200)
            deadline = time.time() + 10
            st = {}
            while time.time() < deadline:
                st = client.get("/api/team/capture-job/state").json()
                if not st["running"]:
                    break
                time.sleep(0.05)
            self.assertFalse(st["running"])
            self.assertTrue(st["download_ready"])
            self.assertEqual(st["error"], "")

            r_dl = client.get("/api/team/capture-job/download")
            self.assertEqual(r_dl.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(r_dl.content), "r") as zf:
                names = set(zf.namelist())
                self.assertIn("hits.txt", names)
                self.assertIn("C150_Lionel Messi_GEN001/C150_Lionel Messi_GEN001.png", names)
                self.assertIn("C150_Lionel Messi_GEN001/C150_Lionel Messi_GEN001.dat", names)
                self.assertIn("GEN001", zf.read("C150_Lionel Messi_GEN001/C150_Lionel Messi_GEN001.dat").decode("utf-8"))

    def test_decode_uploaded_zip_bom_and_vault_gen_import(self) -> None:
        _, b_bom = _make_dat("ZIPBOM1", 801, coin=200)
        raw_bom = b"\xef\xbb\xbf" + b_bom + b"\x00\x00"
        _, b_z2 = _make_dat("ZIPOK2", 802, coin=300)

        zbuf = io.BytesIO()
        with zipfile.ZipFile(zbuf, "w") as zf:
            zf.writestr("sub/a.dat", raw_bom)
            zf.writestr("__MACOSX/._a.dat", b"junk")
            zf.writestr("sub/b.dat", b_z2)
        b64_zip = base64.b64encode(zbuf.getvalue()).decode("ascii")

        accs = gacha_runner.decode_uploaded_accounts([{"filename": "pack.zip", "content_b64": b64_zip}])
        self.assertEqual([a.user_code for a in accs], ["ZIPBOM1", "ZIPOK2"])
        self.assertEqual(accs[0].coin, None)  # filename inside zip was a.dat without [tag]

        imp = dat_vault.import_dat_items([("one.dat", raw_bom)], target_bucket="gen")
        self.assertEqual(imp["imported"], 1)
        self.assertTrue((self.gen_dir / "ZIPBOM1.dat").is_file())

    def test_capture_and_hit_from_selected_folder(self) -> None:
        # Put one ID in accounts/ and a separate ID in a custom folder (both cached in team_cache)
        acc_main, _ = _make_dat("MAINID1", 901, coin=100)
        acc_main.save(self.accounts_dir, "[100]-MAINID1.dat")

        custom_dir = self.base / "custom_box_ids"
        custom_dir.mkdir(parents=True, exist_ok=True)
        acc_cust, _ = _make_dat("CUSTID9", 902, coin=300)
        acc_cust.save(custom_dir, "[300]-CUSTID9.dat")
        # Also test bot-decorated filenames like [320]-Pele+ASCV610367086.dat and ASCV610367087+[200].dat
        acc_bot1, _ = _make_dat("ASCV610367086", 903, coin=320)
        acc_bot1.save(custom_dir, "[320]-Pele+ASCV610367086.dat")
        acc_bot2, _ = _make_dat("ASCV610367087", 904, coin=200)
        acc_bot2.save(custom_dir, "ASCV610367087+[200].dat")
        team_checker._save_team_entry({
            "user_code": "ASCV610367086",
            "coins": 320,
            "gp": 1000,
            "total_players": 1,
            "special_count": 1,
            "players": [{"id": 88040387119495, "name": "Pele", "ovr": 106, "stars": 5, "type": "EPIC"}],
        }, flush_now=True)
        team_checker._save_team_entry({
            "user_code": "ASCV610367087",
            "coins": 200,
            "gp": 1000,
            "total_players": 1,
            "special_count": 1,
            "players": [{"id": 89138556575063, "name": "Lionel Messi", "ovr": 107, "stars": 5, "type": "BIG_TIME"}],
        }, flush_now=True)

        team_checker._save_team_entry({
            "user_code": "MAINID1",
            "coins": 100,
            "gp": 1000,
            "total_players": 1,
            "special_count": 1,
            "players": [{"id": 89138556575063, "name": "Lionel Messi", "ovr": 107, "stars": 5, "type": "BIG_TIME"}],
        }, flush_now=True)

        # Scan uncached custom folder via TeamCheckManager
        def fake_team(_self, account: PesDatAccount):
            return {
                "user_code": account.user_code,
                "user_id": account.user_id,
                "coins": 300,
                "gp": 2000,
                "total_players": 1,
                "special_count": 1,
                "players": [{"id": 88040387119495, "name": "Pele", "ovr": 106, "stars": 5, "type": "EPIC"}],
            }

        tmgr = TeamCheckManager()
        with (
            patch.object(ProtocolConfig, "load", return_value=MagicMock(is_ready=True)),
            patch.object(PesHttpClient, "get_team_players", fake_team),
        ):
            tmgr.start(TeamScanConfig(
                card_types=["BIG_TIME", "EPIC"],
                source="folder_custom",
                folder_path=str(custom_dir),
                only_uncached=True,
                workers=1,
                use_proxy=False,
            ))
            deadline = time.time() + 10
            while tmgr.running and time.time() < deadline:
                time.sleep(0.05)

        self.assertEqual(tmgr.snapshot()["total_files"], 3)
        self.assertEqual(tmgr.snapshot()["matched_count"], 3)
        self.assertEqual(set(tmgr.snapshot()["matched_codes"]), {"CUSTID9", "ASCV610367086", "ASCV610367087"})

        client = TestClient(server.app)
        # Match cached filtered to folder_custom -> returns CUSTID9 + ASCV610367086 + ASCV610367087 (not MAINID1)
        r_m = client.post("/api/team/match-cached", json={
            "source": "folder_custom",
            "folder_path": str(custom_dir),
            "card_types": ["BIG_TIME", "EPIC"],
            "skip_empty": True,
        })
        self.assertEqual(r_m.status_code, 200)
        dm = r_m.json()
        self.assertEqual(set(dm["matched_codes"]), {"CUSTID9", "ASCV610367086", "ASCV610367087"})
        self.assertEqual(dm["folder_files_total"], 3)
        self.assertEqual(dm["cached_in_source"], 3)

        # Export .dat ZIP directly from custom folder
        r_zip = client.post("/api/team/export-hit-zip", json={
            "user_codes": ["CUSTID9"],
            "source": "folder_custom",
            "folder_path": str(custom_dir),
        })
        self.assertEqual(r_zip.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
            self.assertEqual(zf.namelist(), ["[300]-CUSTID9.dat"])

        # Export bundle (.dat + .png per-ID folder) from custom folder
        with (
            patch.object(team_render, "_download_card_image", return_value=None),
            patch.object(server, "capture_batch_manager", team_render.CaptureBatchManager()),
        ):
            r_s = client.post("/api/team/capture-job/start", json={
                "user_codes": ["CUSTID9"],
                "card_types": ["EPIC"],
                "mode": "bundle_zip",
                "source": "folder_custom",
                "folder_path": str(custom_dir),
            })
            self.assertEqual(r_s.status_code, 200)
            deadline = time.time() + 10
            st = {}
            while time.time() < deadline:
                st = client.get("/api/team/capture-job/state").json()
                if not st["running"]:
                    break
                time.sleep(0.05)
            self.assertTrue(st["download_ready"])
            r_dl = client.get("/api/team/capture-job/download")
            with zipfile.ZipFile(io.BytesIO(r_dl.content), "r") as zf_b:
                bnames = set(zf_b.namelist())
                self.assertIn("C300_Pele_CUSTID9/C300_Pele_CUSTID9.dat", bnames)
                self.assertIn("C300_Pele_CUSTID9/C300_Pele_CUSTID9.png", bnames)

        # Verify /api/pick-folder handles Thai / non-ASCII folder paths without cp1252 UnicodeEncodeError
        fake_proc = MagicMock(returncode=0, stdout="C:\\Users\\leoku\\Desktop\\โฟลเดอร์ไอดี", stderr="")
        with patch.object(server.subprocess, "run", return_value=fake_proc) as mock_run:
            r_pick = client.post("/api/pick-folder")
            self.assertEqual(r_pick.status_code, 200)
            self.assertEqual(r_pick.json(), {"path": "C:\\Users\\leoku\\Desktop\\โฟลเดอร์ไอดี", "cancelled": False})
            self.assertEqual(mock_run.call_args.kwargs.get("encoding"), "utf-8")

        # Verify missing card images are negative-cached so batch render doesn't re-hit HTTP 7,000+ times
        miss_pid = 999888777666
        cache_dir = self.base / "card_cache_miss_test"
        resp_404 = MagicMock(status_code=404, content=b"")
        fake_sess = MagicMock()
        fake_sess.get.return_value = resp_404
        with (
            patch.object(team_render, "_IMG_MEM_CACHE", {}),
            patch.object(team_render, "_IMG_MISS_CACHE", {}),
            patch.object(team_render, "_CARD_RESIZED_CACHE", {}),
            patch.object(team_render, "_get_http_session", return_value=fake_sess),
        ):
            self.assertIsNone(team_render._download_card_image(miss_pid, cache_dir=cache_dir))
            self.assertIsNone(team_render._get_resized_card(miss_pid, 185))
            self.assertIsNone(team_render._download_card_image(miss_pid, cache_dir=cache_dir))
            self.assertEqual(fake_sess.get.call_count, 1)

    def test_tutorial_skip_flow_uploaded_and_folder_to_turtoral_dat(self) -> None:
        raw_dir = self.base / "raw_tut_ids"
        raw_dir.mkdir(parents=True, exist_ok=True)
        acc_new, b_new = _make_dat("TUTNEW1", 1001, auth_code="a-new")
        acc_new.save(raw_dir, "TUTNEW1.dat")
        acc_done, b_done = _make_dat("TUTOLD2", 1002, auth_code="a-old")
        acc_up, b_up = _make_dat("TUTUP03", 1003, auth_code="a-up")

        entry_calls: list[int] = []

        def fake_post(_self, _path: str, payload: dict) -> dict:
            msg = payload["msgid"]
            uid = int(payload.get("user_id") or 0)
            if msg == "CMD_LOGIN":
                is_done = uid == 1002
                return {
                    "result": "NOERR",
                    "session_id": f"s-{uid}",
                    "auth_code": f"refreshed-{uid}",
                    "entry_info": {
                        "is_exist_creative_team": "YES" if is_done else "NO",
                        "squad_list": [{"squad_id": 1}] if is_done else [],
                    },
                }
            if msg == "CMD_GET_MAINMENU_INFO":
                is_done = uid == 1002 or uid in entry_calls
                return {
                    "result": "NOERR",
                    "is_already_myclub_entry": "YES" if is_done else "NO",
                    "coin_info": {"coin": 150 if uid == 1001 else 50},
                    "gp": 20000,
                }
            if msg == "CMD_SET_MYCLUB_ENTRY_INFO":
                entry_calls.append(uid)
                return {"result": "NOERR", "entry_info": {"is_exist_creative_team": "YES", "squad_list": [{"squad_id": 1}]}}
            raise AssertionError(f"Unexpected command: {msg}")

        with (
            patch.object(ProtocolConfig, "load", return_value=MagicMock(is_ready=True)),
            patch.object(PesHttpClient, "_post_gate", fake_post),
            patch.object(server, "tutorial_manager", TutorialSkipManager()),
        ):
            client = TestClient(server.app)

            # 1) Folder mode with move_from_source=True -> TUTNEW1 moved from raw_dir to turtoral-dat/
            r1 = client.post("/api/tutorial/start", json={
                "source": "custom",
                "folder_path": str(raw_dir),
                "workers": 2,
                "use_proxy": False,
                "move_from_source": True,
            })
            self.assertEqual(r1.status_code, 200)
            deadline = time.time() + 10
            st1 = {}
            while time.time() < deadline:
                st1 = client.get("/api/tutorial/state").json()
                if not st1["running"]:
                    break
                time.sleep(0.05)
            self.assertFalse(st1["running"])
            self.assertEqual(st1["skipped_count"], 1)
            self.assertEqual(st1["already_done_count"], 0)
            self.assertFalse((raw_dir / "TUTNEW1.dat").exists())
            self.assertTrue((self.tutorial_dir / "[150]-TUTNEW1.dat").is_file())

            # 2) Uploaded mode (.dat drop) with 1 fresh + 1 already-done account
            r2 = client.post("/api/tutorial/start", json={
                "source": "uploaded",
                "workers": 2,
                "use_proxy": False,
                "uploaded_items": [
                    {"filename": "TUTOLD2.dat", "content_b64": base64.b64encode(b_done).decode("ascii")},
                    {"filename": "TUTUP03.dat", "content_b64": base64.b64encode(b_up).decode("ascii")},
                ],
            })
            self.assertEqual(r2.status_code, 200)
            deadline = time.time() + 10
            st2 = {}
            while time.time() < deadline:
                st2 = client.get("/api/tutorial/state").json()
                if not st2["running"]:
                    break
                time.sleep(0.05)
            self.assertEqual(st2["skipped_count"], 1)
            self.assertEqual(st2["already_done_count"], 1)
            self.assertEqual(st2["fail_count"], 0)
            self.assertEqual(set(entry_calls), {1001, 1003})
            self.assertTrue((self.tutorial_dir / "[50]-TUTOLD2.dat").is_file())
            self.assertTrue((self.tutorial_dir / "[50]-TUTUP03.dat").is_file())
            self.assertEqual(dat_vault.resolve_vault_dir("tutorial"), self.tutorial_dir)

            # 3) Export ZIP from tutorial endpoint
            r_zip = client.get("/api/tutorial/export-zip")
            self.assertEqual(r_zip.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
                self.assertEqual(set(zf.namelist()), {"[50]-TUTOLD2.dat", "[50]-TUTUP03.dat"})


if __name__ == "__main__":
    unittest.main()
