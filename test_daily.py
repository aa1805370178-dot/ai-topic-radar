import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

import boards
import daily
import daily_sources
from sources import Item


class NotCancelled:
    def get(self):
        return False


class DailyTest(unittest.TestCase):
    def test_calendar_day_once_and_optional_delivery(self):
        with tempfile.TemporaryDirectory() as temp:
            options = {"keywords": "猫咖", "time": "08:00", "sources": {"B站": {"enabled": True}}}
            start = datetime(2026, 11, 22, 7, tzinfo=timezone.utc).timestamp()
            video = "https://www.bilibili.com/video/BV1234567890"

            def run(offset, *, manual=False):
                with patch("daily.time.time", return_value=start + offset):
                    return daily.run(temp, temp, json.dumps(options), "UTC", 0, manual, NotCancelled())

            def item(n):
                return [Item("B站", "BV1234567890", "author", "猫咖开张", video, 0, n)]

            with patch("daily.bili_items", side_effect=[item(4), item(6), item(11), item(None)]) as fetch, \
                    patch("radar.request", return_value={"success": True, "data": 42}) as send:
                self.assertEqual(run(0), "等待今日采集时间")
                self.assertEqual(run(3600), "今日日报已保存在手机")
                self.assertEqual(run(3700), "今日日报已保存在手机")
                fetch.assert_called_once()
                send.assert_not_called()
                options.update(push_key="secret", push_requested=True)
                self.assertIn("受理", run(3800))
                self.assertIn("受理", run(3900))
                send.assert_called_once()
                self.assertIn("保存在手机", run(4000, manual=True))
                send.assert_called_once()
                options.pop("push_key")
                options["push_requested"] = False
                tomorrow = 86400 + 3600
                self.assertIn("保存在手机", run(tomorrow))
                day_file = Path(temp) / "每日采集/2026-11-23.json"
                result = json.loads(day_file.read_text(encoding="utf-8"))
                self.assertEqual(result["works"][0]["comment_change"], 5)
                self.assertIn("保存在手机", run(tomorrow + 5, manual=True))
                snapshot = json.loads(day_file.read_text(encoding="utf-8"))
                self.assertIsNone(snapshot["works"][0]["comment_change"])
                self.assertEqual(snapshot["works"][0]["previous_comments"], 6)
                self.assertNotIn("secret", str(snapshot))
                self.assertEqual(fetch.call_count, 4)

    def test_weibo_and_public_note_use_independent_sources(self):
        link = "https://www.xiaohongshu.com/explore/1234567890abcdef12345678"
        responses = [
            {"code": 0, "data": {"token": "temporary"}},
            {"code": 0, "data": {"data": [{"word": "猫咖开张", "num": 100}], "source": "微博热搜", "callTime": "08:00"}},
            {"code": 0, "data": {"completed": True, "content": "摘要", "source": "微博智搜", "callTime": "08:00"}},
            {"code": 0, "data": {"mid": 456, "text": "猫咖开张", "comments_count": 13}},
            b"<html></html>",
            (f'<meta property="og:title" content="猫咖开张"><meta property="og:url" content="{link}">'
             '<script type="application/ld+json">{"@type":"SocialMediaPosting","commentCount":8}</script>').encode(),
        ]
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("daily_sources.request", side_effect=responses) as net,
            patch("daily.read_public_boards", return_value=[]) as archive,
        ):
            options = {"keywords": "猫咖", "time": "08:00", "sources": {
                "微博": {"enabled": True, "links": "https://weibo.com/123/456", "app_id": "mine", "secret": "private"},
                "小红书": {"enabled": True, "links": link},
                "抖音": {"enabled": True, "links": "https://example.org/video/123"},
            }}
            daily.run(temp, temp, json.dumps(options), "UTC", 0, True, NotCancelled())
            files = list(Path(temp).glob("每日采集/*.json"))
            self.assertEqual(len(files), 1)
            snapshot = json.loads(files[0].read_text(encoding="utf-8"))
            self.assertEqual([w["comments"] for w in snapshot["works"]], [13, 8])
            self.assertEqual(snapshot["events"][0]["evidence_groups"], [[0, 1]])
            self.assertEqual(snapshot["summaries"][0]["query"], "猫咖")
            self.assertIn("链接格式不支持", snapshot["sources"]["抖音"]["notes"][0])
            self.assertNotIn("private", str(snapshot))
            self.assertNotIn("temporary", str(snapshot))
            self.assertEqual(net.call_count, 6)
            self.assertTrue(all(not call.kwargs["follow_redirects"] for call in net.call_args_list))
            archive.assert_called_once_with()
            self.assertIn("抖音公开热榜快照缺少该平台", snapshot["sources"]["抖音"]["notes"])
            for platform in ("微博", "小红书"):
                self.assertFalse(
                    any("公开热榜" in note for note in snapshot["sources"][platform]["notes"])
                )

    def test_discovers_bilibili_videos_without_search_or_links(self):
        row = {"bvid": "BV1234567890", "title": "刚发布的视频", "pubdate": 1_790_000_000,
               "stat": {"reply": 13, "view": 1200, "like": 50}, "owner": {"mid": 17}}
        with patch("daily_sources.request", return_value={"code": 0, "data": {"list": [row]}}) as net:
            items = list(daily_sources.bili_items([], [], [], []))
        self.assertEqual([w.item_id for w in items], [row["bvid"]])
        self.assertEqual((items[0].comments, items[0].views, items[0].discovery), (13, 1200, "B站热门"))
        self.assertEqual(net.call_count, 2)

    def test_discovers_douyin_rising_topic_and_related_video(self):
        data = [{"access_token": "private"}, {"list": [{"sentence": "猫咖新店", "hot_level": 50}]}, {"list": []},
                {"list": [{"video_id": "123", "title": "猫咖新店探访", "statistics": {"comment_count": 8}}]}]
        with patch("daily_sources.request", side_effect=[{"data": dict(d, error_code=0)} for d in data]) as net:
            topics = []
            items = list(daily_sources.douyin_items(["猫咖"], {"app_id": "app", "secret": "secret"}, [], topics))
        self.assertEqual((topics[0]["board"], topics[0]["heat"]), ("上升词", 50))
        self.assertEqual((items[0].title, items[0].comments), ("猫咖新店探访", 8))
        self.assertTrue(all(call.args[0].startswith("https://open.douyin.com/") for call in net.call_args_list))
        self.assertNotIn("private", str(topics))

    def test_rejects_untrusted_link(self):
        with self.assertRaises(ValueError):
            daily_sources.canonical("B站", "https://www.bilibili.com@example.org/video/BV1234567890")

    def test_xiaohongshu_login_redirect_is_not_a_successful_feed(self):
        headers = Message()
        headers["Location"] = "https://www.xiaohongshu.com/login"
        error = HTTPError("https://www.xiaohongshu.com/explore", 302, "Redirect", headers, None)
        with patch("daily_sources.request", side_effect=error):
            notes = []
            self.assertEqual(list(daily_sources.xiaohongshu_items([], notes)), [])
        self.assertIn("要求登录", notes[0])

    def test_bilibili_ai_category_recovers_from_blocked_search(self):
        popular = {"bvid": "BV1234567890", "title": "大模型发布"}
        category = [
            Item("B站", key, "author", title, f"https://www.bilibili.com/video/{key}", 0, 1)
            for key, title in (
                (popular["bvid"], popular["title"]),
                ("BV1234567891", "大模型教程"),
                ("BV1234567892", "猫咖开张"),
            )
        ]
        responses = [
            {"code": 0, "data": {"list": [popular]}},
            {"code": -412},
            HTTPError("https://api.bilibili.com/", 412, "blocked", {}, None),
        ]
        with (
            patch("daily_sources.request", side_effect=responses) as net,
            patch("daily_sources.bilibili", return_value=category) as ai_category,
        ):
            notes = []
            items = list(daily_sources.bili_items(["大模型"], [], [], notes))

        self.assertEqual(
            [(item.item_id, item.discovery) for item in items],
            [("BV1234567890", "B站热门"), ("BV1234567891", "B站 AI 分区")],
        )
        self.assertIn("B站关键词搜索不可用（HTTP 412）", notes)
        ai_category.assert_called_once_with([], notes)
        self.assertEqual(net.call_count, 3)

    def test_public_boards_share_one_fetch_and_apply_keyword_and_freshness_filters(self):
        now = int(datetime(2026, 11, 22, 9, tzinfo=timezone.utc).timestamp())
        explore = "https://www.xiaohongshu.com/explore"
        rows = [
            {"title": "大模型发布", "rank": 1, "hot": "123", "url": "https://example.org/ai"},
            {"title": "猫咖开张", "rank": 2, "num": "45", "url": "http://example.org/cats"},
            {"title": "大模型与猫咖", "rank": 3, "url": "file:///example"},
        ]
        document = {"boards": [
            {"platform": "weibo", "ok": True, "fetched_at": now, "items": rows},
            {"platform": "douyin", "ok": True, "fetched_at": now - 10801, "items": rows},
            {"platform": "xiaohongshu", "ok": True, "fetched_at": now + 300, "items": rows},
        ]}

        def respond(url, *, follow_redirects, **kwargs):
            self.assertFalse(follow_redirects)
            if url == boards.ARCHIVE:
                return document
            self.assertEqual(url, explore)
            self.assertTrue(kwargs["raw"])
            hdrs = Message()
            hdrs["Location"] = "/login"
            raise HTTPError(explore, 302, "redirect", hdrs, None)

        defaults = {**daily.radar.config(), "board_keywords": ["猫咖"]}
        for keywords, expected in (("大模型", rows[0]), ("", rows[1])):
            with self.subTest(keywords=keywords):
                options = {
                    "keywords": keywords,
                    "sources": {
                        platform: {"enabled": True}
                        for platform in ("微博", "抖音", "小红书")
                    },
                }
                with (
                    closing(sqlite3.connect(":memory:")) as db,
                    patch("daily_sources.request", side_effect=respond) as net,
                    patch("daily.radar.config", return_value=defaults),
                ):
                    db.executescript(daily.SCHEMA)
                    snapshot = daily.gather(db, options, "2026-11-22", now)

                self.assertEqual(net.call_count, 2)
                archive_calls = [
                    call for call in net.call_args_list if call.args == (boards.ARCHIVE,)
                ]
                self.assertEqual(len(archive_calls), 1)
                self.assertEqual(archive_calls[0].kwargs, {"follow_redirects": False})
                self.assertEqual(len(snapshot["topics"]), 2)
                self.assertEqual(
                    {topic["platform"] for topic in snapshot["topics"]},
                    {"微博", "小红书"},
                )
                for topic in snapshot["topics"]:
                    self.assertEqual(topic, {
                        "platform": topic["platform"],
                        "board": "公开热榜",
                        "title": expected["title"],
                        "rank": expected["rank"],
                        "heat": int(expected.get("hot") or expected["num"]),
                        "time": now if topic["platform"] == "微博" else now + 300,
                        "source": "公开热榜快照",
                        "url": expected["url"],
                        "rank_change": None,
                        "heat_change": None,
                    })
                self.assertIn(
                    "抖音公开热榜快照超出时效", snapshot["sources"]["抖音"]["notes"],
                )
                self.assertIn(
                    "小红书公开发现页要求登录，本轮未取得自动候选",
                    snapshot["sources"]["小红书"]["notes"],
                )

    def test_failed_official_board_and_missing_credentials_share_archive_failure(self):
        now = int(datetime(2026, 11, 22, 9, tzinfo=timezone.utc).timestamp())
        options = {"keywords": "大模型", "sources": {
            "微博": {"enabled": True},
            "抖音": {"enabled": True, "app_id": "test-id", "secret": "test-secret"},
        }}
        official_responses = [
            {"access_token": "test-token"},
            {"list": [{"sentence": "猫咖开张"}]},
            OSError("test-token"),
        ]
        with (
            closing(sqlite3.connect(":memory:")) as db,
            patch("daily_sources.douyin_call", side_effect=official_responses) as official,
            patch("daily_sources.request", side_effect=OSError("private detail")) as net,
        ):
            db.executescript(daily.SCHEMA)
            snapshot = daily.gather(db, options, "2026-11-22", now)

        self.assertEqual(official.call_count, 3)
        net.assert_called_once_with(boards.ARCHIVE, follow_redirects=False)
        self.assertEqual(snapshot["topics"], [])
        self.assertIn("抖音热点榜失败（OSError）", snapshot["sources"]["抖音"]["notes"])
        for platform in ("微博", "抖音"):
            self.assertIn(
                f"{platform}公开热榜读取失败（OSError）", snapshot["sources"][platform]["notes"],
            )
        for value in ("test-secret", "test-token", "private detail"):
            self.assertNotIn(value, str(snapshot))

    def test_empty_scheduled_runs_retry_and_replace_legacy_zero(self):
        day = "2026-11-22"
        now = int(datetime(2026, 11, 22, 9, tzinfo=timezone.utc).timestamp())
        options = {"keywords": "大模型", "time": "08:00", "sources": {
            "B站": {"enabled": True},
        }}
        item = Item(
            "B站", "BV1234567890", "author", "大模型发布",
            "https://www.bilibili.com/video/BV1234567890", 0, 1,
        )
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("daily.time.time", return_value=now),
            patch("daily.bili_items", side_effect=[[], [], [item]]) as fetch,
        ):
            def run():
                return daily.run(temp, temp, json.dumps(options), "UTC", 0, False, NotCancelled())

            self.assertEqual(run(), "本轮暂无结果，详见本机日报")
            with closing(sqlite3.connect(Path(temp) / "radar.sqlite")) as db:
                select = "SELECT has_data FROM daily_collections WHERE day=?"
                self.assertIsNone(db.execute(select, (day,)).fetchone())
                with db:
                    db.execute("INSERT INTO daily_collections VALUES(?, 0)", (day,))

                self.assertEqual(run(), "本轮暂无结果，详见本机日报")
                self.assertEqual(db.execute(select, (day,)).fetchone(), (0,))
                self.assertEqual(run(), "今日日报已保存在手机")
                self.assertEqual(db.execute(select, (day,)).fetchone(), (1,))
                self.assertEqual(run(), "今日日报已保存在手机")

            self.assertEqual(fetch.call_count, 3)
