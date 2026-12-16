"""Local-only credentials and isolated browser profiles."""
import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, quote_plus

from . import DATA_DIR, PLATFORMS

SITES = {
    "B站": ("bilibili.com", "https://www.bilibili.com/"),
    "微博": ("weibo.com", "https://weibo.com/"),
    "抖音": ("douyin.com", "https://www.douyin.com/"),
    "小红书": ("xiaohongshu.com", "https://www.xiaohongshu.com/explore"),
}
WEIBO_HOSTS = ("m.weibo.cn", "weibo.com")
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


def auth_coverage(vault, platforms):
    try:
        status = vault.status()
    except VaultError:
        return {"platforms": {}, "tikhub": None}, [{"platform": None, "code": "unavailable",
            "message": "本地凭证文件无法读取，暂时无法判断认证覆盖。"}]
    warnings = []
    tikhub = status["tikhub"]
    for name in platforms:
        credential = status[name]
        fields = set(credential["configured_fields"])
        if "cookie" not in fields:
            alternatives = []
            if {"app_id", "app_secret"} <= fields:
                alternatives.append("开放平台")
            if tikhub["configured"]:
                alternatives.append("TikHub")
            fallback = "、".join(alternatives) if alternatives else "公开渠道"
            warnings.append({"platform": name, "code": "missing_login",
                             "message": f"{name} 缺少网页登录凭证，当前可尝试{fallback}，覆盖可能受限。"})
        elif credential["verified_ok"] is False:
            warnings.append({"platform": name, "code": "unverified_login",
                             "message": f"{name} 上次认证未通过，请在面板内检查登录或应用权限。"})
    return {"platforms": {name: status[name] for name in PLATFORMS}, "tikhub": tikhub}, warnings


def redact_agent_fields(value, redact, field=None):
    # Only stored human-readable fields can contain arbitrary upstream or user input.
    if isinstance(value, dict):
        return {key: redact_agent_fields(item, redact, key) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_agent_fields(item, redact, field) for item in value]
    if isinstance(value, str) and field in {
            "name", "title", "titles", "board", "category", "section", "display_title", "macro_label", "author", "notes",
            "keywords", "exclude", "url", "work_id", "focus", "auth_status", "description", "tags", "tag", "keyword", "term", "facet", "benefit", "summary"}:
        result = redact(value)
        return "" if field == "url" and result != value else result
    return value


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
        if platform == "微博" and "cookie" in values and "cookie_by_host" in saved:
            scoped = saved["cookie_by_host"]
            if not isinstance(scoped, dict) or any(host not in WEIBO_HOSTS or not credential_text(value)
                                                    for host, value in scoped.items()):
                raise VaultError("微博分站登录格式无效，请重新同步")
            values["cookie_by_host"] = scoped
        return values, sources

    def credentials(self, platform):
        with _file_lock:
            return self._effective(self._read(), platform)[0]

    def save(self, platform, values, source="manual", *, cookie_by_host=None):
        if not values or any(field not in FIELDS[platform] or not credential_text(value)
                             for field, value in values.items()):
            raise VaultError("凭证格式无效，请输入单行 Cookie 或密钥")
        with _file_lock:
            doc = self._read()
            saved = self._section(doc, platform)
            if "cookie" in values:
                saved.pop("cookie_by_host", None)
                if cookie_by_host and platform == "微博":
                    saved["cookie_by_host"] = cookie_by_host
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
                    for value in (raw.values() if key == "cookie_by_host" else [raw]):
                        secrets.add(value)
                        if key in ("cookie", "cookie_by_host"):
                            secrets.update(part.partition("=")[2].strip() for part in value.split(";"))
        terms = {encoded for secret in secrets if secret for encoded in {secret, quote(secret, safe=""), quote_plus(secret)}}
        # Common short cookie values such as 1 must not match inside unrelated titles or work IDs.
        alternatives = [re.escape(term) if len(term) >= 6 else rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])"
                        for term in sorted(terms, key=len, reverse=True)]
        pattern = re.compile("|".join(alternatives)) if alternatives else None
        return lambda value: pattern.sub("***", value) if pattern else value

    def import_browser(self, platform, browser):
        if browser not in ("chrome", "edge") or platform not in SITES:
            raise VaultError("请选择该平台的 Chrome 或 Edge 登录记录")
        domain, _ = SITES[platform]
        cookies = []
        try:
            import browser_cookie3

            domains = (domain, "weibo.cn") if platform == "微博" else (domain,)
            for host in domains:
                jar = getattr(browser_cookie3, browser)(domain_name=host)
                for cookie in jar:
                    if same_domain(cookie.domain, host) and not cookie.is_expired():
                        cookies.append((cookie.domain, cookie.name, cookie.value))
        except Exception:
            if os.name == "nt":
                raise VaultError("无法读取 Chrome／Edge 的 Cookie，可能受 Windows 浏览器加密保护。"
                                 "请使用「打开浏览器登录」，或手动粘贴 Cookie") from None
            raise VaultError("无法读取浏览器 Cookie。可关闭 Chrome／Edge 后重试，或使用扫码登录、手动粘贴") from None
        if not cookies and os.name == "nt":
            raise VaultError("没有找到可导入的 Cookie，请使用「打开浏览器登录」后同步，或手动粘贴 Cookie")
        return self._save_cookies(platform, cookies, browser)

    def _save_cookies(self, platform, cookies, source):
        def header(rows):
            return "; ".join(f"{name}={value}" for name, value in rows.items()
                             if re.fullmatch(r"[\w.\-]+", name, flags=re.ASCII)
                             and isinstance(value, str) and value and ";" not in value and credential_text(value))

        if platform == "微博":
            # Keep the two browser origins distinct even when cookie names collide.
            scoped = {}
            for host in WEIBO_HOSTS:
                rows = {}
                for domain, name, value in cookies:
                    domain = domain.lower()
                    if domain == host or (domain.startswith(".") and same_domain(host, domain[1:])):
                        rows[name] = value
                if token := header(rows):
                    scoped[host] = token
            if scoped:
                return self.save(platform, {"cookie": next(iter(scoped.values()))}, source, cookie_by_host=scoped)
        elif token := header({name: value for _, name, value in cookies}):
            return self.save(platform, {"cookie": token}, source)
        raise VaultError("没有找到该平台的 Cookie，请登录后再同步或手动粘贴")


VERIFY_MESSAGES = {
    "cookie": "网页登录已确认", "open_api": "开放平台已授权", "tikhub": "TikHub 密钥有效",
    "missing": "尚未配置凭证，采集会尝试公开渠道", "invalid": "未确认认证，请检查登录或应用权限",
    "network": "认证请求暂时失败，请检查平台连通性",
}


def same_domain(value, domain):
    host = value.lstrip(".").lower()
    return host == domain or host.endswith("." + domain)


def windows_browser():
    if os.name != "nt":
        return None

    import winreg

    for suffix in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
        for key in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            if os.getenv(key) and (exe := Path(os.environ[key]) / suffix).is_file():
                return exe
        app_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths" + "\\" + Path(suffix).name
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            with suppress(OSError):
                with winreg.OpenKey(hive, app_path) as key:
                    value, _ = winreg.QueryValueEx(key, "")
                if isinstance(value, str) and (exe := Path(os.path.expandvars(value.strip('"')))).is_file():
                    return exe


@contextmanager
def browser_context(path, *, headless):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        executable = windows_browser()
        options = {}
        if executable:
            options["executable_path"] = str(executable)
        elif not Path(playwright.chromium.executable_path).is_file():
            options["channel"] = "chrome"
        context = playwright.chromium.launch_persistent_context(
            path, headless=headless, timeout=15000, **options)
        try:
            yield context
        finally:
            try:
                context.close()
            except Exception:
                pass


def show_windows_browser(pid):
    """Restore and activate the browser's top-level window on its desktop."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = (callback_type, wintypes.LPARAM)
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user32.GetWindow.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetWindow.restype = wintypes.HWND
    user32.GetClassNameW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
    user32.IsWindowVisible.argtypes = (wintypes.HWND,)
    user32.IsIconic.argtypes = (wintypes.HWND,)
    user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
    user32.BringWindowToTop.argtypes = (wintypes.HWND,)
    visible = False

    @callback_type
    def visit(window, _):
        nonlocal visible
        owner = wintypes.DWORD()
        window_thread = user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
        if owner.value != pid or user32.GetWindow(window, 4):  # GW_OWNER
            return True
        name = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(window, name, len(name))
        if name.value != "Chrome_WidgetWin_1" or not user32.GetWindowTextLengthW(window):
            return True
        if not user32.IsWindowVisible(window) or user32.IsIconic(window):
            user32.ShowWindowAsync(window, 9)  # SW_RESTORE
            return True
        user32.SetForegroundWindow(window)
        foreground = user32.GetForegroundWindow()
        if foreground and foreground != window:
            foreground_thread = user32.GetWindowThreadProcessId(foreground, None)
            current_thread = threading.get_native_id()
            # The hidden server may need to share the foreground input queue for activation.
            with ExitStack() as input_queues:
                for thread in dict.fromkeys((foreground_thread, window_thread)):
                    if thread and thread != current_thread and user32.AttachThreadInput(current_thread, thread, True):
                        input_queues.callback(user32.AttachThreadInput, current_thread, thread, False)
                if user32.GetForegroundWindow() != window:
                    user32.BringWindowToTop(window)
                    user32.SetForegroundWindow(window)
        visible = True
        return False

    user32.EnumWindows(visit, 0)
    return visible


def stop_windows_browser(process):
    try:
        process.wait(timeout=3)
        return
    except subprocess.TimeoutExpired:
        pass
    # A stalled browser may have renderers and other subprocesses still using the profile.
    with suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW, timeout=3, check=False)
    if process.poll() is None:
        process.kill()
    process.wait(timeout=2)


@dataclass(frozen=True)
class LoginBrowser:
    cookies: Callable[[], list[dict]]
    focus: Callable[[], object]
    wait: Callable[[], bool]


def cdp_port_listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=.2):
            return True
    except OSError:
        return False


@contextmanager
def login_context(profile, url, stop):
    from playwright.sync_api import Error, sync_playwright

    executable = windows_browser()
    if not executable:
        with browser_context(profile, headless=False) as context:
            page = context.pages[0] if context.pages else context.new_page()
            with suppress(Error):
                page.goto(url, timeout=12000, wait_until="domcontentloaded")

            def focus_window():
                if pages := context.pages:
                    pages[0].bring_to_front()

            def wait_for_window():
                if not (pages := context.pages):
                    return False
                page = pages[0]
                try:
                    page.wait_for_timeout(250)
                except Error:
                    if not page.is_closed():
                        raise
                return bool(context.pages)

            yield LoginBrowser(context.cookies, focus_window, wait_for_window)
        return

    profile = profile.resolve()
    profile.mkdir(parents=True, exist_ok=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESHOWWINDOW, wShowWindow=1)  # SW_SHOWNORMAL
    process = subprocess.Popen(
        [str(executable), f"--user-data-dir={profile}", f"--remote-debugging-port={port}",
         "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
         "--new-window", url],
        startupinfo=startup, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        with ExitStack() as stack:
            playwright = None
            browser = None

            def connect():
                nonlocal playwright, browser
                if playwright is None:
                    playwright = stack.enter_context(sync_playwright())
                if browser is None or not browser.is_connected():
                    browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=1000)
                return browser

            try:
                deadline = time.monotonic() + 15
                while not stop.is_set() and time.monotonic() < deadline:
                    if process.poll() is not None:
                        raise VaultError("无法打开本地 Chrome／Edge，请关闭正在使用此登录配置的浏览器后重试")
                    if show_windows_browser(process.pid) and cdp_port_listening(port):
                        break
                    stop.wait(.1)
                else:
                    if stop.is_set():
                        yield None
                        return
                    raise VaultError("未能连接到可见的 Chrome／Edge 窗口，请在已登录的 Windows 桌面中重试")

                yield LoginBrowser(lambda: connect().contexts[0].cookies(),
                                   lambda: show_windows_browser(process.pid),
                                   lambda: not stop.wait(.25) and process.poll() is None)
            finally:
                if process.poll() is None and (browser is not None or cdp_port_listening(port)):
                    with suppress(Error):
                        connect().new_browser_cdp_session().send("Browser.close")
    finally:
        stop_windows_browser(process)


def clear_stale_profile_locks(profile):
    lockfile = profile / "SingletonLock"
    if os.name == "posix" and lockfile.is_symlink():
        # Chromium's POSIX lock is a symlink to hostname-pid. Keep foreign or live locks.
        try:
            host, _, pid = os.readlink(lockfile).rpartition("-")
            if host != socket.gethostname() or not pid.isdecimal() or int(pid) <= 0:
                return
            os.kill(int(pid), 0)
        except ProcessLookupError:
            pass
        except (OSError, OverflowError):
            return
        else:
            return
    try:
        lockfile.unlink(missing_ok=True)
    except OSError:
        return
    for name in ("SingletonCookie", "SingletonSocket"):
        with suppress(OSError):
            (profile / name).unlink()


class BrowserLogin:
    """Playwright runs on one owning thread per interactive platform session."""

    def __init__(self, vault):
        self.vault = vault
        self.lock = threading.Lock()
        self.sessions = {}
        self.profile_locks = {platform: threading.Lock() for platform in PLATFORMS}
        self.login_requested = {platform: threading.Event() for platform in PLATFORMS}

    def is_login_requested(self, platform):
        return self.login_requested[platform].is_set()

    def manage(self, platform, action):
        with self.lock:
            session = self.sessions.get(platform)
            if action == "open":
                if not session or not session["thread"].is_alive():
                    session = {"state": "opening", "message": "正在打开浏览器", "sync": threading.Event(),
                               "stop": threading.Event(), "focus": threading.Event()}
                    session["thread"] = threading.Thread(target=self._login, args=(platform, session), daemon=True)
                    self.sessions[platform] = session
                    session["thread"].start()
                elif session["state"] == "ready":
                    session["focus"].set()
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
        requested = self.login_requested[platform]
        requested.set()
        domain, url = SITES[platform]
        lock = self.profile_locks[platform]
        acquired = False
        try:
            acquired = lock.acquire(blocking=False)
            if not acquired:
                self._state(session, "opening", "正在暂停后台采集并打开登录浏览器…")
                acquired = lock.acquire(timeout=12)
                if not acquired:
                    self._state(session, "error", "浏览器配置正在采集中，请稍后重试")
                    return
            requested.clear()
            stored = False
            from playwright.sync_api import Error

            if session["stop"].is_set():
                self._state(session, "closed", "浏览器已关闭")
                return
            profile = self.vault.profiles / PLATFORMS[platform]
            clear_stale_profile_locks(profile)
            with login_context(profile, url, session["stop"]) as browser:
                if browser is not None and not session["stop"].is_set():
                    self._state(session, "ready", "请在浏览器完成登录，再点击保存并同步 Cookie")
                while browser is not None and not session["stop"].is_set():
                    if session["focus"].is_set():
                        session["focus"].clear()
                        with suppress(Error):
                            browser.focus()
                    if session["sync"].is_set():
                        session["sync"].clear()
                        try:
                            hosts = (domain, "weibo.cn") if platform == "微博" else (domain,)
                            cookies = [(row["domain"], row["name"], row["value"]) for row in browser.cookies()
                                       if any(same_domain(row["domain"], host) for host in hosts)
                                       and (row["expires"] == -1 or row["expires"] > time.time())]
                            self.vault._save_cookies(platform, cookies, "playwright")
                        except VaultError as exc:
                            self._state(session, "ready", str(exc))
                        except Error:
                            self._state(session, "ready", "暂时无法读取登录浏览器的 Cookie，请重试")
                        else:
                            stored = True
                            break
                    if not browser.wait():
                        break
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
        except VaultError as exc:
            self._state(session, "error", str(exc))
        except Exception:
            self._state(session, "error", "无法打开本地 Chrome／Edge，或浏览器配置正在使用")
        finally:
            requested.clear()
            if acquired:
                lock.release()

    @contextmanager
    def verifying_cookie(self, cookie, *, urls):
        """Check a saved Cookie in a temporary profile scoped to the supplied site hosts."""
        pairs = []
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if value and re.fullmatch(r"[\w.\-]+", name, flags=re.ASCII):
                pairs.append((name, value))
        with browser_context("", headless=True) as context:
            context.add_cookies([{"url": url, "name": name, "value": value}
                                 for url in urls for name, value in pairs])
            yield context

    @contextmanager
    def collecting(self, platform):
        profile = self.vault.profiles / PLATFORMS[platform]
        if not profile.is_dir():
            raise VaultError("尚无浏览器登录配置")
        lock = self.profile_locks[platform]
        if self.is_login_requested(platform) or not lock.acquire(blocking=False):
            raise VaultError("浏览器登录窗口正在使用配置")
        try:
            if self.is_login_requested(platform):
                raise VaultError("浏览器登录窗口正在使用配置")
            with browser_context(profile, headless=True) as context:
                yield context
        finally:
            lock.release()

    def close(self):
        with self.lock:
            sessions = list(self.sessions.values())
            for session in sessions:
                session["stop"].set()
        deadline = time.monotonic() + 20
        for session in sessions:
            session["thread"].join(timeout=max(0, deadline - time.monotonic()))
