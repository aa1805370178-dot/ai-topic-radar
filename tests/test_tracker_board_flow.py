import json
import sqlite3
import unittest
from unittest.mock import patch

from tracker.adapters.base import BoardEntry, MetricPoint
from tracker.adapters.bilibili import Bilibili, native_tags
from tracker.board_clusters import cluster_titles, digest
from tracker.board_flow import board_flow, speed
from tracker.board_identity import group_snapshot
from tracker.board_index import BoardIndex
from tracker.board_sources import GUEST, NATIONAL
from tracker.db import HOUR
from tracker.sections import cache_boards
from tracker.site_ranks import save_reference, site_ranks


def snapshot(t, groups, previous=(), model="a"):
    videos, mapping = [], {}
    for members in groups:
        for key in members:
            mapping[digest(key)] = members[0]
            videos.append({"title": key, "id": key, "source": NATIONAL})
    return group_snapshot(t, {"semantic": {"mapping": mapping, "model_name": model}, "videos": videos}, previous)


class IdentityTests(unittest.TestCase):
    def test_new_point_can_change_complete_link(self):
        import numpy as np
        a = np.radians([0, 30, 45])
        vectors = np.column_stack([np.cos(a), np.sin(a)])
        old = cluster_titles(["a", "b"], vectors[:2])
        new = cluster_titles(["a", "b", "c"], vectors)
        self.assertEqual(old[digest("a")], old[digest("b")])
        self.assertEqual(new[digest("b")], new[digest("c")])
        self.assertNotEqual(new[digest("a")], new[digest("b")])

    def test_representative_switch_and_core_drift(self):
        first = snapshot(1, ["abc"])
        second = snapshot(2, ["bcd"], first)
        third = snapshot(3, ["cde"], second)
        self.assertEqual(first[0]["group_id"], second[0]["group_id"])
        self.assertNotEqual(second[0]["group_id"], third[0]["group_id"])
        self.assertNotEqual(first[0]["group_id"], snapshot(2, ["abc"], first, "b")[0]["group_id"])
        self.assertNotEqual(first[0]["group_id"], snapshot(4*HOUR, ["abc"], first)[0]["group_id"])

    def test_split_and_merge_start_fresh(self):
        a = snapshot(1, ["abcd"])
        b = snapshot(2, ["ab", "cd"], a)
        c = snapshot(3, ["abcd"], b)
        self.assertEqual(len({r["group_id"] for r in a+b+c}), 4)

    def test_native_tags_check_identity(self):
        data = {"View": {"bvid": "BV0000000000"}, "Tags": [
            {"tag_type": "topic", "tag_name": "跑分"}, {"tag_type": "bgm", "tag_name": "歌曲"}],
            "desc": "#假标签#", "tname": "知识", "tag": "GPT,算法"}
        self.assertEqual(native_tags(data), ("GPT", "算法", "跑分"))
        from tracker.adapters.base import Unavailable
        adapter = object.__new__(Bilibili)
        with patch.object(adapter, "_web", return_value=data):
            self.assertEqual(adapter.board_tags("BV0000000000"), native_tags(data))
            with self.assertRaises(Unavailable):
                adapter.board_tags("BV0000000001")

    def test_title_or_full_tag_then_exclusion(self):
        idx = BoardIndex({1: "别的", 2: "ChatGPT", 3: "GPT 生成", 4: "GPT5"},
                         {1: ["＃ＧＰＴ＃"], 2: ["GPT-5"], 3: ["二创"], 4: ["GPT"]})
        self.assertEqual(idx.select(["gpt"], ["二创"]), ({1, 4}, {4}, {1, 4}, {3}))
        self.assertEqual(idx.matched_keywords(3, ["GPT", "二创"]), {"title": ["GPT"], "tag": ["二创"]})

    def test_counter_rollback_even_between_endpoints(self):
        self.assertEqual(speed({0: 1, HOUR//2: 6, HOUR: 5}, HOUR, HOUR), {})
        self.assertEqual(speed({0: 1, HOUR: 6, 2*HOUR: 8}, 2*HOUR, HOUR)["rate_gain"], -3)
        self.assertEqual(speed({0: 1, HOUR: 6}, 3*HOUR, HOUR), {})


class FlowTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE section_samples(platform,board,ts,items,PRIMARY KEY(platform,board,ts));
            CREATE TABLE bili_reference(ts PRIMARY KEY,items);
            CREATE TABLE section_groups(id,ts,result);
            CREATE TABLE section_boards(platform PRIMARY KEY,ts,items);
        """)
        self.now = 100*HOUR

    def seed(self):
        titles = ["发布会速看", "新模型首测", "同题复测", "GPT 做动画", "角色短片", "聊几句", "另一家模型"]
        tags = ["GPT 新模型", "GPT 新模型 跑分", "GPT 跑分 算法", "AIGC 二创", "GPT AIGC 二创", "GPT", "跑分"]
        for step in range(3):
            stamp = self.now + (step-2)*HOUR
            rows = [BoardEntry("B站", stamp, t, i+1, board=NATIONAL, published=self.now-4*HOUR,
                               url=f"https://www.bilibili.com/video/BV{i:010}", tags=tuple(tags[i].split()),
                               metrics=MetricPoint(views=1000+10*step+([100,200,300,400,500,50,800][i] if step==2 else 0)))
                    for i, t in enumerate(titles)]
            from dataclasses import replace
            rows += [replace(rows[0], board="分区榜·科技"), replace(rows[1], board=GUEST, rank=1)]
            with patch("tracker.sections.store_history"):
                cache_boards(self.db, rows)
            save_reference(self.db, stamp, rows, [], str)
            data = json.loads(self.db.execute("SELECT items FROM bili_reference WHERE ts=?", (stamp,)).fetchone()[0])
            data["semantic"] = {"ts": stamp, "mapping": {digest(t): titles[j] for t, j in
                                zip(titles, [0,0,2,3,3,5,6])}}
            self.db.execute("UPDATE bili_reference SET items=? WHERE ts=?", (json.dumps(data), stamp))

    def test_overlapping_facets_do_not_merge_or_double_count(self):
        self.seed()
        def query(tag="", limit=10):
            return board_flow(self.db, "B站", self.now, 1, limit, "GPT", tag)
        result = query()
        self.assertEqual((result["sample_count"], result["matched"]["count"], result["tag_only_count"]), (7,6,5))
        self.assertEqual(result["matched"]["rate_gain"], 1550)
        self.assertEqual(query(limit=1)["matched"], result["matched"])
        self.assertEqual(query("跑分")["matched"]["rate_gain"], 500)
        self.assertEqual(query("新模型")["matched"]["rate_gain"], 300)
        self.assertEqual(query("算法")["matched"]["count"], 1)
        self.assertEqual({v["tag"] for v in result["facets"]}, {"跑分","新模型","二创","AIGC"})
        self.assertEqual(len(result["subtopics"]), 2)
        self.assertFalse(query("跑分")["subtopics"])
        self.assertEqual(result["rising"][0]["title"], "角色短片")
        self.assertEqual(result["current"][0]["board"], NATIONAL)
        self.assertFalse(board_flow(self.db, "B站", self.now-HOUR, 1)["rising"])

    def test_hit_groups_are_disjoint_and_keep_missing_counters_unknown(self):
        self.seed()
        self.db.execute("CREATE TABLE bili_board_descriptions(bv, ts, description)")
        self.db.executemany("INSERT INTO bili_board_descriptions VALUES(?,?,?)", [
            ("BV0000000000", self.now, "实测 GPT"),
            ("BV0000000001", self.now+1, "未来简介 GPT"),
            ("BV0000000002", self.now, " - "),
            ("BV0000000006", self.now, "只靠简介 GPT")])
        result = board_flow(self.db, "B站", self.now, 1, 1, "GPT")
        groups = result["hit_groups"]
        self.assertEqual([groups[k]["count"] for k in ("title_only", "both", "tag_only")], [1,0,5])
        self.assertEqual(groups["tag_only"]["description_hits"], 1)
        self.assertEqual(groups["tag_only"]["described"], 1)
        self.assertEqual(result["title_matches"]["rate_gain"], 400)
        self.assertEqual(groups["tag_only"]["rate_gain"], 1150)
        self.assertEqual(result["positive_gain"], 1550)
        self.assertEqual(result["top_positive_share"], round(500/1550,6))
        self.assertIsNone(groups["both"]["rate_gain"])
        self.assertEqual(sum(b["unique"] for b in result["chart_coverage"]["boards"]), 7)
        self.assertEqual(result["matched"]["count"], 6)
        self.assertTrue(result["current"][0]["description_hit"])
        then = board_flow(self.db, "B站", self.now-HOUR, 1, 5, "GPT")
        self.assertIsNone(then["positive_gain"])
        self.assertIsNone(then["top_positive_share"])
        self.assertNotIn("description", then["current"][0])

    def test_keyword_ranks_have_exclusions_and_tag_provenance(self):
        self.seed()
        topic = {"id": 1, "platforms": ["B站"], "keywords": ["GPT"], "exclude": ["二创"], "name": "目标"}
        with patch("tracker.site_ranks.legacy_samples", return_value={}):
            result = site_ranks(self.db, topic, self.now)
        for period in ("current", "day"):
            row = result[period][1]
            self.assertEqual((row["matched_count"], row["tag_only_count"]), (4,4))
            g = row["coverage"][0]["hit_groups"]
            self.assertAlmostEqual(sum(v["score"] for v in g.values()), row["score"], places=4)
            self.assertEqual(g["tag_only"]["observations"], 4 * row["hours"])
            self.assertEqual(row["chart_coverage"]["complete_hours"], 0)

    def test_later_tags_never_credit_past_traffic(self):
        from tracker.site_ranks import platform_sample
        samples = [(i*HOUR, [{"title": "视频", "id": "a", "source": NATIONAL,
                            "signal": 5, "tags": tags}]) for i, tags in enumerate([[], ["GPT"]])]
        row = platform_sample("B站", samples, {}, True, {"keywords": ["GPT"], "exclude": []})
        self.assertEqual(row.matched_weights["B站", "a"], .5)

    def test_compare_same_chart_only_and_detect_entries(self):
        def insert(board, t, keys):
            rows = [{"rank": i+1, "title": str(k)} for i,k in enumerate(keys)]
            self.db.execute("INSERT INTO section_samples VALUES(?,?,?,?)", ("微博",board,t,json.dumps(rows)))
        insert("公开热榜", self.now-HOUR, range(10))
        insert("主榜", self.now, reversed(range(1,11)))
        def read():
            return board_flow(self.db,"微博",self.now,1)
        self.assertFalse(read()["new_entries"] or read()["rising"])
        insert("主榜", self.now-HOUR, range(10))
        self.assertEqual(read()["new_entries"][0]["title"], "10")
        self.assertEqual(read()["rising"][0]["up"], 8)
        self.assertIsNone(read()["matched"]["rate_gain"])
