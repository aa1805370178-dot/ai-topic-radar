import random
import re
import time
from contextlib import ExitStack, suppress
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import requests

from boards import is_ai
from ..board_sources import ACCOUNT, GUEST, NATIONAL
from sources import objects

from .base import (MetricPoint, NormalizedWork, PlatformAdapter, Unavailable, clean_text,
                   hashtags, metric_count, normalized_tags, source_ts, unique_works, valid_id, work_url)


PARTITIONS = {1001: "影视", 1002: "娱乐", 1003: "音乐", 1004: "舞蹈", 1005: "二次元", 1007: "鬼畜",
              1008: "游戏", 1010: "知识", 1012: "科技数码", 1013: "汽车", 1014: "时尚美妆",
              1018: "体育运动", 1020: "美食", 1024: "动物"}
RANK_PAGES = {0: "all", 1001: "cinephile", 1002: "ent", 1003: "music", 1004: "dance",
              1005: "douga", 1007: "kichiku", 1008: "game", 1010: "knowledge", 1012: "tech",
              1013: "car", 1014: "fashion", 1018: "sports", 1020: "food", 1024: "animal"}


def ranking_rid(url):
    parts = urlsplit(url)
    if parts.netloc != "api.bilibili.com" or parts.path != "/x/web-interface/ranking/v2":
        return None
    raw = parse_qs(parts.query).get("rid", [""])[0]
    return int(raw) if re.fullmatch(r"[0-9]{1,6}", raw) else None


def native_tags(row):
    # Do not infer platform tags from categories, descriptions, BGM or hashtags in the title.
    raw = row.get("tag")
    tags = row.get("Tags")
    return normalized_tags([*(raw.split(",") if isinstance(raw, str) else []),
                            *(t.get("tag_name") for t in (tags if isinstance(tags, list) else [])
                              if isinstance(t, dict) and t.get("tag_type") in ("old_channel", "topic"))])


def recent_partition(rows, now):
    # Retired IDs can return HTTP 200 and a complete chart frozen months ago.
    recent = sum(now - 14 * 86400 <= source_ts(row.get("pubdate")) <= now + 300
                 for row in rows if isinstance(row, dict))
    return bool(rows) and recent * 2 > len(rows)


class Bilibili(PlatformAdapter):
    platform = "B站"
    home = "https://www.bilibili.com/"
    api = "https://api.bilibili.com/x/web-interface/"

    def open_rank_page(self):
        """A guest context for this claim only, isolated from login and work visits."""
        self.rank_page = None
        if getattr(self, "browser", None) is None:
            return "http"
        stack = ExitStack()
        try:
            from playwright.sync_api import sync_playwright
            from ..vault import windows_browser
            pw = stack.enter_context(sync_playwright())
            exe = windows_browser()
            browser = pw.chromium.launch(executable_path=str(exe) if exe else None,
                                         headless=True, timeout=12000)
            stack.callback(browser.close)
            page = browser.new_page()
            self.rank_requested = set()
            self.rank_display = {}
            self.rank_expected = None
            page.route("https://api.bilibili.com/x/web-interface/ranking/v2*", self._route_rank)
        except Exception:
            # Browser unavailable before navigation. Never issue a second call after a denial.
            with suppress(Exception):
                stack.close()
            return "http"
        self.rank_stack = stack
        self.rank_page = page
        return "page"

    def close_rank_page(self):
        if getattr(self, "rank_page", None) is not None:
            self.rank_page = None
            with suppress(Exception):
                self.rank_stack.close()
            self.rank_display.clear()

    def _route_rank(self, route):
        # The official tabs may reload the previous chart while switching.
        rid = ranking_rid(route.request.url)
        if rid != self.rank_expected and rid in self.rank_display:
            # The page waits for the previous tab. Reuse its public body only for
            # rendering. The collector below accepts only the new target RID.
            route.fulfill(status=200, content_type="application/json",
                          headers={"access-control-allow-origin": "https://www.bilibili.com",
                                   "access-control-allow-credentials": "true"},
                          body=self.rank_display[rid])
            return
        if rid is None or rid != self.rank_expected or rid in self.rank_requested:
            route.abort()
            return
        self.rank_requested.add(rid)
        route.continue_()

    def _page_ranking(self, rid, url):
        page = self.rank_page
        try:
            if self.rank_requested:
                page.wait_for_timeout(2600)
            self.rank_expected = rid
            with page.expect_response(lambda r: ranking_rid(r.url) == rid, timeout=9000) as pending:
                if page.url == "about:blank":
                    page.goto(url, wait_until="domcontentloaded", timeout=12000)
                else:
                    label = "动画" if rid == 1005 else PARTITIONS[rid]
                    page.get_by_text(label, exact=True).first.click(timeout=4000)
            response = pending.value
            if response.status != 200:
                raise Unavailable(f"HTTP {response.status}", blocked=response.status in (401, 403, 412, 429))
            body = response.body()
            result = self._response_json(body, response.headers)
            if isinstance(result, dict) and result.get("code") == 0:
                self.rank_display = {rid: body}
            return result
        except Unavailable:
            raise
        except Exception:
            raise Unavailable("排行榜页面未取得对应分区数据") from None

    def _response_json(self, data, headers):
        result = super()._response_json(data, headers)
        if isinstance(result, dict) and result.get("code") == -352:
            payload = result.get("data")
            voucher = payload.get("v_voucher") if isinstance(payload, dict) else None
            result["_voucher_present"] = bool((isinstance(voucher, str) and voucher.strip())
                                              or headers.get("x-bili-gaia-vvoucher", "").strip())
        return result

    def _web(self, path, params=None, channel="public"):
        code = None
        try:
            # Both the national and category rankings belong to the ranking page.
            # Keep this request-local so detail and popular calls retain their defaults.
            rid = (params or {}).get("rid", 0)
            page = self.home + "v/popular/rank/" + RANK_PAGES.get(rid, "all") if path == "ranking/v2" else None
            if page and channel == "public" and getattr(self, "rank_page", None) is not None:
                result = self._page_ranking(rid, page)
            else:
                result = self.http(self.api + path, params=params, credential=channel, referer=page)
            code = result.get("code")
            if code != 0:
                raise Unavailable("B站接口限制或作品不可用", blocked=code in (-101, -352, -412, -799))
            return result["data"]
        except (Unavailable, OSError, ValueError, KeyError, AttributeError) as exc:
            if path in ("ranking/v2", "popular", "newlist"):
                # Only persist bounded diagnostic fields. Never log URLs, bodies or headers.
                error = {"path": path, "channel": channel, "error": type(exc).__name__,
                         "blocked": getattr(exc, "blocked", False)}
                for field in ("rid", "pn"):
                    if type((params or {}).get(field)) is int:
                        error[field] = params[field]
                if isinstance(exc, Unavailable) and re.fullmatch(r"HTTP [0-9]{3}", str(exc)):
                    error["http"] = int(str(exc)[5:])
                if type(code) is int:
                    error["code"] = code
                if code == -352 and isinstance(result.get("_voucher_present"), bool):
                    error["voucher_present"] = result["_voucher_present"]
                self.chart_errors = [*getattr(self, "chart_errors", []), error]
            raise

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
        if stage == "board":
            # board() already includes public controls. Never request them twice on fallback.
            yield "public+cookie" if self.cookie else "public"
            return
        yield "cookie" if self.cookie else "cookie_missing"
        yield "public_api"
        if self.token:
            yield "tikhub"
        if stage != "resample":
            yield "public"

    def discover(self, topic, channel):
        from ..analytics import matches

        candidates = []
        if channel == "public":
            # The scheduler enrolls chart hits from the shared snapshot. A second
            # ranking lookup here would bypass cooldown and duplicate observations.
            if any(matches(title, topic) for title in getattr(self, "national_titles", ())):
                return []
            if not is_ai("AI", topic["keywords"]) and not is_ai("人工智能", topic["keywords"]):
                raise Unavailable("榜单候选由本地快照补入")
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
        # Keep the same two pages as the web app. Public charts and visitor
        # controls never receive credentials, even when a saved cookie exists.
        entries = []
        try:
            entries.extend(self._charts(now, "public", [
                (NATIONAL, "ranking/v2", {"rid": 0, "type": "all", "web_location": "333.934"})]))
        except (Unavailable, requests.RequestException, OSError, KeyError, TypeError, ValueError) as exc:
            if getattr(exc, "blocked", False):
                raise
        channels = [(GUEST, "public")]
        if channel in ("cookie", "public+cookie") and self.cookie:
            channels.append((ACCOUNT, "cookie"))
        for label, method in channels:
            seen = set()
            for page in (1, 2):
                try:
                    rows = self._charts(now, method, [(label, "popular", {"pn": page, "ps": 20,
                                                                         "web_location": "333.934"})])
                except (Unavailable, requests.RequestException, OSError, KeyError, TypeError, ValueError) as exc:
                    if getattr(exc, "blocked", False):
                        self.board_limited = True
                        if entries:
                            return entries
                        raise
                    break
                for item in rows:
                    if item.url not in seen:
                        entries.append(replace(item, rank=item.rank+20*(page-1)))
                        seen.add(item.url)
                if len(rows) < 20:
                    break
        if not entries:
            raise Unavailable("B站榜单未返回有效条目")
        return entries

    def board_detail(self, key):
        """Keep the author description separate from native tags on the same public request."""
        data = self._web("view/detail", self._view_params(key))
        if not isinstance(data, dict) or (data.get("View") or {}).get("bvid") != key:
            raise Unavailable("详情作品与榜单不一致")
        if not isinstance(data.get("Tags"), list):
            raise Unavailable("详情缺少标签字段")
        from ..board_topics import typed_tags
        return native_tags(data), clean_text(data["View"].get("desc"), 1200), typed_tags(data)

    def board_tags(self, key):
        return self.board_detail(key)[0]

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
                if getattr(exc, "blocked", False):
                    self.board_limited = True
                if getattr(exc, "blocked", False) or isinstance(exc, OSError):
                    break
        return items

    def partition_boards(self, now, last_seen=None):
        charts = [("分区榜·" + name, "ranking/v2", {"rid": rid, "type": "all", "web_location": "333.934"})
                  for rid, name in PARTITIONS.items()]
        # Avoid starving the tail when the time budget expires in successive rounds.
        charts.sort(key=lambda chart: (last_seen or {}).get(chart[0], 0))
        return self._charts(now, "public", charts, extended=True)

    def _charts(self, now, channel, charts, extended=False):
        entries = []
        failure = None
        start = time.monotonic()
        deadline = start + (85 if getattr(self, "rank_page", None) is not None else 18)
        if extended:
            self.partition_log = {board: {"status": "skipped", "count": 0} for board, _, _ in charts}
        for board, path, params in charts:
            if extended and time.monotonic() >= deadline:
                self.partition_log[board]["status"] = "budget"
                break
            began, offset = time.monotonic(), len(entries)
            try:
                rows = self._web(path, params, channel)["list"]
                if not isinstance(rows, list):
                    raise Unavailable("榜单结构异常")
                if extended and not recent_partition(rows, now):
                    self.partition_log[board]["status"] = "stale" if rows else "empty"
                    raise Unavailable("分区榜样本缺少近期作品")
                for rank, row in enumerate(rows[:100], 1):
                    if not isinstance(row, dict) or not row.get("title") or not valid_id(self.platform, str(row.get("bvid", ""))):
                        continue
                    entry = self.board_entry(now, row["title"], rank, url=work_url(self.platform, row["bvid"]),
                        board=board, category=row.get("pid_name_v2") or row.get("tnamev2")
                        or row.get("tname_v2") or row.get("tname"))
                    work = self.normalize(row) if isinstance(row.get("stat"), dict) else None
                    entries.append(replace(entry, metrics=work.metrics, published=work.published,
                                           author_id=work.author, tags=native_tags(row)) if work else entry)
                if extended:
                    count = len({row.url for row in entries[offset:]})
                    self.partition_log[board]["status"] = "ok" if count == 100 else "partial"
            except (Unavailable, requests.RequestException, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
                failure = exc
                if extended:
                    del entries[offset:]
                    record = self.partition_log[board]
                    if getattr(exc, "blocked", False):
                        record["status"] = "blocked"
                        break
                    if record["status"] == "skipped":
                        record["status"] = "network" if isinstance(exc, OSError) else "unavailable"
            finally:
                if extended:
                    self.partition_log[board].update(count=len(entries)-offset,
                                                      elapsed=round(time.monotonic()-began, 3))
            if extended and getattr(self, "rank_page", None) is None:
                time.sleep(.35)
        if not entries and failure:
            raise failure
        return entries

    def verify_cookie(self):
        return self._web("nav", channel="cookie").get("isLogin") is True
