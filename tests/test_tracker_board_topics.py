import json
import unittest
from pathlib import Path
from threading import Event
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from tracker.adapters.base import BoardEntry, Unavailable
from tracker.adapters.bilibili import Bilibili
from tracker.board_flow import board_flow
from tracker.board_sources import NATIONAL
from tracker.board_tags import collect
from tracker.board_topics import fetch_topic, read_cache, store_topic, typed_tags
from tracker.db import Database, HOUR, now_ts
from tracker.server import create_app


class TopicEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(Path(self.enterContext(TemporaryDirectory())) / "topics.sqlite")
        self.db.initialize()
        self.now = now_ts()
        self.ids = ["BV0000000001", "BV0000000002"]
        self.db.save_boards([BoardEntry("B站", self.now, "影片", n+1, board=NATIONAL,
                             url="https://www.bilibili.com/video/"+i) for n,i in enumerate(self.ids)])
        self.adapter = object.__new__(Bilibili)
        self.adapter._web = Mock(side_effect=lambda path, params: {
            "View": {"bvid": params["bvid"], "desc": "secret", "mission_id": 27 if params["bvid"]==self.ids[0] else None},
            "Tags": [{"tag_id": 91, "tag_type":"topic", "tag_name":"测试活动"},
                     {"tag_id": 72, "tag_type":"old_channel", "tag_name":"GPT"},
                     {"tag_id": 0, "tag_type":"bgm", "tag_name":"歌曲"}]})
        self.adapter.http = Mock(return_value={"code":0,"data":{
            "top_details":{"topic_item":{"id":91,"name":"测试活动","description":"secret","view":100,"like":0}},
            "functional_card":{"traffic_card":{"name":"新一期","jump_url":"https://bad.example/path"}}}})
        self.stop = Event()
        self.enterContext(patch.object(self.stop, "wait", return_value=False))

    def run_at(self, t):
        with patch("tracker.board_tags.now_ts", return_value=t):
            return collect(self.db, self.adapter, lambda s:s.replace("secret","***"), self.stop)

    def test_migration_dedup_and_no_time_travel(self):
        with self.db.connect(write=True) as conn:
            conn.execute("INSERT INTO bili_board_tags VALUES(?,?,?)", (self.ids[0],self.now,json.dumps(["GPT"])))
        stats = self.run_at(self.now+1)
        self.assertEqual((stats["typed"], stats["topic_attempts"]), (2,1))
        self.assertEqual(self.run_at(self.now+10)["attempts"], 0)
        self.adapter.http.assert_called_once()
        with self.db.connect() as conn:
            self.assertIsNone(read_cache(conn, self.now, self.ids[0])["evidence"])
            r = board_flow(conn, "B站", self.now+2, keyword="GPT")
            self.assertEqual(r["evidence_coverage"], {"typed":2,"with_topic":2,"with_mission":1,"unknown":0})
            self.assertEqual(r["current"][0]["tag_match_types"], ["old_channel"])
            self.assertEqual(r["current"][0]["ordinary_tags"], [{"name":"GPT","id":72}])
            self.assertIsNone(r["current"][1]["mission_id"])
            self.assertEqual(r["topic_cache"][0]["card"]["url"], "")
            self.assertNotIn("secret", str(r))
            self.assertNotIn("歌曲", str(r))
            self.assertEqual(board_flow(conn,"B站",self.now+2,keyword="测试活动")["current"][0]["tag_match_types"],["topic"])

    def test_refresh_without_refetching_videos_and_counter_rollback(self):
        self.run_at(self.now)
        self.adapter.http.return_value["data"]["top_details"]["topic_item"].update(view=95,like=7)
        self.assertEqual(self.run_at(self.now+HOUR)["topic_success"],1)
        self.assertEqual(self.adapter._web.call_count,2)
        with self.db.connect() as conn:
            t=read_cache(conn,self.now+HOUR,platform_topic_id=91)["topics"][0]
            self.assertEqual(len(t["history"]),2)
            self.assertIsNone(t["delta"]["view"])
            self.assertEqual(t["delta"]["like"],7)
            self.assertIsNone(t["metrics"]["discuss"])
            self.assertNotIn("delta",read_cache(conn,self.now,platform_topic_id=91)["topics"][0])

    def test_limited_topic_does_not_erase_prior_cache(self):
        self.run_at(self.now)
        self.adapter.http.return_value={"code":-412}
        self.assertEqual(self.run_at(self.now+HOUR)["status"],"blocked")
        with self.db.connect() as conn:
            t=read_cache(conn,self.now+HOUR,self.ids[1])["topics"][0]
            self.assertTrue(t["stale"])
            self.assertEqual(t["metrics"]["view"],100)

    def test_ambiguous_id_and_read_only_api(self):
        self.run_at(self.now)
        with self.assertRaises(Unavailable):
            fetch_topic(self.adapter, 92)
        with TestClient(create_app(self.db.path,autostart=False), base_url="http://127.0.0.1") as client:
            path="/api/agent/bili-topics"
            self.assertEqual(client.get(path).status_code,422)
            self.assertEqual(client.get(path,params={"bv":self.ids[1],"platform_topic_id":91}).status_code,422)
            self.assertEqual(client.get(path,params={"bv":self.ids[0]}).json()["evidence"]["mission_id"],27)
            self.assertEqual(client.get(path,params={"platform_topic_id":91}).json()["topics"][0]["description"],"***")
