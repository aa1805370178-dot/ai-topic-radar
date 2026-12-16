import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from tracker.adapters import Bilibili, Douyin, Weibo, Xiaohongshu, verify_credentials
from tracker.adapters.base import AuthCheckResult, MetricPoint, NormalizedWork, PlatformAdapter, Unavailable, parse_work_url
from tracker.adapters.public_boards import fetch_public_boards
from tracker.db import HOUR, Database, now_ts
from tracker.scheduler import METADATA_REQUEST_INTERVAL, Scheduler
from tracker.vault import BrowserLogin, LoginBrowser, Vault, VaultError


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
        with patch("tracker.vault.os", wraps=os, name="vault_os") as vault_os:
            vault_os.name = "nt"
            with patch("browser_cookie3.edge", side_effect=RuntimeError("DPAPI secret message")):
                with self.assertRaisesRegex(VaultError, "打开浏览器登录") as raised:
                    self.vault.import_browser("B站", "edge")
                self.assertNotIn("secret", str(raised.exception))
            with patch.dict("sys.modules", {"browser_cookie3": None}):
                with self.assertRaisesRegex(VaultError, "打开浏览器登录"):
                    self.vault.import_browser("B站", "chrome")

    def wait_for_browser(self, manager, platform, state):
        for _ in range(200):
            result = manager.manage(platform, "status")
            if result["state"] == state:
                return result
            if result["state"] == "error":
                break
            time.sleep(.01)
        self.fail(f"Browser did not reach {state}: {result}")

    def xiaohongshu_browser(self):
        manager = BrowserLogin(self.vault)
        self.addCleanup(manager.close)
        profile = self.vault.profiles / "xiaohongshu"
        profile.mkdir(parents=True)
        page = Mock(url="https://www.xiaohongshu.com/explore")
        page.content.return_value = "<html>小红书</html>"
        page.goto.return_value = Mock(url=page.url, status=200)
        page.evaluate.return_value = None
        page.get_by_text.return_value.first.is_visible.return_value = False
        context = Mock()
        context.new_page.return_value = page
        launch = self.enterContext(patch("tracker.vault.browser_context"))
        launch.return_value.__enter__.return_value = context
        return manager, profile, page, launch

    def test_open_preempts_active_xiaohongshu_collector_and_cleans_stale_locks(self):
        manager, profile, page, launch = self.xiaohongshu_browser()
        platform = "小红书"
        waiting = threading.Event()
        lockfiles = [profile / name for name in ("SingletonLock", "SingletonCookie", "SingletonSocket")]
        for path in lockfiles:
            path.touch()

        def state(session, status, message):
            original_state(session, status, message)
            if message == "正在暂停后台采集并打开登录浏览器…":
                waiting.set()

        @contextmanager
        def login(directory, url, stop):
            self.assertEqual(directory, profile)
            self.assertEqual(url, page.url)
            self.assertFalse(any(path.exists() for path in lockfiles))
            self.assertFalse(manager.is_login_requested(platform))
            launch.return_value.__exit__.assert_called_once()
            yield LoginBrowser(Mock(), Mock(), lambda: not stop.wait(.01))

        original_state = manager._state
        with (Xiaohongshu(self.vault, manager) as adapter,
              patch.object(manager, "_state", side_effect=state),
              patch("tracker.vault.login_context", login)):
            adapter.page_data(page.url, "browser")
            self.assertTrue(manager.profile_locks[platform].locked())
            manager.manage(platform, "open")
            self.assertTrue(waiting.wait(2))
            self.assertTrue(manager.is_login_requested(platform))
            with self.assertRaisesRegex(Unavailable, "用户正在登录") as raised:
                adapter.discover({"keywords": ["AI"]}, "browser")
            self.assertTrue(raised.exception.blocked)
            page.goto.assert_called_once()
            page.close.assert_called_once()
            self.wait_for_browser(manager, platform, "ready")
            self.assertTrue(manager.profile_locks[platform].locked())
            manager.close()
        self.assertFalse(manager.profile_locks[platform].locked())
        self.assertFalse(manager.is_login_requested(platform))

    def test_xiaohongshu_browser_breaker_releases_after_three_failed_resamples(self):
        manager, _, page, launch = self.xiaohongshu_browser()
        self.vault.save("小红书", {"cookie": "web_session=fixture"})
        page.expect_response.return_value.__enter__ = Mock(return_value=SimpleNamespace(value=None))
        page.expect_response.return_value.__exit__ = Mock()
        with (Xiaohongshu(self.vault, manager) as adapter,
              patch.object(adapter, "http", return_value="<html>无作品计数</html>")):
            for i in range(4):
                result = adapter.collect("resample", {"work_id": f"{i:024x}"})
                self.assertFalse(result.ok)
                self.assertEqual(("resample", "browser") in adapter.blocked, i >= 2)
                self.assertEqual(manager.profile_locks["小红书"].locked(), i < 2)
                if i == 2:
                    self.assertTrue(any("连续 3 次" in note for note in result.notes))
            self.assertEqual(page.goto.call_count, 3)
            page.close.assert_called_once()
            launch.return_value.__exit__.assert_called_once()

    def test_successful_browser_resample_prevents_zero_success_breaker(self):
        manager, _, page, _ = self.xiaohongshu_browser()
        self.vault.save("小红书", {"cookie": "web_session=fixture"})
        work = {"work_id": "a" * 24}
        response = Mock(url=page.url, status=200)
        response.json.side_effect = [{"note_id": work["work_id"], "title": "AI", "liked_count": 3}] + [{}] * 3
        with (Xiaohongshu(self.vault, manager) as adapter,
              patch.object(adapter, "http", return_value="<html></html>"),
              patch.object(adapter, "navigate_for_response", return_value=response)):
            self.assertEqual(adapter.collect("resample", work).adapter, "browser")
            for _ in range(3):
                self.assertFalse(adapter.collect("resample", work).ok)
            self.assertNotIn(("resample", "browser"), adapter.blocked)
            self.assertTrue(manager.profile_locks["小红书"].locked())

    def test_xiaohongshu_auth_wall_releases_browser_on_first_failure(self):
        manager, _, page, _ = self.xiaohongshu_browser()
        url = page.url
        payloads = [{"code": code} for code in (-100, -101, 300011, "300012")]
        payloads.append({"success": True, "data": {"guest": True}})
        cases = [(200, url, payload, 200, False) for payload in payloads]
        cases += [(200, url, {}, status, False) for status in (401, 403, 461, 471)]
        cases += [(200, url + "/login", {}, 200, False), (403, url, {}, 200, False), (200, url, {}, 200, True)]
        for nav_status, nav_url, payload, api_status, wall in cases:
            with self.subTest(status=nav_status, url=nav_url, payload=payload, api=api_status, wall=wall):
                page.reset_mock()
                page.goto.return_value = Mock(url=nav_url, status=nav_status)
                response = Mock(url=url, status=api_status)
                response.json.return_value = payload
                pending = page.expect_response.return_value
                pending.__enter__ = Mock(return_value=SimpleNamespace(value=response))
                pending.__exit__ = Mock(return_value=False)
                page.get_by_text.return_value.first.is_visible.return_value = wall
                with Xiaohongshu(self.vault, manager) as adapter:
                    with self.assertRaisesRegex(Unavailable, "小红书登录已失效") as raised:
                        adapter.resample({"work_id": "a" * 24}, "browser")
                    self.assertTrue(raised.exception.blocked)
                    self.assertFalse(manager.profile_locks["小红书"].locked())
                    self.assertIsNone(adapter.browser_page)
                    page.close.assert_called_once()
                    page.evaluate.assert_not_called()
                    if nav_url != url or nav_status != 200:
                        response.json.assert_not_called()

    def test_browser_login_falls_back_to_persistent_profile_and_syncs_cookie(self):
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

        with patch("tracker.vault.windows_browser", return_value=None), patch("tracker.vault.browser_context", browser), \
                patch("tracker.adapters.verify_credentials",
                return_value=AuthCheckResult(True, "cookie")):
            manager.manage("B站", "open")
            self.wait_for_browser(manager, "B站", "ready")
            manager.manage("B站", "sync")
            self.assertNotIn("browser-session-private", json.dumps(self.wait_for_browser(manager, "B站", "saved")))
        page.goto.assert_called_once_with("https://www.bilibili.com/", timeout=12000, wait_until="domcontentloaded")
        self.assertEqual(self.vault.status("B站")["source"], "playwright")
        self.assertTrue(self.vault.status("B站")["verified_ok"])
        self.assertEqual(self.vault.credentials("B站")["cookie"], "SESSDATA=browser-session-private")

    def test_windows_login_shows_browser_and_syncs_cdp_cookies(self):
        manager = BrowserLogin(self.vault)
        self.addCleanup(manager.close)
        profile = self.vault.profiles / "weibo"
        exe = Path("Chrome") / "chrome.exe"
        process = Mock(pid=1234)
        process.poll.return_value = None
        context = Mock()
        context.cookies.return_value = [
            {"domain": ".weibo.com", "name": "SUB", "value": "session-private", "expires": -1},
            {"domain": "m.weibo.cn", "name": "SCF", "value": "second-private", "expires": 9999999999},
            {"domain": ".notweibo.com", "name": "other", "value": "ignored", "expires": -1},
            {"domain": ".weibo.com", "name": "expired", "value": "ignored", "expires": 1},
        ]
        browser = Mock(contexts=[context])
        cdp = browser.new_browser_cdp_session.return_value
        window_checked = threading.Event()
        window_visible = threading.Event()

        def show(pid):
            window_checked.set()
            return window_visible.is_set()

        def verify(*args):
            cdp.send.assert_called_once_with("Browser.close")
            process.wait.assert_called_once_with(timeout=3)
            return AuthCheckResult(True, "cookie")

        with (
            patch("tracker.vault.windows_browser", return_value=exe),
            patch("tracker.vault.subprocess.STARTUPINFO", SimpleNamespace, create=True),
            patch("tracker.vault.subprocess.STARTF_USESHOWWINDOW", 1, create=True),
            patch("tracker.vault.subprocess.Popen", return_value=process) as popen,
            patch("tracker.vault.show_windows_browser", side_effect=show) as show_window,
            patch("tracker.vault.cdp_port_listening", return_value=True) as port_listening,
            patch("playwright.sync_api.sync_playwright") as playwright,
            patch("tracker.adapters.verify_credentials", side_effect=verify),
        ):
            chromium = playwright.return_value.__enter__.return_value.chromium
            chromium.connect_over_cdp.return_value = browser
            manager.manage("微博", "open")
            self.assertTrue(window_checked.wait(2))
            self.assertEqual(manager.manage("微博", "status")["state"], "opening")
            chromium.connect_over_cdp.assert_not_called()
            window_visible.set()
            self.wait_for_browser(manager, "微博", "ready")

            args, kwargs = popen.call_args
            command, = args
            port = int(next(arg.split("=")[1] for arg in command if arg.startswith("--remote-debugging-port=")))
            self.assertGreater(port, 0)
            self.assertEqual(command[0], str(exe))
            self.assertIn(f"--user-data-dir={profile.resolve()}", command)
            self.assertIn("--remote-debugging-address=127.0.0.1", command)
            self.assertIn("--no-first-run", command)
            self.assertIn("--no-default-browser-check", command)
            self.assertNotIn("--enable-automation", command)
            self.assertFalse(any(arg.startswith("--headless") for arg in command))
            self.assertEqual(command[-1], "https://weibo.com/")
            self.assertEqual((kwargs["startupinfo"].dwFlags, kwargs["startupinfo"].wShowWindow), (1, 1))
            show_window.assert_called_with(process.pid)
            port_listening.assert_called_once_with(port)
            chromium.connect_over_cdp.assert_not_called()
            with self.assertRaisesRegex(VaultError, "正在使用配置"):
                with manager.collecting("微博"):
                    pass

            manager.manage("微博", "sync")
            self.wait_for_browser(manager, "微博", "saved")
            chromium.connect_over_cdp.assert_called_once_with(f"http://127.0.0.1:{port}", timeout=1000)
            manager.close()
        self.assertEqual(self.vault.credentials("微博")["cookie_by_host"],
                         {"weibo.com": "SUB=session-private", "m.weibo.cn": "SCF=second-private"})
        self.assertTrue(self.vault.status("微博")["verified_ok"])
        with patch("tracker.vault.browser_context") as launch:
            with manager.collecting("微博"):
                launch.assert_called_once_with(profile, headless=True)

    def test_weibo_requests_are_domain_scoped_and_manual_replacement_clears_scopes(self):
        self.vault._save_cookies("微博", [(".weibo.com", "SUB", "desktop-private"),
                                        (".weibo.cn", "SUB", "mobile-private")], "playwright")
        with Weibo(self.vault, None) as adapter, patch.object(adapter.session, "request") as request:
            response = request.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [b"{}"]
            for host, value in [("weibo.com", "desktop-private"), ("m.weibo.cn", "mobile-private")]:
                adapter.http("https://"+host+"/", credential="cookie")
                self.assertEqual(request.call_args.kwargs["headers"]["Cookie"], "SUB="+value)
                self.assertEqual(self.vault.redactor()(value), "***")
            with self.assertRaises(Unavailable):
                adapter.http("https://example.org/", credential="cookie")
            adapter.http("https://example.org/")
            self.assertNotIn("Cookie", request.call_args.kwargs["headers"])
        self.assertNotIn("private", str(self.vault.status("微博")))
        self.vault.save("微博", {"cookie": "SUB=replaced"})
        self.assertNotIn("cookie_by_host", self.vault.credentials("微博"))

    def test_windows_browser_cleanup_kills_stalled_process_tree(self):
        from tracker.vault import stop_windows_browser

        process = Mock(pid=1234)
        process.wait.side_effect = [subprocess.TimeoutExpired("chrome", 3), 0]
        process.poll.return_value = 0
        with patch("tracker.vault.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True), \
                patch("tracker.vault.subprocess.run") as run:
            stop_windows_browser(process)
        self.assertEqual(run.call_args.args[0], ["taskkill.exe", "/PID", "1234", "/T", "/F"])
        process.kill.assert_not_called()

    def test_xiaohongshu_verifies_in_browser_after_unsigned_request_is_rejected(self):
        platform = "小红书"
        self.vault.save(platform, {"cookie": "web_session=***==; id_token=***"}, source="playwright")
        page = Mock()
        context = Mock()
        context.new_page.return_value = page
        me = "https://edith.xiaohongshu.com/api/sns/web/v2/user/me"
        response = Mock(url=me, ok=True, request=SimpleNamespace(method="GET"))
        response.json.return_value = {"code": 0, "success": True, "data": {"guest": False, "user_id": "fixture"}}

        @contextmanager
        def expect_response(matches, *, timeout):
            self.assertFalse(matches(Mock(url=me, request=SimpleNamespace(method="OPTIONS"))))
            self.assertFalse(matches(Mock(url=me.replace("edith.", "other."))))
            self.assertTrue(matches(response))
            yield SimpleNamespace(value=response)

        page.expect_response.side_effect = expect_response
        with patch.object(Xiaohongshu, "http", side_effect=Unavailable("HTTP 406")) as http, \
                patch("tracker.vault.browser_context") as launch:
            launch.return_value.__enter__.return_value = context
            before = self.path.read_bytes()
            result = verify_credentials(platform, self.vault, BrowserLogin(self.vault))
            self.assertTrue(before == self.path.read_bytes())

        self.assertEqual(result, AuthCheckResult(True, "cookie"))
        http.assert_called_once_with(me, credential="cookie")
        launch.assert_called_once_with("", headless=True)
        page.goto.assert_called_once_with("https://www.xiaohongshu.com/explore",
                                         wait_until="domcontentloaded", timeout=10000)
        cookies, = context.add_cookies.call_args.args
        self.assertEqual({(row["url"], row["name"]) for row in cookies}, {
            (url, name) for url in ("https://www.xiaohongshu.com/", "https://edith.xiaohongshu.com/")
            for name in ("web_session", "id_token")
        })
        self.assertTrue(all(row["value"] == "***==" for row in cookies if row["name"] == "web_session"))

    def test_xiaohongshu_rejects_guest_and_unauthenticated_responses(self):
        platform = "小红书"
        self.vault.save(platform, {"cookie": "a1=***"})
        browser = BrowserLogin(self.vault)
        for doc in (
            {"success": True, "code": 0, "data": {"guest": True, "user_id": "fixture"}},
            {"success": True, "code": 0, "data": {"user_id": "fixture"}},
            {"success": True, "code": 0, "data": {"guest": False}},
            {"success": False, "code": -1, "data": None},
        ):
            response = Mock(ok=True)
            response.json.return_value = doc
            with self.subTest(doc=doc), patch.object(Xiaohongshu, "http", return_value=doc), \
                    patch.object(browser, "verifying_cookie"), \
                    patch.object(Xiaohongshu, "navigate_for_response", return_value=response):
                result = verify_credentials(platform, self.vault, browser)
                self.assertEqual(result, AuthCheckResult(False, "invalid"))
                response.json.assert_called_once_with()

    def test_xiaohongshu_accepts_authenticated_direct_response_without_browser(self):
        platform = "小红书"
        self.vault.save(platform, {"cookie": "web_session=***"})
        doc = {"success": True, "code": 0, "data": {"guest": False, "userId": "fixture"}}
        with patch.object(Xiaohongshu, "http", return_value=doc):
            result = verify_credentials(platform, self.vault, None)
        self.assertEqual(result, AuthCheckResult(True, "cookie"))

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

    def test_bilibili_detail_prioritizes_topics_and_falls_back_to_view(self):
        key = "BV1Fx1SzBEEH"
        video = {"bvid": key, "title": "停电啦，还能做生意吗？【AI全民制作人】", "desc": " ",
                 "dynamic": "#浣熊##萌宠日常#", "tname": "动画", "tname_v2": "动画", "tag": "喵星人,短片",
                 "stat": {"view": 80}}
        detail = {"View": video, "Tags": [{"tag_name": "喵星人", "tag_type": "old_channel"},
                                           {"tag_name": "AI萌宠故事", "tag_type": "topic"},
                                           {"tag_name": "浣熊", "tag_type": "old_channel"}]}
        with Bilibili(self.vault, None) as adapter:
            with patch.object(adapter, "_web", return_value=detail) as web:
                item, = adapter.resample({"work_id": key}, "public_api")
                self.assertEqual(item.tags, ("AI萌宠故事", "喵星人", "浣熊", "动画", "萌宠日常", "短片"))
                self.assertEqual(item.description, video["dynamic"])
                web.assert_called_once_with("view/detail", {"bvid": key}, "public_api")
            for missing in ({"Tags": detail["Tags"]}, Unavailable("服务暂不可用")):
                with self.subTest(missing=missing), patch.object(adapter, "_web", side_effect=[missing, video]) as web:
                    item, = adapter.resample({"work_id": key}, "public_api")
                    self.assertEqual(item.metrics.views, 80)
                    self.assertEqual(item.tags, ("动画", "浣熊", "萌宠日常", "喵星人", "短片"))
                    self.assertEqual(web.call_args_list, [call(path, {"bvid": key}, "public_api")
                                                         for path in ("view/detail", "view")])

    def test_platform_normalizers_extract_structured_and_inline_topics(self):
        fixtures = (
            (Weibo, {"id": 123, "user": {}, "text": "<a>#萌宠日常#</a> #AI",
                     "topic_struct": [{"topic_title": "#参与活动#"}]}),
            (Xiaohongshu, {"note_card": {"note_id": "697c0eee000000000a03c308", "title": "#萌宠日常[话题]#",
                           "desc": "一起看 #AI", "tagList": [{"name": "参与活动"}]}}),
            (Douyin, {"aweme_id": "123", "title": "#萌宠日常", "desc": "一起看 #AI",
                      "text_extra": [{"hashtag_name": "参与活动"}, {"user_id": "ignored"}]}),
        )
        for cls, row in fixtures:
            with self.subTest(platform=cls.platform), cls(self.vault, None) as adapter:
                tags = adapter.normalize(row).tags
                self.assertEqual(tags[0], "参与活动")
                self.assertCountEqual(tags, ("参与活动", "萌宠日常", "AI"))

    def test_metadata_backfill_prioritizes_growth_and_preserves_sampling_state(self):
        db = Database(self.path.with_name("radar.sqlite"))
        db.initialize()
        topic_id = db.topics()[0]["id"]
        now = now_ts()
        hot, steady, tagged = (f"BV1AA411{i:04d}" for i in range(3))
        with db.connect(write=True) as conn:
            for key, gains in ((hot, (10, 80)), (steady, (200, 210)), (tagged, (0, 1000))):
                item = NormalizedWork("B站", key, "作品", "", tags=("已知",) if key == tagged else ())
                db.attach(conn, topic_id, item, now - HOUR)
                for ts, likes in zip((now - HOUR, now), gains):
                    db.store_metric(conn, "B站", key, ts, MetricPoint(likes=likes), "fixture")
        scheduler = Scheduler(db, self.vault, None)
        self.addCleanup(scheduler.stop)
        detail = {"View": {"bvid": hot, "title": "详情标题"},
                  "Tags": [{"tag_type": "topic", "tag_name": "萌宠日常"}]}
        with (patch.object(Bilibili, "_web", side_effect=[detail, Unavailable("限流", blocked=True)]) as web,
              patch.object(scheduler.stop_event, "wait", return_value=False) as wait):
            result = scheduler.enrich_metadata(topic_id, 3)
        self.assertEqual((result["attempted"], result["enriched"], result["with_tags"], result["stopped_reason"]),
                         (2, 1, 1, "限流"))
        self.assertEqual([args.args[:2] for args in web.call_args_list],
                         [("view/detail", {"bvid": hot}), ("view/detail", {"bvid": steady})])
        wait.assert_called_once_with(METADATA_REQUEST_INTERVAL)
        with Bilibili(self.vault, None) as adapter, db.connect(write=True) as conn:
            tracked = conn.execute("SELECT title,last_seen FROM tracked_works WHERE work_id=?", (hot,)).fetchone()
            self.assertEqual(tuple(tracked), ("作品", now - HOUR))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_metrics").fetchone()[0], 6)
            db.attach(conn, topic_id, adapter.normalize({"bvid": hot, "title": "作品", "tname": "动画"}), now)
            self.assertEqual(json.loads(conn.execute("SELECT tags_json FROM work_semantic_metadata WHERE work_id=?",
                                                     (hot,)).fetchone()[0]), ["萌宠日常"])

    def test_public_board_preserves_heat_and_rejects_stale_snapshots(self):
        data = [{"platform": "weibo", "ok": True, "fetched_at": 100000,
                 "items": [{"title": "AI", "rank": "3", "heat": "15", "url": "https://weibo.com/?token=private"}]},
                {"platform": "douyin", "ok": True, "fetched_at": 50000, "items": [{"title": "old", "rank": 1}]}]
        with patch("tracker.adapters.public_boards.read_public_boards", return_value=data):
            snapshots = fetch_public_boards(101000)
        result = snapshots["微博"][0][0]
        self.assertEqual((result.rank, result.heat, result.url), (3, 15, "https://weibo.com/"))
        self.assertFalse(snapshots["抖音"][0])
