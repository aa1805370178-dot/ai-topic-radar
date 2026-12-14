"""Collect the same public archive as the legacy collector, retaining heat when supplied."""
from decimal import Decimal, InvalidOperation

from boards import PLATFORMS as BOARD_NAMES
from daily_sources import read_public_boards

from .base import BoardEntry, clean_text, first, metric_count, source_ts
from ..db import HOUR, safe_url


def archive_heat(row):
    value = first(row, "heat", "hot", "num", "score")
    if isinstance(value, str) and value.lower().endswith(("万", "w", "亿")):
        try:
            number = Decimal(value[:-1])
            factor = 100_000_000 if value.endswith("亿") else 10_000
            if number.is_finite() and 0 <= number <= (2**53-1) // factor:
                return int(number * factor)
        except InvalidOperation:
            pass
        return None
    return metric_count(value)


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
                               archive_heat(row), safe_url(row.get("url")),
                               category=clean_text(row.get("category"), 40) if isinstance(row.get("category"), str) else ""))
        results[platform] = (entries, "公开热榜快照已读取" if entries else "公开热榜未返回有效榜单条目")
    return results
