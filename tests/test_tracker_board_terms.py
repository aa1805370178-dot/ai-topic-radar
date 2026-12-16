"""Synthetic contract tests. No provider access or production samples."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from tracker.board_sources import GUEST, NATIONAL
from tracker.board_terms import collect, read, extract
from tracker.db import DAY, HOUR, Database, now_ts
from tracker.server import create_app


def video(i, title, creator, source=NATIONAL):
    return {"id": f"BV{i:010d}", "title": title, "creator": creator, "source": source}


def batch(base):
    return ([video(base+i, f"Tool 2.4 Nebula {base+i}", str(base+i)) for i in range(6)] +
            [video(base+i, f"else {base+i}", str(base+i)) for i in range(6, 106)])


class TermTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(Path(self.enterContext(TemporaryDirectory())) / "radar.sqlite")
        self.db.initialize()
        self.db.create_topic(name="词库测试", keywords=["Tool"], platforms=["B站"])
        self.ts = now_ts()-3*DAY

    def add(self, ts, videos):
        raw = json.dumps({"videos": videos})
        with self.db.connect(write=True) as conn:
            conn.execute("INSERT INTO bili_reference VALUES(?,?)", (ts, raw))
        collect(self.db, ts)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT items FROM bili_reference WHERE ts=?", (ts,)).fetchone()[0], raw)
            return read(conn, "Tool", "nebula")

    def test_lifecycle_disjoint_authors_and_separate_tables(self):
        first = self.add(self.ts, batch(0))
        self.assertFalse(first["affects_ranking"])
        self.assertEqual(first["counts"], {"candidates": 1, "verified": 0})
        self.assertEqual(first["candidates"][0]["qualified_at"], self.ts)
        collect(self.db, self.ts)
        again = self.add(self.ts+HOUR, batch(0))
        self.assertEqual(again["coverage"]["batches"], 2)
        self.assertEqual(again["coverage"]["new_works"], 0)
        same = self.add(self.ts+DAY, [video(500+i, f"Tool Nebula2.4 X{i}", str(i)) for i in range(6)])
        self.assertFalse(same["verified"])
        self.assertEqual(same["candidates"][0]["follow_up"]["support"], 0)
        new = self.add(self.ts+DAY+HOUR, batch(200))
        self.assertEqual(new["counts"], {"candidates": 0, "verified": 1})
        self.assertEqual(new["verified"][0]["follow_up"]["support"], 6)
        self.db.initialize()
        with self.db.connect() as conn:
            self.assertEqual(read(conn, "tool", "2.4NEBULA")["counts"], new["counts"])
            self.assertEqual(conn.execute("SELECT count(*) FROM board_snapshots").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM work_metrics").fetchone()[0], 0)
        expired = self.add(self.ts+33*DAY, [video(1000, "独立", "x")])
        self.assertEqual(expired["counts"], {"candidates": 0, "verified": 0})

    def test_source_scope_copies_and_missing_author(self):
        x = self.add(self.ts, [video(1, "Tool Nebula2.4", "a"), video(2, "Tool 2.4Nebula", "a"),
                              video(3, "Tool Nebula2.4", "b"), video(4, "Tool Nebula2.4 demo", ""),
                              video(5, "Tool Nebula2.4 more", "d", "新投稿"),
                              video(6, "Tool Nebula2.4 last", "e", GUEST)])
        self.assertEqual(x["coverage"]["missing_author"], 1)
        self.assertEqual(x["coverage"]["works"], 3)
        self.assertFalse(x["candidates"])
        self.assertIn("nebula 2.4", extract("tool-2.4 nebula"))
        self.assertIn("nebula 2.4", extract("nebula2.4"))

    def test_hourly_commit_queues_only_fresh_observations(self):
        from unittest.mock import Mock
        from tracker.adapters.base import BoardEntry, Collection, MetricPoint
        from tracker.adapters.bilibili import Bilibili
        from tracker.scheduler import Scheduler
        from tracker.sections import bili_boards

        adapter = object.__new__(Bilibili)
        adapter.blocked = set()
        entries = [BoardEntry("B站", self.ts, row["title"], i+1, board=NATIONAL,
                              url="https://www.bilibili.com/video/"+row["id"],
                              metrics=MetricPoint(views=10), published=self.ts-HOUR,
                              author_id="author-"+row["creator"]) for i, row in enumerate(batch(0))]
        adapter.collect = Mock(return_value=Collection(entries, "public", (), True))
        adapter.partition_boards = Mock(return_value=[])
        adapter.recent_uploads = Mock(return_value=[])
        scheduler = Scheduler(self.db, Mock(), None)
        self.addCleanup(scheduler.stop)
        bili_boards(scheduler, adapter, self.ts, str)
        bili_boards(scheduler, adapter, self.ts+100, str, subscription=True)
        scheduler.maintenance_pool.submit(lambda: None).result(timeout=10)
        adapter.collect.assert_called_once()
        with self.db.connect() as conn:
            result = read(conn, "Tool", "Nebula")
            self.assertEqual(result["coverage"]["batches"], 1)
            self.assertEqual(result["counts"], {"candidates": 1, "verified": 0})
            self.assertEqual(conn.execute("SELECT count(*) FROM bili_reference").fetchone()[0], 1)

    def test_empty_no_replay_and_http(self):
        with self.db.connect(write=True) as conn:
            conn.execute("INSERT INTO bili_reference VALUES(?,?)",
                         (self.ts, json.dumps({"videos": batch(0)})))
        with TestClient(create_app(self.db.path, autostart=False), base_url="http://127.0.0.1") as client:
            path = "/api/agent/bili-terms"
            self.assertIsNone(client.get(path).json()["as_of"])
            self.assertEqual(client.get(path+"?limit=0").status_code, 422)
            self.add(self.ts+HOUR, batch(200))
            result = client.get(path+"?keyword=TOOL&term=nebula&limit=1").json()
            self.assertEqual(result["candidates"][0]["current"]["support"], 6)
            self.assertEqual(result["coverage"]["works"], 106)
            self.assertNotIn("creator", str(result))
            self.assertEqual(client.get(path+"?keyword=other").json()["candidates"], [])
            self.assertEqual(client.get(path+"?keyword=tool&offset=1").json()["candidates"], [])
