"""Read-only platform connections used by the phone's daily collector."""
import html
import json
import re
from dataclasses import replace
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlencode, urlsplit

import boards
from sources import Item, bilibili, bilibili_details, count, objects, request, timestamp
from boards import is_ai

WEIBO = "https://open-im.api.weibo.com"
DOUYIN = "https://open.douyin.com"
RULES = {
    "B站": ({"www.bilibili.com", "bilibili.com", "m.bilibili.com"}, r"/video/(BV\w{10})/?"),
    "微博": ({"weibo.com", "www.weibo.com", "m.weibo.cn"}, r"/(?:detail|status|\d+)/([a-zA-Z0-9]+)/?"),
    "小红书": ({"www.xiaohongshu.com", "xiaohongshu.com"}, r"/(?:explore|discovery/item)/([0-9a-fA-F]{24})/?"),
    "抖音": ({"www.douyin.com", "douyin.com"}, r"/video/(\d+)/?"),
}


def canonical(platform, value):
    uri = urlsplit(value)
    hosts, pattern = RULES[platform]
    match = re.fullmatch(pattern, uri.path)
    if uri.scheme != "https" or uri.netloc.lower() not in hosts or not match:
        raise ValueError("请输入该平台的 HTTPS 作品完整链接")
    key = match[1]
    return key, f"https://{uri.netloc.lower()}{uri.path.rstrip('/')}"


def bili_items(queries, links, previous, notes):
    ids = [canonical("B站", link)[0] for link in links]
    seen = set()
    for name, path, params in (
        ("B站热门", "popular", {"pn": 1, "ps": 40}),
        ("B站综合排行", "ranking/v2", {"rid": 0, "type": "all"}),
    ):
        try:
            result = request("https://api.bilibili.com/x/web-interface/" + path + "?" + urlencode(params),
                             follow_redirects=False)
            if result.get("code") != 0 or not isinstance(result.get("data", {}).get("list"), list):
                raise ValueError("未取得榜单")
            matched = 0
            for row in result["data"]["list"]:
                key, title = row.get("bvid", ""), row.get("title", "")
                if not re.fullmatch(r"BV\w{10}", key) or not title or key in seen:
                    continue
                if queries and not is_ai(title + " " + (row.get("desc") or ""), queries):
                    continue
                seen.add(key)
                matched += 1
                stat = row.get("stat") or {}
                yield Item("B站", key, str((row.get("owner") or {}).get("mid") or ""), title,
                           f"https://www.bilibili.com/video/{key}", count(row.get("pubdate")) or 0,
                           count(stat.get("reply")), views=count(stat.get("view")), likes=count(stat.get("like")),
                           discovery=name)
                if matched >= 15:
                    break
            notes.append(f"{name} · {matched} 条新候选")
        except (ValueError, OSError, TypeError, KeyError, AttributeError) as exc:
            notes.append(f"{name}读取失败（{status(exc)}）")
    for query in queries:
        url = "https://api.bilibili.com/x/web-interface/search/type?" + urlencode({
            "search_type": "video", "keyword": query, "page": 1, "order": "pubdate",
        })
        try:
            result = request(url, follow_redirects=False)
            if result.get("code") != 0:
                notes.append(f"B站关键词搜索未返回结果（接口状态 {count(result.get('code')) or '拒绝或异常'}）")
                continue
            rows = result["data"].get("result") or []
            latest = [r["bvid"] for r in rows if re.fullmatch(r"BV\w{10}", str(r.get("bvid", "")))
                      and r["bvid"] not in seen][:5]
            seen.update(latest)
            for item in bilibili_details(latest, notes):
                yield replace(item, discovery="B站关键词新发")
        except (ValueError, OSError, TypeError, KeyError) as exc:
            notes.append(f"B站关键词搜索不可用（{status(exc)}）")
    if (queries and len(seen) < 5) or (not queries and not seen):
        for item in bilibili([], notes):
            if item.item_id in seen or (queries and not is_ai(item.title, queries)):
                continue
            seen.add(item.item_id)
            yield replace(item, discovery="B站 AI 分区")
    for item in bilibili_details([key for key in dict.fromkeys([*ids, *previous]) if key not in seen], notes):
        yield replace(item, discovery="回访")


def status(exc):
    code = getattr(exc, "code", None)
    return f"HTTP {code}" if isinstance(code, int) else type(exc).__name__


def read_public_boards():
    document = request(boards.ARCHIVE, follow_redirects=False)
    if not isinstance(document, dict) or not isinstance(document.get("boards"), list):
        raise ValueError("公开热榜响应格式异常")
    return document["boards"]


def add_public_board_topics(snapshot_boards, platform, keywords, now, notes, topics):
    found = False
    for board in snapshot_boards:
        if not isinstance(board, dict):
            continue
        key = board.get("platform")
        if not isinstance(key, str) or boards.PLATFORMS.get(key) != platform:
            continue

        found = True
        rows = board.get("items")
        if not board.get("ok") or not isinstance(rows, list) or not rows:
            notes.append(f"{platform}公开热榜无可用快照")
            continue

        fetched_at = board.get("fetched_at")
        try:
            age = now - timestamp(fetched_at)
        except (ValueError, TypeError, OverflowError, OSError, AttributeError):
            notes.append(f"{platform}公开热榜快照时间无效")
            continue
        if not -300 <= age <= 3 * 3600:
            notes.append(f"{platform}公开热榜快照超出时效")
            continue

        matched = 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            title, url, rank = row.get("title"), row.get("url"), count(row.get("rank"))
            if not isinstance(title, str) or not title or not is_ai(title, keywords):
                continue
            if not isinstance(url, str) or rank is None or rank < 1:
                continue
            try:
                if urlsplit(url).scheme not in ("https", "http"):
                    continue
            except ValueError:
                continue

            topics.append({
                "platform": platform,
                "board": "公开热榜",
                "title": title,
                "rank": rank,
                "heat": count(row.get("hot") or row.get("num") or row.get("heat")),
                "time": fetched_at,
                "source": "公开热榜快照",
                "url": url,
            })
            matched += 1

        notes.append(f"{platform}公开热榜 · {matched}/{len(rows)} 条命中")

    if not found:
        notes.append(f"{platform}公开热榜快照缺少该平台")


def weibo_call(path, *, token=None, body=None, **args):
    params = dict(args, token=token) if token else args
    suffix = "?" + urlencode(params) if params else ""
    result = request(WEIBO + path + suffix, body=body, follow_redirects=False)
    if result.get("code") != 0:
        code = count(result.get("code"))
        raise ValueError(f"微博返回 {code}" if code is not None else "微博响应格式异常")
    return result["data"]


def weibo_items(queries, links, config, notes, summaries, topics, *, board_results=None):
    if not config.get("app_id") or not config.get("secret"):
        notes.append("微博未配置应用凭证")
        return

    auth = weibo_call(
        "/open/auth/ws_token",
        body={"app_id": config["app_id"], "app_secret": config["secret"]},
    )
    token = auth["token"]
    if not isinstance(token, str) or not token:
        raise ValueError("微博令牌无效")

    try:
        board = weibo_call(
            "/open/weibo/hot_search", token=token, category="主榜", count=50,
        )
        rows = board["data"]
        if not isinstance(rows, list):
            raise ValueError("微博热搜响应格式异常")

        matched = 0
        for rank, row in enumerate(rows, 1):
            title = row.get("word")
            if isinstance(title, str) and title and (not queries or is_ai(title, queries)):
                topics.append({
                    "platform": "微博",
                    "board": "主榜",
                    "title": title,
                    "rank": rank,
                    "heat": count(row.get("num")),
                    "time": board.get("callTime"),
                    "source": board.get("source"),
                    "url": "https://s.weibo.com/weibo?" + urlencode({"q": title}),
                })
                matched += 1
        notes.append(f"微博主榜 · {matched} 条命中")
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
        notes.append(f"微博热搜失败（{status(exc)}）")
        if board_results is not None:
            board_results.append(False)
    else:
        if board_results is not None:
            board_results.append(True)
    for query in queries:
        try:
            data = weibo_call("/open/wis/search_query", token=token, query=query)
            if data.get("completed") and data.get("content") and data.get("source") and data.get("callTime"):
                content = str(data["content"])[:6000]
                summaries.append({"query": data.get("query") or query, "time": data["callTime"],
                                  "source": data["source"], "content": content})
                for candidate in re.findall(r'https://[^\s)<>\]"、，。]+', content):
                    try:
                        _, link = canonical("微博", candidate)
                    except ValueError:
                        continue
                    if link not in links and len(links) < 10:
                        links.append(link)
            else:
                notes.append("微博智搜无结果" if data.get("noContent") else "微博智搜未返回完整摘要")
        except (ValueError, OSError, KeyError, TypeError) as exc:
            notes.append(f"微博智搜失败（{status(exc)}）")
    for link in links:
        try:
            _, url = canonical("微博", link)
            row = weibo_call("/open/weibo/status_show", url=url, token=token)
            key = str(row.get("mid") or row["id"])
            if not key.isascii() or not key.isalnum():
                raise ValueError("微博作品 ID 异常")
            title = html.unescape(re.sub(r"<[^>]+>", "", row.get("text") or ""))
            if not title.strip():
                raise ValueError("未取得博文正文")
            user = row.get("user") or {}
            origin_id = str((row.get("repost") or {}).get("mid") or "")
            origin = f"https://m.weibo.cn/detail/{origin_id}" if origin_id.isascii() and origin_id.isalnum() else ""
            try:
                published = timestamp(row["created_at"])
            except (KeyError, ValueError, TypeError):
                published = 0
            yield Item("微博", key, str(user.get("id") or user.get("screen_name") or ""),
                       title, f"https://m.weibo.cn/detail/{key}", published, count(row.get("comments_count")), origin,
                       likes=count(row.get("attitudes_count")), discovery="微博博文详情")
        except (ValueError, OSError, KeyError, TypeError) as exc:
            notes.append(f"微博单条博文读取失败（{status(exc)}）")


def douyin_call(path, *, token=None, body=None, **args):
    url = DOUYIN + path + ("?" + urlencode(args) if args else "")
    result = request(url, body=body, access_token=token, follow_redirects=False)
    data = result["data"]
    if data.get("error_code") != 0:
        raise ValueError("抖音接口未授权或请求失败")
    return data


def douyin_items(queries, config, notes, topics, *, board_results=None):
    if not config.get("app_id") or not config.get("secret"):
        notes.append("抖音未配置应用凭证")
        return

    token = douyin_call(
        "/oauth/client_token/",
        body={
            "client_key": config["app_id"],
            "client_secret": config["secret"],
            "grant_type": "client_credential",
        },
    )["access_token"]
    if not isinstance(token, str) or not token:
        raise ValueError("抖音令牌无效")

    words = {}
    for board, path in (
        ("上升词", "/hotsearch/trending/sentences/"),
        ("热点榜", "/hotsearch/sentences/"),
    ):
        try:
            data = douyin_call(path, token=token)
            rows = data["list"]
            if not isinstance(rows, list):
                raise ValueError("抖音热榜响应格式异常")

            matched = 0
            for rank, row in enumerate(rows, 1):
                title = row.get("sentence")
                if isinstance(title, str) and title and (not queries or is_ai(title, queries)):
                    matched += 1
                    words.setdefault(title, None)
                    topics.append({
                        "platform": "抖音",
                        "board": board,
                        "title": title,
                        "rank": rank,
                        "heat": count(row.get("hot_level")),
                        "time": data.get("active_time"),
                        "source": "抖音开放平台",
                        "url": "https://www.douyin.com/search/" + quote(title, safe=""),
                    })
            notes.append(f"抖音{board} · {matched} 条命中")
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            notes.append(f"抖音{board}失败（{status(exc)}）")
            if board_results is not None:
                board_results.append(False)
        else:
            if board_results is not None:
                board_results.append(True)
    for word in list(words)[:3]:
        try:
            data = douyin_call("/hotsearch/videos/", token=token, hot_sentence=word)
            for row in data["list"][:5]:
                stats = row.get("statistics") or {}
                url = row.get("share_url") or row.get("video_url") or ""
                try:
                    public_id, url = canonical("抖音", url)
                except ValueError:
                    public_id = str(row.get("video_id") or "")
                    url = f"https://www.douyin.com/video/{public_id}" if public_id.isascii() and public_id.isdigit() else ""
                key = str(row.get("video_id") or row.get("item_id") or public_id)
                title = row.get("title")
                if key and title:
                    yield Item("抖音", key, str(row.get("author_id") or ""), title, url,
                               timestamp(count(row.get("create_time")) or 0), count(stats.get("comment_count")),
                               views=count(stats.get("play_count")), likes=count(stats.get("digg_count", stats.get("like_count"))),
                               discovery="抖音热点相关视频")
        except (ValueError, OSError, KeyError, TypeError) as exc:
            notes.append(f"抖音热点相关视频失败（{status(exc)}）")


class PublicMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.jsonld = []
        self.page_data = []
        self.script = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("property") in ("og:title", "og:url"):
            self.meta[attrs["property"]] = attrs.get("content") or ""
        if tag == "script":
            self.script = attrs

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = None

    def handle_data(self, data):
        if self.script is None:
            return
        try:
            if self.script.get("type") == "application/ld+json":
                self.jsonld.append(json.loads(data))
            elif self.script.get("id") == "RENDER_DATA":
                self.page_data.append(json.loads(unquote(data)))
            elif match := re.match(r"\s*window\.__INITIAL_STATE__\s*=\s*", data):
                self.page_data.append(json.JSONDecoder().raw_decode(data, match.end())[0])
        except ValueError:
            pass


def known_public_item(platform, key, url, page):
    for row in objects(page.page_data):
        if platform == "小红书" and row.get("noteId") == key and isinstance(row.get("interactInfo"), dict):
            user = row.get("user") or {}
            title = row.get("title") or row.get("desc")
            if title:
                return Item(platform, key, str(user.get("userId") or ""), title, url,
                            timestamp(count(row.get("time")) or 0),
                            count(row["interactInfo"].get("commentCount")))
        if platform == "抖音" and str(row.get("awemeId") or row.get("aweme_id")) == key:
            stats = row.get("statistics") or row.get("stats") or {}
            if row.get("desc") and isinstance(stats, dict):
                return Item(platform, key, "", row["desc"], url, 0,
                            count(stats.get("commentCount", stats.get("comment_count"))))
    return None


def xiaohongshu_items(queries, notes):
    page = PublicMetadata()
    try:
        response = request("https://www.xiaohongshu.com/explore", raw=True, follow_redirects=False)
    except HTTPError as exc:
        destination = urlsplit(exc.headers.get("Location", ""))
        if 300 <= exc.code < 400 and destination.path.rstrip("/") == "/login":
            notes.append("小红书公开发现页要求登录，本轮未取得自动候选")
            return
        raise
    page.feed(response.decode("utf-8", "replace"))
    seen = set()
    feed_seen = False
    for state in page.page_data:
        if not isinstance(state, dict) or not isinstance(state.get("feed"), dict):
            continue
        feed_seen = True
        for row in objects(state["feed"]):
            card = row.get("noteCard")
            key = row.get("id")
            if not isinstance(card, dict) or not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{24}", key):
                continue
            title = card.get("displayTitle") or card.get("title") or card.get("desc")
            if not title or key in seen or (queries and not is_ai(title, queries)):
                continue
            seen.add(key)
            interaction = card.get("interactInfo") or {}
            yield Item("小红书", key, str((card.get("user") or {}).get("userId") or ""), title,
                       f"https://www.xiaohongshu.com/explore/{key}", timestamp(count(card.get("time")) or 0),
                       count(interaction.get("commentCount")), likes=count(interaction.get("likedCount")),
                       discovery="小红书公开发现页")
            if len(seen) >= 12:
                break
        if len(seen) >= 12:
            break
    if feed_seen:
        notes.append(f"小红书公开发现页 · {len(seen)} 条命中")
    else:
        notes.append("小红书公开发现页没有可读候选，可能需要在原站登录")


def public_works(platform, links, notes):
    for link in links:
        try:
            key, url = canonical(platform, link)
            page = PublicMetadata()
            page.feed(request(url, raw=True, follow_redirects=False).decode("utf-8", "replace"))
            if item := known_public_item(platform, key, url, page):
                yield item
                continue
            title = page.meta.get("og:title", "").strip()
            page_key, _ = canonical(platform, page.meta.get("og:url", ""))
            if not title or page_key != key:
                raise ValueError("页面未公开作品信息")
            comments = next((n for obj in objects(page.jsonld)
                             if obj.get("@type") in ("SocialMediaPosting", "Article", "VideoObject")
                             and (n := count(obj.get("commentCount"))) is not None), None)
            yield Item(platform, key, "", title, url, 0, comments)
        except (ValueError, OSError, TypeError) as exc:
            notes.append(f"{platform}公开页面未取得作品（{status(exc)}）")
