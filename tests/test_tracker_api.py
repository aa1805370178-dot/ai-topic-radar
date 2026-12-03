import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from tracker.adapters.base import AuthCheckResult, BoardEntry, Collection, MetricPoint, NormalizedWork
from tracker.analytics import aggregate_topic
from tracker.db import DAY, HOUR, Database, now_ts
from tracker.server import create_app
from tracker.vault import LoginBrowser

WORK_ID = "BV1Ab411c7ZZ"
URL = f"https://www.bilibili.com/video/{WORK_ID}"


class FakeAdapter:
    def __init__(self, platform, blocker):
        self.platform = platform
        self.blocker = blocker

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def collect(self, stage, argument):
        self.blocker.wait(2)
        if stage == "board" or self.platform != "B站":
            return Collection([], "unavailable", ("使用公开渠道",), False)
        return Collection([NormalizedWork("B站", WORK_ID, "AI 样本标题", URL, author="作者",
                           published=now_ts(), metrics=MetricPoint(comments=30, likes=12))], "public", (), True)


class TrackerAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.sqlite"
        self.db = Database(self.path)
        self.blocker = threading.Event()
        self.blocker.set()
        app = create_app(self.path, autostart=False,
                         adapter_factory=lambda platform, vault, browser: FakeAdapter(platform, self.blocker),
                         board_fetch=lambda now: {"微博": ([BoardEntry("微博", now, "AI 榜单", 3)], "榜单可用")})
        self.client = self.enterContext(TestClient(app, base_url="http://127.0.0.1:8765"))
        self.addCleanup(self.blocker.set)

    def post_topic(self, name="测试话题"):
        return self.client.post("/api/topics", json={"name": name, "keywords": ["AI", "AI"], "platforms": ["B站"]})

    def wait_task(self, task_id):
        for _ in range(100):
            response = self.client.get(f"/api/sampling/{task_id}")
            self.assertEqual(response.status_code, 200)
            task = response.json()
            if task["finished_at"] is not None:
                return task
            time.sleep(.02)
        self.fail("采样任务没有结束")

    def test_static_overview_and_seed_topic(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("AI 热点雷达", page.text)
        for asset in ("styles.css", "app.js"):
            self.assertEqual(self.client.get("/assets/"+asset).status_code, 200)
        self.assertIn("javascript", self.client.get("/assets/app.js").headers["content-type"])
        overview = self.client.get("/api/overview")
        self.assertEqual(overview.status_code, 200)
        data = overview.json()
        self.assertEqual(data["topics"][0]["name"], "AI 综合热点")
        self.assertEqual(len(data["topics"][0]["trend"]), 7)
        self.assertFalse(data["scheduler"]["running"])
        self.assertIn("小红书", data["auth"]["platforms"])

    def test_ping_and_agent_summary_roll_up_window_and_mask_credentials(self):
        self.assertEqual(self.client.get("/ping").json(),
                         {"ok": True, "service": "ai-topic-radar", "version": "2.0.0"})
        topic = self.post_topic().json()
        secret = "fake-session-value"
        base = now_ts() // HOUR * HOUR - 8 * HOUR
        self.client.post("/api/auth/credentials", json={"platform": "B站", "cookie": "SESSDATA="+secret})
        work = NormalizedWork("B站", WORK_ID, "AI [示例] "+secret, URL+"?session="+secret, author="测试作者")
        with self.db.connect(write=True) as conn:
            self.db.attach(conn, topic["id"], work, base-DAY)
            for ts, likes, comments, views in ((base-DAY, 1, 1, 1), (base, 2, 4, 20),
                                               (base+HOUR, 12, 8, 100), (base+2*HOUR, 20, 10, 120)):
                self.db.store_metric(conn, "B站", WORK_ID, ts,
                                     MetricPoint(likes=likes, comments=comments, views=views), "public")
            aggregate_topic(conn, topic)
        result = self.client.get("/api/agent/summary", params={"topic_id": topic["id"]})
        self.assertEqual(result.status_code, 200)
        self.assertNotIn(secret, result.text)
        summary = result.json()
        self.assertEqual(summary["range"], "24h")
        self.assertEqual(summary["auth"]["platforms"]["B站"]["masked_preview"], "cookie=***")
        self.assertEqual(summary["auth_warnings"], [])
        item, = summary["topics"]
        comparison = item["platform_comparison"]["B站"]
        self.assertEqual((item["trend_phase"], item["leading_platform"]), ("cooling", "B站"))
        self.assertGreater(item["peak_index"], 0)
        self.assertIsInstance(item["peak_timestamp"], int)
        self.assertEqual((comparison["tracked_works"], comparison["active_authors"], comparison["top_author_share"]),
                         (1, 1, 1))
        self.assertGreater(comparison["delta_engagement"], 0)
        self.assertIn("board_best_rank", comparison)
        self.assertIn("board_max_heat", comparison)
        self.assertEqual(item["curves"]["granularity"], "hour")
        self.assertEqual(item["top_works"][0]["url"], URL)
        self.assertIn(f"({URL})", summary["markdown"])
        self.assertIn("近 24 小时", summary["markdown"])

        all_topics = self.client.get("/api/agent/summary?range=all&top_works=0").json()
        self.assertTrue(any(warning["platform"] == "小红书" for warning in all_topics["auth_warnings"]))
        self.assertTrue(all(not item["top_works"] for item in all_topics["topics"]))
        self.assertEqual(self.client.get("/api/agent/summary?topic_id=999999").status_code, 404)
        self.assertEqual(self.client.get("/api/agent/summary?range=invalid").status_code, 422)
        self.assertEqual(self.client.get("/api/agent/summary?top_works=51").status_code, 422)

    @patch("tracker.scheduler.os_schedule", return_value={"kind": "cron", "detected": True})
    def test_schedule_pause_resume_and_scoped_trigger(self, _os_schedule):
        topic = self.post_topic().json()
        topic_id = topic["id"]
        path = "/api/schedule"
        state = self.client.get(path).json()
        self.assertFalse(state["running"])
        self.assertEqual(state["active_topics"], 2)
        self.assertEqual(state["dashboard_url"], "http://127.0.0.1:8765")
        self.assertTrue(state["os_schedule"]["detected"])
        paused = self.client.post(path, json={"action": "stop", "topic_id": topic_id, "interval_minutes": 15}).json()
        target = next(row for row in paused["topic_intervals"] if row["topic_id"] == topic_id)
        self.assertEqual((target["interval_minutes"], target["status"], target["next_due_at"]), (15, "paused", None))
        self.assertEqual(self.client.post(path, json={"action": "start", "topic_id": topic_id}).json()["active_topics"], 2)
        running = self.client.post(path, json={"action": "start"}).json()
        self.assertTrue(running["running"])
        self.assertIsInstance(running["next_check_at"], int)
        stopped = self.client.post(path, json={"action": "stop"}).json()
        self.assertFalse(stopped["running"])
        self.assertIsNone(stopped["next_check_at"])
        self.assertTrue(self.client.post(path, json={"action": "start"}).json()["running"])
        self.client.post(path, json={"action": "stop"})
        task, = self.client.post(path, json={"action": "run_now", "topic_id": topic_id}).json()["tasks"]
        self.assertEqual(self.wait_task(task["task_id"])["state"], "completed")
        result = self.client.get(path+"?limit_runs=1").json()
        self.assertEqual(len(result["recent_runs"]), 1)
        self.assertNotIn("message", result["recent_runs"][0])
        self.assertEqual(self.client.post(path, json={"action": "run_now", "topic_id": 999999}).status_code, 404)
        self.assertEqual(self.client.post(path, json={"action": "stop", "interval_minutes": 10}).status_code, 422)

    def test_topic_create_update_delete_and_validation(self):
        new = self.post_topic()
        self.assertEqual(new.status_code, 201)
        topic = new.json()
        self.assertEqual(topic["keywords"], ["AI"])
        self.assertEqual(self.post_topic().status_code, 409)
        path = f"/api/topics/{topic['id']}"
        updated = self.client.patch(path, json={"status": "paused", "interval_minutes": 5})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(self.client.get(path).json()["interval_minutes"], 5)
        self.assertEqual(self.client.patch(path, json={"name": None}).status_code, 422)
        self.assertEqual(self.client.patch(path, json={"platforms": []}).status_code, 422)
        self.assertEqual(self.client.delete(path).status_code, 204)
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_pin_manual_sampling_curves_drill_and_history(self):
        topic_id = self.post_topic().json()["id"]
        path = f"/api/topics/{topic_id}"
        self.assertEqual(self.client.post(path+"/pin-work", json={"url": "https://example.org/video/1"}).status_code, 422)
        self.assertEqual(self.client.post(path+"/pin-work", json={"url": "https://www.douyin.com/video/123"}).status_code, 409)
        self.assertEqual(self.client.post(path+"/pin-work", json={"url": URL+"?token=private"}).json()["url"], URL)
        self.assertEqual(self.client.post(path+"/pin-work", json={"url": URL}).status_code, 201)
        with self.db.connect(write=True) as conn:
            self.db.store_metric(conn, "B站", WORK_ID, now_ts()-HOUR, MetricPoint(comments=10, likes=2), "public")

        self.blocker.clear()
        first = self.client.post(path+"/sample")
        self.assertEqual(first.status_code, 202)
        task_id = first.json()["task_id"]
        self.assertEqual(self.client.post(path+"/sample").json()["task_id"], task_id)
        self.blocker.set()
        self.assertEqual(self.wait_task(task_id)["state"], "completed")
        payload = self.client.get(path+"/curves", params={"range": "24h", "metric": "delta_comments",
                                  "platforms": "B站"}).json()
        points = payload["series"]["B站"]
        self.assertAlmostEqual(sum(point["value"] for point in points), 20)
        bucket = max(points, key=lambda point: point["value"])["ts"]
        result = self.client.get(path+"/works", params={"bucket_ts": bucket, "platform": "B站",
                                  "metric": "delta_comments", "limit": 3})
        self.assertEqual(result.status_code, 200)
        item = result.json()["items"][0]
        self.assertEqual((item["work_id"], item["title"], item["pinned"]), (WORK_ID, "AI 样本标题", 1))
        self.assertGreater(item["delta_comments"], 0)
        history = self.client.get(f"/api/works/B站/{WORK_ID}/history").json()
        self.assertEqual([point["likes"] for point in history["points"]], [2, 12])
        self.assertEqual(self.client.get(path+"/curves", params={"range": "invalid"}).status_code, 422)
        self.assertEqual(self.client.get(path+"/curves", params={"platforms": "HN"}).status_code, 422)
        self.assertEqual(self.client.get("/api/works/B站/absent/history").status_code, 404)
        log = self.client.get("/api/runs?limit=4").json()["items"]
        self.assertEqual({row["stage"] for row in log}, {"aggregate", "discover", "resample", "board"})

    def test_sample_all_includes_active_topics_only_and_records_board_fallback(self):
        key = self.post_topic().json()["id"]
        self.client.patch(f"/api/topics/{key}", json={"status": "archived"})
        response = self.client.post("/api/topics/sample")
        self.assertEqual(response.status_code, 202)
        tasks = response.json()["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(self.wait_task(tasks[0]["task_id"])["state"], "completed")
        overview = self.client.get("/api/overview").json()
        self.assertEqual(overview["metrics"]["active_topics"], 1)
        ranks = self.client.get(f"/api/topics/{tasks[0]['topic_id']}/curves",
                                params={"metric": "board_rank", "platforms": "微博"}).json()["series"]
        self.assertEqual(ranks["微博"][0]["value"], 3)

    def test_credentials_import_login_verify_never_echo_sensitive_values(self):
        secret = "sample-cookie-value"
        payload = {"platform": "B站", "cookie": "SESSDATA="+secret}
        saved = self.client.post("/api/auth/credentials", json=payload)
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()["masked_preview"], "cookie=***")
        status = self.client.get("/api/auth/status")
        self.assertEqual(status.headers["cache-control"], "no-store")
        self.assertNotIn(secret, status.text)
        invalid = self.client.post("/api/auth/credentials", json={"platform": "B站", "cookie": {"secret": secret}})
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn(secret, invalid.text)
        supported = self.client.post("/api/auth/credentials", json={"platform": "小红书", "token": secret})
        self.assertEqual(supported.status_code, 422)
        self.assertNotIn(secret, supported.text)
        with patch("tracker.server.verify_credentials", return_value=AuthCheckResult(True, "cookie")):
            verify = self.client.post("/api/auth/verify/B站")
        self.assertTrue(verify.json()["verified_ok"])
        self.assertNotIn(secret, verify.text)
        with patch("tracker.vault.Vault.import_browser", return_value={"configured": True}) as imported:
            self.assertEqual(self.client.post("/api/auth/browser-import/B站", json={"browser": "edge"}).status_code, 200)
            imported.assert_called_once_with("B站", "edge")
        with patch("tracker.vault.BrowserLogin.manage", return_value={"state": "opening"}) as browser:
            self.assertEqual(self.client.post("/api/auth/browser-login/B站").json()["state"], "opening")
            browser.assert_called_once_with("B站", "open")
        csrf = self.client.post("/api/auth/credentials", json=payload, headers={"origin": "https://remote.example"})
        self.assertEqual(csrf.status_code, 403)
        self.assertEqual(self.client.get("/api/auth/status", headers={"host": "remote.example"}).status_code, 400)

    def test_lifespan_runs_due_topics_and_stops_background_scheduler(self):
        other = Path(self.temp.name) / "auto.sqlite"
        app = create_app(other, adapter_factory=lambda platform, vault, browser: FakeAdapter(platform, self.blocker),
                         board_fetch=lambda now: {})
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            for _ in range(100):
                model = client.get("/api/overview").json()
                if model["topics"][0]["last_sampled_at"]:
                    break
                time.sleep(.02)
            self.assertTrue(model["scheduler"]["running"])
            self.assertGreater(model["topics"][0]["last_sampled_at"], 0)
        self.assertFalse(app.state.scheduler.status()["running"])

    def test_browser_login_api_syncs_and_verifies_without_exposing_cookie(self):
        secret = "browser-session-private"
        cookies = Mock(side_effect=[
            [],
            [{"domain": ".bilibili.com", "name": "SESSDATA", "value": secret, "expires": -1}],
        ])
        closed = threading.Event()

        @contextmanager
        def login(profile, url, stop):
            self.assertEqual(profile, self.path.parent / "browser_profiles" / "bilibili")
            self.assertEqual(url, "https://www.bilibili.com/")
            try:
                yield LoginBrowser(cookies, Mock(), lambda: not stop.wait(.01))
            finally:
                closed.set()

        path = "/api/auth/browser-login/B站"

        def manage(action):
            response = self.client.post(path, json={"action": action})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(secret, response.text)
            return response.json()

        def wait_for(state, message=None):
            for _ in range(100):
                result = manage("status")
                if result["state"] == state and (message is None or message in result["message"]):
                    return
                time.sleep(.01)
            self.fail(f"Browser did not reach {state}: {result}")

        with patch("tracker.vault.login_context", login), patch("tracker.adapters.verify_credentials",
                return_value=AuthCheckResult(True, "cookie")) as verify:
            self.assertEqual(manage("open")["state"], "opening")
            wait_for("ready")
            manage("sync")
            wait_for("ready", "没有找到该平台的 Cookie")
            self.assertFalse(closed.is_set())
            manage("sync")
            wait_for("saved")
            self.assertTrue(closed.is_set())
            verify.assert_called_once()

        status = self.client.get("/api/auth/status")
        self.assertNotIn(secret, status.text)
        self.assertTrue(status.json()["platforms"]["B站"]["verified_ok"])
