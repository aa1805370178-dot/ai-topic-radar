"""Source identities are part of each observation. Never infer a national rank from a feed."""
import json
from math import fsum

from .db import HOUR

NATIONAL = "综合排行榜"
ACCOUNT = "综合热门·登录请求"
GUEST = "综合热门·访客"
LEGACY = "热门榜"
FEEDS = (ACCOUNT, GUEST, LEGACY)
TERM_BOARDS = {
    "微博": ("主榜", "热搜榜（60s 镜像）", "公开热榜"),
    "抖音": ("热点榜", "实时热点榜", "公开热榜"),
    "小红书": ("热点榜", "公开热榜"),
}
MIRRORS = ("热搜榜（60s 镜像）", "公开热榜")
LABELS = {"external": "手动导入", "rank": "平台榜单", "partition": "分区榜", "mirror": "公开镜像", "account": "登录请求",
          "guest": "访客请求", "legacy": "历史列表", "other": "独立来源"}


def kind(platform, board):
    if board == "外部热榜":
        return "external"
    if platform == "B站":
        if board.startswith("分区榜·") or board == "分榜":
            return "partition"
        return {ACCOUNT: "account", GUEST: "guest", LEGACY: "legacy", NATIONAL: "rank",
                "主榜": "rank", "公开热榜": "rank"}.get(board, "other")
    if board not in TERM_BOARDS.get(platform, ()):
        return "other"
    return "mirror" if board in MIRRORS else "rank"


def is_feed(platform, board):
    return platform == "B站" and board in FEEDS


def eligible(platform, board):
    return kind(platform, board) in ("rank", "partition", "mirror", "external")


def policy(platform, board):
    role = kind(platform, board)
    return {"source_kind": role, "source_label": LABELS[role], "rank_eligible": eligible(platform, board)}


def ranked_video(item):
    """Filter provenance before differencing. A shared BV retains only its chart memberships."""
    sources = [b for b in item.get("sources", [item.get("source", "")]) if b == NATIONAL or b.startswith("分区榜·")]
    if sources:
        return item | {"sources": sources, "source": sources[0]}


def overlap(left, right, p=.9):
    """Extrapolated rank-biased overlap (Webber et al., eq. 32 for equal-length, untied lists)."""
    a, b = list(dict.fromkeys(left)), list(dict.fromkeys(right))
    depth = min(len(a), len(b))
    if not depth:
        return None
    x, y, fractions = set(), set(), []
    for i, (first, second) in enumerate(zip(a, b), 1):
        x.add(first)
        y.add(second)
        fractions.append(len(x & y) / i)
    score = (1-p)*fsum(p**i*v for i, v in enumerate(fractions)) + p**depth*fractions[-1]
    return {"depth": depth, "sizes": [len(a), len(b)], "shared": len(x & y),
            "top10_overlap": fractions[9] if depth >= 10 else None,
            "same_position": sum(i == j for i, j in zip(a, b)), "rbo_ext": round(score, 5), "p": p}


def paired_feeds(conn, since, end):
    """Compare only simultaneous, unfiltered list samples. No cross-time substitutions."""
    pairs = {}
    for ts, board, raw in conn.execute("""SELECT ts,board,items FROM section_samples WHERE platform='B站'
            AND board IN (?,?) AND ts BETWEEN ? AND ? ORDER BY ts DESC""", (ACCOUNT, GUEST, since, end)):
        keys = [r["url"].split("/video/")[1].split("?")[0].strip("/")
                for r in sorted(json.loads(raw), key=lambda r: r["rank"]) if "/video/" in r["url"]]
        pairs.setdefault(ts, {})[board] = keys
    scores = [(ts, overlap(lists[ACCOUNT], lists[GUEST])) for ts, lists in pairs.items()
              if lists.get(ACCOUNT) and lists.get(GUEST)]
    if not scores:
        return None
    ts, score = scores[0]
    return score | {"ts": ts, "stale": end-ts > 3*HOUR, "pairs": len(scores), "mean_rbo": round(fsum(r["rbo_ext"] for _, r in scores)/len(scores), 5)}


def collection_health(conn, topic_id, platforms, end):
    """Expose bounded status codes, never raw collector messages or credentials."""
    result = {}
    for platform in platforms:
        stages = result[platform] = {}
        for stage in ("board", "discover", "resample"):
            row = conn.execute("""SELECT finished_at,ok,adapter,message FROM collector_runs
                WHERE topic_id=? AND platform=? AND stage=? AND finished_at<=? AND adapter!='queue'
                ORDER BY id DESC LIMIT 1""", (topic_id, platform, stage, end)).fetchone()
            if not row:
                continue
            ts, ok, channel, message = row
            notes = []
            for marker, text in (("HTTP 403", "直连返回 403"), ("HTTP 302", "请求重定向 302"),
                                 ("验证挑战", "需要验证"), ("登录已失效", "网页登录已失效"),
                                 ("无可用快照", "无可用快照"), ("本地数据库写入失败", "本地数据库写入失败"),
                                 ("平台采集异常", "平台采集异常"), ("来源连接失败", "来源连接失败")):
                if marker in (message or ""):
                    notes.append(text)
            notes.extend(label for label in ("全站榜缺失", "访客列表缺失", "登录请求列表缺失")
                         if label in (message or ""))
            stages[stage] = {"ts": ts, "ok": bool(ok), "channel": channel, "notes": notes}
    return result
