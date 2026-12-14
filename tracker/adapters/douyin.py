import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from daily_sources import DOUYIN

from .base import (MetricPoint, NormalizedWork, PlatformAdapter, Unavailable, clean_text,
                   field_tags, first, hashtags, metric_count, normalized_tags, parse_work_url, source_ts,
                   unique_works, valid_id, work_url)
from ..analytics import matches


CHALLENGE_TITLE = re.compile(r"<title\b[^>]*>[^<]*(?:验证码|安全验证|人机验证)[^<]*</title\s*>", re.I)
CHALLENGE_WIDGET = (":is(#captcha_container, #captcha-verify-image, #secsdk-captcha-drag-wrapper, "
                    ".captcha_verify_container, iframe[src*='captcha']):visible")


class Douyin(PlatformAdapter):
    platform = "抖音"
    platform_slug = "douyin"
    uses_browser = True
    uses_open_api = True
    home = "https://www.douyin.com/"

    def __init__(self, vault, browser):
        super().__init__(vault, browser)
        self.hot_videos = {}

    def normalize(self, row, locator=""):
        key = str(first(row, "aweme_id", "awemeId", "video_id") or "")
        if not valid_id(self.platform, key) and row.get("share_url"):
            # Open platform IDs may be app-scoped. Use only a direct public share URL for those rows.
            url = row["share_url"]
            if isinstance(url, str) and url.startswith(self.home+"video/"):
                try:
                    key = parse_work_url(url).work_id
                except ValueError:
                    return None
        if not valid_id(self.platform, key):
            return None
        title = clean_text(row.get("desc") or row.get("title")) or key
        stats = row.get("statistics") or row.get("stats") or row
        author = row.get("author") or {}
        tags = normalized_tags([
            *field_tags(row, ("text_extra", "textExtra", "cha_list", "challenges", "tags"),
                        ("hashtag_name", "hashtagName", "cha_name", "challenge_name", "name")),
            *hashtags(row.get("desc"), row.get("title"), row.get("description")),
        ])
        return NormalizedWork(self.platform, key, title, work_url(self.platform, key),
            str(first(author, "uid", "sec_uid", "secUid") or row.get("author_id") or ""),
            source_ts(first(row, "create_time", "createTime")),
            MetricPoint(views=metric_count(first(stats, "play_count", "playCount")),
                        likes=metric_count(first(stats, "digg_count", "diggCount", "like_count")),
                        comments=metric_count(first(stats, "comment_count", "commentCount")),
                        shares=metric_count(first(stats, "share_count", "shareCount")),
                        collects=metric_count(first(stats, "collect_count", "collectCount"))), locator=locator,
            tags=tags)

    def _open(self, path, params=None, body=None):
        # The open platform uses an access-token header rather than a bearer header.
        self.session.headers.update({"access-token": self.open_token} if self.open_token else {})
        try:
            result = self.http(DOUYIN + path, params=params, body=body)
        finally:
            self.session.headers.pop("access-token", None)
        data = result["data"]
        if data.get("error_code") != 0:
            raise Unavailable("抖音开放平台未授权或未返回数据")
        return data

    def get_open_token(self):
        if not self.open_token:
            token = self._open("/oauth/client_token/", body={"client_key": self.credentials["app_id"],
                    "client_secret": self.credentials["app_secret"], "grant_type": "client_credential"}).get("access_token")
            if not isinstance(token, str) or not token:
                raise Unavailable("应用凭证未获授权", blocked=True)
            self.open_token = token
        return self.open_token

    def _videos(self, word):
        if word not in self.hot_videos:
            self.get_open_token()
            doc = self._open("/hotsearch/videos/", {"hot_sentence": word})
            self.hot_videos[word] = unique_works(self.normalize(row, word) for row in doc["list"])
        return self.hot_videos[word]

    @staticmethod
    def _check_web_page(html, page):
        if CHALLENGE_TITLE.search(html) or (
                page is not None and page.locator(CHALLENGE_WIDGET).first.is_visible()):
            raise Unavailable("抖音触发验证挑战，暂不可自动抓取", blocked=True)

    def discover(self, topic, channel):
        items = []
        if channel == "open_api":
            board = self.board(0, channel)
            for word in [row.title for row in board if matches(row.title, topic)][:4]:
                items.extend(self._videos(word))
        else:
            for query in topic.get("search_keywords", topic["keywords"]):
                if channel == "tikhub":
                    data = self.tik("douyin/search/fetch_general_search_v2",
                            body={"keyword": query, "cursor": 0, "sort_type": "0", "publish_time": "0",
                                  "content_type": "0", "filter_duration": "0", "search_id": "", "backtrace": ""})
                else:
                    data = self.page_data(self.home+"search/"+quote(query, safe=""), channel, "/search/item/",
                                          check_page=self._check_web_page)
                items.extend(self.works_from(data, 10))
                if channel != "tikhub" and not items:
                    raise Unavailable("搜索页未提供作品数据")
        return unique_works(items)

    def resample(self, work, channel):
        key = work["work_id"]
        if channel == "open_api":
            if not work.get("locator"):
                raise Unavailable("开放平台回访需要已知关联热点词")
            for item in self._videos(work["locator"]):
                if item.work_id == key and item.metrics.has_data():
                    return [item]
            raise Unavailable("热点词接口未返回该作品")
        if channel == "tikhub":
            doc = self.tik("douyin/web/fetch_one_video", params={"aweme_id": key})
        else:
            doc = self.page_data(work_url(self.platform, key), channel, "/aweme/detail/",
                                 check_page=self._check_web_page)
        return self.select_work(doc, key)

    def board(self, now, channel):
        if channel == "public":
            doc = self.http("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/")
            if doc.get("status_code") != 0 or not isinstance(doc.get("word_list"), list):
                raise Unavailable("抖音公开榜无效")
            stamp = datetime.fromisoformat(doc["active_time"])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone(timedelta(hours=8)))
            stamp = int(stamp.timestamp())
            if not -300 <= now - stamp <= 10800:
                raise Unavailable("抖音公开榜已过期")
            return [self.board_entry(stamp, title, rank, heat=row.get("hot_value"), board="实时热点榜",
                                     url=self.home+"search/"+quote(title, safe=""))
                    for rank, row in enumerate(doc["word_list"][:50], 1)
                    if isinstance(row, dict) and (title := clean_text(row.get("word")))]
        if channel != "open_api":
            return super().board(now, channel)
        self.get_open_token()
        doc = self._open("/hotsearch/sentences/")
        stamp = source_ts(doc.get("active_time")) or now
        return [self.board_entry(stamp, row["sentence"], rank, heat=row.get("hot_level"),
                                 url=self.home+"search/"+quote(row["sentence"], safe=""), board="热点榜")
                for rank, row in enumerate(doc["list"], 1) if row.get("sentence")]

    def verify_cookie(self):
        data = self.http(self.home+"aweme/v1/web/user/profile/self/", credential="cookie",
                         params={"device_platform": "webapp", "aid": 6383})
        user = data.get("user") or {}
        return data.get("status_code") == 0 and bool(user.get("uid") or user.get("sec_uid"))
