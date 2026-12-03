import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from radar import SCHEMA as LEGACY_SCHEMA
from tracker import METRICS, PLATFORMS, ROOT, engagement
from tracker.adapters.base import BoardEntry, MetricPoint, NormalizedWork
from tracker.analytics import (MAX_GAP, aggregate_topic, bucket_deltas, counter_deltas, curves,
                               detect_peaks, empty_bucket, list_works, normalized_index, topic_summary)
from tracker.db import DAY, HOUR, Database


def observation(ts, **values):
    return dict.fromkeys(METRICS) | values | {"ts": ts}


class TrackerAnalyticsTests(unittest.TestCase):
    def test_engagement_nulls_zero_and_weights(self):
        self.assertIsNone(engagement({"views": 120}))
        self.assertEqual(engagement({"likes": 0, "comments": None}), 0)
        self.assertEqual(engagement({"likes": 4, "comments": 5, "shares": 3, "collects": 2, "danmaku": 6}), 31)

    def test_rollback_missing_counter_and_large_gaps(self):
        points = [observation(110, comments=9), observation(100, comments=10, likes=12),
                  observation(120, comments=12, likes=21), observation(121+MAX_GAP, comments=1000)]
        changes = list(counter_deltas(points))
        self.assertIn(("comments", 100, 110, 0), changes)
        self.assertIn(("comments", 110, 120, 3), changes)
        self.assertIn(("likes", 100, 120, 9), changes)
        self.assertEqual(len(changes), 3)
        self.assertEqual(bucket_deltas(points, 1)[120]["engagement"], 18)

    def test_growth_is_allocated_by_elapsed_time_and_conserved(self):
        points = [observation(HOUR//2, views=20, comments=20), observation(HOUR*3//2, views=60, comments=26)]
        buckets = bucket_deltas(points, HOUR)
        self.assertEqual(set(buckets), {0, HOUR})
        for bucket in buckets.values():
            self.assertEqual((bucket["views"], bucket["comments"], bucket["engagement"]), (20, 3, 9))
        self.assertEqual(bucket_deltas(points, DAY)[0]["views"], 40)
        self.assertEqual(bucket_deltas(points, HOUR, HOUR)[HOUR]["engagement"], 9)

    def test_weekly_topic_keeps_comparable_weekly_observations(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.sqlite")
            db.initialize()
            topic = db.create_topic(name="Weekly", keywords=["AI"], platforms=["B站"], interval_minutes=7*1440)
            start = 100*DAY
            with db.connect(write=True) as conn:
                db.attach(conn, topic["id"], NormalizedWork("B站", "work", "AI", ""), start)
                db.store_metric(conn, "B站", "work", start, MetricPoint(comments=0), "public")
                db.store_metric(conn, "B站", "work", start+7*DAY, MetricPoint(comments=7), "public")
                aggregate_topic(conn, topic)
                result = curves(conn, topic, "all", "day", "delta_comments", ["B站"])
                self.assertEqual([p["value"] for p in result["series"]["B站"]], [1]*7+[0])

    def test_index_strictly_increases_with_activity(self):
        for platform in PLATFORMS:
            with self.subTest(platform=platform):
                quiet = empty_bucket(platform, 0)
                self.assertEqual(normalized_index(platform, quiet), 0.0)
                for field in ("delta_engagement", "delta_views"):
                    values = [normalized_index(platform, quiet | {field: 100 * multiplier})
                              for multiplier in (1, 10, 100, 1000, 10**10)]
                    self.assertTrue(0 < values[0] < values[1] < values[2] < values[3] < values[4] < 100)
        hourly = empty_bucket("B站", 0) | {"delta_engagement": 100, "delta_views": 200}
        daily = hourly | {"delta_engagement": 2400, "delta_views": 4800}
        self.assertEqual(normalized_index("B站", hourly), normalized_index("B站", daily, DAY))
        self.assertNotEqual(normalized_index("B站", hourly), normalized_index("微博", hourly))

    def test_index_increases_with_better_rank_and_higher_heat(self):
        quiet = empty_bucket("微博", 0)
        ranks = [normalized_index("微博", quiet | {"board_best_rank": rank}) for rank in (50, 10, 1)]
        heats = [normalized_index("微博", quiet | {"board_max_heat": heat}) for heat in (100, 100_000, 10**10)]
        self.assertTrue(0 < ranks[0] < ranks[1] < ranks[2] < 100)
        self.assertTrue(0 < heats[0] < heats[1] < heats[2] < 100)

    def test_index_separates_real_topic_activity(self):
        bilibili = empty_bucket("B站", 0)
        peak = normalized_index("B站", bilibili | {"delta_engagement": 10439, "delta_views": 122983})
        drop = normalized_index("B站", bilibili | {"delta_engagement": 2714, "delta_views": 31216})
        quiet = normalized_index("B站", bilibili | {"delta_engagement": 105})
        self.assertLess(peak, 95)
        self.assertGreaterEqual(peak - drop, 5)
        self.assertGreaterEqual(drop - quiet, 5)

        weibo = empty_bucket("微博", 0)
        peak = normalized_index("微博", weibo | {"delta_engagement": 744.7, "board_best_rank": 12,
                                                 "board_max_heat": 292584})
        drop = normalized_index("微博", weibo | {"delta_engagement": 224.3, "board_best_rank": 13,
                                                 "board_max_heat": 457815})
        board_only = normalized_index("微博", weibo | {"board_best_rank": 10, "board_max_heat": 277620})
        self.assertLess(peak, 95)
        self.assertGreaterEqual(peak - drop, 5)
        self.assertGreaterEqual(drop - board_only, 5)

        xiaohongshu = empty_bucket("小红书", 0)
        high = normalized_index("小红书", xiaohongshu | {"delta_engagement": 13})
        low = normalized_index("小红书", xiaohongshu | {"delta_engagement": 4.9})
        self.assertGreaterEqual(low, 10)
        self.assertGreaterEqual(high - low, 5)

    def test_detect_peaks(self):
        peaks = detect_peaks({"微博": [{"ts": i, "value": v} for i, v in enumerate([1, 6, 6, 2, 4, 2])]})
        self.assertEqual([peak["ts"] for peak in peaks], [1, 4])

    def test_reaggregate_cli_rebuilds_all_topics_without_importing_legacy_data(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.sqlite")
            db.initialize()
            start = 100 * DAY
            active = db.topics()[0]
            archived = db.create_topic(name="Archived", keywords=["AI"], platforms=["B站"], status="archived")
            with db.connect(write=True) as conn:
                work = NormalizedWork("B站", "work", "AI video", "")
                db.attach(conn, active["id"], work, start)
                db.attach(conn, archived["id"], work, start)
                db.store_metric(conn, "B站", "work", start, MetricPoint(likes=0), "public")
                db.store_metric(conn, "B站", "work", start + HOUR, MetricPoint(likes=10439), "public")
                for topic in (active, archived):
                    aggregate_topic(conn, topic)
                conn.execute("UPDATE topic_timeseries SET normalized_index=100")
            # Add unimported legacy data after tracker initialization.
            with db.connect(write=True) as conn:
                conn.executescript(LEGACY_SCHEMA)
                conn.execute("INSERT INTO samples VALUES (?,?,?,?)", ("B站", "work", start + 2 * HOUR, 50))

            result = subprocess.run([sys.executable, str(ROOT / "radar_cli.py"), "--db", str(db.path), "reaggregate"],
                                    capture_output=True, encoding="utf-8", timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"topics": 2, "rows": 6})
            with db.connect() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_metrics").fetchone()[0], 2)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 1)
                for topic in (active, archived):
                    rows = conn.execute("""SELECT * FROM topic_timeseries WHERE topic_id=?
                                           ORDER BY granularity, bucket_ts""", (topic["id"],)).fetchall()
                    self.assertEqual([row["granularity"] for row in rows], ["day", "hour", "hour"])
                    for row in rows:
                        width = DAY if row["granularity"] == "day" else HOUR
                        self.assertEqual(row["normalized_index"], normalized_index("B站", row, width))

    def test_hour_day_raw_and_drilldown_match_metric_inputs(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.sqlite")
            db.initialize()
            start = 100 * DAY
            topic = db.create_topic(name="样本", keywords=["AI"], exclude=["排除"], platforms=["B站", "微博"])
            work = NormalizedWork("B站", "work", "AI 作品", "", author="作者")
            with db.connect(write=True) as conn:
                db.attach(conn, topic["id"], work, start)
                db.store_metric(conn, "B站", "work", start+HOUR//2, MetricPoint(comments=10), "legacy")
                db.store_metric(conn, "B站", "work", start+HOUR*3//2, MetricPoint(comments=20), "legacy")
            db.save_boards([BoardEntry("微博", start+HOUR, "AI 话题", 2, 4000),
                            BoardEntry("微博", start+HOUR, "AI 排除", 1, 50000)])
            with db.connect(write=True) as conn:
                self.assertEqual(aggregate_topic(conn, topic), 5)
                hourly = curves(conn, topic, "all", "hour", "delta_comments", topic["platforms"])
                daily = curves(conn, topic, "all", "day", "delta_comments", topic["platforms"])
                raw = curves(conn, topic, "all", "raw", "delta_comments", topic["platforms"])
                rank = curves(conn, topic, "all", "hour", "board_rank", ["微博"])
                views = curves(conn, topic, "all", "hour", "delta_views", ["B站"])
                self.assertEqual([point["value"] for point in hourly["series"]["B站"]], [5, 5])
                self.assertEqual(daily["series"]["B站"], [{"ts": start, "value": 10}])
                self.assertEqual([point["value"] for point in raw["series"]["B站"]], [None, 0, 10])
                self.assertEqual(rank["series"]["微博"][0]["value"], 2)
                self.assertEqual(rank["peaks"][0]["value"], 2)
                self.assertTrue(all(point["value"] is None for point in views["series"]["B站"]))
                works = list_works(conn, topic, ["B站"], "hour", start+HOUR, "delta", 4, "delta_comments")
                self.assertEqual((works[0]["title"], works[0]["delta_comments"], works[0]["delta_engagement"]),
                                 ("AI 作品", 5, 15))
                summary = topic_summary(conn, topic, start+2*HOUR)
                self.assertEqual((summary["tracked_works"], summary["delta_engagement"], summary["board_best_rank"]),
                                 (1, 30, 2))
