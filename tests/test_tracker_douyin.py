import unittest
from unittest.mock import Mock, patch

from tracker.adapters.douyin import Douyin
from tracker.adapters.base import Unavailable


class DouyinWebTests(unittest.TestCase):
    topic = {"keywords": ["AI"]}
    challenge = "抖音触发验证挑战，暂不可自动抓取"

    def setUp(self):
        self.adapter = self.enterContext(Douyin(Mock(), None))
        self.page = self.adapter.browser_page = Mock()
        self.page.locator.return_value.first.is_visible.return_value = False
        self.page.content.return_value = "<html><title>搜索 - 抖音</title></html>"

    def test_cookie_challenge_title_surfaces_in_collector_notes(self):
        html = "<html><title>验证码</title><body><div id='root'></div></body></html>"
        with (patch.object(self.adapter, "channels", return_value=("cookie",)),
              patch.object(self.adapter, "http", return_value=html) as http):
            result = self.adapter.collect("discover", self.topic)
        self.assertFalse(result.ok)
        self.assertEqual(result.items, [])
        self.assertEqual(result.notes, (f"cookie：{self.challenge}",))
        self.assertIn(("discover", "cookie"), self.adapter.blocked)
        http.assert_called_once_with("https://www.douyin.com/search/AI", raw=True, credential="cookie")

    def test_visible_browser_challenge_surfaces_after_search_response_timeout(self):
        self.page.locator.return_value.first.is_visible.return_value = True
        with patch.object(self.adapter, "navigate_for_response", side_effect=TimeoutError):
            with self.assertRaisesRegex(Unavailable, self.challenge) as error:
                self.adapter.discover(self.topic, "browser")
        self.assertTrue(error.exception.blocked)
        self.page.evaluate.assert_not_called()

    def test_hidden_challenge_markup_with_nested_search_works(self):
        self.page.content.return_value = '<html><div id="captcha_container" hidden></div></html>'
        response = Mock()
        response.json.return_value = {
            "status_code": 0,
            "data": [{"aweme_info": {"aweme_id": "123", "desc": "AI",
                                    "statistics": {"digg_count": 8, "comment_count": 0}}}],
        }
        with patch.object(self.adapter, "navigate_for_response", return_value=response):
            items = self.adapter.discover(self.topic, "browser")
        self.assertEqual([(item.work_id, item.title) for item in items], [("123", "AI")])
        self.assertEqual((items[0].metrics.likes, items[0].metrics.comments), (8, 0))

    def test_empty_search_html_has_no_assumed_login_gate(self):
        with patch.object(self.adapter, "http", return_value='<html><script src="captcha.js"></script></html>'):
            with self.assertRaisesRegex(Unavailable, "^搜索页未提供作品数据$") as error:
                self.adapter.discover(self.topic, "public")
        self.assertFalse(error.exception.blocked)

    def test_resample_surfaces_cookie_challenge(self):
        with patch.object(self.adapter, "http", return_value="<html><title>验证码</title></html>"):
            with self.assertRaisesRegex(Unavailable, self.challenge):
                self.adapter.resample({"work_id": "123"}, "cookie")
