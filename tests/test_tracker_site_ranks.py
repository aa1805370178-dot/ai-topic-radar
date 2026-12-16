import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from tracker.adapters.base import BoardEntry, MetricPoint, NormalizedWork
from tracker.db import Database, now_ts, HOUR
from tracker.server import create_app
from tracker.site_ranks import save_reference, site_ranks


class EstimateTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(root / 'sample.sqlite')
        self.db.initialize()
        self.topic = self.db.create_topic(name="目标", keywords=["甲方", "乙方"], exclude=["排除"], platforms=["B站"])
        self.now = now_ts()

    def sample(self, ts, likes):
        rows = [BoardEntry("B站", ts, name, i+1, url=f"https://www.bilibili.com/video/BV{i:010}",
                           board="分区榜·测试", published=self.now - 3*HOUR, metrics=MetricPoint(likes=like))
                for i, (name, like) in enumerate(zip(["甲方乙方", "乙方", "音乐一", "音乐二", "足球一", "足球二",
                                                       "甲方排除", "单独爆款"], likes))]
        repeat = NormalizedWork("B站", "BV0000000000", "重复", rows[0].url, published=ts-600,
                                metrics=MetricPoint(likes=900000))
        with self.db.connect(write=True) as conn:
            save_reference(conn, ts, rows, [repeat], str)

    def ranks(self, later=0):
        with self.db.connect() as conn:
            return site_ranks(conn, self.topic, self.now+later)

    def test_ranks_aggregate_unique_works_ignore_board_position_and_no_fake_history(self):
        self.sample(self.now, [9, 9, 20, 20, 5, 5, 500, 10000])
        data = self.ranks()
        current = data["current"][1]
        self.assertEqual((current["rank"], current["matched_count"], current["candidate_count"]), (2, 2, 3))
        self.assertEqual(current["sample_count"], 8)
        self.assertEqual(data["day"][1]["reason"], "collecting")
        self.assertEqual(self.ranks(4*HOUR)["current"][1]["reason"], "no_sample")
        self.assertIsNone(self.ranks(24*HOUR)["day"][1]["rank"])

    def test_later_growth_changes_current_and_day_is_mean_of_hours(self):
        self.sample(self.now - HOUR, [1, 1, 300, 300, 1, 1, 0, 0])
        self.sample(self.now, [10, 10, 301, 301, 9, 9, 0, 0])
        ranks = self.ranks()
        self.assertEqual(ranks["current"][1]["rank"], 1)
        self.assertEqual(ranks["day"][1]["rank"], 2)
        self.assertEqual(ranks["day"][1]["hours"], 2)
        self.assertEqual(ranks["current"][1]["coverage"][0]["delta_count"], 8)

    def test_ties_and_api_agent_agree(self):
        self.sample(self.now, [9, 9, 9, 9, 5, 5, 0, 0])
        with TestClient(create_app(self.db.path, autostart=False), base_url="http://127.0.0.1") as client:
            path = f'/api/topics/{self.topic["id"]}/site-ranks'
            result = client.get(path).json()
            self.assertEqual([x["rank"] for x in result["current"][1]["leaders"]], [1, 1, 3])
            summary = client.get("/api/agent/summary", params={"topic_id": self.topic["id"]}).json()["topics"][0]["site_ranks"]
            self.assertEqual(result["current"], summary["current"])
            self.assertEqual(client.get("/api/topics/333/site-ranks").status_code, 404)

    def test_topic_flow_filters_before_limit_and_keeps_public_chart_and_revisits_separate(self):
        from tracker.sections import cache_boards
        topic_id = self.topic["id"]
        with self.db.connect(write=True) as conn:
            for ts, order in [(self.now-3*HOUR, [0,1,2,3,4,5,8,6]), (self.now, range(8))]:
                cache_boards(conn, [
                    BoardEntry("B站", ts, {5:"甲方排除", 6:"甲方", 7:"短片"}.get(i, f"其他{i}"), rank,
                               board="综合排行榜", url=f"https://www.bilibili.com/video/BV{i:010}",
                               tags=("乙方",) if i == 7 else ())
                    for rank, i in enumerate(order, 1)])
        self.db.log_run(topic_id, "B站", "resample", "cookie", self.now-60, True, 4, 3, "", "")
        self.db.log_run(topic_id, "B站", "board", "public", self.now, False, 0, 0, "", "")
        with TestClient(create_app(self.db.path, autostart=False), base_url="http://127.0.0.1") as client:
            path = f"/api/topics/{topic_id}/site-ranks"
            result = client.get(path).json()
            flow, = result["flow"]
            self.assertEqual((flow["sample_count"], flow["matched"]["count"]), (8, 2))
            self.assertEqual([(x["title"], x["matched_by"]) for x in flow["current"]],
                             [("甲方", ["title"]), ("短片", ["tag"])])
            self.assertEqual([x["matched_keywords"] for x in flow["current"]],
                             [{"title": ["甲方"], "tag": []}, {"title": [], "tag": ["乙方"]}])
            self.assertEqual([(x["prior_rank"], x["rank"]) for x in flow["rising"]], [(8, 7)])
            self.assertEqual([x["title"] for x in flow["new_entries"]], ["短片"])
            self.assertEqual(result["bili_resample"]["items_sampled"], 3)
            public = client.get("/api/agent/platform-trends", params={"platform":"B站"}).json()
            self.assertEqual(public["matched"]["count"], 8)
            self.assertEqual(public["current"][0]["title"], "其他0")
            other = self.db.create_topic(name="其他话题", keywords=["无命中"], platforms=["B站"])
            empty = client.get(f'/api/topics/{other["id"]}/site-ranks').json()
            self.assertIsNone(empty["bili_resample"])
            for name in ("rising", "new_entries", "current"):
                self.assertEqual(empty["flow"][0][name], [])

    def test_no_peers_and_no_match(self):
        self.sample(self.now, [9, 9])
        self.assertEqual(self.ranks()["current"][1]["reason"], "insufficient_peers")
        self.topic["keywords"] = ["无关"]
        self.assertEqual(self.ranks()["current"][1]["reason"], "no_match")
        self.topic["keywords"] = ["甲方"]
        self.assertEqual(self.ranks()["current"][1]["reason"], "insufficient_matches")


    def test_cluster_is_independent_and_agent_gets_one_rank(self):
        self.sample(self.now, [9, 9, 20, 20, 5, 5, 500, 10000])
        first = self.ranks()["current"][1]
        self.assertFalse({"projection","multi_projection","experiment","rank_gap"} & first.keys())
        self.topic["keywords"] = ["音乐", "乙方"]
        other = self.ranks()["current"][1]
        self.assertEqual(first["reference_id"], other["reference_id"])
        self.assertEqual(first["grouped_count"], other["grouped_count"])
        self.assertEqual(other["attachments"][0]["shared"], 2)
        self.assertAlmostEqual(other["attachments"][0]["coefficient"], 2**-.5)
        self.assertAlmostEqual(other["attachments"][0]["adjusted_score"], other["attachments"][0]["score"] * (1-2**-.5), places=6)
        self.assertEqual(first["uploads"]["sample_count"], 1)  # Same BV on both frames.
        self.assertEqual(first["sample_count"], 8)

    def test_full_match_replaces_self(self):
        self.sample(self.now, [9, 9, 20, 20, 5, 5, 500, 10000])
        self.topic["keywords"] = ["音乐"]
        row = self.ranks()["current"][1]
        self.assertEqual(row["attachments"][0]["coefficient"], 1)
        self.assertEqual(row["attachments"][0]["adjusted_score"], 0)
        self.assertNotIn("projection", row)
        self.assertEqual(row["reason"], "insufficient_peers")

    def test_hour_boundary_and_rollback(self):
        self.sample(self.now - HOUR + 1, [9] * 8)
        self.sample(self.now, [8] * 8)
        self.assertEqual(self.ranks()["day"][1]["reason"], "collecting")
        # Across a rolling bucket boundary, timestamps are still less than an hour apart.
        self.assertEqual(self.ranks(2)["day"][1]["reason"], "collecting")
        current = self.ranks()["current"][1]["coverage"][0]
        self.assertEqual(current["basis"], "mean")
        self.assertEqual(current["states"], {"rollback": 8})
        self.sample(self.now + HOUR, [20] * 8)
        self.assertIsNotNone(self.ranks(HOUR)["day"][1]["rank"])
        self.assertEqual(self.ranks(HOUR)["current"][1]["coverage"][0]["basis"], "delta")

    def test_legacy_and_changed_masks(self):
        from tracker.site_ranks import video_sample
        row = dict(id="a", title="A", source="热门榜", views=10, engagement=5, published=self.now-HOUR)
        old = {}
        def step(stamp, **values):
            return next(video_sample([row | values], stamp, old))["state"]
        self.assertEqual(step(self.now), "first")
        self.assertEqual(step(self.now+HOUR, views=20), "delta")
        self.assertEqual(step(self.now+2*HOUR, metrics={"likes": 2}), "fields_changed")
        self.assertEqual(step(self.now+6*HOUR, metrics={"likes": 3}), "gap")
        self.assertEqual(step(self.now+7*HOUR, metrics={"likes": 4, "views": 1}), "fields_changed")
        self.assertEqual(step(self.now+8*HOUR, metrics={"likes": 3, "views": 100}), "rollback")

    def test_new_posts_are_a_separate_comparison(self):
        uploads = [NormalizedWork("B站", str(i), title, "https://www.bilibili.com/video/BV" + str(i),
                                  published=self.now - 100, metrics=MetricPoint(likes=10), sample_category="8")
                   for i, title in enumerate(["足球一", "足球二", "音乐一", "音乐二", "甲方", "乙方"])]
        with self.db.connect(write=True) as conn:
            save_reference(conn, self.now, [], uploads, str, [{"page": 7}])
        result = self.ranks()
        self.assertEqual(result["current"][0]["reason"], "no_sample")
        row = result["current"][1]
        self.assertEqual(row["sample_count"], 0)
        self.assertEqual(row["uploads"]["rank"], 1)
        self.assertEqual(row["uploads"]["strata"][0]["observations"], 6)
        self.assertEqual(row["uploads"]["draws"][0]["page"], 7)

    def test_zero_delta_does_not_reuse_lifetime_popularity(self):
        self.sample(self.now - HOUR, [50] * 8)
        self.sample(self.now, [50] * 8)
        row = self.ranks()["current"][1]
        self.assertIsNone(row["rank"])
        self.assertEqual(row["reason"], "no_activity")
        self.assertEqual(row["coverage"][0]["basis"], "delta")

    def test_new_uploads_cluster_separately_and_freeze_with_the_snapshot(self):
        import json
        from unittest.mock import patch
        from tracker.board_clusters import compute, digest, ZeroCostTopicEngine
        try:
            import numpy as np
            import sklearn  # noqa: F401
        except ImportError:
            self.skipTest("optional semantic packages")
        self.db.save_boards([BoardEntry("微博", self.now, "榜一", 1), BoardEntry("微博", self.now, "榜二", 2)])
        uploads = [NormalizedWork("B站", str(i), title, "https://www.bilibili.com/video/BV" + str(i),
                                  published=self.now - 100, metrics=MetricPoint(likes=10))
                   for i, title in enumerate(["投稿一", "投稿二"])]
        with self.db.connect(write=True) as conn:
            save_reference(conn, self.now, [], uploads, str)
        with (patch("tracker.board_clusters.prefer_qwen", return_value=False),
              patch.object(ZeroCostTopicEngine, "_encode", return_value=np.array([[1,0],[0,1],[1,0],[.9,.1]]))):
            compute(self.db)
        with self.db.connect() as conn:
            batch = json.loads(conn.execute("SELECT items FROM bili_reference").fetchone()[0])
        frozen = batch["semantic"]
        self.assertNotIn(digest("投稿一"), frozen["mapping"])
        self.assertEqual(len(set(frozen["upload_mapping"].values())), 1)
        self.assertGreater(frozen["links"][digest("投稿一")][digest("投稿二")], .8)
        with self.db.connect(write=True) as conn:
            conn.execute("UPDATE section_groups SET result=?", (json.dumps({
                "mapping": {}, "upload_mapping": {digest("投稿一"): "变化"}, "links": {}}),))
        with self.db.connect() as conn:
            from tracker.site_ranks import load_inputs
            replay = load_inputs(conn, ["B站"], now_ts())["semantic"]
        self.assertEqual(replay["upload_mapping"], frozen["upload_mapping"])
        self.assertEqual(replay["links"], frozen["links"])

    def test_audit_freeze_and_replay(self):
        from tracker.rank_audit import audit, freeze, read_snapshot
        self.sample(self.now, [9, 9, 20, 20, 5, 5, 500, 10000])
        path = self.db.path.with_suffix(".json")
        freeze(self.db.path, self.topic["id"], self.now, path)
        data = read_snapshot(path)
        before = audit(data, repeats=2)
        self.sample(self.now+HOUR, [11] * 8)
        self.assertEqual(audit(read_snapshot(path), repeats=2), before)
        self.assertEqual(before["current"]["reference_id"], self.ranks()["current"][1]["reference_id"])
        path.write_text(path.read_text(encoding="utf8").replace("音乐一", "音乐三"), encoding="utf8")
        with self.assertRaises(ValueError):
            read_snapshot(path)


class IndependentTests(unittest.TestCase):
    def test_sampling_draws_are_recorded_and_block_stops_further_requests(self):
        from unittest.mock import Mock
        from tracker.adapters.bilibili import Bilibili, Unavailable
        adapter = object.__new__(Bilibili)
        row = {"bvid": "BV1234567890", "title": "音乐", "tid": 5, "pubdate": 95000, "stat": {"like": 7}}
        adapter._web = Mock(side_effect=[{"archives": [row]}, Unavailable(blocked=True)])
        plan = []
        item, = adapter.recent_uploads(100000, plan)
        self.assertEqual([d["status"] for d in plan], ["ok", "failed", "skipped"])
        self.assertEqual(item.sample_page, plan[0]["page"])
        self.assertEqual(item.sample_category, "5")
        self.assertEqual([d["start"] for d in plan], [1, 4801, 9601])
        for d in plan:
            self.assertTrue(d["start"] <= d["page"] <= d["end"])
            self.assertAlmostEqual(d["page_probability"], 1/4800)

    def test_soft_similarity_is_one_to_one_and_exclusions_are_respected(self):
        from tracker.site_ranks import attachment, similarities, digest
        a, b, c = ("B站", 1), ("B站", 2), ("B站", 3)
        names = {a: "命中", b: "排除", c: "相似"}
        links = {digest("命中"): {digest("排除"): .99, digest("相似"): .9}}
        edges = similarities(names, {a}, links, {b})
        self.assertNotIn(b, edges)
        coef, common, soft = attachment({a}, {b, c}, edges)
        self.assertAlmostEqual(coef, .5 / 2**.5)
        self.assertEqual((common, soft), (0, 1))
        edges = similarities(names, {a}, links, set())
        self.assertEqual(attachment({a}, {b, c}, edges)[2], 1)
        self.assertEqual(attachment({a}, {a, b, c}, edges)[2], 0)

    def test_semantic_cluster_first_then_aliases(self):
        from tracker.site_ranks import reference_groups, digest
        titles = ["人工智能热点", "ＡＩ教程", "AI娘直播", "AI娘剪辑", "游戏一", "音乐二", "游戏二", "游戏三"]
        keys = [("B站", i) for i in range(len(titles))]
        result = reference_groups(dict(zip(keys, titles)), {digest(t): "事件" for t in titles[4:6]})
        self.assertEqual(result["ai"], set(keys[:2]))
        self.assertEqual(result["ai娘"], set(keys[2:4]))
        self.assertEqual(result["事件"], set(keys[4:6]))
        self.assertEqual(result["游戏"], set(keys[6:]))
        self.assertEqual(sum(map(len, result.values())), len(keys))

    def test_agreement_ties_and_no_common_labels(self):
        from tracker.rank_audit import agreement
        scores = {i: i // 2 for i in range(20)}
        self.assertEqual(agreement(scores, scores)["tau_b"], 1)
        self.assertEqual(agreement(scores, scores)["top10_overlap"], 1)
        reverse = agreement(scores, {k: -v for k, v in scores.items()})
        self.assertEqual(reverse["tau_b"], -1)
        self.assertEqual(reverse["top10_overlap"], 0)
        self.assertIsNone(agreement(scores, {})["tau_b"])

    def test_manual_audit_ignores_unlabeled_items(self):
        from tracker.rank_audit import membership_quality
        items = [("B站", name) for name in ("a", "b", "c", "d")]
        report = membership_quality({"scope": items, "hits": items[:3]}, {"a": True, "b": False, "d": True})
        self.assertEqual((report["precision"], report["recall"], report["labeled"]), (.5, .5, 3))
