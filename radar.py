"""AI topic monitor. All paths are relative to this tool, independent of the video project."""
import argparse
from getpass import getpass
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import boards
from ranking import HOUR, Index, Work, group_works, increments, rank
from sources import bilibili, bilibili_search, request, social

ROOT = Path(__file__).resolve().parent
SEARCH_PLATFORMS = ("B站", "微博", "抖音", "小红书")
SCHEMA = """
CREATE TABLE IF NOT EXISTS works(platform TEXT,id TEXT,author TEXT,title TEXT,url TEXT,
 published INTEGER,origin TEXT,first INTEGER,last INTEGER,PRIMARY KEY(platform,id));
CREATE TABLE IF NOT EXISTS samples(platform TEXT,id TEXT,t INTEGER,n INTEGER,PRIMARY KEY(platform,id,t));
CREATE INDEX IF NOT EXISTS sample_time ON samples(t);
CREATE TABLE IF NOT EXISTS runs(t INTEGER PRIMARY KEY,health TEXT);
CREATE TABLE IF NOT EXISTS signals(t INTEGER,title TEXT,body TEXT,score REAL,urls TEXT);
CREATE TABLE IF NOT EXISTS sent(day TEXT,channel TEXT,PRIMARY KEY(day,channel));
CREATE TABLE IF NOT EXISTS clock_state(name TEXT PRIMARY KEY, t INTEGER NOT NULL);
"""


def config(overrides=None):
    c = json.loads((ROOT/"config.json").read_text(encoding="utf-8-sig"))
    local = ROOT/"config.local.json"
    if local.exists():
        c.update(json.loads(local.read_text(encoding="utf-8-sig")))
    c.update(overrides or {})
    if "digest_time" not in c:
        c["digest_time"] = f"{c['digest_hour']:02d}:00"
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", str(c["digest_time"])):
        raise ValueError("每日推送时间使用 24 小时制 HH:MM")
    ZoneInfo(c["timezone"])
    if not 15 <= c["interval_minutes"] <= 90 or not 1 <= c["top_n"] <= 20:
        raise ValueError("采样间隔须为 15–90 分钟，条数 1–20")
    if c["phone_channel"] not in ("ntfy","微信","QQ"):
        raise ValueError("手机渠道可设为 ntfy、微信或 QQ")
    return c


def save_settings(updates):
    config(updates)
    path = ROOT/"config.local.json"
    current = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    current.update(updates)
    save_report(path, json.dumps(current, ensure_ascii=False, indent=2) + "\n")


def jobs(c, db, now, warnings):
    mobile_queries = c.get("mobile_queries")
    if mobile_queries:
        token = c.get("tikhub_token")
        if not c.get("search_requested", True):
            warnings.append("后台作品搜索已关闭，本轮仅筛公开热榜")
        elif token:
            for q in mobile_queries:
                for platform in SEARCH_PLATFORMS:
                    entries = (bilibili_search(q, token, warnings) if platform == "B站" else
                               social(platform, q, token, recent_only=c.get("recent_only", True)))
                    yield f"{platform}/{q}", entries
        else:
            warnings.append("四平台作品搜索需要 TikHub API Token，本轮仅筛公开热榜")
        return
    if c["bilibili"]:
        old = db.execute("""SELECT id FROM works WHERE platform='B站' AND first>=?
                            ORDER BY last ASC, published DESC LIMIT 40""", (now-2*86400,)).fetchall()
        yield "B站 AI 分区", bilibili([r[0] for r in old], warnings)
    if c["social_queries"] and os.getenv("RADAR_TIKHUB_TOKEN"):
        for q in c["social_queries"]:
            for p in ("微博", "小红书", "抖音"):
                yield f"{p}/{q}", social(p, q)
    else:
        warnings.append("微博博文、小红书笔记与抖音作品搜索未启用")


def collect(db, c, now, *, search=None):
    success, notes = boards.collect_boards(db, c, now)
    if search is not None:
        search["board_status"] = notes.copy()
    found = {}
    for name, entries in jobs(c, db, now, notes):
        items = {}
        error = ""
        source_notes = len(notes)
        try:
            for item in entries:
                if not item.title.strip() or not item.author:
                    continue
                key = item.platform, item.item_id
                found[key] = item
                items[key] = item
            notes.append(f"{name} {len(items)} 条")
            if items:
                success += 1
        except Exception as exc:
            # HTTP exceptions may contain a tokenized URL; keep diagnostics credential-free.
            code = getattr(exc, "code", "")
            error = f"采集失败（{type(exc).__name__} {code}），已读 {len(items)} 条"
            notes.append(f"{name} {error}")
        if search is not None:
            platform, _, query = name.partition("/")
            if query in search["queries"] and platform in SEARCH_PLATFORMS:
                warnings = notes[source_notes:-1]
                search["queries"][query]["platforms"][platform] = {
                    "status": " · ".join([error or f"{len(items)} 条作品", *warnings]),
                    "works": [{"title": safe_text(item.title), "url": item.url, "comments": item.comments}
                              for item in items.values()],
                }
    with db:
        for item in found.values():
            db.execute("""INSERT INTO works VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(platform,id) DO UPDATE SET author=excluded.author,title=excluded.title,
                url=excluded.url,published=excluded.published,origin=excluded.origin,last=excluded.last""",
                       (item.platform, item.item_id, item.author, item.title, item.url,
                        item.published, item.origin, now, now))
            if item.comments is not None:
                db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?,?)",
                           (item.platform, item.item_id, now, item.comments))
        db.execute("INSERT OR REPLACE INTO runs VALUES(?,?)", (now, " · ".join(notes)))
        if success:
            db.execute("INSERT OR REPLACE INTO clock_state VALUES('success',?)", (now,))
        for table, field in (("samples", "t"), ("works", "last"), ("runs", "t"), ("signals", "t")):
            db.execute(f"DELETE FROM {table} WHERE {field} < ?", (now-30*86400,))
    return success


def search_snapshot(db, c, now):
    queries = c["mobile_queries"]
    snapshot = {
        "time": now,
        "queries": {q: {"platforms": {p: {"status": "需要 TikHub API Token", "works": []}
                                       for p in SEARCH_PLATFORMS}, "boards": []} for q in queries},
    }
    ok = collect(db, c, now, search=snapshot)
    for platform, t, title, position, url in boards.latest_items(db, now):
        for query in queries:
            if boards.is_ai(title, [query]):
                snapshot["queries"][query]["boards"].append({
                    "platform": platform, "time": t, "title": safe_text(title), "rank": position, "url": url,
                })
    return ok, snapshot


def corpus(db, now):
    works = {}
    for row in db.execute("""SELECT platform,id,author,title,url,published,origin,last FROM works
                             WHERE last>=? AND platform IN ('B站','微博','抖音','小红书')
                             ORDER BY first,platform,id""", (now-2*86400,)):
        works[row[:2]] = Work(*row)
    for p, key, t, n in db.execute("SELECT platform,id,t,n FROM samples WHERE t>=? ORDER BY t",
                                    (now-8*HOUR,)):
        if (p, key) in works:
            works[p, key].samples.append((t, n))
    return Index(list(works.values()))


def safe_text(value):
    return " ".join(value.split()).replace("[", "［").replace("]", "］")[:160]


def links(index, r):
    lines = []
    for i in r["evidence"][:3]:
        w = index.works[i]
        line = f"  - {w.platform} [{safe_text(w.title)}](<{w.url}>)"
        if w.origin and w.origin != w.url and urlsplit(w.origin).scheme in ("http","https"):
            line += f" · [原文](<{w.origin}>)"
        lines.append(line)
    return lines


def card(index, r):
    lines = [f"- **{safe_text(r['title'])}**"]
    if r["tag"] != "新线索":
        lines.append(f"  前后两个 3 小时约新增评论 {r['raw'][0]:.0f} → {r['raw'][1]:.0f}；"
                     f"升温 {r['growth']:.2f}×，去最大作者后 {r['rest']:.2f}×；"
                     f"{r['authors']} 个活跃账号，最大账号占 {r['share']:.0%}，评分 {r['score']:.0f}/100。")
    if r["copies"]:
        lines.append(f"  另有 {r['copies']} 条同源或近似转载已折叠。")
    if r.get("baseline"):
        lines.append("  " + r["baseline"])
    return "\n".join(lines + links(index, r))


def author_baseline(db, idx, event, now):
    # Compare to other observed works by the lead account at a similar publication age.
    totals = defaultdict(float)
    for i in event["evidence"]:
        w = idx.works[i]
        totals[w.platform, w.author] += increments(w,now)[0][1]
    platform, author = max(totals, key=totals.get)
    lead = next(idx.works[i] for i in event["evidence"]
                if (idx.works[i].platform,idx.works[i].author) == (platform,author))
    bounds = (0, 24, 72, 168, 720, float("inf"))
    age = (now-lead.published)/HOUR
    if not lead.published or age < 0:
        return "作者同期历史样本不足。"
    lo,hi = next((lo,hi) for lo,hi in zip(bounds,bounds[1:]) if lo<=age<hi)
    excluded = {idx.works[i].item_id for i in event["members"] if idx.works[i].platform == platform}
    rows = db.execute("""SELECT w.id,w.published,s.t,s.n FROM works w JOIN samples s
                        ON w.platform=s.platform AND w.id=s.id WHERE w.platform=? AND w.author=?
                        AND w.published>0 AND s.t BETWEEN ? AND ? ORDER BY w.id,s.t""",
                      (platform,author,now-30*86400,now))
    historical = defaultdict(list)
    last = {}
    for key,pub,t,n in rows:
        prior = last.get(key)
        if key not in excluded and prior and lo <= (t-pub)/HOUR < hi:
            dt = t-prior[0]
            if HOUR/4 <= dt <= 100*60 and n>=prior[1]:
                historical[key].append((n-prior[1])*HOUR/dt)
        last[key] = t,n
    if len(historical) < 5:
        return f"作者同发布阶段的其他作品仅 {len(historical)} 条，粉丝效应证据不足。"
    normal = median(median(v) for v in historical.values())
    values,coverage = increments(lead,now)
    current = values[1]*HOUR/max(1,coverage[1])
    return (f"主力作品约 {current:.1f} 评论/小时，作者另 {len(historical)} 条同发布阶段作品"
            f"的中位数为 {normal:.1f} 评论/小时。")


def build_report(db, c, now, remember):
    zone = c.get("local_zone") or ZoneInfo(c["timezone"])
    index = corpus(db, now)
    groups = group_works(index, c["topic_rules"])
    ranked = rank(index, groups, now)
    day = datetime.fromtimestamp(now,zone).strftime("%Y-%m-%d %H:%M")
    queries = c.get("mobile_queries")
    lines = [f"# {'关键词聚合' if queries else 'AI 热点选题'} · {day}", ""]
    if queries:
        lines += [f"关注词：{'、'.join(queries)}", "", "## 最近搜到的作品", ""]
        for platform in ("B站", "微博", "抖音", "小红书"):
            rows = db.execute("""SELECT title,url FROM works WHERE platform=? AND last>=?
                                 ORDER BY last DESC,published DESC,id LIMIT ?""",
                              (platform, now-2*86400, c["top_n"])).fetchall()
            lines.extend(f"- {platform} [{safe_text(title)}](<{url}>)" for title, url in rows)
        if lines[-1] == "":
            lines.append("暂无作品，见下方样本状态。")
        lines.append("")
    if remember:
        with db:
            for r in ranked:
                if r["tag"] == "多作者升温":
                    urls = [index.works[i].url for i in r["evidence"]]
                    db.execute("INSERT INTO signals VALUES(?,?,?,?,?)",
                               (now, r["title"], card(index,r), r["score"], json.dumps(urls)))
    seen_urls, seen_titles = set(), set()
    for tag in ("多作者升温", "单作者集中", "观察中", "新线索"):
        choices = [r for r in ranked if r["tag"] == tag][:c["top_n"]]
        lines += [f"## {tag}", ""]
        if not choices:
            lines += ["本轮没有达到条件的事件。", ""]
        for r in choices:
            if tag == "单作者集中":
                r["baseline"] = author_baseline(db,index,r,now)
            lines += [card(index,r), ""]
            seen_titles.add(r["title"])
            seen_urls.update(index.works[i].url for i in r["evidence"])
    previous = db.execute("""SELECT t,title,body,urls FROM signals WHERE t BETWEEN ? AND ?
                             ORDER BY score DESC,t DESC""", (now-86400, now-1))
    peaks = []
    for t, title, body, urls in previous:
        keys = set(json.loads(urls))
        if title not in seen_titles and not seen_urls.intersection(keys):
            peaks.append(f"观测于 {datetime.fromtimestamp(t,zone):%m-%d %H:%M}\n\n{body}")
            seen_titles.add(title)
            seen_urls.update(keys)
            if len(peaks) >= c["top_n"]:
                break
    if peaks:
        lines += ["## 过去 24 小时曾升温", "", *peaks, ""]
    lines += ["## 热搜榜位变化", "", *boards.board_lines(db, now, c["top_n"], zone), ""]
    health = db.execute("SELECT t,health FROM runs ORDER BY t DESC LIMIT 1").fetchone()
    observed = sum(bool(w.samples) for w in index.works)
    lines += ["## 样本", "", f"近 48 小时见到 {len(index.works)} 条作品，"
              f"其中 {observed} 条在近 8 小时有评论快照。"]
    if health:
        lines.append(f"最近一轮 {datetime.fromtimestamp(health[0],zone):%m-%d %H:%M} · {health[1]}")
    return "\n".join(lines) + "\n"


def save_report(path, report):
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(report)
    tmp.replace(path)


def ntfy_body(report):
    sections = report.split("\n## ")
    order = ("多作者升温", "过去 24 小时曾升温", "热搜榜位变化", "单作者集中", "新线索", "观察中", "样本")
    parts = []
    for name in order:
        section = next((s.split("\n",1)[1].strip() for s in sections[1:] if s.startswith(name+"\n")), "")
        if not section or section.startswith(("本轮没有","过去 24 小时没有")):
            continue
        if name == "样本":
            parts.append(section.splitlines()[0])
            continue
        # Keep whole cards, including their source link, within ntfy's 4 KiB body.
        entries = re.split(r"\n(?=- \*\*|- (?:微博|抖音|小红书) )",section)
        kept = []
        for entry in entries[:3]:
            candidate = "\n".join([*parts, name, *kept, entry])
            if len(candidate.encode()) <= 3450:
                kept.append(entry.strip())
        if kept:
            parts.extend([name,*kept,""])
    if len(parts) <= 1:
        parts.insert(0,"今天还没有达到升温阈值的选题。")
    return "\n".join(parts).strip()


def topic(data, create=False):
    if os.getenv("RADAR_NTFY_TOPIC"):
        return os.environ["RADAR_NTFY_TOPIC"]
    path = data/"ntfy-topic.txt"
    if create and not path.exists():
        with path.open("x", encoding="utf-8") as f:
            f.write("ai-radar-" + secrets.token_hex(20))
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def qq_body(report):
    lines = ["AI 热点选题"]
    seen = set()
    for section in report.split("\n## ")[1:]:
        name, _, content = section.partition("\n")
        titles = []
        for line in content.splitlines():
            match = re.match(r"^- \*\*(.+)\*\*$|^- (?:微博|抖音|小红书) \[(.+?)\]\(<", line)
            if not match:
                continue
            title = match.group(1) or match.group(2)
            # The public Qmsg service excludes URLs, IP addresses and number strings.
            if title in seen or re.search(r"(?i)://|www\.|\b[\w-]+\.[a-z]{2,}\b|\d{2,}|(?:\d{1,3}\.){3}\d{1,3}", title):
                continue
            title_line = "· " + title[:140]
            candidate = "\n".join([*lines, name, *titles, title_line])
            if len(candidate.encode("utf-16-le")) // 2 > 1780:
                break
            seen.add(title)
            titles.append(title_line)
            if len(titles) == 3:
                break
        if titles:
            lines.extend([name, *titles])
    lines.append("完整选题与来源见本地日报。")
    return "\n".join(lines)


def deliver(db, report, day, channel, ntfy_topic=None, *, settings=None):
    settings = settings or {}
    dest = {"QQ": os.getenv("RADAR_QMSG_KEY") or settings.get("qmsg_key"),
            "微信": os.getenv("RADAR_PUSHPLUS_TOKEN"),
            "ntfy": ntfy_topic or os.getenv("RADAR_NTFY_TOPIC")}[channel]
    if not dest:
        print(f"{channel} 缺少推送配置", file=sys.stderr)
        return
    name = channel
    # Serialize the local check and send. A crash after remote acceptance can still duplicate.
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("SELECT 1 FROM sent WHERE day=?", (day,)).fetchone():
            db.commit()
            return
        title = f"AI 热点选题 {day}"
        if name == "微信":
            result = request("https://www.pushplus.plus/send", body=dict(token=dest, title=title,
                             content=report, template="markdown", channel="wechat"))
            if result.get("code") != 200:
                raise ValueError(f"PushPlus {result.get('code')}")
        elif name == "QQ":
            payload = {"msg": qq_body(report)}
            group = os.getenv("RADAR_QMSG_GROUP") or settings.get("qmsg_group")
            if group:
                payload["group"] = str(group)
            result = request("https://qmsg.zendee.cn/v3/jsend/" + quote(dest, safe=""), body=payload)
            if result.get("success") is not True or not result.get("data"):
                raise ValueError("Qmsg 未确认受理")
        else:
            host = os.getenv("RADAR_NTFY_SERVER", "https://ntfy.sh").rstrip("/")
            if urlsplit(host).scheme != "https":
                raise ValueError("ntfy 服务器需要 HTTPS")
            result = request(host, token=os.getenv("RADAR_NTFY_TOKEN"),
                             body=dict(topic=dest, title=title, message=ntfy_body(report), markdown=True))
            if not result.get("id"):
                raise ValueError("ntfy 未确认接收")
        db.execute("INSERT INTO sent VALUES(?,?)", (day, name))
        db.commit()
        print(f"{name} 已受理 {day} 简报")
    except Exception as exc:
        db.rollback()
        print(f"{name} 未确认受理（{type(exc).__name__}），下轮重试", file=sys.stderr)


def claim_window(db, name, now, seconds):
    # Reserve the slot before network I/O so overlapping scheduler launches skip it.
    with db:
        changed = db.execute("""INSERT INTO clock_state VALUES(?,?) ON CONFLICT(name)
            DO UPDATE SET t=excluded.t WHERE clock_state.t < ? OR clock_state.t > ?""",
                             (name, now, now - now % seconds, now))
    return changed.rowcount == 1


def due_digest(db, data, c, now, *, delivery_db=None):
    delivery_db = db if delivery_db is None else delivery_db
    local = datetime.fromtimestamp(now, c.get("local_zone") or ZoneInfo(c["timezone"]))
    if local.strftime("%H:%M") < c["digest_time"]:
        return
    day = local.date().isoformat()
    already_sent = delivery_db.execute("SELECT 1 FROM sent WHERE day=?", (day,)).fetchone()
    if already_sent and delivery_db is db:
        return
    daily = data/"日报"/f"{day}.md"
    local_only = c["phone_channel"] == "本地"
    if local_only and daily.exists():
        return
    if not daily.exists():
        fresh = db.execute("SELECT t FROM clock_state WHERE name='success'").fetchone()
        if not fresh or not 0 <= now-fresh[0] <= (c["interval_minutes"]+15)*60:
            return
    if not claim_window(db, "push_attempt", now, 300):
        return
    if not daily.exists():
        daily.parent.mkdir(exist_ok=True)
        save_report(daily, build_report(db, c, now, False))
    if not local_only and not already_sent:
        deliver(delivery_db, daily.read_text(encoding="utf-8"), day, c["phone_channel"], topic(data), settings=c)


def scheduled_step(db, data, c, now, *, force_sample=False, delivery_db=None):
    due_digest(db, data, c, now, delivery_db=delivery_db)
    if not force_sample and not claim_window(db, "sample_attempt", now, c["interval_minutes"] * 60):
        return
    ok = collect(db, c, now)
    path = data/"最新简报.md"
    save_report(path, build_report(db, c, now, True))
    print(path, flush=True)
    if ok:
        due_digest(db, data, c, int(time.time()), delivery_db=delivery_db)
    return ok


def main():
    parser = argparse.ArgumentParser(description="AI 热点选题与讨论增速")
    parser.add_argument("action", choices=["once","tick","pulse","watch","report","find","subscribe","set-time","setup-qq"])
    parser.add_argument("query", nargs="?")
    parser.add_argument("--data", type=Path, default=ROOT/"data")
    parser.add_argument("--timezone", help="set-time 的 IANA 时区，例如 Asia/Shanghai")
    parser.add_argument("--group", help="setup-qq 的已绑定 QQ 群号，默认发私聊")
    args = parser.parse_args()
    if args.action == "set-time":
        updates = {"digest_time": args.query or ""}
        if args.timezone:
            updates["timezone"] = args.timezone
        try:
            save_settings(updates)
        except (KeyError, ValueError) as exc:
            parser.error(str(exc))
        print(f"每日推送 {args.query}（{config()['timezone']}）")
        return
    if args.action == "setup-qq":
        if args.group and not re.fullmatch(r"[0-9]+", args.group):
            parser.error("群号只能包含数字")
        key = os.getenv("RADAR_QMSG_KEY") or getpass("Qmsg API Key（输入隐藏）：").strip()
        if not key:
            parser.error("需要 Qmsg API Key")
        updates = {"phone_channel": "QQ", "qmsg_group": args.group or ""}
        if not os.getenv("RADAR_QMSG_KEY"):
            updates["qmsg_key"] = key
        save_settings(updates)
        print("已启用 QQ 推送")
        return
    if args.action == "find" and not args.query:
        parser.error("find 需要检索词")
    args.data.mkdir(parents=True, exist_ok=True)
    if args.action == "subscribe":
        print(os.getenv("RADAR_NTFY_SERVER","https://ntfy.sh").rstrip("/") + "/" + topic(args.data,create=True))
        return
    if sys.stdout is None:
        sys.stdout = sys.stderr = (args.data/"最近运行.log").open("a", encoding="utf-8", buffering=1)
    db = sqlite3.connect(args.data/"radar.sqlite", timeout=60)
    db.executescript(SCHEMA + boards.SCHEMA)
    while True:
        now = int(time.time())
        c = config()
        if args.action in ("pulse", "tick", "watch"):
            ok = scheduled_step(db, args.data, c, now, force_sample=args.action == "tick")
            if args.action == "watch":
                time.sleep(60 - time.time() % 60)
                continue
            if ok is False or ok == 0:
                raise SystemExit("本轮没有取得数据，请查看简报的样本栏")
            return
        if args.action == "find":
            idx = corpus(db, now)
            matches = idx.search(args.query)
            groups = group_works(idx,c["topic_rules"])
            memberships = {i: g for g in range(len(groups)) for family in groups[g]["families"] for i in family}
            returned = set()
            for i in matches:
                event = memberships[i]
                if event not in returned:
                    w = idx.works[i]
                    print(w.platform, safe_text(w.title), w.url)
                    returned.add(event)
                if len(returned) >= 20:
                    break
            board_matches = db.execute("""SELECT platform,title,url,MIN(rank) FROM board_items
                WHERE t>=? AND instr(lower(title),lower(?))>0 GROUP BY platform,title,url ORDER BY MIN(rank) LIMIT 10""",
                                       (now-2*86400,args.query)).fetchall()
            for p,title,url,pos in board_matches:
                print(f"{p}榜（近 48 小时最高第 {pos} 名）",safe_text(title),url)
            if not matches and not board_matches:
                print("近 48 小时没有匹配作品或热搜")
            return
        sampled = args.action != "report"
        ok = collect(db, c, now) if sampled else True
        report = build_report(db, c, now, sampled)
        path = args.data/"最新简报.md"
        save_report(path, report)
        print(path, flush=True)
        if not ok:
            raise SystemExit("本轮没有取得数据，请查看简报的样本栏")
        return


if __name__ == "__main__":
    main()
