"""Calendar-day collection and local reports for Android."""
import json
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import radar
import sources
from daily_sources import (
    RULES,
    add_public_board_topics,
    bili_items,
    canonical,
    douyin_items,
    public_works,
    read_public_boards,
    status,
    weibo_items,
    xiaohongshu_items,
)
from ranking import Index, Work, group_works

SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_observations(day TEXT,platform TEXT,id TEXT,comments INTEGER,
 PRIMARY KEY(day,platform,id));
CREATE TABLE IF NOT EXISTS daily_collections(day TEXT PRIMARY KEY,has_data INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS daily_work_metrics(day TEXT,platform TEXT,id TEXT,views INTEGER,likes INTEGER,published INTEGER,
 PRIMARY KEY(day,platform,id));
CREATE TABLE IF NOT EXISTS daily_topics(day TEXT,platform TEXT,board TEXT,title TEXT,rank INTEGER,heat INTEGER,source_time TEXT,
 PRIMARY KEY(day,platform,board,title));
"""


def growth(current, previous):
    return current - previous if current is not None and previous is not None and current >= previous else None


def gather(db, options, day, now):
    queries = options["keywords"].splitlines()
    snapshot = {"date": day, "time": now, "keywords": queries, "sources": {}, "works": [], "summaries": [], "topics": []}
    yesterday = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    archive_boards = None
    archive_error = None
    board_keywords = queries or None
    for platform in RULES:
        source = options["sources"].get(platform, {})
        if not source.get("enabled"):
            continue
        notes, links, items = [], [], {}
        board_results = []
        for link in dict.fromkeys(source.get("links", "").split()):
            try:
                canonical(platform, link)
                links.append(link)
            except ValueError:
                notes.append(f"{platform}有一条链接格式不支持")
        links = links[:5]
        if platform == "B站":
            previous = [row[0] for row in db.execute(
                """SELECT o.id FROM daily_observations o LEFT JOIN daily_work_metrics m USING(day,platform,id)
                WHERE o.day=? AND o.platform='B站' ORDER BY m.published DESC,o.comments DESC,o.id LIMIT 10""", (yesterday,))]
            entries = bili_items(queries, links, previous, notes)
        elif platform == "微博":
            previous = [f"https://m.weibo.cn/detail/{row[0]}" for row in db.execute(
                "SELECT id FROM daily_observations WHERE day=? AND platform='微博' ORDER BY comments DESC,id LIMIT 5",
                (yesterday,))]
            entries = weibo_items(
                queries,
                list(dict.fromkeys(links + previous)),
                source,
                notes,
                snapshot["summaries"],
                snapshot["topics"],
                board_results=board_results,
            )
        elif platform == "抖音":
            entries = douyin_items(
                queries, source, notes, snapshot["topics"], board_results=board_results,
            )
        else:
            entries = xiaohongshu_items(queries, notes)
        def read_entries(feed):
            try:
                for item in feed:
                    items.setdefault(item.item_id, item)
            except (ValueError, TypeError, OSError, KeyError, AttributeError) as exc:
                notes.append(f"{platform}采集失败（{status(exc)}）")

        read_entries(entries)
        if platform in ("小红书", "抖音"):
            template = ("https://www.xiaohongshu.com/explore/{}" if platform == "小红书"
                        else "https://www.douyin.com/video/{}")
            follow = list(links)
            for (key,) in db.execute("""SELECT o.id FROM daily_observations o
                                     LEFT JOIN daily_work_metrics m USING(day,platform,id)
                                     WHERE o.day=? AND o.platform=? ORDER BY m.published DESC,o.comments DESC,o.id LIMIT 5""",
                                    (yesterday, platform)):
                if key not in items and (platform == "小红书" or key.isascii() and key.isdigit()):
                    follow.append(template.format(key))
            read_entries(public_works(platform, [link for link in dict.fromkeys(follow)
                                                 if canonical(platform, link)[0] not in items], notes))
        needs_public_board = (
            platform in ("微博", "抖音") and not (board_results and all(board_results))
        ) or (platform == "小红书" and not items)
        if needs_public_board:
            if archive_boards is None and archive_error is None:
                try:
                    archive_boards = read_public_boards()
                except (ValueError, OSError, TypeError) as exc:
                    archive_error = status(exc)

            if archive_error is not None:
                notes.append(f"{platform}公开热榜读取失败（{archive_error}）")
            else:
                if board_keywords is None:
                    board_keywords = radar.config()["board_keywords"]
                add_public_board_topics(
                    archive_boards, platform, board_keywords, now, notes, snapshot["topics"],
                )
        snapshot["sources"][platform] = {"count": len(items), "notes": notes}
        for item in items.values():
            old = db.execute("""SELECT o.comments,m.views,m.likes FROM daily_observations o
                             LEFT JOIN daily_work_metrics m USING(day,platform,id) WHERE o.day=? AND o.platform=? AND o.id=?""",
                             (yesterday, platform, item.item_id)).fetchone()
            previous_comments, previous_views, previous_likes = old or (None, None, None)
            age = now - item.published if item.published else None
            recent = age is not None and 0 <= age <= 86400
            snapshot["works"].append({"platform": platform, "id": item.item_id, "author": item.author,
                                      "title": radar.safe_text(item.title), "url": item.url,
                                      "published": item.published or None, "origin": item.origin or None,
                                      "recent": recent, "discovery": item.discovery,
                                      "since_publish_comments_hour": (round(item.comments * 3600 / age, 1)
                                          if recent and age >= 900 and item.comments is not None else None),
                                      "comments": item.comments, "previous_comments": previous_comments,
                                      "comment_change": growth(item.comments, previous_comments),
                                      "views": item.views, "view_change": growth(item.views, previous_views),
                                      "likes": item.likes, "like_change": growth(item.likes, previous_likes)})

    snapshot["works"].sort(key=lambda w: (not (w["comment_change"] or 0) > 0, -(w["comment_change"] or 0),
                           not w["recent"], -(w["since_publish_comments_hour"] or 0),
                           -(w["view_change"] or 0), -(w["published"] or 0)))
    index = Index([Work(w["platform"], w["id"], w["author"], w["title"], w["url"], w["published"] or 0,
                        w["origin"] or "", now) for w in snapshot["works"]])
    snapshot["events"] = []
    changes = [w["comment_change"] if w["comment_change"] is not None else -1 for w in snapshot["works"]]
    for group in group_works(index, {}):
        family_ids = group["families"]
        recent = sum(any(snapshot["works"][i]["recent"] for i in family) for family in family_ids)
        # Pick a single observable discussion per near-duplicate group.
        representative = [max(family, key=changes.__getitem__) for family in family_ids]
        growth_by_author = {}
        total_growth = comparable_works = 0
        for i in representative:
            work = snapshot["works"][i]
            delta = work["comment_change"]
            if delta is None:
                continue
            comparable_works += 1
            total_growth += delta
            if work["author"]:
                author = work["platform"], work["author"]
                growth_by_author[author] = growth_by_author.get(author, 0) + delta
        rep = snapshot["works"][family_ids[0][0]]
        snapshot["events"].append({"title": rep["title"], "evidence_groups": family_ids, "recent_works": recent,
                                   "comment_growth": total_growth, "comparable_works": comparable_works,
                                   "top_author_growth": max(growth_by_author.values(), default=None)})
    snapshot["events"].sort(key=lambda e: (e["comment_growth"], e["recent_works"]), reverse=True)
    for topic in snapshot["topics"]:
        prior = db.execute("SELECT rank,heat,source_time FROM daily_topics WHERE day=? AND platform=? AND board=? AND title=?",
                           (yesterday, topic["platform"], topic["board"], topic["title"])).fetchone()
        comparable = prior and not (topic["time"] and topic["time"] == prior[2])
        topic["rank_change"] = prior[0] - topic["rank"] if comparable else None
        topic["heat_change"] = (topic["heat"] - prior[1] if comparable and topic["heat"] is not None
                                and prior[1] is not None else None)
    snapshot["topics"].sort(key=lambda t: (-(t["rank_change"] or 0), t["rank"], t["platform"], t["board"]))
    return snapshot


def report(snapshot):
    lines = [f"# 每日采集 · {snapshot['date']}", "", "## 事件与原帖", ""]
    for event in snapshot["events"]:
        lines.append(f"- **{event['title']}**")
        signal = f"  近 24 小时新发 {event['recent_works']} 组" if event["recent_works"] else "  "
        if event["comparable_works"]:
            signal = signal.rstrip() + f" · 已观测新增 {event['comment_growth']} 条评论"
            if event["top_author_growth"] is not None:
                signal += f" · 已识别作者中最高贡献 {event['top_author_growth']} 条"
        if signal.strip():
            lines.append("  " + signal.strip(" ·"))
        for family in event["evidence_groups"]:
            for position, i in enumerate(family):
                item = snapshot["works"][i]
                change = item["comment_change"]
                detail = "暂未取得评论数" if item["comments"] is None else f"评论 {item['comments']} 条"
                if change is not None:
                    detail += f"，较昨日 +{change}"
                if item["view_change"] is not None:
                    detail += f"，播放较昨日 +{item['view_change']}"
                if item["recent"]:
                    detail += "，24 小时内发布"
                if item["since_publish_comments_hour"] is not None:
                    detail += f"，发布后平均 {item['since_publish_comments_hour']:.1f} 条评论/小时"
                if item["discovery"]:
                    detail += f" · {item['discovery']}"
                if position:
                    detail += "，疑似同源"
                link = " · " + item["url"] if item["url"] else ""
                lines.append(f"  - {item['platform']} · {detail}{link}")
    if not snapshot["events"]:
        lines.append("本轮暂无作品。")
    if snapshot["topics"]:
        lines += ["", "## 热榜与上升词", ""]
        for topic in snapshot["topics"][:15]:
            detail = f"第 {topic['rank']} 位"
            if topic["rank_change"] is not None:
                detail += f"，较昨日 {topic['rank_change']:+} 位"
            if topic["heat"] is not None:
                detail += f"，平台热度 {topic['heat']}"
            if topic["heat_change"] is not None:
                detail += f"（{topic['heat_change']:+}）"
            attribution = " · ".join(str(topic[k]) for k in ("time", "source") if topic[k])
            lines += [f"- **{radar.safe_text(topic['title'])}**", f"  {topic['platform']} {topic['board']} · {detail} · {topic['url']}"]
            if attribution:
                lines.append("  " + attribution)
    for summary in snapshot["summaries"]:
        lines += ["", "## 微博智搜", "", f"关键词 {summary['query']} · {summary['time']} · {summary['source']}",
                  "", summary["content"]]
    lines += ["", "## 数据源状态", ""]
    for platform, result in snapshot["sources"].items():
        lines.append(f"- {platform} · {result['count']} 条作品")
        lines.extend(f"  - {note}" for note in result["notes"])
    return "\n".join(lines) + "\n"


def run(data_path, root_path, config_json, zone_id, offset, manual, cancelled):
    options = json.loads(str(config_json))
    try:
        zone = ZoneInfo(str(zone_id))
    except ZoneInfoNotFoundError:
        zone = timezone(timedelta(seconds=int(offset)))
    now = int(time.time())
    local = datetime.fromtimestamp(now, zone)
    if not manual and local.strftime("%H:%M") < options["time"]:
        return "等待今日采集时间"
    data = Path(str(data_path))
    reports = data / "每日采集"
    reports.mkdir(parents=True, exist_ok=True)
    day = local.date().isoformat()
    handle = sources.cancel_request.set(cancelled.get)
    try:
        with closing(sqlite3.connect(data / "radar.sqlite", timeout=60)) as db:
            db.executescript(SCHEMA)
            done = db.execute("SELECT has_data FROM daily_collections WHERE day=?", (day,)).fetchone()
            if manual or not (done and done[0]):
                snapshot = gather(db, options, day, now)
                if cancelled.get():
                    return "任务已停止"
                body = report(snapshot)
                radar.save_report(reports / f"{day}.json", json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n")
                radar.save_report(reports / f"{day}.md", body)
                has_data = bool(snapshot["works"] or snapshot["summaries"] or snapshot["topics"])
                with db:
                    db.executemany("""INSERT INTO daily_observations VALUES(?,?,?,?)
                        ON CONFLICT(day,platform,id) DO UPDATE SET comments=COALESCE(excluded.comments,comments)""",
                        [(day, w["platform"], w["id"], w["comments"]) for w in snapshot["works"]])
                    db.executemany("""INSERT INTO daily_work_metrics VALUES(?,?,?,?,?,?)
                        ON CONFLICT(day,platform,id) DO UPDATE SET views=COALESCE(excluded.views,views),
                        likes=COALESCE(excluded.likes,likes),published=COALESCE(excluded.published,published)""",
                        [(day, w["platform"], w["id"], w["views"], w["likes"], w["published"]) for w in snapshot["works"]])
                    db.executemany("INSERT OR REPLACE INTO daily_topics VALUES(?,?,?,?,?,?,?)",
                        [(day, t["platform"], t["board"], t["title"], t["rank"], t["heat"], t["time"]) for t in snapshot["topics"]])
                    if not manual and has_data:
                        db.execute(
                            """INSERT INTO daily_collections(day, has_data) VALUES(?, 1)
                               ON CONFLICT(day) DO UPDATE SET has_data=excluded.has_data""",
                            (day,),
                        )
                if manual:
                    return "采集完成，日报已保存在手机" if has_data else "本轮暂无结果，详见本机日报"
            else:
                has_data = bool(done[0])

        if not has_data:
            return "本轮暂无结果，详见本机日报"
        if not options.get("push_requested"):
            return "今日日报已保存在手机"
        if not options.get("push_key"):
            return "日报已保存在手机，QQ 凭证不可用"
        if cancelled.get():
            return "任务已停止"
        with closing(sqlite3.connect(Path(str(root_path)) / "radar.sqlite", timeout=60)) as delivery_db:
            delivery_db.executescript(radar.SCHEMA)
            stored = json.loads((reports / f"{day}.json").read_text(encoding="utf-8"))
            titles = [event["title"] for event in stored["events"]]
            titles.extend(radar.safe_text(topic["title"]) for topic in stored.get("topics", [])[:8])
            if stored["summaries"]:
                titles.append("微博智搜已返回摘要")
            digest = "# 每日采集\n## 事件\n" + "\n".join(f"- **{title}**" for title in titles)
            radar.deliver(delivery_db, digest, day, "QQ",
                          settings={"qmsg_key": options["push_key"], "qmsg_group": options.get("group", "")})
            if delivery_db.execute("SELECT 1 FROM sent WHERE day=? AND channel='QQ'", (day,)).fetchone():
                return "今日日报已由 QQ 推送服务受理"
            return "今日日报待受理，将重试推送"
    except sources.InterruptedJob:
        return "任务已停止"
    finally:
        sources.cancel_request.reset(handle)
