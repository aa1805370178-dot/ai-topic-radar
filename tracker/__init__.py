from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = (ROOT if (ROOT / "pyproject.toml").is_file() else Path.home() / ".ai-topic-radar") / "data"
if (ROOT / "runtime" / "python313._pth").is_file():
    DATA_DIR = ROOT.parent / "data"
VERSION = "3.0.0"
PLATFORMS = {"B站": "bilibili", "微博": "weibo", "抖音": "douyin", "小红书": "xiaohongshu"}
METRICS = ("views", "likes", "comments", "shares", "collects", "danmaku")
WEIGHTS = {"likes": 1, "comments": 3, "shares": 2, "collects": 1.5, "danmaku": 0.5}


def engagement(values):
    available = [values[key] * weight for key, weight in WEIGHTS.items() if values.get(key) is not None]
    return sum(available) if available else None
