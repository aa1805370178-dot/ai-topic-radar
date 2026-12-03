import tempfile
import unittest
from pathlib import Path

from tracker import METRICS, engagement
from tracker.adapters.base import BoardEntry, MetricPoint, NormalizedWork
from tracker.analytics import (MAX_GAP, aggregate_topic, bucket_deltas, counter_deltas, curves,
                               detect_peaks, list_works, normalized_index, topic_summary)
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

    def test_index_bounds_platform_scales_and_peaks(self):
        quiet = {"delta_engagement": 0, "delta_views": 0, "board_max_heat": None, "board_best_rank": None}
        self.assertEqual(normalized_index("微博", quiet), 0)
        signal = quiet | {"delta_engagement": 100, "delta_views": 200}
        values = {name: normalized_index(name, signal) for name in ("B站", "微博", "抖音", "小红书")}
        self.assertTrue(all(0 < value < 100 for value in values.values()))
        self.assertGreater(len(set(values.values())), 1)
        self.assertGreater(normalized_index("微博", quiet | {"board_max_heat": 200, "board_best_rank": 1}), 0)
        self.assertEqual(normalized_index("抖音", quiet | {"delta_engagement": 10**10}), 100)
        peaks = detect_peaks({"微博": [{"ts": i, "value": v} for i, v in enumerate([1, 6, 6, 2, 4, 2])]})
        self.assertEqual([peak["ts"] for peak in peaks], [1, 4])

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
