import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from fastapi.testclient import TestClient

from tracker import sections
from tracker.adapters.bilibili import Bilibili, recent_partition
from tracker.adapters.douyin import Douyin
from tracker.adapters.weibo import Weibo
from tracker.adapters.public_boards import archive_heat
from tracker.adapters.base import Unavailable
from tracker.adapters.base import BoardEntry, Collection
from tracker.db import Database, HOUR, now_ts
from tracker.server import create_app


class SectionTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db = Database(Path(folder) / "radar.sqlite")
        self.db.initialize()
        self.now = now_ts()

    def test_rankings_normalize_platforms_and_preserve_native_labels(self):
        self.db.save_boards([
            BoardEntry("B站", self.now, "完全没有关键词", 1, category="手机游戏"),
            BoardEntry("B站", self.now, "另一条", 2, category="单机游戏"),
            BoardEntry("微博", self.now, "电影首映", 1, 9000000),
            BoardEntry("抖音", self.now - 4 * HOUR, "电影开播", 1),
        ])
        result = sections.rankings(self.db, self.now)
        self.assertEqual(result["platform_count"], 2)
        games, films = result["sections"]
        self.assertEqual((games["section"], games["score"], films["score"]), ("游戏", 50, 50))
        self.assertEqual(films["items"][0]["method"], "标题推断")
        self.assertIn("?q=", films["items"][0]["url"])
        rows = sections.rankings(self.db, self.now, "B站")["sections"]
        self.assertEqual(rows[0]["section"], "手机游戏")
        self.assertGreater(rows[0]["score"], rows[1]["score"])

    def test_concurrent_charts_keep_each_position_but_count_a_video_once(self):
        adapter = object.__new__(Bilibili)
        video = {"title": "游戏", "bvid": "BV1234567890"}
        film = {"title": "电影", "bvid": "BV1234567891"}
        adapter._web = Mock(side_effect=[{"list": [film, video]}, {"list": [video]}])
        entries = adapter.board(self.now, "public")
        self.assertEqual(len(entries), 3)
        self.db.save_boards(entries)
        data = sections.rankings(self.db, self.now)
        self.assertEqual(data["item_count"], 2)
        source = next(s for s in data["sources"] if s["platform"] == "B站")
        self.assertEqual(source["board_counts"], {"综合排行榜": 2, "热门榜": 1})
        games = next(s for s in data["sections"] if s["section"] == "游戏")
        self.assertEqual(games["score"], 50)
        self.assertEqual(games["items"][0]["ranks"], {"综合排行榜": 2, "热门榜": 1})
        self.assertEqual(sections.curves(self.db, self.now, "游戏", "", "24h")["series"]["B站"][0]["value"], 50)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM board_snapshots").fetchone()[0], 3)
        for responses in ([OSError(), {"list": [film]}], [{"list": [film]}, OSError()]):
            adapter._web = Mock(side_effect=responses)
            self.assertEqual(len(adapter.board(self.now, "public")), 1)

    def test_expanded_boards_do_not_change_category_shares(self):
        url = "https://www.bilibili.com/video/BV1234567890"
        self.db.save_boards([BoardEntry("B站", self.now, "游戏", 3, url=url, board="综合排行榜"),
                             BoardEntry("B站", self.now, "游戏", 1, url=url, board="分区榜·游戏"),
                             BoardEntry("B站", self.now, "电影", 1, board="分区榜·影视")])
        data = sections.rankings(self.db, self.now)
        self.assertEqual(data["item_count"], 1)
        self.assertEqual(data["sections"][0]["items"][0]["rank"], 3)
        sources, entries = sections.snapshot_data(self.db, self.now, expanded=True)
        self.assertEqual(next(s["partition_count"] for s in sources if s["platform"] == "B站"), 2)
        self.assertEqual(len(entries), 2)
        self.assertEqual(next(x["ranks"] for x in entries if x["url"] == url), {"综合排行榜": 3, "分区榜·游戏": 1})
        self.assertAlmostEqual(sum(x["weight"] for x in entries), 1)
        self.db.save_boards([BoardEntry("B站", self.now+10, "电影新片", 2, board="综合排行榜")])
        self.assertEqual(len(sections.snapshot_data(self.db, self.now+10, expanded=True)[1]), 3)
        self.assertEqual(sections.snapshot_data(self.db, self.now+4*HOUR, expanded=True)[1], [])

    def test_partition_rejects_retired_chart_with_successful_response(self):
        recent = {"pubdate": self.now - HOUR, "title": "新", "bvid": "BV1234567890"}
        old = recent | {"pubdate": self.now - HOUR*24*200}
        self.assertFalse(recent_partition([old, recent], self.now))
        self.assertFalse(recent_partition([{}, {}], self.now))
        self.assertTrue(recent_partition([old, recent, recent], self.now))
        adapter = object.__new__(Bilibili)
        adapter._web = Mock(side_effect=[{"list": [old]}, {"list": [recent]}])
        charts = [("分区榜·影视", "ranking/v2", {}), ("分区榜·游戏", "ranking/v2", {})]
        entries = adapter._charts(self.now, "public", charts, extended=True)
        self.assertEqual([entry.board for entry in entries], ["分区榜·游戏"])

    def test_day_view_has_separate_latest_and_best_with_pagination(self):
        self.db.save_boards([BoardEntry("小红书", self.now-25*HOUR, "已过期", 1),
                             BoardEntry("小红书", self.now-HOUR, "第一", 1, 100),
                             BoardEntry("小红书", self.now-HOUR, "第二", 2),
                             BoardEntry("小红书", self.now, "第二", 1, 200)])
        data = sections.sample_history(self.db, self.now, "小红书", limit=1)
        self.assertEqual(data["boards"][0]["distinct_count"], 2)
        self.assertEqual(data["items"][0]["latest_rank"], 1)
        self.assertTrue(data["has_more"])
        data = sections.sample_history(self.db, self.now, "小红书", "公开热榜", offset=1)
        self.assertIsNone(data["items"][0]["latest_rank"])
        self.assertEqual(data["items"][0]["heat"], 100)
        self.assertFalse(data["has_more"])

    def test_snapshot_frequency_and_chart_changes_are_independent(self):
        def observe(seconds_ago, names, heat):
            self.db.save_boards([BoardEntry("微博", self.now-seconds_ago, title, index, heat)
                                 for index, title in enumerate(names, 1)])
            return sections.sample_history(self.db, self.now, "微博")["boards"][0]

        first = observe(3600, "甲乙", 100)
        self.assertIsNone(first["median_snapshot_seconds"])
        self.assertIsNone(first["last_position_change_at"])
        duplicate = observe(3600, "甲乙", 120)
        self.assertEqual(duplicate["snapshot_count"], 1)
        heat_only = observe(3000, "甲乙", 200)
        self.assertEqual(heat_only["median_snapshot_seconds"], 600)
        self.assertIsNone(heat_only["last_position_change_at"])
        reordered = observe(2400, "乙甲", 200)
        self.assertEqual(reordered["last_position_change_at"], self.now-2400)
        unchanged = observe(0, "乙甲", 300)
        self.assertEqual(unchanged["median_snapshot_seconds"], 600)
        self.assertEqual(unchanged["last_position_change_at"], self.now-2400)

    def test_douyin_clock_and_mirror_use_no_credentials(self):
        adapter = object.__new__(Douyin)
        adapter.http = Mock(return_value={"status_code": 0, "active_time": "2025-01-01 08:00:00",
                                          "word_list": [{"word": "游戏", "hot_value": 100}]})
        result = adapter.board(1735689600, "public")
        self.assertEqual((result[0].ts, result[0].heat), (1735689600, 100))
        with self.assertRaises(Unavailable):
            adapter.board(1735689600 + 4 * HOUR, "public")
        wb = object.__new__(Weibo)
        wb.http = Mock(return_value={"code": 200, "data": [{"title": "电影", "hot_value": 20}]})
        entry, = wb.board(self.now, "public")
        self.assertEqual((entry.title, entry.heat), ("电影", 20))
        self.assertNotIn("credential", wb.http.call_args.kwargs)
        self.assertEqual(archive_heat({"score": "947.5w"}), 9475000)
        self.assertIsNone(archive_heat({"score": "NaNw"}))

    def test_hour_retains_newest_only_and_gap_is_not_zero(self):
        hour = self.now // HOUR * HOUR - HOUR
        for ts, title in [(hour-2*HOUR, "游戏"), (hour+60, "电影"), (hour, "游戏")]:
            self.db.save_boards([BoardEntry("微博", ts, title, 1)])
        series = sections.curves(self.db, self.now, "游戏", "", "24h")["series"]
        self.assertEqual([(p["ts"], p["value"]) for p in series["微博"]], [(hour-2*HOUR, 100), (hour, 0)])
        self.assertFalse(series["B站"])
        self.assertEqual(sections.rankings(self.db, self.now)["sections"][0]["section"], "影视综艺")

    def test_no_topic_required_and_no_keyword_analytics_writes(self):
        with self.db.connect(write=True) as conn:
            conn.execute("DELETE FROM topics")
        public = Mock(side_effect=OSError())
        adapter = Mock()
        adapter.collect.return_value = Collection([BoardEntry("B站", self.now, "游戏直播", 1)], "public", (), True)
        factory = Mock()
        factory.return_value.__enter__ = Mock(return_value=adapter)
        factory.return_value.__exit__ = Mock(return_value=False)
        app = create_app(self.db.path, autostart=False, adapter_factory=factory, board_fetch=public)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            with self.db.connect(write=True) as conn:
                conn.execute("DELETE FROM topics")
            self.assertEqual(client.get("/api/sections").json()["sections"], [])
            for _ in range(2):
                data = client.get("/api/sections?refresh=true").json()
                self.assertEqual(data["sections"][0]["section"], "游戏")
            policy = data["refresh_policy"]
            self.assertEqual(policy["foreground_seconds"], 300)
            self.assertEqual(policy["background_seconds"], HOUR)
            self.assertEqual(policy["partition_seconds"], HOUR)
            self.assertFalse(policy["background_enabled"])
            self.assertEqual(policy["checked_at"], data["checked_at"])
            self.assertEqual(client.get("/api/sections/samples").json()["refresh_policy"], policy)
            public.assert_called_once()
            self.assertEqual(client.get("/api/sections?platform=不存在").status_code, 422)
            self.assertEqual(client.get("/api/sections/curves?section=游戏").json()["series"]["B站"][0]["value"], 100)
        with self.db.connect() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM board_snapshots").fetchone())
            self.assertFalse(conn.execute("SELECT 1 FROM topics").fetchone())

    def test_backfill_ignores_partial_legacy_matches_and_external_boards(self):
        with self.db.connect(write=True) as conn:
            for platform, board, count in [("B站", "综合排行榜", 10), ("微博", "公开热榜", 3), ("抖音", "外部热榜", 10)]:
                self.db._store_boards(conn, [BoardEntry(platform, self.now, f"游戏{i}", i, board=board)
                                             for i in range(1, count + 1)])
        sections.backfill(self.db, self.now)
        series = sections.curves(self.db, self.now, "游戏", "", "24h")["series"]
        self.assertEqual(series["B站"][0]["value"], 100)
        self.assertTrue(series["B站"][0]["inferred"])
        self.assertEqual(series["微博"], [])
        self.assertEqual(series["抖音"], [])
