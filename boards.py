"""Rank movement from timestamped public copies of the three platforms' hot lists."""
import re
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlsplit

from sources import request, timestamp

ARCHIVE = "https://solarhell.github.io/hot-search-crawler/latest.json"
PLATFORMS = {"weibo": "微博", "douyin": "抖音", "xiaohongshu": "小红书"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS boards(platform TEXT,t INTEGER,PRIMARY KEY(platform,t));
CREATE TABLE IF NOT EXISTS board_items(platform TEXT,t INTEGER,title TEXT,rank INTEGER,url TEXT,
 PRIMARY KEY(platform,t,title));
"""


def is_ai(title, keywords):
    text = title.casefold()
    for word in keywords:
        word = word.casefold()
        if not word:
            continue
        if word.isascii():
            if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", text):
                return True
        elif word in text:
            return True
    return False


def ingest(db, doc, keywords, now):
    health = []
    ok = False
    for board in doc["boards"]:
        name = PLATFORMS.get(board["platform"])
        if not name:
            continue
        if not board.get("ok") or not board.get("items"):
            health.append(f"{name}榜无可用快照")
            continue
        t = timestamp(board["fetched_at"])
        if not -300 <= now-t <= 3*3600:
            health.append(f"{name}榜快照过期")
            continue
        entries = [r for r in board["items"] if is_ai(r["title"], keywords)
                   and urlsplit(r.get("url") or "").scheme in ("https","http")]
        db.execute("INSERT OR IGNORE INTO boards VALUES(?,?)", (name,t))
        db.executemany("INSERT OR REPLACE INTO board_items VALUES(?,?,?,?,?)",
                       [(name,t,r["title"],r["rank"],r["url"]) for r in entries])
        health.append(f"{name}热榜命中 {len(entries)}/{len(board['items'])}")
        ok = True
    return ok, health


def collect_boards(db, c, now):
    try:
        doc = request(ARCHIVE)
        with db:
            result = ingest(db, doc, c["board_keywords"], now)
            for table in ("board_items", "boards"):
                db.execute(f"DELETE FROM {table} WHERE t<?", (now-30*86400,))
        return result
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return False, [f"三平台榜单读取失败（{type(exc).__name__}）"]


def latest_items(db, now):
    return db.execute("""SELECT i.platform,i.t,i.title,i.rank,i.url FROM board_items i
        JOIN (SELECT platform,MAX(t) t FROM boards WHERE t BETWEEN ? AND ? GROUP BY platform) b
        ON i.platform=b.platform AND i.t=b.t ORDER BY i.rank,i.platform,i.title""",
                      (now-3*3600, now+300))


def board_lines(db, now, limit, zone=None):
    # Include overnight spikes even if they have left the latest board.
    snapshots = defaultdict(list)
    for platform, t in db.execute("SELECT platform,t FROM boards WHERE t>=? ORDER BY t", (now-27*3600,)):
        snapshots[platform].append(t)
    topics = defaultdict(dict)
    for platform,t,title,pos,url in db.execute("SELECT * FROM board_items WHERE t>=?", (now-27*3600,)):
        topics[platform,title][t] = (pos,url)
    signals = []
    for (platform,title), history in topics.items():
        times = snapshots[platform]
        for i,t in enumerate(times):
            if t not in history or t < now-86400:
                continue
            pos,url = history[t]
            prior = times[i-1] if i else None
            comparable = prior and 900 <= t-prior <= 3*3600
            rate = None
            if comparable and prior in history:
                old = history[prior][0]
                rate = (old-pos)*3600/(t-prior)
                note = f"第 {old} → {pos} 名，{rate:+.1f} 位/小时"
            elif comparable:
                note = f"新进本次榜单样本，第 {pos} 名"
            else:
                note = f"第 {pos} 名，待可比快照"
            signals.append((rate or 0, -pos, t, platform, title, note, url))
    used, lines = set(), []
    for _,_,t,p,title,note,url in sorted(signals, reverse=True):
        if (p,title) in used:
            continue
        used.add((p,title))
        lines.append(f"- {p} [{title}](<{url}>) · {note} · {datetime.fromtimestamp(t,zone):%m-%d %H:%M}")
        if len(lines) >= limit:
            break
    return lines or ["过去 24 小时没有命中的热榜词条。数据源状态见样本栏。"]
