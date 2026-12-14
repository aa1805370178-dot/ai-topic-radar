import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from radar import SCHEMA as LEGACY_SCHEMA
from tracker import METRICS, PLATFORMS, ROOT, engagement
from tracker.adapters.base import BoardEntry, MetricPoint, NormalizedWork
from tracker.analytics import (COVERAGE, MAX_GAP, aggregate_topic, bucket_deltas, counter_deltas, curves,
                               detect_peaks, empty_bucket, list_works, normalized_index, topic_summary)
from tracker.clustering import traffic_rollup
from tracker.creator_metrics import LIFECYCLE_LABELS, TopicDynamics, lifecycle_stage
from tracker.db import DAY, HOUR, Database


def observation(ts, **values):
    return dict.fromkeys(METRICS) | values | {"ts": ts}


class TopicDynamicsTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Database(Path(folder) / "metrics.sqlite")
        self.db.initialize()
        self.topic = self.db.create_topic(name="创作者", keywords=["AI"], platforms=["B站", "微博", "小红书"])
        self.end = 100 * DAY
        self.split = self.end - 2 * HOUR
        self.start = self.split - 6 * HOUR

    def add(self, conn, key, author, added, points=(), *, platform="B站", published=0, author_id="", in_topic=True):
        if in_topic:
            work = NormalizedWork(platform, key, key, "", author=author, published=published, author_id=author_id)
            self.db.attach(conn, self.topic["id"], work, added)
        for ts, counters in points:
            self.db.store_metric(conn, platform, key, ts, MetricPoint(**counters), "fixture")

    def test_all_metrics_use_complete_windows_and_platform_wide_baseline(self):
        with self.db.connect(write=True) as conn:
            self.add(conn, "lead", "主创", self.start - 1,
                     [(self.start, {"views": 0}), (self.split, {"views": 60}), (self.end, {"views": 120})])
            self.add(conn, "small", "同名", self.split + 1,
                     [(self.split + 1, {"views": 10}), (self.end, {"views": 30}), (self.end + 1, {"views": 3000})],
                     author_id="one-account")
            self.add(conn, "repeat", "改名", self.split + 2, published=self.split, author_id="one-account")
            self.add(conn, "weibo-new", "同名", self.split + 3, platform="微博")
            self.add(conn, "weibo-prior", "基线作者", self.start, platform="微博")
            self.add(conn, "masked", "***", self.start + 1)
            self.add(conn, "current-hour", "暂不纳入", self.end)
            self.add(conn, "disabled", "停用平台", self.split, platform="抖音")
            self.add(conn, "other-topic", "外部作者", self.start,
                     [(self.start, {"views": 0}), (self.split, {"views": 12})], in_topic=False)
            dynamics = TopicDynamics(conn, self.topic, self.end)
            result = dynamics.metrics()
            self.assertEqual(result, topic_summary(conn, self.topic, self.end)["metrics"])
        self.assertEqual(result["window_end"], self.end)
        self.assertEqual(result["new_works_velocity"], 1.5)
        self.assertEqual((result["views_growth_rate"], result["views_per_hour"], result["views_growth_ratio"]), (40, 40, 4))
        self.assertEqual((result["traffic_acceleration"], result["acceleration_ratio"]), (.005, 3))
        self.assertEqual((result["new_authors_growth"], result["author_growth_rate"]), (2, 6))
        self.assertEqual((result["active_platforms"], result["active_platforms_count"], result["enabled_platforms_count"]),
                         (["B站", "微博"], 2, 3))
        self.assertEqual(result["cross_platform_spread"], .6667)
        self.assertEqual((result["small_creator_outperformance"], result["outperformance_basis"]), (1.6667, "views"))
        self.assertEqual((result["supply_growth_rate"], result["supply_saturation_index"]), (4.5, 2.5))
        self.assertEqual((result["lifecycle_stage"], result["lifecycle_label"]), ("saturated", "饱和期"))
        subgroup = dynamics.metrics([("B站", "small"), ("B站", "repeat")])
        self.assertEqual((subgroup["new_authors_growth"], subgroup["new_works_velocity"]), (1, 1))
        self.assertEqual((subgroup["supply_recent_works"], subgroup["supply_baseline_works"]), (2, 0))
        self.assertIsNone(subgroup["supply_growth_rate"])
        self.assertIsNone(subgroup["supply_saturation_index"])

    def test_engagement_fallback_and_observed_zero_views(self):
        with self.db.connect(write=True) as conn:
            for key, count in (("lead", 260), ("small", 100)):
                self.add(conn, key, key, self.start - HOUR,
                         [(self.start, {"likes": 0}), (self.split, {"likes": 60}), (self.end, {"likes": count})],
                         platform="微博")
            result = TopicDynamics(conn, self.topic, self.end).metrics()
            self.assertIsNone(result["views_per_hour"])
            self.assertIsNone(result["views_growth_ratio"])
            self.assertEqual((result["small_creator_outperformance"], result["outperformance_basis"]), (2, "engagement"))
            self.assertEqual(result["lifecycle_stage"], "exploding")
            self.add(conn, "zero", "零播放", self.start - 1,
                     [(self.start, {"views": 0}), (self.split, {"views": 12}), (self.end, {"views": 12})])
            measured = TopicDynamics(conn, self.topic, self.end).metrics([("B站", "zero")])
        self.assertEqual((measured["views_per_hour"], measured["views_growth_ratio"]), (0, 0))
        self.assertLess(measured["traffic_acceleration"], 0)
        self.assertEqual(measured["acceleration_ratio"], -1)
        self.assertEqual(measured["lifecycle_label"], "衰退期")
        self.assertIsNone(measured["small_creator_outperformance"])
        self.assertIsNone(measured["outperformance_basis"])

    def test_historical_author_medians_exclude_top_tier_even_when_not_the_lead(self):
        with self.db.connect(write=True) as conn:
            for author in range(5):
                for work in range(3):
                    self.add(conn, f"history-{author}-{work}", f"作者{author}", self.start - DAY,
                             [(self.start - HOUR, {"views": (author + 1) * 100 + work})])
            for author, gain in ((0, 80), (4, 40)):
                self.add(conn, f"current-{author}", f"作者{author}", self.start - DAY,
                         [(self.start, {"views": 0}), (self.split, {"views": 60}), (self.end, {"views": 60 + gain})])
            result = TopicDynamics(conn, self.topic, self.end).metrics([("B站", "current-0"), ("B站", "current-4")])
        self.assertEqual((result["small_creator_outperformance"], result["outperformance_basis"]), (4, "views"))

    def test_returning_author_and_late_discovery_do_not_inflate_supply_or_diffusion(self):
        with self.db.connect(write=True) as conn:
            self.add(conn, "old", "作者", self.split + 1, published=self.start - DAY)
            self.add(conn, "new", "作者", self.split + 2)
            self.add(conn, "future", "下一小时", self.end)
            result = TopicDynamics(conn, self.topic, self.end + 42).metrics()
        self.assertEqual((result["new_works_velocity"], result["new_authors_growth"]), (.5, 0))
        self.assertIsNone(result["traffic_acceleration"])
        self.assertEqual(result["lifecycle_label"], "萌芽期")

    def test_lifecycle_transitions_and_chinese_labels(self):
        defaults = dict(recent_traffic=0, prior_traffic=None, acceleration_ratio=None, works_velocity=0,
                        new_authors=0, dividend=None, supply_growth=None, saturation=None)
        sequence = [
            ("quiet", "平静期", {}),
            ("emerging", "萌芽期", dict(works_velocity=.5, new_authors=1)),
            ("exploding", "爆发期", dict(recent_traffic=3, prior_traffic=2, acceleration_ratio=.5, new_authors=2)),
            ("exploding", "爆发期", dict(recent_traffic=3, dividend=1.51)),
            ("peaking", "高峰期", dict(recent_traffic=3, prior_traffic=3, acceleration_ratio=0, dividend=1.5)),
            ("saturated", "饱和期", dict(recent_traffic=3, prior_traffic=3, supply_growth=1.25, saturation=.5)),
            ("declining", "衰退期", dict(recent_traffic=3, prior_traffic=4, acceleration_ratio=-.25)),
            ("quiet", "平静期", dict(recent_traffic=None, prior_traffic=3)),
        ]
        for stage, label, values in sequence:
            with self.subTest(stage=stage, values=values):
                actual, reason = lifecycle_stage(**(defaults | values))
                self.assertEqual((actual, LIFECYCLE_LABELS[actual]), (stage, label))
                self.assertTrue(reason)



class TrackerAnalyticsTests(unittest.TestCase):
    def test_legacy_comment_only_trailing_hour_is_unknown_but_measured_zero_survives(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "test.sqlite")
            db.initialize()
            topic = db.topics()[0]
            trailing = 1796281200
            with db.connect(write=True) as conn:
                for i in range(27):
                    work = NormalizedWork("B站", f"legacy-{i}", "AI 作品", "")
                    db.attach(conn, topic["id"], work, trailing, source="legacy_import")
                    db.store_metric(conn, "B站", work.work_id, trailing, MetricPoint(comments=5), "legacy_samples")
                work = NormalizedWork("B站", "resampled", "AI 作品", "")
                db.attach(conn, topic["id"], work, trailing - HOUR)
                for ts, count in ((trailing - HOUR, 10), (trailing, 200)):
                    db.store_metric(conn, "B站", work.work_id, ts - 1, MetricPoint(views=count), "resample")
                aggregate_topic(conn, topic)
                args = (topic["id"], "B站", trailing)
                row = conn.execute("""SELECT * FROM topic_timeseries WHERE topic_id=? AND platform=?
                    AND granularity='hour' AND bucket_ts=?""", args).fetchone()
                self.assertEqual((row["tracked_works"], row["delta_views"], row["delta_engagement"]), (27, 0, 0))
                self.assertIsNone(row["normalized_index"])
                result = curves(conn, topic, "all", "hour", "normalized_index", ["B站"], trailing + 1)
                self.assertEqual(result["series"]["B站"][-1], {"ts": trailing, "value": None})
                self.assertGreater(result["series"]["B站"][-2]["value"], 0)
                for ts in (trailing + 1, trailing + 10):
                    db.store_metric(conn, "B站", "legacy-0", ts, MetricPoint(comments=5), "resample")
                aggregate_topic(conn, topic)
                result = curves(conn, topic, "all", "hour", "normalized_index", ["B站"], trailing + HOUR)
                self.assertEqual(result["series"]["B站"][-1], {"ts": trailing, "value": 0.0})

    def test_current_hour_distinguishes_snapshots_zero_growth_and_partial_rate(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        db = Database(Path(folder) / "test.sqlite")
        db.initialize()
        topic = db.topics()[0]
        current = 100 * DAY
        platform = "B站"
        with db.connect(write=True) as conn:
            def series(metric, elapsed):
                result = curves(conn, topic, "all", "hour", metric, [platform], current + elapsed)
                return {point["ts"]: point["value"] for point in result["series"][platform]}

            db.attach(conn, topic["id"], NormalizedWork(platform, "flat", "AI", ""), current - HOUR)
            for ts in (current - HOUR, current):
                db.store_metric(conn, platform, "flat", ts, MetricPoint(likes=20), "resample")
            db.attach(conn, topic["id"], NormalizedWork(platform, "new", "AI", ""), current + 30)
            db.store_metric(conn, platform, "new", current + 30, MetricPoint(likes=50), "discovery")
            aggregate_topic(conn, topic)
            row = conn.execute("""SELECT coverage, normalized_index FROM topic_timeseries
                WHERE topic_id=? AND platform=? AND granularity='hour' AND bucket_ts=?""",
                               (topic["id"], platform, current)).fetchone()
            self.assertTrue(row["coverage"] & COVERAGE["total_engagement"])
            self.assertFalse(row["coverage"] & COVERAGE["delta_engagement"])
            self.assertIsNone(row["normalized_index"])
            for metric in ("normalized_index", "delta_engagement"):
                self.assertEqual(series(metric, 55 * 60), {current - HOUR: 0.0, current: None})
            self.assertEqual(series("total_engagement", 55 * 60)[current], 70)

            db.store_metric(conn, platform, "flat", current + 60, MetricPoint(likes=20), "resample")
            aggregate_topic(conn, topic)
            for metric in ("normalized_index", "delta_engagement"):
                self.assertIsNone(series(metric, 55 * 60)[current])
                self.assertEqual(series(metric, HOUR)[current], 0.0)

            db.store_metric(conn, platform, "flat", current + 120, MetricPoint(likes=22), "resample")
            db.store_metric(conn, platform, "flat", current + 55 * 60, MetricPoint(likes=75), "resample")
            aggregate_topic(conn, topic)
            for metric in ("normalized_index", "delta_engagement"):
                for elapsed in (120, 599):
                    self.assertIsNone(series(metric, elapsed)[current])
            self.assertEqual(series("delta_engagement", 600)[current], 2)
            self.assertEqual(series("delta_engagement", 55 * 60)[current], 55)
            hourly = empty_bucket(platform, current) | {"delta_engagement": 60}
            self.assertAlmostEqual(series("normalized_index", 55 * 60)[current], normalized_index(platform, hourly))

    def test_current_utc_day_normalizes_by_elapsed_hours(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        db = Database(Path(folder) / "test.sqlite")
        db.initialize()
        topic = db.topics()[0]
        current = 100 * DAY
        with db.connect(write=True) as conn:
            work = NormalizedWork("B站", "daily", "AI", "")
            db.attach(conn, topic["id"], work, current - DAY)
            for ts, likes in ((current - DAY, 0), (current, 240), (current + HOUR, 250), (current + 2 * HOUR, 260)):
                db.store_metric(conn, work.platform, work.work_id, ts, MetricPoint(likes=likes), "resample")
            aggregate_topic(conn, topic)
            result = curves(conn, topic, "all", "day", "normalized_index", [work.platform], current + 2 * HOUR)
            previous, today = result["series"][work.platform]
            self.assertGreater(today["value"], 0)
            self.assertAlmostEqual(today["value"], previous["value"])

    def test_cluster_sparkline_omits_unmeasured_current_hour(self):
        current = 100 * DAY
        key = ("B站", "work")
        totals = {current - HOUR: {"likes": 4}, current: {"likes": 5}}
        changes = {current - HOUR: {"engagement": 1}}
        histories = {key: ({"platform": "B站", "author": "作者"}, totals, changes)}
        for now in (current + 600, current + HOUR):
            series, _, _ = traffic_rollup(histories, [key], now)
            self.assertEqual([point[0] for point in series], [current - HOUR])
        changes[current] = {"engagement": 0}
        series, _, _ = traffic_rollup(histories, [key], current + 600)
        self.assertEqual(series[-1][:2], (current, 0))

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
                self.assertEqual([p["value"] for p in result["series"]["B站"]], [1]*7+[None])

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
                    for row in rows[:-1]:
                        width = DAY if row["granularity"] == "day" else HOUR
                        expected = normalized_index("B站", row, width)
                        self.assertEqual(row["normalized_index"], expected)
                    self.assertIsNone(rows[-1]["normalized_index"])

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
                self.assertEqual([point["value"] for point in raw["series"]["B站"]], [None, None, 10])
                self.assertEqual(rank["series"]["微博"][0]["value"], 2)
                self.assertEqual(rank["peaks"][0]["value"], 2)
                self.assertTrue(all(point["value"] is None for point in views["series"]["B站"]))
                works = list_works(conn, topic, ["B站"], "hour", start+HOUR, "delta", 4, "delta_comments")
                self.assertEqual((works[0]["title"], works[0]["delta_comments"], works[0]["delta_engagement"]),
                                 ("AI 作品", 5, 15))
                summary = topic_summary(conn, topic, start+2*HOUR)
                self.assertEqual((summary["tracked_works"], summary["delta_engagement"], summary["board_best_rank"]),
                                 (1, 30, 2))
