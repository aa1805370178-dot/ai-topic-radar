import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from tracker.adapters.base import BoardEntry, Unavailable
from tracker.board_flow import board_flow
from tracker.board_sources import GUEST, NATIONAL
from tracker.board_tags import collect, cached_tags, TAG_AGE
from tracker.db import DAY, Database, now_ts
from tracker.sections import with_cached_tags


class TagTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(Path(self.enterContext(TemporaryDirectory())) / "sample.sqlite")
        self.db.initialize()
        self.now = now_ts()
        self.rows = [BoardEntry("B站", self.now, "作品" + str(i), i+1, board=NATIONAL,
                                url=f"https://www.bilibili.com/video/BV{i:010}") for i in range(9)]
        self.db.save_boards(self.rows + [
            BoardEntry("B站", self.now, "重复", 1, board="分区榜·游戏", url=self.rows[0].url),
            BoardEntry("B站", self.now, "推荐", 1, board=GUEST, url="https://www.bilibili.com/video/BV9999999999")])
        self.adapter = Mock()
        self.stop = Event()
        self.enterContext(patch.object(self.stop, "wait", return_value=False))
        self.enterContext(patch("tracker.board_tags.now_ts", return_value=self.now+1))

    def run_batch(self):
        return collect(self.db, self.adapter, lambda t: t.replace("secret", "safe"), self.stop)

    def test_full_queue_dedup_and_snapshot_time(self):
        self.adapter.board_tags.return_value = ("GPT", "secret")
        first = self.run_batch()
        self.assertEqual((first["success"],first["total"]), (9,9))
        self.assertEqual(self.run_batch()["attempts"], 0)
        self.assertEqual(self.adapter.board_tags.call_count, 9)
        with self.db.connect() as conn:
            then = board_flow(conn,"B站",self.now,keyword="GPT")
            current = board_flow(conn,"B站",self.now+2,keyword="GPT")
            self.assertEqual(then["matched"]["count"], 0)
            self.assertEqual(current["tag_only_count"], 9)
            self.assertNotIn("secret", json.dumps(current))
            self.assertFalse(cached_tags(conn,self.now+TAG_AGE+1))
            cache = cached_tags(conn,self.now+2)
            self.assertFalse(with_cached_tags(self.rows[0],cache).tags)
            from dataclasses import replace
            new = with_cached_tags(replace(self.rows[0], ts=self.now+2), cache)
            self.assertEqual((new.tags,new.tags_at), (("GPT","safe"),self.now+1))

    def test_detail_reuses_tag_request_without_retroactive_description(self):
        from tracker.adapters.bilibili import Bilibili
        self.adapter = object.__new__(Bilibili)
        with patch.object(self.adapter,"board_detail", return_value=(("GPT",), "GPT secret",
                {"ordinary": [{"name":"GPT","id":3}], "topics":[], "mission_id":None})) as lookup:
            self.assertEqual(self.run_batch()["success"], 9)
            self.assertEqual(self.run_batch()["attempts"], 0)
            self.assertEqual(lookup.call_count, 9)
        with self.db.connect() as conn:
            row = board_flow(conn,"B站",self.now+2,keyword="GPT")["current"][0]
            self.assertEqual((row["description"], row["description_source"]), ("GPT safe","detail"))
            self.assertEqual(row["description_observed_at"], self.now+1)
            self.assertEqual(row["tags"], ("GPT",))

    def test_stop_on_limit_then_resume_missing_only(self):
        self.adapter.board_tags.side_effect = [("一",), Unavailable(blocked=True)]
        result = self.run_batch()
        self.assertEqual((result["status"], result["attempts"]), ("blocked",2))
        self.adapter.board_tags.side_effect = None
        self.adapter.board_tags.return_value = ()
        result = self.run_batch()
        self.assertEqual((result["empty"],result["cached"]), (8,1))
        with self.db.connect() as conn:
            self.assertEqual(len(cached_tags(conn,self.now+DAY+2)), 1)

    def test_failures_and_shutdown(self):
        self.adapter.board_tags.side_effect = [Unavailable(), ("成功",), OSError(), OSError(), OSError()]
        result = self.run_batch()
        self.assertEqual((result["status"],result["failures"],result["success"]), ("unavailable",4,1))
        self.stop.set()
        self.assertEqual(self.run_batch()["status"], "stopped")

    def test_turnover_excludes_partial_rounds_and_separates_returns(self):
        from tracker.source_audit import turnover
        from tracker.db import HOUR
        with self.db.connect(write=True) as conn, patch("tracker.source_audit.PARTITIONS",{1:"游戏"}):
            for step, extra in enumerate([99,100,101,99]):
                for board in (NATIONAL,"分区榜·游戏"):
                    if step == 2 and board == NATIONAL:
                        continue
                    items = [{"url": f"https://www.bilibili.com/video/BV{i:010}"} for i in [*range(99),extra]]
                    conn.execute("INSERT INTO section_samples VALUES(?,?,?,?)",
                                 ("B站",board,self.now+(step+1)*HOUR,json.dumps(items)))
            stats = turnover(conn, self.now+4*HOUR)
            self.assertEqual((stats["complete_rounds"],stats["initial"]), (3,100))
            self.assertEqual((stats["new"],stats["returned"]), (1,1))
            self.assertEqual((stats["observed_unique"],stats["complete_unique"]), (102,101))
