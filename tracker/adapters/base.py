"""Provider data types, bounded requests, and channel fallback."""
import html
import json
import logging
import re
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

import requests

from daily_sources import PublicMetadata, RULES
from sources import count, objects, timestamp

from .. import METRICS
from ..db import now_ts, safe_url
from ..vault import VaultError

TIKHUB = "https://api.tikhub.io/api/v1/"
SHORT_HOSTS = {"b23.tv", "v.douyin.com", "xhslink.com", "www.xhslink.com", "t.cn"}
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
HASHTAG_WORD = r"[\w-]+(?:[.+][\w-]+)*"
HASHTAG = re.compile(rf"[#＃]([^\s#＃](?:[^#＃\r\n]*?[^\s#＃])?(?=(?:\[话题\])?[#＃](?![\w-]))"
                     rf"|{HASHTAG_WORD})(?:\[话题\])?(?:[#＃](?![#＃]))?")
# HTTP debug logging can include URLs with provider tokens or Cookie headers.
logging.getLogger("urllib3.connectionpool").setLevel(logging.WARNING)


@dataclass(frozen=True)
class MetricPoint:
    views: int | None = None
    likes: int | None = None
    comments: int | None = None
    shares: int | None = None
    collects: int | None = None
    danmaku: int | None = None

    def has_data(self):
        return any(getattr(self, key) is not None for key in METRICS)


@dataclass(frozen=True)
class NormalizedWork:
    platform: str
    work_id: str
    title: str
    url: str
    author: str = ""
    published: int = 0
    metrics: MetricPoint = field(default_factory=MetricPoint)
    description: str = ""
    locator: str = ""
    tags: tuple[str, ...] = ()
    author_id: str = ""
    follower_count: int | None = None
    replace_tags: bool = True
    sample_page: int | None = None
    sample_category: str = "unknown"


@dataclass(frozen=True)
class BoardEntry:
    platform: str
    ts: int
    title: str
    rank: int
    heat: int | None = None
    url: str = ""
    board: str = "公开热榜"
    category: str = ""
    metrics: MetricPoint | None = None
    published: int = 0
    author_id: str = ""
    tags: tuple[str, ...] = ()
    tags_at: int = 0


@dataclass(frozen=True)
class AuthCheckResult:
    ok: bool
    code: str


@dataclass(frozen=True)
class Collection:
    items: list
    adapter: str
    notes: tuple
    ok: bool


class Unavailable(Exception):
    def __init__(self, message="未返回可用数据", *, blocked=False):
        super().__init__(message)
        self.blocked = blocked


def clean_text(value, limit=360):
    return html.unescape(re.sub(r"<[^>]+>", "", str(value or ""))).strip()[:limit]


def hashtags(*texts):
    for value in texts:
        if isinstance(value, str):
            yield from HASHTAG.findall(clean_text(value, len(value)))


def normalized_tags(values):
    tags = (clean_text(value, 120).strip("#＃ ").removesuffix("[话题]").rstrip()
            for value in values if isinstance(value, str))
    return tuple(dict.fromkeys(" ".join(tag.split())[:60].rstrip() for tag in tags if tag))[:20]


def field_tags(row, fields, names):
    for field in fields:
        entries = row.get(field)
        if isinstance(entries, (str, dict)):
            entries = [entries]
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    entry = next((entry[name] for name in names if entry.get(name)), None)
                if isinstance(entry, str):
                    yield from HASHTAG.findall(entry) or (entry,)


def source_ts(value):
    try:
        return min(2**53-1, max(0, timestamp(value))) if value else 0
    except (ValueError, AttributeError, TypeError, OSError, OverflowError):
        return 0


def metric_count(value):
    value = count(value)
    return value if value is not None and value <= 2**53-1 else None


def first(row, *keys):
    return next((row[key] for key in keys if row.get(key) is not None), None)


def unique_works(items, limit=30):
    found = {}
    for item in items:
        if item and (item.work_id not in found or item.metrics.has_data()):
            found[item.work_id] = item
        if len(found) >= limit:
            break
    return list(found.values())


def valid_id(platform, key):
    patterns = {"B站": r"(?:BV[A-Za-z0-9]{10}|av[0-9]{1,20})", "微博": r"[A-Za-z0-9]{1,32}",
                "抖音": r"[0-9]{1,24}", "小红书": r"[a-fA-F0-9]{24}"}
    return bool(re.fullmatch(patterns[platform], key))


def work_url(platform, key):
    prefixes = {"B站": "https://www.bilibili.com/video/", "微博": "https://m.weibo.cn/detail/",
                "抖音": "https://www.douyin.com/video/", "小红书": "https://www.xiaohongshu.com/explore/"}
    return prefixes[platform] + key


def parse_work_url(value):
    """Resolve platform share links using restricted, unauthenticated redirects."""
    match = re.search(r"https://[^\s<>、，。]+", value)
    if not match:
        raise ValueError("请输入 HTTPS 作品链接")
    url = match[0].rstrip(").,]")
    try:
        for _ in range(5):
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc.lower() != parsed.hostname:
                break
            host = parsed.hostname
            for platform, (hosts, pattern) in RULES.items():
                if host not in hosts and not (platform == "微博" and host in {"weibo.cn", "m.weibo.com"}):
                    continue
                if platform == "B站":
                    pattern = r"/video/((?:BV[A-Za-z0-9]{10}|av[0-9]+))/?"
                if platform == "抖音":
                    pattern = r"/(?:video|note|share/video)/([0-9]+)/?"
                candidate = re.fullmatch(pattern, parsed.path)
                if candidate and valid_id(platform, candidate[1]):
                    key = candidate[1].lower() if platform == "小红书" else candidate[1]
                    locator = ""
                    if platform == "小红书":
                        token = parse_qs(parsed.query).get("xsec_token", [""])[0]
                        if re.fullmatch(r"[A-Za-z0-9_+=/\-]{1,1024}", token):
                            locator = token
                    return NormalizedWork(platform, key, key, work_url(platform, key), locator=locator)
            if host not in SHORT_HOSTS or not re.fullmatch(r"/[A-Za-z0-9_\-]+/?", parsed.path):
                break
            with requests.get(f"https://{host}{parsed.path}", allow_redirects=False, stream=True,
                              headers={"User-Agent": USER_AGENT}, timeout=6) as response:
                destination = response.headers.get("Location")
                if not response.is_redirect or not destination:
                    break
                url = urljoin(url, destination)
    except (requests.RequestException, ValueError):
        pass
    raise ValueError("无法识别作品链接，请粘贴平台作品详情页地址")


class PlatformAdapter:
    platform = ""
    home = ""
    uses_browser = False
    uses_open_api = False

    def __init__(self, vault, browser):
        self.vault, self.browser = vault, browser
        self.credentials = self._credentials(self.platform)
        self.token = self._credentials("tikhub").get("token")
        self.cookie = self.credentials.get("cookie")
        self.open_token = None
        self.blocked = set()
        self.stack = ExitStack()
        self.session = self.stack.enter_context(requests.Session())
        self.session.headers["User-Agent"] = USER_AGENT
        self.browser_stack = ExitStack()
        self.browser_page = None
        self.browser_resample_failures = 0
        self.browser_resample_succeeded = False

    def _credentials(self, platform):
        try:
            return self.vault.credentials(platform)
        except VaultError:
            return {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        try:
            self.release_browser()
        finally:
            self.stack.close()

    def release_browser(self):
        page, self.browser_page = self.browser_page, None
        try:
            if page is not None:
                with suppress(Exception):
                    page.close()
        finally:
            self.browser_stack.close()

    def check_browser_preemption(self):
        if self.browser and self.browser.is_login_requested(self.platform):
            self.release_browser()
            raise Unavailable("用户正在登录，已暂停后台浏览器采集", blocked=True)

    def http(self, url, *, params=None, credential=None, body=None, raw=False, referer=None):
        origin_page = self.home if referer is None else referer
        headers = {"Referer": origin_page} if origin_page else {}
        if credential == "cookie" and self.cookie:
            scoped = self.credentials.get("cookie_by_host")
            if scoped is not None:
                host = urlsplit(url).hostname
                if host not in scoped:
                    raise Unavailable("当前站点未同步登录")
                headers["Cookie"] = scoped[host]
            else:
                headers["Cookie"] = self.cookie
        elif credential == "tikhub":
            headers["Authorization"] = f"Bearer {self.token}"
        self.session.cookies.clear()
        with self.session.request("POST" if body is not None else "GET", url, headers=headers, params=params,
                                  json=body, allow_redirects=False, stream=True, timeout=(5, 10)) as response:
            if not 200 <= response.status_code < 300:
                raise Unavailable(f"HTTP {response.status_code}",
                                  blocked=response.status_code in (401, 403, 412, 429))
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > 12_000_000:
                    raise Unavailable("响应超过读取上限")
        if raw:
            return data.decode("utf-8", "replace")
        return self._response_json(data, response.headers)

    def _response_json(self, data, headers):
        return json.loads(data)

    def tik(self, path, *, params=None, body=None):
        result = self.http(TIKHUB + path, params=params, body=body, credential="tikhub")
        if result.get("code") != 200:
            raise Unavailable("TikHub 未返回成功状态", blocked=result.get("code") in (401, 403, 429))
        return result.get("data")

    @staticmethod
    def navigate_for_response(page, url, matches, *, check_navigation=None):
        with page.expect_response(matches, timeout=8500) as pending:
            response = page.goto(url, wait_until="domcontentloaded", timeout=10000)
            if check_navigation and response is not None:
                check_navigation(response)
        return pending.value

    def check_browser_response(self, response):
        pass

    def browser_response_data(self, response):
        self.check_browser_response(response)
        return response.json()

    def _browser_page_data(self, url, response_path, check_page):
        self.check_browser_preemption()
        if self.browser_page is None:
            try:
                context = self.browser_stack.enter_context(self.browser.collecting(self.platform))
                self.browser_page = context.new_page()
            except Exception:
                self.release_browser()
                self.check_browser_preemption()
                raise Unavailable("浏览器配置不可用", blocked=True) from None
        self.check_browser_preemption()
        page = self.browser_page
        embedded = None
        if response_path:
            try:
                response = self.navigate_for_response(page, url, lambda r: response_path in urlsplit(r.url).path,
                                                      check_navigation=self.check_browser_response)
                self.check_browser_preemption()
                embedded = self.browser_response_data(response)
            except Unavailable:
                raise
            except Exception:
                pass
        else:
            response = page.goto(url, wait_until="domcontentloaded", timeout=10000)
            if response is not None:
                self.check_browser_response(response)
        self.check_browser_preemption()
        text = page.content()
        if check_page:
            check_page(text, page)
        if embedded is None:
            embedded = page.evaluate("() => window.__INITIAL_STATE__ ?? window._ROUTER_DATA ?? null")
        return text, embedded

    def page_data(self, url, channel, response_path=None, *, check_page=None):
        embedded = None
        if channel != "browser":
            text = self.http(url, raw=True, credential=channel)
            if check_page:
                check_page(text, None)
        else:
            try:
                text, embedded = self._browser_page_data(url, response_path, check_page)
            except Unavailable as exc:
                if exc.blocked:
                    self.release_browser()
                raise
        page_meta = PublicMetadata()
        page_meta.feed(text)
        return [embedded, *page_meta.page_data, *page_meta.jsonld]

    def channels(self, stage):
        if self.cookie:
            yield "cookie"
        elif stage != "board":
            yield "cookie_missing"
        if self.cookie and self.uses_browser and self.browser and (self.vault.profiles / self.platform_slug).is_dir():
            yield "browser"
        if self.uses_open_api and "app_id" in self.credentials and "app_secret" in self.credentials:
            yield "open_api"
        if self.token and stage != "board":
            yield "tikhub"
        yield "public"

    def collect(self, stage, argument):
        notes = []
        empty_channel = None
        for channel in self.channels(stage):
            if channel == "browser" or self.browser_page is not None:
                try:
                    self.check_browser_preemption()
                except Unavailable as exc:
                    notes.append(f"browser：{exc}")
                    self.blocked.add((stage, "browser"))
            if channel == "cookie_missing":
                notes.append("未配置网页登录")
                continue
            if (stage, channel) in self.blocked:
                notes.append(f"{channel} 暂不可用")
                continue
            try:
                items = getattr(self, stage)(argument, channel)
            except Unavailable as exc:
                notes.append(f"{channel}：{exc}")
                if exc.blocked:
                    self.blocked.add((stage, channel))
            except (requests.ConnectionError, requests.Timeout):
                self.blocked.add((stage, channel))
                notes.append(f"{channel}：连接失败或超时")
            except (requests.RequestException, OSError, ValueError, KeyError, TypeError, AttributeError):
                notes.append(f"{channel}：请求或响应异常")
            except Exception:
                notes.append(f"{channel}：采集失败")
            else:
                if items:
                    if stage == "resample" and channel == "browser":
                        self.browser_resample_succeeded = True
                    return Collection(items, channel, tuple(notes), True)
                empty_channel = channel
                notes.append(f"{channel}：没有匹配数据")
            finally:
                if self.browser_page is not None and self.browser and self.browser.is_login_requested(self.platform):
                    self.release_browser()
            if channel == "browser":
                if stage == "resample" and not self.browser_resample_succeeded:
                    self.browser_resample_failures += 1
                    if self.browser_resample_failures == 3 and (stage, channel) not in self.blocked:
                        self.blocked.add((stage, channel))
                        notes.append("browser：连续 3 次回访未取得数据，已暂停本轮浏览器回访")
                if (stage, channel) in self.blocked:
                    self.release_browser()
        return Collection([], empty_channel or "unavailable", tuple(notes), empty_channel is not None)

    def board(self, now, channel):
        # Public archive is shared and fetched separately by the scheduler.
        raise Unavailable("转用公开热榜")

    def verify(self):
        checks = []
        if self.cookie:
            checks.append(("cookie", self.verify_cookie))
        if self.uses_open_api and "app_id" in self.credentials and "app_secret" in self.credentials:
            checks.append(("open_api", self.verify_open_api))
        if not checks:
            return AuthCheckResult(False, "missing")
        network_error = False
        for code, run in checks:
            try:
                if run():
                    return AuthCheckResult(True, code)
            except requests.RequestException:
                network_error = True
            except Exception:
                pass
        return AuthCheckResult(False, "network" if network_error else "invalid")

    def verify_open_api(self):
        self.board(now_ts(), "open_api")
        return True

    def works_from(self, document, limit=30):
        return unique_works((self.normalize(row) for row in objects(document)), limit)

    def select_work(self, document, key):
        for row in objects(document):
            work = self.normalize(row)
            if work and work.work_id == key and work.metrics.has_data():
                return [work]
        raise Unavailable("未取得作品计数")

    def board_entry(self, now, title, rank, *, heat=None, url="", board="主榜", category=""):
        return BoardEntry(self.platform, now, clean_text(title), rank, metric_count(heat), safe_url(url), board,
                          clean_text(category, 40) if isinstance(category, str) else "")
