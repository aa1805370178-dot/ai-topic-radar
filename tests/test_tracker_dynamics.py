import tempfile
import unittest
from pathlib import Path

from tracker.adapters.base import MetricPoint, NormalizedWork
from tracker.db import DAY, HOUR, Database
from tracker.dynamics import LIFECYCLE_LABELS, TopicDynamics, lifecycle


class TopicDynamicsTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Database(Path(folder) / "radar.sqlite")
        self.db.initialize()
        self.topic = self.db.topics()[0]
        self.end = 100 * DAY

    def add(self, conn, work_id, author, published_hour, points=(), *, platform="B站", author_id="", followers=None):
        published = self.end + published_hour * HOUR
        work = NormalizedWork(platform, work_id, "AI 作品", "", author=author, published=published,
                              author_id=author_id, follower_count=followers)
        self.db.attach(conn, self.topic["id"], work, published)
        for hour, views, likes in points:
            self.db.store_metric(conn, platform, work_id, self.end + hour * HOUR, MetricPoint(views=views, likes=likes),
                                 "fixture")

    def test_equal_windows_topic_subset_and_author_diffusion(self):
        with self.db.connect(write=True) as conn:
            self.add(conn, "core", "原作者", -10, [(-12, 0, 0), (-6, 60, 60), (0, 180, 180)])
            self.add(conn, "new-1", "同作者旧名", -4, author_id="shared")
            self.add(conn, "new-2", "同作者新名", -3, author_id="shared")
            self.add(conn, "weibo", "微博作者", -1, platform="微博")
            dynamics = TopicDynamics(conn, self.topic, "24h", self.end)
            result = dynamics.metrics()
            cluster = dynamics.metrics([("B站", "core"), ("B站", "new-1")])
            week = TopicDynamics(conn, self.topic, "7d", self.end).metrics()
        self.assertEqual(result["metadata"]["comparison_hours"], 6)
        self.assertEqual(week["metadata"]["comparison_hours"], 24)
        self.assertEqual(result["new_works_velocity"], 4 / 24)
        self.assertEqual(week["new_works_velocity"], 4 / 168)
        self.assertEqual(result["delta_views_per_hour"], 20)
        self.assertEqual(result["view_growth_rate"], 1)
        self.assertEqual(result["engagement_growth_rate"], 1)
        self.assertIsNone(result["platform_traffic"]["微博"]["delta_views_per_hour"])
        self.assertEqual((result["traffic_acceleration"], result["view_acceleration"]), (10, 10))
        self.assertEqual((result["unique_author_growth"], result["unique_author_growth_rate"],
                          result["total_unique_authors"]), (2, 2, 3))
        self.assertEqual(result["cross_platform_spread_rate"], .5)
        self.assertEqual(result["active_platforms"], ["B站", "微博"])
        self.assertEqual(result["non_leading_platform_share"], .25)
        self.assertEqual((result["small_author_median_views"], result["baseline_median_views"],
                          result["small_author_excess_views_ratio"]), (20, 10, 2))
        self.assertEqual(result["content_supply_growth_rate"], 2)
        self.assertEqual((result["saturation_status"], result["lifecycle_stage"]), ("balanced", "exploding"))
        self.assertEqual((cluster["new_works_velocity"], cluster["unique_author_growth"],
                          cluster["cross_platform_spread_rate"]), (2 / 24, 1, .25))
        self.assertIn("新作者 2 位", result["lifecycle_reason"])

    def test_no_views_uses_engagement_and_retains_measured_zero(self):
        with self.db.connect(write=True) as conn:
            self.add(conn, "weibo", "作者", -10, [(-12, None, 0), (-6, None, 60), (0, None, 120)], platform="微博")
            self.add(conn, "quiet", "作者", -10, [(-12, 0, None), (-6, 0, None), (0, 0, None)])
            dynamics = TopicDynamics(conn, self.topic, "24h", self.end)
            result = dynamics.metrics([("微博", "weibo")])
            flat = dynamics.metrics([("B站", "quiet")])
        self.assertIsNone(result["delta_views_per_hour"])
        self.assertIsNone(result["view_growth_rate"])
        self.assertIsNone(result["view_acceleration"])
        self.assertEqual(result["small_author_excess_engagement_ratio"], 1)
        self.assertEqual((result["engagement_growth_rate"], result["traffic_acceleration"]), (0, 0))
        self.assertEqual((flat["delta_views_per_hour"], flat["view_acceleration"]), (0, 0))
        self.assertIsNone(flat["view_growth_rate"])

    def test_follower_stratification_excludes_top_account(self):
        with self.db.connect(write=True) as conn:
            self.add(conn, "small", "小作者", -10, [(-12, 0, None), (-6, 60, None), (0, 240, None)], followers=100)
            self.add(conn, "large", "头部", -10, [(-12, 0, None), (-6, 60, None), (0, 660, None)], followers=90000)
            result = TopicDynamics(conn, self.topic, "24h", self.end).metrics()
        self.assertEqual(result["small_author_excess_views_ratio"], 3)
        self.assertEqual(result["small_author_by_platform"]["B站"]["views"]["sample_authors"], 1)

    def test_high_coverage_with_one_stray_post_is_imbalanced(self):
        with self.db.connect(write=True) as conn:
            for index in range(99):
                self.add(conn, str(index), "同一作者", -2)
            self.add(conn, "stray", "同名作者", -2, platform="微博")
            result = TopicDynamics(conn, self.topic | {"platforms": ["B站", "微博"]}, "24h", self.end).metrics()
        self.assertEqual(result["cross_platform_spread_rate"], 1)
        self.assertAlmostEqual(result["non_leading_platform_share"], .01)
        self.assertEqual(result["unique_author_growth"], 2)

    def test_supply_demand_verdicts_follow_per_work_traffic(self):
        with self.db.connect(write=True) as conn:
            self.add(conn, "rise", "升", -10, [(-12, None, 0), (-6, None, 60), (0, None, 240)], platform="微博")
            self.add(conn, "steady", "升", -2, platform="微博")
            self.add(conn, "fall", "降", -10, [(-12, None, 0), (-6, None, 120), (0, None, 180)])
            self.add(conn, "surge-1", "降", -3)
            self.add(conn, "surge-2", "降", -2)
            dynamics = TopicDynamics(conn, self.topic, "24h", self.end)
            rise = dynamics.metrics([("微博", "rise"), ("微博", "steady")])
            fall = dynamics.metrics([("B站", "fall"), ("B站", "surge-1"), ("B站", "surge-2")])
        self.assertEqual(rise["saturation_status"], "undersupplied")
        self.assertEqual(fall["saturation_status"], "saturating")
        self.assertEqual((fall["content_supply_growth_rate"], fall["per_work_traffic_growth_rate"]), (1, -.5))
        self.assertEqual(fall["traffic_acceleration"], -10)
        self.assertEqual(fall["lifecycle_stage"], "declining")

    def test_all_lifecycle_stages_and_numeric_rationales(self):
        base = dict(delta_engagement_per_hour=20, delta_views_per_hour=None, engagement_growth_rate=0,
                    view_growth_rate=None, traffic_acceleration=0, view_acceleration=None,
                    unique_author_growth=0, cross_platform_spread_rate=.5, content_supply_growth_rate=0,
                    spike_ratio=1, new_works_velocity=.5, recent_supply_velocity=.5)
        stages = {
            "emerging": {"engagement_growth_rate": None, "unique_author_growth": 1},
            "exploding": {"engagement_growth_rate": .8, "traffic_acceleration": 8, "unique_author_growth": 3},
            "peaking": {},
            "declining": {"engagement_growth_rate": -.3, "traffic_acceleration": -3},
            "dormant": {"delta_engagement_per_hour": None, "new_works_velocity": 0, "recent_supply_velocity": 0},
        }
        for stage, values in stages.items():
            with self.subTest(stage=stage):
                result = lifecycle(base | values)
                self.assertEqual(result["lifecycle_stage"], stage)
                self.assertEqual(result["lifecycle_label"], LIFECYCLE_LABELS[stage])
                self.assertIn("平台覆盖 50%", result["lifecycle_reason"])
