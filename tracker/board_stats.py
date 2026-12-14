"""Keyword matches on individual lists. Rank is ordinal within one platform and board only."""
from collections import defaultdict
from functools import lru_cache
from urllib.parse import urlencode

from boards import is_ai
from .db import HOUR, safe_url


def matches(text, topic):
    return is_ai(text, topic["keywords"]) and not is_ai(text, topic["exclude"])


def link(platform, title, url):
    if platform == "微博":
        return "https://s.weibo.com/weibo?" + urlencode({"q": title})
    if platform == "小红书":
        return "https://www.xiaohongshu.com/search_result?" + urlencode({"keyword": title})
    return safe_url(url)


def board_report(conn, topic, start, end, *, platforms=None, limit=3, offset=0, width=None, board=None):
    selected = topic["platforms"] if platforms is None else platforms

    @lru_cache(maxsize=8192)
    def included(title):
        return matches(title, topic)

    boards = []
    for platform in selected:
        groups = defaultdict(dict)
        stamps = defaultdict(set)
        heats = {}
        buckets = defaultdict(dict)
        rows = conn.execute("""SELECT board,title,rank,heat,url,ts FROM board_snapshots
            WHERE platform=? AND ts BETWEEN ? AND ? AND rank>0 ORDER BY ts,rank,title""", (platform, start, end))
        for row in rows:
            name, ts, title = row["board"], row["ts"], row["title"]
            if board is not None and name != board:
                continue
            stamps[name].add(ts)
            if width:
                point = buckets[name].setdefault(ts // width * width, {"value": None, "titles": []})
            if not included(title):
                continue
            rank = row["rank"]
            if row["heat"] is not None:
                heats[name] = max(heats.get(name, 0), row["heat"])
            if width:
                if point["value"] is None or rank < point["value"]:
                    point.update(value=rank, titles=[])
                if rank == point["value"] and title not in point["titles"]:
                    point["titles"].append(title)
            url = link(platform, title, row["url"])
            identity = url if platform == "B站" and "/video/" in url else title
            entry = groups[name].setdefault(identity, {"title": title, "url": url, "first_seen": ts,
                                                        "best_rank": rank, "samples": 0, "first_place_samples": 0})
            if rank <= entry["best_rank"]:
                entry.update(best_rank=rank, best_at=ts, heat_at_best=row["heat"], title=title, url=url)
            entry.update(last_seen=ts, last_rank=rank)
            entry["samples"] += 1
            entry["first_place_samples"] += int(rank == 1)
        for name, times in sorted(stamps.items()):
            latest = max(times)
            entries = sorted(groups[name].values(), key=lambda r: (r["best_rank"], -r["best_at"], r["title"]))
            for entry in entries:
                entry["latest_rank"] = entry["last_rank"] if entry["last_seen"] == latest else None
            best = entries[0]["best_rank"] if entries else None
            report = {"platform": platform, "max_heat": heats.get(name), "board": name, "snapshot_count": len(times), "latest_ts": latest,
                      "stale": end - latest > 3 * HOUR, "best_rank": best,
                      "best_count": sum(e["best_rank"] == best for e in entries),
                      "first_place_count": sum(e["best_rank"] == 1 for e in entries),
                      "matched_count": len(entries), "latest_count": sum(e["latest_rank"] is not None for e in entries),
                      "items": entries[offset:offset+limit], "has_more": offset+limit < len(entries)}
            if width:
                report["points"] = [{"ts": ts, **point} for ts, point in buckets[name].items()]
            boards.append(report)
    return {"topic_id": topic["id"], "start": start, "end": end, "offset": offset, "boards": boards,
            "unobserved_platforms": [p for p in selected if not any(b["platform"] == p for b in boards)],
            "matched_boards": sum(bool(b["matched_count"]) for b in boards),
            "first_place_count": sum(b["first_place_count"] for b in boards),
            "method": "榜内按B站视频链接或标题去重，跨榜分别计数。best_at 为最近一次达到最佳名次的采样。"
                      "latest_rank 仅指末次快照，空值表示没有观测到。部分来源只提供榜单前段。"}
