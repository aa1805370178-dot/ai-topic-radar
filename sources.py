"""Public discovery sources. Every row is a cumulative counter observed at fetch time."""
import json
import html
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen


@dataclass(frozen=True)
class Item:
    platform: str
    item_id: str
    author: str
    title: str
    url: str
    published: int
    comments: int | None
    origin: str = ""
    views: int | None = None
    likes: int | None = None
    discovery: str = ""


cancel_request = ContextVar("cancel_request", default=None)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(url, *, body=None, token=None, raw=False, follow_redirects=True, access_token=None):
    cancelled = cancel_request.get()
    if cancelled is not None and cancelled():
        raise InterruptedJob()
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if access_token:
        headers.update({"access-token": access_token, "Content-Type": "application/json"})
    open_url = urlopen if follow_redirects else build_opener(NoRedirect()).open
    with open_url(Request(url, data=data, headers=headers), timeout=18) as r:
        result = r.read(12_000_001)
    if len(result) > 12_000_000:
        raise ValueError("响应超过 12 MB")
    return result if raw else json.loads(result)


class InterruptedJob(BaseException):
    """Stop a cancelled job even inside a source's recoverable-error handler."""


def bilibili(previous, warnings):
    ids = []
    try:
        page = request("https://www.bilibili.com/c/ai/", raw=True).decode()
        ids = list(dict.fromkeys(re.findall(r'class="bili-cover-card"[^>]+href="[^"]*/video/(BV\w{10})', page)))
        if not ids:
            raise ValueError("分区页没有视频卡片")
    except (ValueError, OSError) as exc:
        warnings.append(f"B站发现失败（{type(exc).__name__}），尝试回访")
    yield from bilibili_details([*ids, *previous], warnings)


def bilibili_details(ids, warnings):
    failures = 0
    for bvid in list(dict.fromkeys(ids))[:40]:
        try:
            resp = request("https://api.bilibili.com/x/web-interface/view?" + urlencode({"bvid": bvid}))
            if resp["code"] in (-352, -412, -799):
                warnings.append("B站暂时限制访问，本轮提前结束")
                break
            if resp["code"]:
                failures += 1
                continue
            d = resp["data"]
            yield Item("B站", bvid, str(d["owner"]["mid"]), d["title"],
                       f"https://www.bilibili.com/video/{bvid}", int(d["pubdate"]), count(d["stat"]["reply"]),
                       views=count(d["stat"].get("view")), likes=count(d["stat"].get("like")))
        except (KeyError, OSError, ValueError) as exc:
            failures += 1
            if getattr(exc, "code", None) in (403, 412, 429) or failures >= 3:
                break
        time.sleep(0.25)
    if failures:
        warnings.append(f"B站未取得 {failures} 条详情")


def count(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def timestamp(value):
    if isinstance(value, (int, float)) or str(value).isdigit():
        v = int(value)
        return v // 1000 if v > 10**11 else v
    try:
        return int(parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError):
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def objects(data):
    if isinstance(data, dict):
        yield data
        for value in data.values():
            yield from objects(value)
    elif isinstance(data, list):
        for value in data:
            yield from objects(value)


def bilibili_search(query, token, warnings):
    url = "https://api.tikhub.io/api/v1/bilibili/web/fetch_general_search?" + urlencode({"keyword": query})
    response = request(url, token=token)
    if response.get("code") != 200:
        raise ValueError(f"服务返回 {response.get('code')}")
    videos = {}
    for entry in objects(response["data"]):
        bvid = entry.get("bvid")
        if isinstance(bvid, str) and re.fullmatch(r"BV\w{10}", bvid):
            if entry.get("title") or bvid not in videos:
                videos[bvid] = entry
    ids = list(videos)[:10]
    details = {item.item_id: item for item in bilibili_details(ids, warnings)}
    for bvid in ids:
        if bvid in details:
            yield details[bvid]
            continue
        entry = videos[bvid]
        title = html.unescape(re.sub("<[^>]+>", "", entry.get("title") or ""))
        owner = entry.get("mid") or (entry.get("owner") or {}).get("mid")
        if title and owner:
            published = count(entry.get("pubdate")) or 0
            yield Item("B站", bvid, str(owner), title, f"https://www.bilibili.com/video/{bvid}", published, None)


def social(platform, query, token=None, *, recent_only=True):
    base = "https://api.tikhub.io/api/v1/"
    if token is None:
        token = os.environ["RADAR_TIKHUB_TOKEN"]
    if platform == "抖音":
        response = request(base + "douyin/search/fetch_general_search_v2", token=token,
                           body=dict(keyword=query, cursor=0, sort_type="0", publish_time="1" if recent_only else "0",
                                     content_type="0", filter_duration="0", search_id="", backtrace=""))
    elif platform == "微博":
        response = request(base + "weibo/app/fetch_search_all?" + urlencode(
            dict(query=query, page=1, search_type=1)), token=token)
    else:
        response = request(base + "xiaohongshu/app_v2/search_notes?" + urlencode(
            dict(keyword=query, page=1, sort_type="general", time_filter="一天内" if recent_only else "不限")), token=token)
    if response.get("code") != 200:
        raise ValueError(f"服务返回 {response.get('code')}")
    for d in objects(response["data"]):
        if platform == "微博" and "comments_count" in d and d.get("user") and d.get("id"):
            uid = d["user"].get("idstr") or d["user"].get("id")
            mid = d.get("idstr") or str(d["id"])
            text = html.unescape(re.sub("<[^>]+>", "", d.get("text_raw") or d.get("text") or ""))
            if not (text and uid):
                continue
            origin = d.get("retweeted_status") or {}
            origin_id = origin.get("idstr") or origin.get("id")
            own_text = text.split("//@")[0].strip()
            if origin_id and len(own_text) >= 30:
                origin_id = None
            elif origin_id and origin.get("text"):
                text = html.unescape(re.sub("<[^>]+>", "", origin["text"]))
            created = d.get("created_at")
            try:
                published = timestamp(created) if created else 0
            except (ValueError, AttributeError):
                published = 0
            # Mark the original too, so reposts collapse against it.
            yield Item(platform, mid, str(uid), text[:180], f"https://m.weibo.cn/detail/{mid}",
                       published, count(d["comments_count"]), f"https://m.weibo.cn/detail/{origin_id or mid}")
        elif platform == "抖音" and d.get("aweme_id") and d.get("author") and d.get("statistics"):
            key = str(d["aweme_id"])
            yield Item(platform, key, str(d["author"]["uid"]), d["desc"][:180],
                       f"https://www.douyin.com/video/{key}", timestamp(d["create_time"]),
                       count(d["statistics"].get("comment_count")))
        elif platform == "小红书" and (d.get("note_card") or d.get("note") or
                                    (d.get("user") and (d.get("title") or d.get("display_title")))):
            n = d.get("note_card") or d.get("note") or d
            if not isinstance(n, dict):
                continue
            user = n.get("user") or {}
            author = user.get("user_id") or user.get("userid") or user.get("id")
            key = n.get("note_id") or n.get("id") or d.get("id")
            title = n.get("title") or n.get("display_title") or n.get("desc")
            if not (key and author and title):
                continue
            stat = n.get("interact_info") or n
            comments = stat.get("comment_count", stat.get("comments_count"))
            link = f"https://www.xiaohongshu.com/explore/{key}"
            if d.get("xsec_token") or n.get("xsec_token"):
                link += "?" + urlencode({"xsec_token": d.get("xsec_token") or n["xsec_token"], "xsec_source": "pc_search"})
            yield Item(platform, str(key), str(author), title[:180], link,
                       timestamp(n.get("time") or n.get("create_time") or n.get("timestamp") or 0), count(comments))
