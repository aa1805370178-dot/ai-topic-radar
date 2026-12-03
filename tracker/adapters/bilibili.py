import re
from dataclasses import replace

from boards import is_ai
from sources import objects

from .base import (MetricPoint, NormalizedWork, PlatformAdapter, Unavailable, clean_text,
                   metric_count, source_ts, unique_works, valid_id, work_url)


class Bilibili(PlatformAdapter):
    platform = "B站"
    home = "https://www.bilibili.com/"
    api = "https://api.bilibili.com/x/web-interface/"

    def _web(self, path, params=None, channel="public"):
        result = self.http(self.api + path, params=params, credential=channel)
        if result.get("code") != 0:
            raise Unavailable("B站接口限制或作品不可用",
                              blocked=result.get("code") in (-101, -352, -412, -799))
        return result["data"]

    def normalize(self, row):
        key = str(row.get("bvid") or "")
        if not valid_id(self.platform, key) or not row.get("title"):
            return None
        stats = row.get("stat") or row
        return NormalizedWork(self.platform, key, clean_text(row["title"]), work_url(self.platform, key),
            str((row.get("owner") or {}).get("mid") or row.get("mid") or ""),
            source_ts(row.get("pubdate")),
            MetricPoint(views=metric_count(stats.get("view", stats.get("play"))),
                        likes=metric_count(stats.get("like")), comments=metric_count(stats.get("reply")),
                        shares=metric_count(stats.get("share")), collects=metric_count(stats.get("favorite")),
                        danmaku=metric_count(stats.get("danmaku", stats.get("video_review")))),
            description=clean_text(row.get("desc") or row.get("description"), 1200),
            locator=str(metric_count(row.get("aid") or row.get("id")) or ""),
            tags=tuple(tag for raw in str(row.get("tag") or "").split(",") if (tag := clean_text(raw, 60)))[:20])

    def channels(self, stage):
        yield "cookie" if self.cookie else "cookie_missing"
        if stage != "board":
            yield "public_api"
            if self.token:
                yield "tikhub"
        if stage != "resample":
            yield "public"

    def discover(self, topic, channel):
        from ..analytics import matches

        candidates = []
        if channel == "public":
            for path, params in (("popular", {"pn": 1, "ps": 40}), ("ranking/v2", {"rid": 0, "type": "all"})):
                try:
                    rows = self._web(path, params)["list"]
                except (Unavailable, KeyError, ValueError):
                    continue
                candidates.extend(self.normalize(row) for row in rows)
            matching = [item for item in candidates if item and matches(item.title+" "+item.description, topic)]
            if matching:
                return unique_works(matching)
            if not is_ai("AI", topic["keywords"]) and not is_ai("人工智能", topic["keywords"]):
                if candidates:
                    return []
                raise Unavailable("公开榜单没有可用候选")
            html = self.http(self.home+"c/ai/", raw=True)
            ids = dict.fromkeys(re.findall(r"/video/(BV[A-Za-z0-9]{10})", html))
            for key in list(ids)[:12]:
                try:
                    candidates.extend(self.resample({"work_id": key, "locator": ""}, "public_api"))
                except Unavailable as exc:
                    if exc.blocked:
                        break
            if not candidates:
                raise Unavailable("AI 分区没有可用候选")
        else:
            for query in topic.get("search_keywords", topic["keywords"]):
                if channel == "tikhub":
                    data = self.tik("bilibili/web/fetch_general_search", params={"keyword": query})
                    rows = objects(data)
                else:
                    rows = self._web("search/type", {"search_type": "video", "keyword": query,
                                      "page": 1, "order": "pubdate"}, channel).get("result") or []
                candidates.extend(self.normalize(row) for row in rows)
        return unique_works(item for item in candidates if item and matches(item.title+" "+item.description, topic))

    def resample(self, work, channel):
        key = work["work_id"]
        if channel == "tikhub":
            aid = key[2:] if key.startswith("av") else work.get("locator")
            if not aid or not aid.isdigit():
                raise Unavailable("TikHub 详情需要已知的 AV 编号")
            data = self.tik("bilibili/web/fetch_video_detail", params={"aid": aid})
            item = next((item for row in objects(data) if (item := self.normalize(row))
                         and (item.work_id == key or key.startswith("av")) and item.metrics.has_data()), None)
        else:
            params = {"aid": key[2:]} if key.startswith("av") else {"bvid": key}
            item = self.normalize(self._web("view", params, channel))
        if item is None or not item.metrics.has_data():
            raise Unavailable("未取得视频计数")
        return [replace(item, work_id=key)]

    def board(self, now, channel):
        try:
            rows = self._web("ranking/v2", {"rid": 0, "type": "all"}, channel)["list"]
            board = "综合排行榜"
        except Unavailable:
            rows = self._web("popular", {"pn": 1, "ps": 40}, channel)["list"]
            board = "热门榜"
        return [self.board_entry(now, row["title"], rank, url=work_url(self.platform, row["bvid"]),
                                 board=board) for rank, row in enumerate(rows, 1)
                if row.get("title") and valid_id(self.platform, str(row.get("bvid", "")))]

    def verify_cookie(self):
        return self._web("nav", channel="cookie").get("isLogin") is True
