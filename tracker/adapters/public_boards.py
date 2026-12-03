"""Collect the same public archive as the legacy collector, retaining heat when supplied."""
from boards import PLATFORMS as BOARD_NAMES
from daily_sources import read_public_boards

from .base import BoardEntry, clean_text, first, metric_count, source_ts
from ..db import HOUR, safe_url


def fetch_public_boards(now):
    results = {}
    for board in read_public_boards():
        if not isinstance(board, dict):
            continue
        platform = BOARD_NAMES.get(str(board.get("platform")))
        if not platform:
            continue
        ts = source_ts(board.get("fetched_at"))
        if not board.get("ok") or not isinstance(board.get("items"), list) or not board["items"]:
            results[platform] = ([], "公开热榜无可用快照")
            continue
        if not -300 <= now-ts <= 3*HOUR:
            results[platform] = ([], "公开热榜快照已过期")
            continue
        entries = []
        for row in board["items"]:
            if not isinstance(row, dict):
                continue
            title, rank = clean_text(row.get("title")), metric_count(row.get("rank"))
            if title and rank:
                entries.append(BoardEntry(platform, ts, title, rank,
                               metric_count(first(row, "heat", "hot", "num")), safe_url(row.get("url"))))
        results[platform] = (entries, "公开热榜快照已读取" if entries else "公开热榜未返回有效榜单条目")
    return results
