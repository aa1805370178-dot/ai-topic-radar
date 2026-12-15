import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from tracker.db import HOUR, Database
from tracker.platform_trends import decide, panel_rate
from tracker.server import create_app
from tracker.site_ranks import multi_attachment
from tracker.topic_methods import cluster_keywords, diverse_examples


class ProductTests(unittest.TestCase):
    def test_ties_are_averaged_across_ndcg_boundary(self):
        from tracker.trend_audit import ndcg
        self.assertEqual(ndcg([3, 2, 1], [3, 2, 1]), 1)
        self.assertIsNone(ndcg([3, 2, 1], [0, 0, 0]))
        self.assertEqual(ndcg([1, 1], [4, 0], k=1), .5)
        self.assertEqual(ndcg([1, 1], [0, 4], k=1), .5)

    def test_missing_future_is_not_a_negative_label(self):
        from tracker.trend_audit import future_views
        points = [(0, {"views": 100}, "api"), (HOUR, {"views": 100}, "api")]
        self.assertEqual(future_views(points), 0)
        self.assertIsNone(future_views(points[:1]))
        self.assertIsNone(future_views(points[:1] + [(HOUR, {"views": 10}, "api")]))
        self.assertIsNone(future_views(points[:1] + [(HOUR, {"views": 300}, "other")]))

    def test_viral_and_repeated_works_add_to_heat_once_each(self):
        def signal(creator, prior, current):
            return {"prior": prior, "current": current, "heat": current, "active_hours": {1},
                    "author": creator, "id": creator, "title": creator}
        works = {1: signal("a", 1, 10000), 2: signal("b", 0, 1), 3: signal("c", 1, 1)}
        row = decide(works.keys(), works)
        self.assertEqual(row["metrics"]["velocity"], 10002)
        works[4] = signal("a", 1, 9000)
        m = decide(works.keys(), works)["metrics"]
        self.assertEqual((m["heat"], m["breadth"], m["diffusion"]), (19002, 3, 1))
        self.assertAlmostEqual(m["concentration"], 19000/19002, places=4)
        for item in works.values():
            item["author"] = "a"
        self.assertEqual(decide(works.keys(), works)["metrics"]["concentration"], 1)
        for item in works.values():
            item["author"] = None
        self.assertIsNone(decide(works.keys(), works)["metrics"]["concentration"])

    def test_no_lifetime_rates_or_broken_intervals(self):
        def rate(points):
            return panel_rate(points, "B站", 2 * HOUR, HOUR)
        points = [(i * HOUR, {"likes": value}, "api") for i, value in enumerate([100000, 100010, 100030])]
        self.assertIsNone(rate(points[:2]))
        self.assertEqual(rate(points)["current"], 20)
        self.assertEqual(rate(points)["prior"], 10)
        for last in [(2*HOUR, {"likes": 2}, "api"), (2*HOUR, {"comments": 30}, "api"),
                     (2*HOUR, {"likes": 100030}, "other"), (3*HOUR, {"likes": 100030}, "api")]:
            self.assertIsNone(rate(points[:2] + [last]))

    def test_multicluster_support_never_double_counts(self):
        hits = {"a", "b"}
        groups = [{"a", "c"}, {"b", "d"}]
        coefficient, n, matched = multi_attachment(hits, groups, {"d": [(.95, "a")]})
        self.assertAlmostEqual(coefficient, .5 ** .5)
        self.assertEqual((n, matched), (2, 2))
        self.assertEqual(multi_attachment(hits, [{"a"}, {"b"}], {}), (1, 2, 2))
        self.assertEqual(multi_attachment({"a"}, [{"b"}, {"c"}], {"c": [(.85,"a")], "b": [(.9,"a")]}),
                         (.5, 1, 1))

    def test_keywords_and_non_repetitive_examples(self):
        titles = {1: "topic alpha", 2: "topic alpha", 3: "design beta", 4: "design gamma"}
        terms = cluster_keywords(titles, {"one": {1, 2}, "two": {3, 4}}, {"two"})
        self.assertEqual(terms["two"], ["design"])
        self.assertEqual(diverse_examples(titles, titles, {1: 1, 2: .9, 3: .8, 4: .7}, {}, 2),
                         ["topic alpha", "design beta"])

    def test_real_api_agent_follow_up_and_input_validation(self):
        db = Database(Path(self.enterContext(TemporaryDirectory())) / "t.sqlite")
        db.initialize()
        topic = db.create_topic(name="测试", keywords=["新作"], exclude=[], platforms=["B站"])
        tid = topic["id"]
        ts = HOUR * 400000
        works = [{"work_id": "BV" + str(i).zfill(10), "platform": "B站", "title": f"新作{i}",
                  "author": f"user{i}", "likes": value, "ts": ts + h * HOUR}
                 for i in range(4) for h, value in enumerate([0, 10, 200])]
        with TestClient(create_app(db.path, autostart=False), base_url="http://127.0.0.1") as client:
            saved = client.post(f"/api/topics/{tid}/ingest", json={"works": works})
            self.assertEqual(saved.status_code, 200, saved.text)
            path = f"/api/agent/platform-trends?platform=B站&topic_id={tid}&hours=1"
            with patch("tracker.server.now_ts", return_value=ts + 2 * HOUR):
                result = client.get(path).json()
            self.assertEqual(result["overall"]["metrics"]["acceleration"], 720)
            self.assertEqual(client.get(path+"&sort_by=bad").status_code, 422)
            self.assertEqual(client.get(f"/api/topics/{tid}/events").json()["snapshots"], [])
            self.assertEqual(result["overall"]["paired"], 4)
            self.assertEqual(result["next_call"]["tool"], "radar_work_history")
            self.assertEqual(client.get(path.replace("B站", "微博")).status_code, 422)
            self.assertEqual(client.get(path + "3").status_code, 422)
            self.assertEqual(client.get(path.replace(f"topic_id={tid}", "topic_id=1234567")).status_code, 404)
