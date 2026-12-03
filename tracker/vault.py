"""Local-only credentials and isolated browser profiles."""
import json
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, quote_plus

from . import DATA_DIR, PLATFORMS

SITES = {
    "B站": ("bilibili.com", "https://www.bilibili.com/"),
    "微博": ("weibo.com", "https://weibo.com/"),
    "抖音": ("douyin.com", "https://www.douyin.com/"),
    "小红书": ("xiaohongshu.com", "https://www.xiaohongshu.com/explore"),
}
FIELDS = {"B站": ("cookie",), "微博": ("cookie", "app_id", "app_secret"),
          "抖音": ("cookie", "app_id", "app_secret"), "小红书": ("cookie",), "tikhub": ("token",)}
ENV = {
    "tikhub": {"token": ("RADAR_TIKHUB_TOKEN", "TIKHUB_API_KEY")},
    **{platform: {"cookie": (f"RADAR_{slug.upper()}_COOKIE",)} for platform, slug in PLATFORMS.items()},
}
for platform in ("微博", "抖音"):
    prefix = "RADAR_" + PLATFORMS[platform].upper()
    ENV[platform].update(app_id=(prefix+"_APP_ID",), app_secret=(prefix+"_APP_SECRET",))

_file_lock = threading.RLock()


class VaultError(Exception):
    """A fixed, user-facing error that contains no upstream request details."""


def credential_text(value):
    return isinstance(value, str) and len(value) <= 32000 and all(" " <= char <= "~" for char in value)


class Vault:
    def __init__(self, path=DATA_DIR / "secrets.json"):
        self.path = Path(path)
        self.profiles = self.path.parent / "browser_profiles"

    def _read(self):
        try:
            with self.path.open(encoding="utf-8") as handle:
                doc = json.load(handle)
            if not isinstance(doc, dict) or not isinstance(doc.get("platforms", {}), dict):
                raise ValueError
            return doc
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            raise VaultError("凭证文件无法读取，请检查本地文件和访问权限") from None

    def _write(self, doc):
        temp = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                             prefix=".secrets-", suffix=".tmp", delete=False) as handle:
                temp = Path(handle.name)
                json.dump(doc, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
        except OSError:
            raise VaultError("凭证文件无法保存，请检查本地访问权限") from None
        finally:
            if temp:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _section(self, doc, platform):
        root = doc if platform == "tikhub" else doc.setdefault("platforms", {})
        value = root.setdefault(platform, {})
        if not isinstance(value, dict) or any(not isinstance(value.get(key, {}), dict)
                                              for key in ("verification", "field_sources")):
            raise VaultError("凭证文件结构无效")
        return value

    def _effective(self, doc, platform):
        saved = self._section(doc, platform)
        values, sources = {}, {}
        for field in FIELDS[platform]:
            if field in saved:
                value = saved[field]
                source = saved.get("field_sources", {}).get(field, saved.get("source", "manual"))
            else:
                value = next((os.environ[key] for key in ENV[platform].get(field, ()) if os.getenv(key)), "")
                source = "environment"
            if value and credential_text(value):
                values[field], sources[field] = value, source
        return values, sources

    def credentials(self, platform):
        with _file_lock:
            return self._effective(self._read(), platform)[0]

    def save(self, platform, values, source="manual"):
        if not values or any(field not in FIELDS[platform] or not credential_text(value)
                             for field, value in values.items()):
            raise VaultError("凭证格式无效，请输入单行 Cookie 或密钥")
        with _file_lock:
            doc = self._read()
            saved = self._section(doc, platform)
            saved.update({key: value.strip() for key, value in values.items()})
            saved.setdefault("field_sources", {}).update(dict.fromkeys(values, source))
            saved.update(source=source, updated_at=int(time.time()))
            saved.pop("verification", None)
            self._write(doc)
            return self.status(platform)

    def status(self, platform=None):
        with _file_lock:
            doc = self._read()
            if platform is None:
                return {name: self._status(doc, name) for name in FIELDS}
            return self._status(doc, platform)

    def _status(self, doc, platform):
        values, sources = self._effective(doc, platform)
        saved = self._section(doc, platform)
        verification = saved.get("verification", {})
        code = verification.get("code")
        # Whitelist every returned field. Preview placeholders intentionally contain no characters of the values.
        configured_fields = [key for key in FIELDS[platform] if key in values]
        source = sources.get("cookie") or sources.get("app_id") or sources.get("token")
        if source not in ("manual", "chrome", "edge", "playwright", "environment"):
            source = None
        return {"configured": bool(configured_fields), "configured_fields": configured_fields,
                "masked_preview": " / ".join(f"{key}=***" for key in configured_fields),
                "source": source, "updated_at": saved.get("updated_at", 0)
                if type(saved.get("updated_at")) is int else 0,
                "verified_ok": verification.get("ok") if type(verification.get("ok")) is bool else None,
                "verified_message": VERIFY_MESSAGES.get(code, "") if isinstance(code, str) else "",
                "verified_at": verification.get("ts", 0) if type(verification.get("ts")) is int else 0}

    def verified(self, platform, expected, result):
        with _file_lock:
            doc = self._read()
            if self._effective(doc, platform)[0] == expected:
                self._section(doc, platform)["verification"] = {
                    "ok": bool(result.ok), "code": result.code, "ts": int(time.time())}
                self._write(doc)
            return self._status(doc, platform)

    def redactor(self):
        """Build a filter for collected text using configured secret values."""
        with _file_lock:
            doc = self._read()
            secrets = set()
            for name in FIELDS:
                for key, raw in self._effective(doc, name)[0].items():
                    secrets.add(raw)
                    if key == "cookie":
                        secrets.update(part.partition("=")[2].strip() for part in raw.split(";"))
        terms = {encoded for secret in secrets if secret for encoded in {secret, quote(secret, safe=""), quote_plus(secret)}}
        pattern = re.compile("|".join(re.escape(term) for term in sorted(terms, key=len, reverse=True))) if terms else None
        return lambda value: pattern.sub("***", value) if pattern else value

    def import_browser(self, platform, browser):
        if browser not in ("chrome", "edge") or platform not in SITES:
            raise VaultError("请选择该平台的 Chrome 或 Edge 登录记录")
        domain, _ = SITES[platform]
        cookies = {}
        try:
            import browser_cookie3

            domains = (domain, "weibo.cn") if platform == "微博" else (domain,)
            for host in domains:
                jar = getattr(browser_cookie3, browser)(domain_name=host)
                for cookie in jar:
                    if same_domain(cookie.domain, host) and not cookie.is_expired():
                        cookies[cookie.name] = cookie.value
        except Exception:
            raise VaultError("无法读取浏览器 Cookie。可关闭 Chrome／Edge 后重试，或使用扫码登录、手动粘贴") from None
        return self._save_cookies(platform, cookies, browser)

    def _save_cookies(self, platform, cookies, source):
        header = "; ".join(f"{name}={value}" for name, value in cookies.items()
                           if re.fullmatch(r"[\w.\-]+", name, flags=re.ASCII)
                           and isinstance(value, str) and value and ";" not in value and credential_text(value))
        if not header:
            raise VaultError("没有找到该平台的 Cookie，请登录后再同步或手动粘贴")
        return self.save(platform, {"cookie": header}, source)


VERIFY_MESSAGES = {
    "cookie": "网页登录已确认", "open_api": "开放平台已授权", "tikhub": "TikHub 密钥有效",
    "missing": "尚未配置凭证，采集会尝试公开渠道", "invalid": "未确认认证，请检查登录或应用权限",
    "network": "认证请求暂时失败，请检查平台连通性",
}


def same_domain(value, domain):
    host = value.lstrip(".").lower()
    return host == domain or host.endswith("." + domain)


def browser_options():
    paths = (("ProgramFiles", "Google/Chrome/Application/chrome.exe"),
             ("LOCALAPPDATA", "Google/Chrome/Application/chrome.exe"),
             ("ProgramFiles(x86)", "Microsoft/Edge/Application/msedge.exe"),
             ("ProgramFiles", "Microsoft/Edge/Application/msedge.exe"))
    for key, suffix in paths:
        if os.getenv(key) and (exe := Path(os.environ[key]) / suffix).is_file():
            return {"executable_path": str(exe)}
    return {"channel": "chrome"}


@contextmanager
def browser_context(path, *, headless):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        options = browser_options()
        if options.get("channel") == "chrome" and Path(playwright.chromium.executable_path).is_file():
            options = {}
        context = playwright.chromium.launch_persistent_context(
            path, headless=headless, timeout=15000, **options)
        try:
            yield context
        finally:
            try:
                context.close()
            except Exception:
                pass


class BrowserLogin:
    """Playwright runs on one owning thread per interactive platform session."""

    def __init__(self, vault):
        self.vault = vault
        self.lock = threading.Lock()
        self.sessions = {}
        self.profile_locks = {platform: threading.Lock() for platform in PLATFORMS}

    def manage(self, platform, action):
        with self.lock:
            session = self.sessions.get(platform)
            if action == "open" and (not session or not session["thread"].is_alive()):
                session = {"state": "opening", "message": "正在打开浏览器", "sync": threading.Event(),
                           "stop": threading.Event()}
                session["thread"] = threading.Thread(target=self._login, args=(platform, session), daemon=True)
                self.sessions[platform] = session
                session["thread"].start()
            if not session:
                return {"state": "closed", "message": "请先打开浏览器登录"}
            if action == "sync" and session["state"] == "ready":
                session["sync"].set()
            if action == "close":
                session["stop"].set()
            return {key: session[key] for key in ("state", "message")}

    def _state(self, session, state, message):
        with self.lock:
            session.update(state=state, message=message)

    def _login(self, platform, session):
        domain, url = SITES[platform]
        lock = self.profile_locks[platform]
        if not lock.acquire(blocking=False):
            self._state(session, "error", "浏览器配置正在采集中，请稍后重试")
            return
        try:
            stored = False
            with browser_context(self.vault.profiles / PLATFORMS[platform], headless=False) as context:
                page = context.pages[0] if context.pages else context.new_page()
                try:
                    page.goto(url, timeout=12000, wait_until="domcontentloaded")
                except Exception:
                    pass
                self._state(session, "ready", "请在浏览器完成登录，再点击保存并同步 Cookie")
                while not session["stop"].is_set() and not page.is_closed():
                    if session["sync"].is_set():
                        session["sync"].clear()
                        try:
                            hosts = (domain, "weibo.cn") if platform == "微博" else (domain,)
                            cookies = {row["name"]: row["value"] for row in context.cookies()
                                       if any(same_domain(row["domain"], host) for host in hosts)
                                       and (row["expires"] == -1 or row["expires"] > time.time())}
                            self.vault._save_cookies(platform, cookies, "playwright")
                        except VaultError as exc:
                            self._state(session, "ready", str(exc))
                        else:
                            stored = True
                            break
                    page.wait_for_timeout(250)
            if stored:
                from .adapters import verify_credentials

                self._state(session, "verifying", "已同步 Cookie，正在验证登录")
                try:
                    expected = self.vault.credentials(platform)
                    result = verify_credentials(platform, self.vault, self)
                    status = self.vault.verified(platform, expected, result)
                    message = status["verified_message"] or "已同步 Cookie"
                except VaultError:
                    message = "已同步 Cookie，请测试连通性"
                self._state(session, "saved", message)
            else:
                self._state(session, "closed", "浏览器已关闭")
        except Exception:
            self._state(session, "error", "无法打开本地 Chrome／Edge，或浏览器配置正在使用")
        finally:
            lock.release()

    @contextmanager
    def collecting(self, platform):
        profile = self.vault.profiles / PLATFORMS[platform]
        if not profile.is_dir():
            raise VaultError("尚无浏览器登录配置")
        lock = self.profile_locks[platform]
        if not lock.acquire(blocking=False):
            raise VaultError("浏览器登录窗口正在使用配置")
        try:
            with browser_context(profile, headless=True) as context:
                yield context
        finally:
            lock.release()

    def close(self):
        with self.lock:
            sessions = list(self.sessions.values())
            for session in sessions:
                session["stop"].set()
        for session in sessions:
            session["thread"].join(timeout=3)
