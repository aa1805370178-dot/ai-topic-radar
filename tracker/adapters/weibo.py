import re
from dataclasses import replace
from urllib.parse import urlencode

from daily_sources import WEIBO

from .base import (MetricPoint, NormalizedWork, PlatformAdapter, Unavailable, clean_text,
                   field_tags, first, hashtags, metric_count, normalized_tags, parse_work_url, source_ts,
                   unique_works, valid_id, work_url)


class Weibo(PlatformAdapter):
    platform = "微博"
    uses_open_api = True
    home = "https://m.weibo.cn/"

    def normalize(self, row):
        key = str(first(row, "idstr", "mid", "id") or "")
        text = row.get("text_raw") or row.get("text")
        if not valid_id(self.platform, key) or not text or not isinstance(row.get("user"), dict):
            return None
        tags = normalized_tags([
            *field_tags(row, ("topic_struct", "topics", "tags"), ("topic_title", "topic_name", "tag_name", "name")),
            *hashtags(row.get("text_raw"), row.get("text"), row.get("title"), row.get("description"),
                      row.get("longTextContent")),
        ])
        return NormalizedWork(self.platform, key, clean_text(text), work_url(self.platform, key),
            str(first(row["user"], "idstr", "id") or ""), source_ts(row.get("created_at")),
            MetricPoint(views=metric_count(row.get("view_count")), likes=metric_count(row.get("attitudes_count")),
                        comments=metric_count(row.get("comments_count")), shares=metric_count(row.get("reposts_count"))),
            tags=tags)

    def _open(self, path, params=None, body=None):
        params = dict(params or {})
        if self.open_token:
            params["token"] = self.open_token
        result = self.http(WEIBO + path, params=params, body=body)
        if result.get("code") != 0:
            raise Unavailable("微博开放平台未授权或未返回数据")
        return result["data"]

    def get_open_token(self):
        if not self.open_token:
            token = self._open("/open/auth/ws_token", body={key: self.credentials[key]
                                for key in ("app_id", "app_secret")}).get("token")
            if not isinstance(token, str) or not token:
                raise Unavailable("应用凭证未获授权", blocked=True)
            self.open_token = token
        return self.open_token

    def discover(self, topic, channel):
        items = []
        for query in topic.get("search_keywords", topic["keywords"]):
            if channel == "open_api":
                self.get_open_token()
                data = self._open("/open/wis/search_query", {"query": query})
                for url in re.findall(r'https://[^\s)<>\]"、，。]+', str(data.get("content") or ""))[:12]:
                    if not re.match(r"https://(?:m\.weibo\.cn|(?:www\.)?weibo\.com)/", url):
                        continue
                    try:
                        work = parse_work_url(url)
                        items.extend(self.resample({"work_id": work.work_id, "url": work.url}, channel))
                    except (ValueError, Unavailable):
                        continue
            elif channel == "tikhub":
                items.extend(self.works_from(self.tik("weibo/app/fetch_search_all",
                             params={"query": query, "page": 1, "search_type": 1}), 10))
            else:
                data = self.http(self.home+"api/container/getIndex", params={"containerid": "100103type=1&q="+query},
                                 credential=channel)
                if data.get("ok") != 1:
                    raise Unavailable("微博搜索需要有效登录或暂不可用", blocked=True)
                items.extend(self.works_from(data.get("data"), 10))
        return unique_works(items)

    def resample(self, work, channel):
        key = work["work_id"]
        if channel == "open_api":
            self.get_open_token()
            data = self._open("/open/weibo/status_show", {"url": work_url(self.platform, key)})
        elif channel == "tikhub":
            data = self.tik("weibo/app/fetch_status_detail", params={"status_id": key})
        else:
            data = self.http(self.home+"statuses/show", params={"id": key}, credential=channel)
            if data.get("ok") != 1:
                raise Unavailable("微博详情需要有效登录或作品已下线")
        for row in (data, data.get("data") if isinstance(data, dict) else None):
            if isinstance(row, dict) and (item := self.normalize(row)) and item.metrics.has_data():
                aliases = {item.work_id, str(row.get("bid")), str(row.get("mblogid"))}
                if key in aliases or not key.isdigit() and not row.get("bid") and not row.get("mblogid"):
                    return [replace(item, work_id=key)]
        if channel == "tikhub":
            return self.select_work(data, key)
        raise Unavailable("未取得博文计数")

    def board(self, now, channel):
        if channel == "open_api":
            self.get_open_token()
            doc = self._open("/open/weibo/hot_search", {"category": "主榜", "count": 50})
            rows = doc["data"]
            now = source_ts(doc.get("callTime")) or now
        elif channel == "cookie":
            doc = self.http("https://weibo.com/ajax/side/hotSearch", credential=channel)
            rows = doc["data"]["realtime"]
        elif channel == "public":
            # Public mirror. Use observation time, never forward a platform cookie.
            doc = self.http("https://60s.viki.moe/v2/weibo")
            if doc.get("code") != 200 or not isinstance(doc.get("data"), list):
                raise Unavailable("公开热搜镜像无效")
            return [self.board_entry(now, title, rank, heat=row.get("hot_value"), board="热搜榜（60s 镜像）")
                    for rank, row in enumerate(doc["data"][:50], 1)
                    if isinstance(row, dict) and (title := clean_text(row.get("title")))]
        else:
            return super().board(now, channel)
        return [self.board_entry(now, title, rank, heat=first(row, "num", "raw_hot"),
                category=row.get("category"), url="https://s.weibo.com/weibo?"+urlencode({"q": title}))
                for rank, row in enumerate(rows, 1) if (title := row.get("word"))]

    def verify_cookie(self):
        data = self.http(self.home+"api/config", credential="cookie")
        return data.get("ok") == 1 and (data.get("data") or {}).get("login") is True
