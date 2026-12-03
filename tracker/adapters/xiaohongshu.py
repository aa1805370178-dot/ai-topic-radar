from urllib.parse import quote, urlencode

from .base import (MetricPoint, NormalizedWork, PlatformAdapter, Unavailable, clean_text,
                   first, metric_count, source_ts, unique_works, valid_id, work_url)


class Xiaohongshu(PlatformAdapter):
    platform = "小红书"
    platform_slug = "xiaohongshu"
    uses_browser = True
    home = "https://www.xiaohongshu.com/"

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
        return NormalizedWork(self.platform, key, clean_text(title), work_url(self.platform, key),
            str(first(user, "userId", "user_id", "userid", "id") or ""),
            source_ts(first(note, "time", "create_time", "publish_time", "timestamp")),
            MetricPoint(views=metric_count(first(stats, "viewCount", "view_count")),
                        likes=metric_count(first(stats, "likedCount", "liked_count", "like_count")),
                        comments=metric_count(first(stats, "commentCount", "comment_count", "comments_count")),
                        shares=metric_count(first(stats, "shareCount", "share_count", "shared_count")),
                        collects=metric_count(first(stats, "collectedCount", "collected_count", "collect_count"))),
            description=clean_text(note.get("desc"), 1200), locator=str(locator)[:1024])

    def discover(self, topic, channel):
        if channel == "public":
            data = self.page_data(self.home+"explore", channel)
            if not data or not (items := self.works_from(data)):
                raise Unavailable("公开发现页需要登录或未提供作品数据")
            return items
        items = []
        for query in topic.get("search_keywords", topic["keywords"]):
            if channel == "tikhub":
                data = self.tik("xiaohongshu/app_v2/search_notes",
                                params={"keyword": query, "page": 1, "sort_type": "general", "time_filter": "不限"})
            else:
                data = self.page_data(self.home+"search_result?keyword="+quote(query), channel, "/search/notes")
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
            data = self.page_data(url, channel, "/web/v1/feed")
        return self.select_work(data, key)

    def verify_cookie(self):
        doc = self.http("https://edith.xiaohongshu.com/api/sns/web/v2/user/me", credential="cookie")
        user = doc.get("data") or {}
        return doc.get("success") is True and bool(first(user, "user_id", "userId")) and user.get("guest") is not True
