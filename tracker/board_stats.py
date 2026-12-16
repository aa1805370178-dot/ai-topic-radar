"""Keyword matches on individual lists. Rank is ordinal within one platform and board only."""
from collections import defaultdict
from functools import lru_cache
from statistics import median
from urllib.parse import urlencode

from boards import is_ai
from .db import HOUR, safe_url
from .board_sources import NATIONAL, collection_health, is_feed, policy, paired_feeds


def position_kind(platform, board):
    return "rank" if policy(platform, board)["rank_eligible"] else "list_position"


def snapshot_interval(times):
    """Observed spacing of distinct snapshot timestamps, independent of polling frequency."""
    stamps = sorted(set(times))
    if len(stamps) < 2:
        return None
    return median(b - a for a, b in zip(stamps, stamps[1:]))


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
        national = {}
        groups = defaultdict(dict)
        stamps = defaultdict(set)
        heats = {}
        buckets = defaultdict(dict)
        # The dashboard can have a more recent broad chart than the topic sampler.
        # Combine by chart and timestamp without counting a shared snapshot twice.
        rows = conn.execute("""SELECT board,title,rank,heat,url,ts FROM board_snapshots
            WHERE platform=?1 AND ts BETWEEN ?2 AND ?3 AND rank>0
            UNION ALL
            SELECT s.board, json_extract(i.value,'$.title'), json_extract(i.value,'$.rank'),
                   json_extract(i.value,'$.heat'), json_extract(i.value,'$.url'), s.ts
            FROM section_samples s, json_each(s.items) i
            WHERE s.platform=?1 AND s.ts BETWEEN ?2 AND ?3 AND s.board NOT LIKE '分区榜·%'
            AND NOT EXISTS (SELECT 1 FROM board_snapshots b WHERE
                (b.platform,b.board,b.ts)=(s.platform,s.board,s.ts))
            ORDER BY ts,rank,title""", (platform, start, end))
        for row in rows:
            name, ts, title = row["board"], row["ts"], row["title"]
            if platform == "B站" and name == NATIONAL and not width:
                national.setdefault(ts, {})[link(platform, title, row["url"])] = row["rank"]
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
            if is_feed(platform, name):
                entry.setdefault("_positions", []).append(rank)
            entry["samples"] += 1
            entry["first_place_samples"] += int(rank == 1 and position_kind(platform, name) == "rank")
        for name, times in sorted(stamps.items()):
            latest = max(times)
            entries = sorted(groups[name].values(), key=lambda r: (r["best_rank"], -r["best_at"], r["title"]))
            for entry in entries:
                entry["latest_rank"] = entry["last_rank"] if entry["last_seen"] == latest else None
                if positions := entry.pop("_positions", None):
                    entry.update(median_position=median(positions), appearance_ratio=round(len(positions)/len(times), 4))
            best = entries[0]["best_rank"] if entries else None
            stale = end - latest > 3 * HOUR
            current = min((e for e in entries if e["latest_rank"] is not None),
                          key=lambda e: e["latest_rank"], default=None)
            report = {**policy(platform, name), "platform": platform, "max_heat": heats.get(name), "board": name, "snapshot_count": len(times), "latest_ts": latest,
                      "position_kind": position_kind(platform, name),
                      "median_snapshot_seconds": snapshot_interval(times),
                      "stale": stale, "best_rank": best,
                      "current_leader": {"rank": current["latest_rank"], "title": current["title"],
                                         "url": current["url"], "ts": latest} if current and not stale else None,
                      "peak_leader": {"rank": best, "title": entries[0]["title"], "url": entries[0]["url"],
                                      "ts": entries[0]["best_at"]} if entries else None,
                      "best_count": sum(e["best_rank"] == best for e in entries),
                      "first_place_count": sum(e["first_place_samples"] > 0 for e in entries),
                      "matched_count": len(entries), "latest_count": sum(e["latest_rank"] is not None for e in entries),
                      "items": entries[offset:offset+limit], "has_more": offset+limit < len(entries)}
            if is_feed(platform, name) and (leader := report["current_leader"]):
                leader.update(appearance_ratio=current["appearance_ratio"], median_position=current["median_position"])
                if latest in national and "/video/" in leader["url"]:
                    leader["national_position"] = national[latest].get(leader["url"])
            if width:
                report["points"] = [{"ts": ts, **point} for ts, point in buckets[name].items()]
            boards.append(report)
    return {"topic_id": topic["id"], "start": start, "end": end, "offset": offset, "boards": boards,
            "collection": collection_health(conn, topic["id"], selected, end) if not width and not board else {},
            "feed_comparison": paired_feeds(conn, start, end) if "B站" in selected and not board and not width else None,
            "unobserved_platforms": [p for p in selected if not any(b["platform"] == p for b in boards)],
            "matched_boards": sum(bool(b["matched_count"]) for b in boards),
            "first_place_count": sum(b["first_place_count"] for b in boards),
            "method": "B站综合热门分登录请求与访客请求，旧热门榜未记录身份。列表位置不计入榜单排名。"
                      "榜内按B站视频链接或标题去重，跨榜分别计数。best_at 为最近一次达到最佳名次的采样。"
                      "current_leader 取最近3小时内最后一份榜单的最高匹配名次，peak_leader 取所选时段最高名次。"
                      "两者可为不同作品。合并话题和热榜页的综合类快照。空值表示未观测到，部分来源只提供榜单前段。"}
