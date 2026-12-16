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
        self.assertIn("热点雷达", page.text)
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
        self.assertIn("metrics", data["topics"][0])

        with patch("tracker.analytics.topic_metrics", side_effect=AssertionError("unexpected metrics calculation")):
            lightweight = self.client.get("/api/overview", params={"include_metrics": "false"})
        self.assertEqual(lightweight.status_code, 200)
        topic = lightweight.json()["topics"][0]
        self.assertEqual(topic["name"], "AI 综合热点")
        self.assertEqual(topic["delta_engagement"], data["topics"][0]["delta_engagement"])
        self.assertNotIn("metrics", topic)

    def test_ping_and_agent_summary_roll_up_window_and_mask_credentials(self):
        self.assertEqual(self.client.get("/ping").json(),
                         {"ok": True, "service": "ai-topic-radar", "version": "3.0.0"})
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

    def test_full_topic_form_rebuilds_curves_only_when_settings_change(self):
        topic = self.post_topic().json()
        path = f"/api/topics/{topic['id']}"
        fields = ("name", "keywords", "exclude", "platforms", "status",
                  "interval_minutes", "discover_every_n", "notes")
        form = {field: topic[field] for field in fields}

        with patch("tracker.analytics.aggregate_topic", wraps=aggregate_topic) as rebuild:
            response = self.client.patch(path, json=form | {"notes": "备注"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["notes"], "备注")
            rebuild.assert_not_called()

            form["keywords"] = ["AI", "Kimi"]
            response = self.client.patch(path, json=form)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.client.get(path).json()["keywords"], ["AI", "Kimi"])
            rebuild.assert_called_once()

            form["keywords"] = ["AI"]
            self.assertEqual(self.client.patch(path, json=form).status_code, 200)
            self.assertEqual(self.client.get(path).json()["keywords"], ["AI"])
            self.assertEqual(rebuild.call_count, 2)

    def test_topic_save_reports_busy_database_and_can_be_retried(self):
        topic = self.post_topic().json()
        path = f"/api/topics/{topic['id']}"
        change = {"keywords": ["AI", "Kimi"]}
        with self.db.connect(write=True), patch("tracker.db.TOPIC_SAVE_TIMEOUT", 0):
            for response in (self.client.patch(path, json=change), self.post_topic("新话题")):
                self.assertEqual(response.status_code, 503)
                self.assertIn("请稍后重试保存话题", response.json()["detail"])

        self.assertEqual(self.client.get(path).json()["keywords"], ["AI"])
        self.assertEqual(self.client.patch(path, json=change).status_code, 200)
        self.assertEqual(self.post_topic("新话题").status_code, 201)

    def test_ingest_work_upserts_metadata_metrics_and_provenance(self):
        topic_id = self.post_topic().json()["id"]
        path = f"/api/topics/{topic_id}/ingest"
        ts = now_ts()
        work = {"platform": "B站", "work_id": WORK_ID, "title": " <b>AI</b> &amp; 雷达 ",
                "author": "采集样本", "published": ts - DAY, "pin": True,
                "views": 100, "likes": 12, "comments": 5, "shares": 2, "collects": 4, "danmaku": 6}
        with patch("tracker.server.now_ts", return_value=ts):
            response = self.client.post(path, json={"source": "local-collector", "works": [work]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"topic_id": topic_id, "source": "local-collector", "works_ingested": 1,
                                          "metrics_written": 1, "boards_ingested": 0, "timeseries_updated": 2})
        history_path = f"/api/works/B站/{WORK_ID}/history"
        history = self.client.get(history_path).json()
        self.assertEqual(history["work"], {"platform": "B站", "work_id": WORK_ID, "title": "AI & 雷达",
                                           "author": "采集样本", "published": ts - DAY, "url": URL})
        self.assertEqual(history["points"], [{"ts": ts, "views": 100, "likes": 12, "comments": 5, "shares": 2,
                                              "collects": 4, "danmaku": 6, "engagement": 40.0,
                                              "raw_source": "ingest:local-collector"}])

        response = self.client.post(path, json={"works": [{"platform": "B站", "url": URL+"?ref=sample#section",
            "title": "AI 更新", "ts": ts, "views": 150}]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["source"], "external")
        history = self.client.get(history_path).json()
        self.assertEqual((history["work"]["url"], history["work"]["title"], history["work"]["author"]),
                         (URL, "AI 更新", "采集样本"))
        point, = history["points"]
        self.assertEqual((point["views"], point["likes"], point["engagement"], point["raw_source"]),
                         (150, 12, 40.0, "ingest:external"))
        run = self.client.get("/api/runs?limit=1").json()["items"][0]
        self.assertEqual((run["topic_id"], run["stage"], run["adapter"], run["ok"],
                          run["items_found"], run["items_sampled"]), (topic_id, "ingest", "external", 1, 1, 1))
        with self.db.connect() as conn:
            link = conn.execute("SELECT source,pinned FROM topic_works WHERE topic_id=?", (topic_id,)).fetchone()
        self.assertEqual(tuple(link), ("external", 1))

    def test_ingest_updates_curves_for_later_observations_and_backfills(self):
        topic_id = self.post_topic().json()["id"]
        path = f"/api/topics/{topic_id}"
        base = now_ts() // DAY * DAY - 25 * HOUR

        def ingest(ts, comments):
            response = self.client.post(path+"/ingest", json={"works": [
                {"platform": "B站", "work_id": WORK_ID, "title": "AI 作品", "ts": ts, "comments": comments}]})
            self.assertEqual(response.status_code, 200, response.text)

        def curve(granularity):
            response = self.client.get(path+"/curves", params={"range": "all", "granularity": granularity,
                                                               "metric": "delta_comments"})
            self.assertEqual(response.status_code, 200, response.text)
            return {point["ts"]: point["value"] for point in response.json()["series"]["B站"]}

        ingest(base, 10)
        ingest(base + 2 * HOUR, 30)
        self.assertEqual(curve("hour"), {base: 10, base + HOUR: 10, base + 2 * HOUR: None})
        ingest(base + HOUR, 14)
        self.assertEqual(curve("hour"), {base: 4, base + HOUR: 16, base + 2 * HOUR: None})
        self.assertEqual(curve("raw"), {base: None, base + HOUR: 4, base + 2 * HOUR: 16})
        day = base // DAY * DAY
        self.assertEqual(curve("day"), {day: 4, day + DAY: 16})

    def test_hourly_curve_api_keeps_measured_zero_and_skips_early_growth(self):
        topic_id = self.post_topic().json()["id"]
        path = f"/api/topics/{topic_id}"
        current = now_ts() // HOUR * HOUR - 2 * HOUR
        works = [{"platform": "B站", "work_id": WORK_ID, "title": "AI 作品", "ts": ts, "likes": likes}
                 for ts, likes in ((current - HOUR, 10), (current, 10), (current + 120, 12), (current + 3300, 65))]
        response = self.client.post(path + "/ingest", json={"works": works})
        self.assertEqual(response.status_code, 200, response.text)
        for metric in ("normalized_index", "delta_engagement"):
            for elapsed in (120, 3300):
                with self.subTest(metric=metric, elapsed=elapsed), patch("tracker.analytics.now_ts", return_value=current + elapsed):
                    response = self.client.get(path + "/curves", params={"metric": metric})
                    self.assertEqual(response.status_code, 200, response.text)
                    previous, trailing = response.json()["series"]["B站"]
                    self.assertEqual(previous, {"ts": current - HOUR, "value": 0.0})
                    self.assertEqual(trailing["ts"], current)
                    if elapsed == 120:
                        self.assertIsNone(trailing["value"])
                    else:
                        self.assertGreater(trailing["value"], 0)

    def test_ingest_boards_and_metadata_only_work(self):
        topic_id = self.post_topic().json()["id"]
        path = f"/api/topics/{topic_id}"
        ts = now_ts()
        with patch("tracker.server.now_ts", return_value=ts):
            result = self.client.post(path+"/ingest", json={"source": "", "boards": [
                {"platform": "B站", "title": " <b>AI</b> 榜单 ", "rank": 3, "heat": 400,
                 "url": "http://example.com:8080/board?token=test"},
                {"platform": "B站", "board": "热议", "title": "不相关", "rank": 1, "ts": ts}]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json(), {"topic_id": topic_id, "source": "ingest", "works_ingested": 0,
                                        "metrics_written": 0, "boards_ingested": 2, "timeseries_updated": 2})
        ranks = self.client.get(path+"/curves?range=all&metric=board_rank").json()["series"]["B站"]
        self.assertEqual(ranks, [{"ts": ts // HOUR * HOUR, "value": 3}])
        with self.db.connect() as conn:
            board = conn.execute("SELECT * FROM board_snapshots WHERE board='外部热榜'").fetchone()
            self.assertEqual(tuple(board), ("B站", "外部热榜", ts, "AI 榜单", 3, 400,
                                            "http://example.com:8080/board"))
            self.assertEqual(conn.execute("SELECT MAX(board_max_heat) FROM topic_timeseries WHERE topic_id=?",
                                          (topic_id,)).fetchone()[0], 400)
        result = self.client.post(path+"/ingest", json={"works": [
            {"platform": "B站", "title": "AI 作品", "url": URL.replace("https:", "http:"), "ts": 0}]})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["metrics_written"], 1)
        point, = self.client.get(f"/api/works/B站/{WORK_ID}/history").json()["points"]
        self.assertEqual((point["ts"], point["views"], point["engagement"]), (0, None, None))

    def test_ingest_rejects_invalid_payloads_and_missing_topic(self):
        path = f"/api/topics/{self.post_topic().json()['id']}/ingest"
        work = {"platform": "B站", "work_id": WORK_ID, "title": "AI"}
        board = {"platform": "B站", "title": "AI", "rank": 1}
        for payload in ({}, {"works": [], "boards": []}, {"works": None}, {"source": 1, "works": [work]},
                        {"source": "x" * 65, "works": [work]}, {"works": [work] * 201}, {"boards": [board] * 201},
                        {"works": [work], "unexpected": True}, {"works": work},
                        {"works": [work, {"platform": "B站", "title": "缺少 ID"}]},
                        {"works": [{"platform": "微博", "title": "平台不匹配", "url": URL}]}):
            with self.subTest(fields=list(payload)):
                self.assertEqual(self.client.post(path, json=payload).status_code, 422)
        for fields in ({"platform": "HN"}, {"title": " <b> </b> "}, {"views": -1}, {"comments": "10"},
                       {"ts": 2.0}, {"published": -1}, {"likes": True}, {"collects": None}, {"pin": 1},
                       {"work_id": ""}, {"url": "ftp://example.com"}, {"url": "https://"},
                       {"url": "https://user:pass@example.com/"}, {"extra": "no"}):
            with self.subTest(work_fields=fields):
                self.assertEqual(self.client.post(path, json={"works": [work | fields]}).status_code, 422)
        for fields in ({"rank": 0}, {"rank": True}, {"heat": -1}, {"title": " "}, {"url": "javascript:alert(1)"}):
            with self.subTest(board_fields=fields):
                self.assertEqual(self.client.post(path, json={"boards": [board | fields]}).status_code, 422)
        self.assertEqual(self.client.post("/api/topics/999999/ingest", json={"works": [work]}).status_code, 404)
        self.assertEqual(self.client.get("/api/runs").json()["items"], [])
        self.assertEqual(self.client.get(f"/api/works/B站/{WORK_ID}/history").status_code, 404)

    def test_ingest_rolls_back_if_aggregation_fails(self):
        topic_id = self.post_topic().json()["id"]
        with patch("tracker.analytics.aggregate_topic", side_effect=RuntimeError("aggregation failed")):
            response = self.client.post(f"/api/topics/{topic_id}/ingest", json={
                "works": [{"platform": "B站", "title": "AI 作品", "work_id": WORK_ID, "likes": 4}],
                "boards": [{"platform": "B站", "title": "AI 榜单", "rank": 1}],
            })
        self.assertEqual(response.status_code, 500)
        with self.db.connect() as conn:
            for table in ("tracked_works", "topic_works", "work_metrics", "board_snapshots",
                          "collector_runs", "topic_timeseries"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)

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
        with patch("tracker.analytics.now_ts", return_value=now_ts() + HOUR):
            payload = self.client.get(path+"/curves", params={"range": "24h", "metric": "delta_comments",
                                      "platforms": "B站"}).json()
        points = [point for point in payload["series"]["B站"] if point["value"] is not None]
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
