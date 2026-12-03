import json
import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tracker.adapters import Bilibili, Douyin, Weibo, Xiaohongshu, verify_credentials
from tracker.adapters.base import AuthCheckResult, PlatformAdapter, Unavailable, parse_work_url
from tracker.adapters.public_boards import fetch_public_boards
from tracker.vault import BrowserLogin, Vault, VaultError


class TrackerVaultTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "secrets.json"
        self.vault = Vault(self.path)

    def test_env_fallback_local_precedence_masking_and_clear(self):
        with patch.dict(os.environ, {"RADAR_TIKHUB_TOKEN": "env-private-token", "RADAR_WEIBO_APP_ID": "env-app-id"}):
            self.assertEqual(self.vault.credentials("tikhub"), {"token": "env-private-token"})
            self.assertEqual(self.vault.status("tikhub")["source"], "environment")
            raw = self.vault.save("tikhub", {"token": "saved-private-token"})
            self.assertEqual(raw["masked_preview"], "token=***")
            self.assertEqual(self.vault.credentials("tikhub")["token"], "saved-private-token")
            self.assertEqual(self.vault.credentials("微博")["app_id"], "env-app-id")
            self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["tikhub"]["token"], "saved-private-token")
            self.assertNotIn("private-token", json.dumps(self.vault.status()))
            self.vault.save("tikhub", {"token": ""})
            self.assertFalse(self.vault.status("tikhub")["configured"])
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])

    def test_invalid_input_and_corrupt_file_errors_do_not_echo_values(self):
        with self.assertRaises(VaultError) as raised:
            self.vault.save("B站", {"cookie": "sensitive\r\nHeader"})
        self.assertNotIn("sensitive", str(raised.exception))
        self.assertFalse(self.path.exists())
        self.path.write_text("secret content", encoding="utf-8")
        with self.assertRaises(VaultError) as raised:
            self.vault.status()
        self.assertNotIn("secret", str(raised.exception))

    def test_redaction_and_verification_is_invalidated_on_update(self):
        self.vault.save("B站", {"cookie": "SESSDATA=secret-value; token=another=secret"})
        before = self.vault.credentials("B站")
        result = self.vault.verified("B站", before, AuthCheckResult(True, "cookie"))
        self.assertTrue(result["verified_ok"])
        redact = self.vault.redactor()
        self.assertEqual(redact("secret-value and another%3Dsecret"), "*** and ***")
        self.vault.save("B站", {"cookie": "SESSDATA=changed-value"})
        self.assertIsNone(self.vault.verified("B站", before, AuthCheckResult(True, "cookie"))["verified_ok"])

    def test_chrome_edge_import_filters_domain_and_handles_dpapi(self):
        valid = SimpleNamespace(domain=".bilibili.com", name="SESSDATA", value="session-private", is_expired=lambda: False)
        other = SimpleNamespace(domain=".fakebilibili.com", name="bad", value="ignored", is_expired=lambda: False)
        stale = SimpleNamespace(domain=".bilibili.com", name="stale", value="ignored", is_expired=lambda: True)
        with patch("browser_cookie3.chrome", return_value=[valid, other, stale]) as chrome:
            status = self.vault.import_browser("B站", "chrome")
            chrome.assert_called_once_with(domain_name="bilibili.com")
        self.assertEqual(status["source"], "chrome")
        self.assertEqual(self.vault.credentials("B站")["cookie"], "SESSDATA=session-private")
        self.assertNotIn("session-private", json.dumps(status))
        with patch("browser_cookie3.edge", side_effect=RuntimeError("DPAPI secret message")):
            with self.assertRaisesRegex(VaultError, "扫码登录") as raised:
                self.vault.import_browser("B站", "edge")
        self.assertNotIn("secret", str(raised.exception))

    def test_browser_login_uses_persistent_profile_and_syncs_cookie(self):
        page = Mock()
        page.is_closed.return_value = False
        page.wait_for_timeout.side_effect = lambda ms: time.sleep(.01)
        context = Mock()
        context.pages = [page]
        context.cookies.return_value = [{"domain": ".bilibili.com", "name": "SESSDATA",
                                         "value": "browser-session-private", "expires": -1}]
        manager = BrowserLogin(self.vault)
        self.addCleanup(manager.close)

        @contextmanager
        def browser(profile, *, headless):
            self.assertEqual(profile, self.path.parent / "browser_profiles" / "bilibili")
            self.assertFalse(headless)
            yield context

        def wait_for(state):
            for _ in range(100):
                result = manager.manage("B站", "status")
                if result["state"] == state:
                    return result
                time.sleep(.01)
            self.fail(f"Browser did not reach {state}")

        with patch("tracker.vault.browser_context", browser), patch("tracker.adapters.verify_credentials",
                return_value=AuthCheckResult(True, "cookie")):
            manager.manage("B站", "open")
            wait_for("ready")
            manager.manage("B站", "sync")
            self.assertNotIn("browser-session-private", json.dumps(wait_for("saved")))
        self.assertEqual(self.vault.status("B站")["source"], "playwright")
        self.assertTrue(self.vault.status("B站")["verified_ok"])
        self.assertEqual(self.vault.credentials("B站")["cookie"], "SESSDATA=browser-session-private")

    def test_tikhub_verification_filters_provider_detail(self):
        self.vault.save("tikhub", {"token": "token-private"})
        with patch("tracker.adapters.TikHub.http", return_value={"code": 200, "api_key_data": {"key": "token-private"}}):
            result = verify_credentials("tikhub", self.vault, None)
        self.assertEqual(result, AuthCheckResult(True, "tikhub"))
        with patch("tracker.adapters.TikHub.http", side_effect=RuntimeError("token-private")):
            result = verify_credentials("tikhub", self.vault, None)
        self.assertEqual(result, AuthCheckResult(False, "invalid"))

    def test_adapter_fallback_order_and_safe_diagnostics(self):
        events = []

        class Demo(PlatformAdapter):
            platform = "微博"
            uses_open_api = True

            def discover(self, topic, channel):
                events.append(channel)
                if channel == "cookie":
                    raise ValueError("private input should not be copied")
                if channel == "open_api":
                    raise Unavailable("应用未获许可", blocked=True)
                if channel == "tikhub":
                    return []
                return ["public work"]

        self.vault.save("微博", {"cookie": "local", "app_id": "id", "app_secret": "secret"})
        self.vault.save("tikhub", {"token": "key"})
        with Demo(self.vault, None) as adapter:
            run = adapter.collect("discover", {})
            self.assertEqual(events, ["cookie", "open_api", "tikhub", "public"])
            self.assertEqual((run.ok, run.adapter, run.items), (True, "public", ["public work"]))
            self.assertNotIn("private input", str(run.notes))
            events.clear()
            adapter.collect("discover", {})
            self.assertEqual(events, ["cookie", "tikhub", "public"])

    def test_link_parser_rejects_external_hosts_and_drops_share_tokens(self):
        work = parse_work_url("分享 https://www.xiaohongshu.com/explore/697c0eee000000000a03c308?xsec_token=private-token")
        self.assertEqual(work.locator, "private-token")
        self.assertNotIn("private-token", work.url)
        with patch("tracker.adapters.base.requests.get") as request:
            for url in ("https://example.org/a", "https://b23.tv@127.0.0.1/b",
                        "https://www.bilibili.com.example.org/video/BV1Ab411c7ZZ"):
                with self.assertRaises(ValueError):
                    parse_work_url(url)
            request.assert_not_called()

    def test_platform_normalizers_preserve_available_counters(self):
        fixtures = (
            (Bilibili, {"bvid": "BV1Ab411c7ZZ", "title": "AI", "stat": {"view": 80, "reply": 0,
                       "favorite": 3, "danmaku": 10, "share": 5}}, (80, 0, 5, 3, 10)),
            (Weibo, {"id": 123, "text": "<b>AI</b>", "user": {"id": 7}, "comments_count": 1,
                     "reposts_count": 3}, (None, 1, 3, None, None)),
            (Douyin, {"aweme_id": "123", "desc": "AI", "statistics": {"play_count": 200,
                      "comment_count": 7, "share_count": 4, "collect_count": 2}}, (200, 7, 4, 2, None)),
            (Xiaohongshu, {"note_card": {"note_id": "697c0eee000000000a03c308", "title": "AI",
                           "interact_info": {"comment_count": "8", "collected_count": "5"}}},
                           (None, 8, None, 5, None)),
        )
        for adapter_class, fixture, expected in fixtures:
            with self.subTest(platform=adapter_class.platform), adapter_class(self.vault, None) as adapter:
                item = adapter.normalize(fixture)
                self.assertEqual(item.title, "AI")
                point = item.metrics
                self.assertEqual((point.views, point.comments, point.shares, point.collects, point.danmaku), expected)

    def test_public_board_preserves_heat_and_rejects_stale_snapshots(self):
        data = [{"platform": "weibo", "ok": True, "fetched_at": 100000,
                 "items": [{"title": "AI", "rank": "3", "heat": "15", "url": "https://weibo.com/?token=private"}]},
                {"platform": "douyin", "ok": True, "fetched_at": 50000, "items": [{"title": "old", "rank": 1}]}]
        with patch("tracker.adapters.public_boards.read_public_boards", return_value=data):
            snapshots = fetch_public_boards(101000)
        result = snapshots["微博"][0][0]
        self.assertEqual((result.rank, result.heat, result.url), (3, 15, "https://weibo.com/"))
        self.assertFalse(snapshots["抖音"][0])
