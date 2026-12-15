import random
import re
import time
from dataclasses import replace

import requests

from boards import is_ai
from sources import objects

from .base import (MetricPoint, NormalizedWork, PlatformAdapter, Unavailable, clean_text,
                   hashtags, metric_count, normalized_tags, source_ts, unique_works, valid_id, work_url)


PARTITIONS = {1001: "影视", 1002: "娱乐", 1003: "音乐", 1004: "舞蹈", 1005: "二次元", 1007: "鬼畜",
              1008: "游戏", 1010: "知识", 1012: "科技数码", 1013: "汽车", 1014: "时尚美妆",
              1018: "体育运动", 1020: "美食", 1024: "动物"}


def recent_partition(rows, now):
    # Retired IDs can return HTTP 200 and a complete chart frozen months ago.
    recent = sum(now - 14 * 86400 <= source_ts(row.get("pubdate")) <= now + 300
                 for row in rows if isinstance(row, dict))
    return bool(rows) and recent * 2 > len(rows)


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

    def normalize(self, row, tags=None):
        key = str(row.get("bvid") or "")
        if not valid_id(self.platform, key) or not row.get("title"):
            return None
        stats = row.get("stat") or row
        entries = [tag for tag in tags if isinstance(tag, dict)] if isinstance(tags, list) else []
        entries.sort(key=lambda tag: tag.get("tag_type") != "topic")
        work_tags = normalized_tags([
            *(tag.get("tag_name") for tag in entries), row.get("tname"), row.get("tname_v2"),
            *hashtags(row.get("dynamic")), *str(row.get("tag") or "").split(","),
            *hashtags(row.get("title"), row.get("desc"), row.get("description")),
        ])
        return NormalizedWork(self.platform, key, clean_text(row["title"]), work_url(self.platform, key),
            str((row.get("owner") or {}).get("mid") or row.get("mid") or ""),
            source_ts(row.get("pubdate")),
            MetricPoint(views=metric_count(stats.get("view", stats.get("play"))),
                        likes=metric_count(stats.get("like")), comments=metric_count(stats.get("reply")),
                        shares=metric_count(stats.get("share")), collects=metric_count(stats.get("favorite")),
                        danmaku=metric_count(stats.get("danmaku", stats.get("video_review")))),
            description=(clean_text(row.get("desc"), 1200) or clean_text(row.get("description"), 1200)
                         or clean_text(row.get("dynamic"), 1200)),
            locator=str(metric_count(row.get("aid") or row.get("id")) or ""),
            tags=work_tags, replace_tags=any(tag.get("tag_name") for tag in entries))

    @staticmethod
    def _view_params(key):
        return {"aid": key[2:]} if key.startswith("av") else {"bvid": key}

    def detail(self, work, channel):
        key = work["work_id"]
        data = self._web("view/detail", self._view_params(key), channel)
        view = data.get("View") if isinstance(data, dict) else None
        if not isinstance(view, dict) or not (item := self.normalize(view, data.get("Tags"))):
            raise Unavailable("B站详情未返回视频信息")
        return replace(item, work_id=key)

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
            try:
                item = self.detail(work, channel)
                if item.metrics.has_data():
                    return [item]
            except (Unavailable, requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
                pass
            item = self.normalize(self._web("view", self._view_params(key), channel))
        if item is None or not item.metrics.has_data():
            raise Unavailable("未取得视频计数")
        return [replace(item, work_id=key)]

    def board(self, now, channel):
        return self._charts(now, channel, [("综合排行榜", "ranking/v2", {"rid": 0, "type": "all"}),
                                           ("热门榜", "popular", {"pn": 1, "ps": 40})])

    def recent_uploads(self, now, draws=None):
        """One uniform page per equal-width band. The feed is a moving, truncated frame."""
        items = []
        rng = random.SystemRandom()
        plan = [{"start": start, "end": start + 4799, "page": rng.randrange(start, start + 4800),
                 "page_probability": 1 / 4800, "status": "skipped", "returned": 0, "eligible": 0}
                for start in (1, 4801, 9601)]
        if draws is not None:
            draws.extend(plan)
        for draw in plan:
            try:
                rows = self._web("newlist", {"rid": 0, "pn": draw["page"], "ps": 50})["archives"]
                draw.update(returned=min(len(rows), 50), status="ok" if rows else "empty")
                for row in rows[:50]:
                    if not isinstance(row, dict):
                        continue
                    work = self.normalize(row)
                    if work and work.metrics.has_data() and now - 86400 < work.published <= now:
                        category = row.get("tid") or row.get("tid_v2")
                        items.append(replace(work, sample_page=draw["page"],
                                             sample_category=str(category) if str(category).isdigit() else "unknown"))
                        draw["eligible"] += 1
            except (Unavailable, requests.RequestException, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
                draw["status"] = "failed"
                if getattr(exc, "blocked", False) or isinstance(exc, OSError):
                    break
        return items

    def partition_boards(self, now):
        charts = [("分区榜·" + name, "ranking/v2", {"rid": rid, "type": "all"})
                  for rid, name in PARTITIONS.items()]
        return self._charts(now, "cookie" if self.cookie else "public", charts, extended=True)

    def _charts(self, now, channel, charts, extended=False):
        entries = []
        failure = None
        deadline = time.monotonic() + 18
        for board, path, params in charts:
            if extended and time.monotonic() >= deadline:
                break
            try:
                rows = self._web(path, params, channel)["list"]
                if not isinstance(rows, list) or (extended and not recent_partition(rows, now)):
                    raise Unavailable("分区榜样本缺少近期作品")
                for rank, row in enumerate(rows[:100], 1):
                    if not isinstance(row, dict) or not row.get("title") or not valid_id(self.platform, str(row.get("bvid", ""))):
                        continue
                    entry = self.board_entry(now, row["title"], rank, url=work_url(self.platform, row["bvid"]),
                        board=board, category=row.get("pid_name_v2") or row.get("tnamev2")
                        or row.get("tname_v2") or row.get("tname"))
                    work = self.normalize(row) if isinstance(row.get("stat"), dict) else None
                    entries.append(replace(entry, metrics=work.metrics, published=work.published,
                                           author_id=work.author) if work else entry)
            except (Unavailable, requests.RequestException, OSError, KeyError, TypeError, ValueError) as exc:
                failure = exc
                if extended and (getattr(exc, "blocked", False) or isinstance(exc, OSError)):
                    break
            if extended:
                time.sleep(.35)
        if not entries and failure:
            raise failure
        return entries

    def verify_cookie(self):
        return self._web("nav", channel="cookie").get("isLogin") is True
