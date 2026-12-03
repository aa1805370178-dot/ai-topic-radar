import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import boards
import radar
from ranking import HOUR, Index, Work, group_works, increments, rank
from sources import Item, bilibili_search, social

NOW = 2_000_000_000


def work(key, title, author, prev=1, current=10):
    steps = [0, prev, 2*prev, 3*prev, 3*prev+current, 3*prev+2*current, 3*prev+3*current]
    return Work("B站", str(key), author, title, f"https://example.org/{key}",
                NOW-12*HOUR, "", NOW, [(NOW+(j-6)*HOUR,v) for j,v in enumerate(steps)])


def compute(works):
    idx = Index(works)
    rules = {"豆包服务中断": {"all": ["豆包","宕机"]}}
    return rank(idx,group_works(idx,rules),NOW)


class RadarTest(unittest.TestCase):
    def test_event_rewrites_with_conflicting_action_or_version(self):
        items = [work(1,"Claude 4.5 服务中断，上午没法开工","a"),
                 work(2,"我画到第三张才发现 Claude 4.5 宕机","b"),
                 work(3,"Claude 4.5 涨价，上午没法开工","c"),
                 work(4,"Claude 4.6 服务中断，上午没法开工","d")]
        self.assertEqual([g["families"] for g in group_works(Index(items),{})], [[[0],[1]],[[2]],[[3]]])

    def test_copies_and_different_events(self):
        items = [work(1,"豆包宕机，语音客服一直忙线","a"),
                 work(2,"豆包宕机，语音客服一直忙线！","b"),
                 work(3,"退款之后豆包涨价","c")]
        groups = group_works(Index(items),{})
        self.assertEqual([g["families"] for g in groups], [[[0,1]],[[2]]])
        self.assertEqual(compute(items)[0]["authors"], 1)

    def test_remove_leader(self):
        items = [work(1,"豆包宕机，外卖员的语音订单去哪了","a"),
                 work(2,"宕机的豆包让我画图一个下午","b"),
                 work(3,"公司晨会被豆包宕机打断","c")]
        result = compute(items)[0]
        self.assertEqual(result["tag"],"多作者升温")
        self.assertGreater(result["rest"],1.3)
        items[0] = work(1,items[0].title,"a",1,1000)
        self.assertEqual(compute(items)[0]["tag"],"单作者集中")
        for item in items:
            item.author = "a"
        self.assertEqual(compute(items)[0]["authors"],1)

    def test_cold_start_and_counter_reset(self):
        w = work(1,"AI 有趣事件","a")
        w.samples = [(NOW,500000)]
        self.assertEqual(compute([w])[0]["tag"],"新线索")
        w.samples = [(NOW-5*HOUR,100),(NOW-HOUR,500),(NOW,30)]
        self.assertEqual(increments(w,NOW),([0.,0.],[0,0]))

    def test_partial_window_constant_rate(self):
        w = work(1,"AI 事件","a",10,10)
        w.samples = w.samples[1:]
        self.assertAlmostEqual(compute([w])[0]["growth"],1)

    def test_board_rank_and_stale_snapshot(self):
        db = sqlite3.connect(":memory:")
        db.executescript(boards.SCHEMA)
        for t,pos in [(NOW-5*HOUR,15),(NOW-HOUR,12),(NOW,3)]:
            source = {"platform":"weibo","ok":True,"fetched_at":datetime.fromtimestamp(t,timezone.utc).isoformat(),
                      "items":[{"title":"豆包语音模仿自己","url":"https://s.weibo.com/","rank":pos}]}
            ok,_ = boards.ingest(db,{"boards":[source]},["豆包"],NOW)
            self.assertEqual(ok,t>=NOW-3*HOUR)
        self.assertIn("+9.0 位/小时",boards.board_lines(db,NOW,3)[0])

    def test_paid_adapters(self):
        fixtures = [
            ("微博",{"mblog":{"user":{"id":123},"id":456,"text":"豆包语音","comments_count":12}}),
            ("小红书",{"id":"456","note_card":{"user":{"user_id":"123"},"display_title":"豆包语音",
                                               "interact_info":{"comment_count":"12"}}}),
            ("抖音",{"aweme_info":{"aweme_id":"456","author":{"uid":"123"},"desc":"豆包语音",
                                   "statistics":{"comment_count":12},"create_time":NOW}})]
        for p,payload in fixtures:
            with self.subTest(p=p), patch.dict("os.environ",{"RADAR_TIKHUB_TOKEN":"test"}), patch(
                    "sources.request",return_value={"code":200,"data":[payload]}):
                entries = list(social(p,"豆包"))
                self.assertEqual([(x.item_id,x.comments) for x in entries],[("456",12)])

    def test_search_snapshot_tracks_keywords_and_platform_failures(self):
        with sqlite3.connect(":memory:") as db:
            db.executescript(radar.SCHEMA + boards.SCHEMA)
            db.execute("INSERT INTO works VALUES(?,?,?,?,?,?,?,?,?)",
                       ("微博", "old", "1", "上次搜到的猫", "https://example.org/old", NOW, "", NOW-60, NOW-60))
            doc = {"boards": [{"platform": "weibo", "ok": True, "fetched_at": NOW,
                              "items": [{"title": "猫咖新开业", "rank": 2, "url": "https://s.weibo.com/"}]}]}
            settings = {"mobile_queries": ["猫咖", "天气/北京"], "board_keywords": ["猫咖", "天气/北京"],
                        "tikhub_token": "test", "recent_only": False}
            seen = []

            def works(platform, query, token, **options):
                seen.append((platform, query, token))
                if platform == "小红书":
                    raise OSError("private request URL")
                if platform != "微博":
                    result = Item(platform, "123", "42", query, "https://example.org/123", NOW, None)
                    yield result
                    yield result

            with patch("boards.request", return_value=doc), patch("radar.social", side_effect=works), patch(
                    "radar.bilibili_search", side_effect=lambda q, token, _: works("B站", q, token)):
                _, result = radar.search_snapshot(db, settings, NOW)
                settings["tikhub_token"] = ""
                _, public_only = radar.search_snapshot(db, settings, NOW + 1)

            self.assertEqual(seen, [(p, q, "test") for q in settings["mobile_queries"] for p in radar.SEARCH_PLATFORMS])
            cat, weather = (result["queries"][q] for q in settings["mobile_queries"])
            self.assertEqual([w["title"] for w in cat["platforms"]["抖音"]["works"]], ["猫咖"])
            self.assertEqual(weather["platforms"]["B站"]["works"][0]["title"], "天气/北京")
            self.assertEqual(cat["platforms"]["微博"]["works"], [])
            self.assertIn("OSError", cat["platforms"]["小红书"]["status"])
            self.assertNotIn("private request URL", str(result))
            self.assertEqual([hit["title"] for hit in cat["boards"]], ["猫咖新开业"])
            self.assertEqual(weather["boards"], [])
            self.assertEqual(public_only["queries"]["猫咖"]["platforms"]["B站"]["works"], [])

    def test_bilibili_search_keeps_results_without_comment_details(self):
        results = {"code": 200, "data": {"data": {"result": [{"bvid": "BV1234567890", "mid": 1,
                   "title": '<em class="keyword">猫咖</em> &amp; 茶', "pubdate": NOW}]}}}
        warnings = []
        with patch("sources.request", side_effect=[results, {"code": -412}]):
            item, = bilibili_search("猫咖", "test", warnings)
        self.assertEqual((item.title, item.published, item.comments), ("猫咖 & 茶", NOW, None))
        self.assertIn("限制访问", warnings[0])

    def test_delivery_retries_and_one_notification_per_day(self):
        db = sqlite3.connect(":memory:")
        db.executescript(radar.SCHEMA)
        with patch.dict("os.environ",{"RADAR_NTFY_TOPIC":"demo","RADAR_PUSHPLUS_TOKEN":"test"}), patch(
                "radar.request",side_effect=[OSError("offline"),{"id":"ok"}]) as send:
            radar.deliver(db,"日报",NOW,"ntfy")
            radar.deliver(db,"日报",NOW,"ntfy")
            radar.deliver(db,"日报",NOW,"微信")
            self.assertEqual(send.call_count,2)

    def test_qq_private_group_and_acknowledgement(self):
        report = "# 日报\n## 多作者升温\n\n- **模型开源**\n  - [原文](<https://example.org/12>)\n"
        for group in ("", "123456"):
            db = sqlite3.connect(":memory:")
            db.executescript(radar.SCHEMA)
            with self.subTest(group=group), patch.dict("os.environ", {}, clear=True), patch(
                    "radar.request", side_effect=[{"success": False}, {"success": True, "data": 42}]) as send:
                for _ in range(3):
                    radar.deliver(db, report, "2026-03-01", "QQ", settings={"qmsg_key":"abc", "qmsg_group":group})
                self.assertEqual(send.call_count, 2)
                args, kwargs = send.call_args
                self.assertEqual(args, ("https://qmsg.zendee.cn/v3/jsend/abc",))
                body = kwargs["body"]
                self.assertEqual(body.get("group"), group or None)
                self.assertIn("模型开源", body["msg"])
                self.assertNotIn("https://", body["msg"])
                self.assertEqual(db.execute("SELECT channel FROM sent").fetchall(), [("QQ",)])

    def test_clock_between_samples_and_catch_up(self):
        db = sqlite3.connect(":memory:")
        db.executescript(radar.SCHEMA + boards.SCHEMA)
        cfg = dict(timezone="UTC", digest_time="08:35", interval_minutes=60, phone_channel="QQ",
                   topic_rules={}, top_n=5, qmsg_key="test")
        at = int(datetime(2026, 3, 1, 8, 0, tzinfo=timezone.utc).timestamp())
        db.execute("INSERT INTO clock_state VALUES('success',?)", (at,))
        self.assertTrue(radar.claim_window(db, "sample_attempt", at, 3600))
        with tempfile.TemporaryDirectory() as folder, patch("radar.collect") as sample, patch(
                "radar.request", return_value={"success":True,"data":42}) as send:
            for minutes in (34, 35, 36, 59):
                radar.scheduled_step(db, Path(folder), cfg, at + 60*minutes)
                self.assertEqual(send.call_count, int(minutes >= 35))
            self.assertTrue((Path(folder)/"日报"/"2026-03-01.md").is_file())
            sample.assert_not_called()
            db.execute("DELETE FROM sent")
            radar.scheduled_step(db, Path(folder), cfg, at + 60*59)
            self.assertEqual(send.call_count, 2)

    def test_legacy_hour_and_time_validation(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(radar, "ROOT", Path(folder)):
            (Path(folder)/"config.json").write_text(
                '{"interval_minutes":60,"digest_hour":7,"timezone":"UTC","top_n":5,"phone_channel":"ntfy"}')
            self.assertEqual(radar.config()["digest_time"], "07:00")
            radar.save_settings({"digest_time":"12:08"})
            with self.assertRaises(ValueError):
                radar.save_settings({"digest_time":"24:00"})
            self.assertEqual(radar.config()["digest_time"], "12:08")


if __name__ == "__main__":
    unittest.main()
