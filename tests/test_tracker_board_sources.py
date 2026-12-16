import json
import unittest
from contextlib import nullcontext
from threading import Event
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from tracker.adapters.base import BoardEntry
from tracker.adapters.bilibili import Bilibili
from tracker.analytics import aggregate_topic, curves, topic_summary
from tracker.scheduler import Scheduler
from tracker.board_sources import collection_health
from tracker.board_sources import ACCOUNT, GUEST, LEGACY, NATIONAL, overlap, paired_feeds
from tracker.db import Database, HOUR
from tracker.sections import curves as section_curves
from tracker.site_ranks import observations


class BoardSources(unittest.TestCase):
    now = 1800000300

    def setUp(self):
        self.db = Database(Path(self.enterContext(TemporaryDirectory())) / "test.db")
        self.db.initialize()
        self.topic = self.db.create_topic(name="test", keywords=["游戏"], exclude=[], platforms=["B站"])
        self.url = "https://www.bilibili.com/video/BV1234567890"

    def test_matching_pages_and_channels(self):
        adapter = object.__new__(Bilibili)
        adapter.cookie = "test"
        self.assertEqual(list(adapter.channels("board")), ["public+cookie"])
        def fetch(path, params, channel):
            start = params.get("pn", 1)*20
            return {"list": [{"title": "游戏", "bvid": f"BV{i:010d}"} for i in range(start, start+20)]}
        adapter._web = Mock(side_effect=fetch)
        rows = adapter.board(self.now, "cookie")
        self.assertEqual([c.args[2] for c in adapter._web.call_args_list], ["public"]*3+["cookie"]*2)
        self.assertEqual([c.args[1] for c in adapter._web.call_args_list[1:]],
                         [{"pn": i, "ps": 20, "web_location": "333.934"} for i in (1, 2, 1, 2)])
        for name in (ACCOUNT, GUEST):
            self.assertEqual([r.rank for r in rows if r.board == name], list(range(1, 41)))
        self.assertNotIn(ACCOUNT, {r.board for r in adapter.board(self.now, "public")})

    def test_top_position_does_not_override_rank(self):
        self.db.save_boards([BoardEntry("B站", self.now, "游戏", n, url=self.url, board=name)
                             for name, n in [(ACCOUNT, 1), (NATIONAL, 89), (GUEST, 6), (LEGACY, 1)]])
        with self.db.connect() as conn:
            summary = topic_summary(conn, self.topic, self.now, include_metrics=False)
            self.assertEqual(summary["board_best_rank"], 89)
            report = summary["board_report"]
            self.assertEqual(report["first_place_count"], 0)
            account = next(b for b in report["boards"] if b["board"] == ACCOUNT)
            self.assertEqual(account["current_leader"]["national_position"], 89)
            self.assertFalse(account["rank_eligible"])
            series = curves(conn, self.topic, "24h", "hour", "board_rank", ["B站"], self.now)
            self.assertEqual(series["series"]["B站"][0]["value"], 89)
            self.assertEqual([r["board"] for r in series["peaks"]], [NATIONAL])
            self.assertEqual(report["feed_comparison"]["shared"], 1)

    def test_pairs_and_order(self):
        a = list(range(10))
        self.assertEqual(overlap(a, a)["rbo_ext"], 1)
        self.assertEqual(overlap(a, range(10, 20))["rbo_ext"], 0)
        self.assertEqual(overlap(a, reversed(a))["top10_overlap"], 1)
        self.assertLess(overlap(a, reversed(a))["rbo_ext"], 1)
        self.assertIsNone(overlap(a, [1, 1])["top10_overlap"])
        self.assertIsNone(overlap(a, []))
        self.db.save_boards([BoardEntry("B站", self.now-i, "游戏", 1, url=self.url, board=name)
                             for i, name in enumerate([GUEST, ACCOUNT])])
        with self.db.connect() as conn:
            self.assertIsNone(paired_feeds(conn, 0, self.now))

    def test_never_seed_deltas_from_a_different_frame(self):
        with self.db.connect(write=True) as conn:
            for i, sources in enumerate(([LEGACY], [GUEST, "分区榜·游戏"], [GUEST, NATIONAL])):
                row = dict(id="BV1234567890", title="游戏", views=100+i, published=self.now-5*HOUR,
                           sources=sources, source=sources[0])
                conn.execute("INSERT INTO bili_reference VALUES (?,?)", (self.now+(i-2)*HOUR, json.dumps([row])))
            frames = observations(conn, ["B站"], self.now, {}, [])
            self.assertEqual(frames["B站"][1][1][0]["state"], "first")
            self.assertEqual(frames["B站"][0][1][0]["state"], "delta")
            self.assertEqual(frames["全站榜"][0][1][0]["state"], "first")
            self.assertNotIn(2, frames["B站"])

    def test_single_source_per_platform_and_rebuild_history(self):
        self.db.save_boards([BoardEntry("微博", self.now-i*HOUR, f"热词{n}", n, board=b)
            for i, b in enumerate(["公开热榜", "主榜", "推荐"]) for n in range(1, 12)])
        self.db.save_boards([BoardEntry("B站", self.now, "游戏", 1, board=NATIONAL, category="游戏")])
        with self.db.connect(write=True) as conn:
            frames = observations(conn, ["微博"], self.now, {}, [])
            self.assertEqual(list(frames["微博"]), [1])
            self.assertEqual(frames["微博"][1][1][0]["source"], "主榜")
            conn.execute("UPDATE section_history SET scores='{}' WHERE platform='B站'")
        series = section_curves(self.db, self.now, "游戏", "", "24h")
        self.assertEqual(series["series"]["B站"][0]["value"], 100)

    def test_legacy_index_migration_preserves_other_fields(self):
        self.db.save_boards([BoardEntry("B站", self.now, "游戏", rank, url=self.url, board=name)
                             for name, rank in [(NATIONAL, 89), (LEGACY, 1)]])
        with self.db.connect(write=True) as conn:
            aggregate_topic(conn, self.topic)
            conn.execute("UPDATE topic_timeseries SET board_best_rank=1, total_views=1234")
            conn.execute("DELETE FROM tracker_migrations WHERE name='board-sources-v3'")
        self.db.initialize()
        self.db.initialize()
        with self.db.connect() as conn:
            values = conn.execute("SELECT board_best_rank,total_views FROM topic_timeseries WHERE topic_id=?",
                                  (self.topic["id"],)).fetchall()
            self.assertEqual([tuple(v) for v in values], [(89, 1234), (89, 1234)])
            self.assertEqual(conn.execute("SELECT count(*) FROM board_snapshots").fetchone()[0], 2)

    def test_board_failure_preserves_revisit_stage_and_redacts_error(self):
        scheduler = Scheduler(self.db, Mock(), None, adapter_factory=lambda *_: nullcontext(None))
        self.addCleanup(scheduler.stop)
        scheduler._board = Mock(side_effect=sqlite3.OperationalError("private"))
        scheduler._resample = Mock(return_value=(set(), 7))
        topic = self.topic | {"discover": False}
        self.assertEqual(scheduler._platform(topic, "B站", Event()), (0, 7, None))
        with self.db.connect() as conn:
            health = collection_health(conn, topic["id"], ["B站"], self.now+10**8)["B站"]
            self.assertEqual(health["board"]["notes"], ["本地数据库写入失败"])
            self.assertNotIn("private", str(health))
