import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from radar import SCHEMA as LEGACY_SCHEMA
from tracker.adapters.base import MetricPoint, NormalizedWork
from tracker.db import DAY, HOUR, TIER_BUDGETS, Database, now_ts


class TrackerDBTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Database(Path(self.directory.name) / "radar.sqlite")
        self.now = now_ts()

    def test_wal_foreign_keys_and_empty_bootstrap(self):
        self.assertTrue(self.db.initialize()["bootstrapped"])
        self.assertFalse(self.db.initialize()["bootstrapped"])
        self.assertEqual(len(self.db.topics()), 1)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"topics", "topic_works", "work_metrics", "topic_timeseries",
                             "board_snapshots", "collector_runs"}.issubset(tables))

    def test_migrate_legacy_rows_idempotently_and_keep_originals(self):
        from boards import SCHEMA as BOARD_SCHEMA

        with closing(sqlite3.connect(self.db.path)) as conn, conn:
            conn.executescript(LEGACY_SCHEMA + BOARD_SCHEMA)
            for key, when in (("recent", self.now-HOUR), ("old", self.now-9*DAY)):
                conn.execute("INSERT INTO works VALUES (?,?,?,?,?,?,?,?,?)",
                             ("B站", key, "author", "AI 视频", "https://www.bilibili.com/video/"+key,
                              when, "", when, when))
                conn.execute("INSERT INTO samples VALUES (?,?,?,?)", ("B站", key, when, 10))
            conn.execute("INSERT INTO board_items VALUES (?,?,?,?,?)",
                         ("微博", self.now, "人工智能", 2, "https://weibo.com/?token=private"))
            tables = ("works", "samples", "board_items", "runs", "signals", "boards", "sent", "clock_state")
            before = {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in tables}

        self.assertEqual(self.db.initialize(), {"samples": 2, "board_items": 1, "works": 2, "bootstrapped": True})
        topic = self.db.topics()[0]
        self.assertIn("AI", topic["keywords"])
        with self.db.connect(write=True) as conn:
            self.assertEqual([tuple(row) for row in conn.execute("SELECT work_id,source FROM topic_works")],
                             [("recent", "legacy_import")])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM topic_timeseries WHERE granularity='hour'").fetchone()[0],
                             2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM topic_timeseries WHERE granularity='day'").fetchone()[0],
                             2)
            point = conn.execute("SELECT * FROM work_metrics WHERE work_id='recent'").fetchone()
            self.assertEqual((point["comments"], point["engagement"], point["raw_source"]), (10, 30, "legacy_samples"))
            board = conn.execute("SELECT * FROM board_snapshots").fetchone()
            self.assertEqual((board["rank"], board["heat"], board["url"]), (2, None, "https://weibo.com/"))
            self.db.store_metric(conn, "B站", "recent", self.now-HOUR, MetricPoint(likes=5, comments=12), "public")

        self.assertEqual(self.db.initialize(), {"samples": 0, "board_items": 0, "works": 0, "bootstrapped": False})
        with closing(sqlite3.connect(self.db.path)) as conn:
            self.assertEqual(before, {table: conn.execute(f"SELECT * FROM {table}").fetchall() for table in tables})
            self.assertEqual(conn.execute("SELECT comments FROM work_metrics WHERE work_id='recent'").fetchone()[0], 12)

    def test_topic_crud_keeps_global_metrics_and_pin_keeps_metadata(self):
        self.db.initialize()
        topic = self.db.create_topic(name="追踪测试", keywords=["测试"], platforms=["B站"])
        key = topic["id"]
        with self.db.connect(write=True) as conn:
            work = NormalizedWork("B站", "BV1Ab411c7ZZ", "测试作品", "https://www.bilibili.com/video/BV1Ab411c7ZZ")
            self.db.attach(conn, key, work, self.now)
            self.db.attach(conn, key, NormalizedWork("B站", work.work_id, work.work_id, work.url), self.now, pinned=True)
            self.db.store_metric(conn, "B站", work.work_id, self.now, MetricPoint(views=40, likes=4), "public")
            self.db.store_metric(conn, "B站", work.work_id, self.now, MetricPoint(comments=5), "public")
            self.assertEqual(conn.execute("SELECT title FROM tracked_works").fetchone()[0], "测试作品")
            self.assertEqual(conn.execute("SELECT engagement FROM work_metrics").fetchone()[0], 19)
        self.assertEqual(self.db.update_topic(key, {"interval_minutes": 12, "status": "paused"})["status"], "paused")
        self.assertTrue(self.db.delete_topic(key))
        self.assertIsNone(self.db.topic(key))
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM topic_works").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_metrics").fetchone()[0], 1)

    def test_queue_calculation_permits_other_platform_writes(self):
        self.db.initialize()
        topic = self.db.topics()[0]["id"]
        with self.db.connect(write=True) as conn:
            self.db.attach(conn, topic, NormalizedWork("B站", "test", "游戏", "", published=self.now), self.now)

        def concurrent_writer(*args):
            with self.db.connect(write=True, timeout=.1) as conn:
                conn.execute("UPDATE topic_works SET pinned=1 WHERE work_id='test'")
            return {}

        with patch("tracker.analytics.bucket_deltas", side_effect=concurrent_writer) as calculate:
            self.db.resampling_queue(topic, "B站", self.now)
            calculate.assert_called_once()

    def test_independent_queue_budgets_rotate_failures_and_keep_hot_and_pinned(self):
        self.db.initialize()
        topic = self.db.topics()[0]["id"]
        with self.db.connect(write=True) as conn:
            def add(key, age, pinned=False, added=None):
                self.db.attach(conn, topic, NormalizedWork("B站", key, key, "", published=self.now-age),
                               self.now-age if added is None else added, pinned=pinned)

            add("pinned-old", 45*DAY, True)
            add("stopped-old", 45*DAY)
            add("growing-old", 22*DAY)
            self.db.store_metric(conn, "B站", "growing-old", self.now-4*HOUR, MetricPoint(comments=2), "public")
            self.db.store_metric(conn, "B站", "growing-old", self.now-HOUR, MetricPoint(comments=12), "public")
            for index in range(36):
                add(f"hot-{index:02d}", DAY)
            for tier, age in (("warm", 5*DAY), ("cold", 19*DAY)):
                for index in range(TIER_BUDGETS[tier]+3):
                    add(f"{tier}-{index:02d}", age)

        first = self.db.resampling_queue(topic, "B站", self.now)
        self.assertEqual([row["work_id"] for row in first["pinned"]], ["pinned-old"])
        self.assertEqual(len(first["hot"]), 37)
        self.assertIn("growing-old", {row["work_id"] for row in first["hot"]})
        self.assertEqual(len(first["warm"]), 24)
        self.assertEqual(len(first["cold"]), 12)
        with self.db.connect(write=True) as conn:
            self.assertEqual(conn.execute("SELECT tracking_tier FROM topic_works WHERE work_id='stopped-old'").fetchone()[0],
                             "stopped")
            for tier in ("warm", "cold"):
                for row in first[tier]:
                    self.db.record_attempt(conn, topic, "B站", row["work_id"], self.now, sampled=False)
        second = self.db.resampling_queue(topic, "B站", self.now+HOUR)
        for tier in ("warm", "cold"):
            self.assertEqual(len(second[tier]), 3)
            self.assertTrue({row["work_id"] for row in first[tier]}.isdisjoint(row["work_id"] for row in second[tier]))
        self.assertEqual(len(second["hot"]), len(first["hot"]))

    def test_schedule_lease_and_discovery_counter(self):
        self.db.initialize()
        topic = self.db.topics()[0]["id"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(lambda token: (token, self.db.claim(topic, token, self.now)), ("a", "b")))
        self.assertEqual(sum(bool(value) for _, value in attempts), 1)
        token, lease = next((token, value) for token, value in attempts if value)
        self.assertTrue(lease["discover"])
        self.assertIsNone(self.db.claim(topic, "manual", self.now+10, force=True))
        self.db.finish(topic, token, self.now, completed=True, discovered=True)
        self.assertIsNone(self.db.claim(topic, "c", self.now+HOUR-1))
        self.assertFalse(self.db.claim(topic, "c", self.now+HOUR)["discover"])
        self.db.finish(topic, "c", self.now+HOUR, completed=True, discovered=False)
        self.assertTrue(self.db.claim(topic, "d", self.now+2*HOUR)["discover"])
        self.assertIsNone(self.db.claim(topic, "e", self.now+2*HOUR+179, force=True))
        self.assertIsNotNone(self.db.claim(topic, "e", self.now+2*HOUR+181, force=True))

    def test_long_sampling_interval_scales_cold_budget_to_pool_size(self):
        self.db.initialize()
        topic = self.db.create_topic(name="日更", keywords=["AI"], platforms=["B站"], interval_minutes=1440)
        with self.db.connect(write=True) as conn:
            for index in range(40):
                key = f"old-{index}"
                self.db.attach(conn, topic["id"], NormalizedWork("B站", key, key, "", published=self.now-20*DAY),
                               self.now-20*DAY)
        self.assertEqual(len(self.db.resampling_queue(topic["id"], "B站", self.now)["cold"]), 40)
