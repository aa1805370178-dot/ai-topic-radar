import re
from urllib.parse import quote, urlencode, urlsplit

from .base import (MetricPoint, NormalizedWork, PlatformAdapter, Unavailable, clean_text,
                   field_tags, first, hashtags, metric_count, normalized_tags, source_ts, unique_works, valid_id,
                   work_url)

API_HOME = "https://edith.xiaohongshu.com/"
USER_ME = API_HOME + "api/sns/web/v2/user/me"
AUTH_ERROR = "小红书登录已失效，请重新打开浏览器登录"
AUTH_CODES = {"-100", "-101", "300011", "300012"}
AUTH_STATUSES = {401, 403, 461, 471}
AUTH_PATHS = {"login", "website-login", "captcha", "verify"}
AUTH_PROMPT = re.compile(r"^(?:请先登录|请登录后查看|登录后查看(?:更多内容)?|请完成(?:安全)?验证|安全验证|访问受限)[！。]?$")


class Xiaohongshu(PlatformAdapter):
    platform = "小红书"
    platform_slug = "xiaohongshu"
    uses_browser = True
    home = "https://www.xiaohongshu.com/"

    @staticmethod
    def _auth_url(url):
        return not AUTH_PATHS.isdisjoint(urlsplit(url).path.lower().split("/"))

    def check_browser_response(self, response):
        if response.status in AUTH_STATUSES or self._auth_url(response.url):
            raise Unavailable(AUTH_ERROR, blocked=True)

    def browser_response_data(self, response):
        document = super().browser_response_data(response)
        if isinstance(document, dict):
            data = document.get("data")
            if str(document.get("code")) in AUTH_CODES or (isinstance(data, dict) and data.get("guest") is True):
                raise Unavailable(AUTH_ERROR, blocked=True)
        return document

    def _check_web_page(self, _html, page):
        if page is not None and (self._auth_url(page.url) or page.get_by_text(AUTH_PROMPT).first.is_visible()):
            raise Unavailable(AUTH_ERROR, blocked=True)

    def normalize(self, row):
        note = row.get("noteCard") or row.get("note_card") or row.get("note") or row
        if not isinstance(note, dict):
            return None
        key = str(first(note, "noteId", "note_id", "id") or row.get("id") or "").lower()
        title = first(note, "title", "display_title", "displayTitle", "desc")
        if not valid_id(self.platform, key) or not title:
            return None
        user = note.get("user") or {}
        stats = note.get("interactInfo") or note.get("interact_info") or note
        locator = first(row, "xsecToken", "xsec_token") or first(note, "xsecToken", "xsec_token") or ""
        tags = normalized_tags([
            *field_tags(note, ("tagList", "tag_list", "topics", "tags"), ("name", "tag_name", "tagName")),
            *hashtags(note.get("title"), note.get("display_title"), note.get("displayTitle"), note.get("desc"),
                      note.get("description")),
        ])
        return NormalizedWork(self.platform, key, clean_text(title), work_url(self.platform, key),
            str(first(user, "userId", "user_id", "userid", "id") or ""),
            source_ts(first(note, "time", "create_time", "publish_time", "timestamp")),
            MetricPoint(views=metric_count(first(stats, "viewCount", "view_count")),
                        likes=metric_count(first(stats, "likedCount", "liked_count", "like_count")),
                        comments=metric_count(first(stats, "commentCount", "comment_count", "comments_count")),
                        shares=metric_count(first(stats, "shareCount", "share_count", "shared_count")),
                        collects=metric_count(first(stats, "collectedCount", "collected_count", "collect_count"))),
            description=clean_text(note.get("desc"), 1200), locator=str(locator)[:1024], tags=tags)

    def discover(self, topic, channel):
        if channel == "public":
            data = self.page_data(self.home+"explore", channel)
            if not data or not (items := self.works_from(data)):
                raise Unavailable("公开发现页需要登录或未提供作品数据")
            return items
        items = []
        for query in topic.get("search_keywords", topic["keywords"]):
            if channel == "browser":
                self.check_browser_preemption()
            if channel == "tikhub":
                data = self.tik("xiaohongshu/app_v2/search_notes",
                                params={"keyword": query, "page": 1, "sort_type": "general", "time_filter": "不限"})
            else:
                data = self.page_data(self.home+"search_result?keyword="+quote(query), channel, "/search/notes",
                                      check_page=self._check_web_page)
                if not self.works_from(data, 1):
                    raise Unavailable("搜索页未提供作品数据，可能要求登录")
            items.extend(self.works_from(data, 10))
        return unique_works(items)

    def resample(self, work, channel):
        key = work["work_id"]
        if channel == "tikhub":
            data = self.tik("xiaohongshu/app_v2/get_image_note_detail", params={"note_id": key})
        else:
            url = work_url(self.platform, key)
            if work.get("locator"):
                url += "?"+urlencode({"xsec_token": work["locator"], "xsec_source": "pc_search"})
            data = self.page_data(url, channel, "/web/v1/feed", check_page=self._check_web_page)
        return self.select_work(data, key)

    def verify_cookie(self):
        try:
            if self._authenticated_user(self.http(USER_ME, credential="cookie")):
                return True
        except (Unavailable, ValueError):
            pass
        if self.browser is None:
            return False

        # The site's explore page makes its own signed user/me request.
        with self.browser.verifying_cookie(self.cookie, urls=(self.home, API_HOME)) as context:
            response = self.navigate_for_response(
                context.new_page(), self.home + "explore",
                lambda r: r.url.partition("?")[0] == USER_ME and r.request.method == "GET",
            )
            return response.ok and self._authenticated_user(response.json())

    @staticmethod
    def _authenticated_user(doc):
        if not isinstance(doc, dict) or doc.get("success") is not True or doc.get("code") != 0:
            return False
        user = doc.get("data")
        return (isinstance(user, dict) and user.get("guest") is False
                and bool(user.get("user_id") or user.get("userId")))
