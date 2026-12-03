"""Platform adapter registry and credential verification."""
from .base import AuthCheckResult, PlatformAdapter, TIKHUB
from .bilibili import Bilibili
from .douyin import Douyin
from .weibo import Weibo
from .xiaohongshu import Xiaohongshu

ADAPTERS = {adapter.platform: adapter for adapter in (Bilibili, Weibo, Douyin, Xiaohongshu)}


def get_adapter(platform, vault, browser):
    return ADAPTERS[platform](vault, browser)


def verify_credentials(platform, vault, browser):
    if platform != "tikhub":
        with get_adapter(platform, vault, browser) as adapter:
            return adapter.verify()
    with TikHub(vault, browser) as adapter:
        if not adapter.token:
            return AuthCheckResult(False, "missing")
        try:
            result = adapter.http(TIKHUB+"tikhub/user/get_user_info", credential="tikhub")
            ok = result.get("code") == 200 and isinstance(result.get("api_key_data"), dict)
        except Exception:
            ok = False
        return AuthCheckResult(ok, "tikhub" if ok else "invalid")


class TikHub(PlatformAdapter):
    platform = "tikhub"
