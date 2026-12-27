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
from pes_api.client.pes_http import PesApiError, PesHttpClient, classify_konami_result
from pes_api.flows import dat_vault, reroll_runner
from pes_api.flows.reroll_runner import DailyConfig, DailyManager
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
        self.failed_dir = self.base / "accounts_failed"
        self.inbox_dir = self.base / "accounts_inbox"
        self.pes_input_dir = self.base / "pes_input"
        self.proxy_file = self.base / "proxy.txt"
        self.proxy_file.write_text("127.0.0.1:8080:u:p\n127.0.0.2:8080:u:p\n", encoding="utf-8")

        self.patches = [
            patch.object(dat_vault, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
            patch.object(dat_vault, "DEFAULT_FAILED_DIR", self.failed_dir),
            patch.object(dat_vault, "DEFAULT_INBOX_DIR", self.inbox_dir),
            patch.object(dat_vault, "DEFAULT_PES_INPUT_DIR", self.pes_input_dir),
            patch.object(reroll_runner, "DEFAULT_OUTPUT_DIR", self.accounts_dir),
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
        html = (ROOT / "pes_api" / "web" / "index.html").read_text(encoding="utf-8")
        ids = set(re.findall(r'id="([^"]+)"', html))
        js = html.split("<script>")[1].split("</script>")[0]
        refs = set(re.findall(r"\$\('([^']+)'\)", js))
        self.assertEqual(sorted(refs - ids), [])


if __name__ == "__main__":
    unittest.main()
