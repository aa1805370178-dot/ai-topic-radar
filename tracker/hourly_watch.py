"""Hourly local follow-up for the B站 AI watchlist. No network or database writes."""
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .analyzer import vault_redactor
from .db import DEFAULT_DB, HOUR, now_ts, topic_row
from .event_history import history
from .platform_trends import observations, platform_trends
from .site_ranks import site_ranks
from .vault import Vault

BEIJING = timezone(timedelta(hours=8))
WATCH = {2496: "AI 娘系列", 140: "AI 数学研究讨论", 2475: "GPT-6.3 Astra 讨论", 3667: "AI 视频生成对比"}
STATES = {"baseline": "初始", "continue": "延续", "new": "新生", "revive": "复现",
          "merge": "合并", "split": "分裂", "related": "关联"}


def stamp(ts):
    return datetime.fromtimestamp(ts, BEIJING).strftime("%Y-%m-%d %H:%M") if ts else "暂无"


def collect(conn, now, previous, redact):
    topic = topic_row(conn.execute("SELECT * FROM topics WHERE id=1").fetchone())
    if not topic or "B站" not in topic["platforms"]:
        raise ValueError("原追踪配置 1 未包含 B站")
    trends = platform_trends(conn, "B站", 1, now, hours=3, limit=10000)
    end = trends["windows"]["end"]
    rows = {r["event_id"]: r for r in trends["events"]}
    _, measured, _, _ = observations(conn, 1, "B站", end, 3*HOUR)
    members = {cid: {(p, k) for p, k, _ in json.loads(raw) if p == "B站"} for cid, raw in conn.execute(
        "SELECT event_id,members FROM event_snapshots WHERE run_id=?", (trends["run_id"],))}
    since = previous.get("run_id") or 0
    focus = set(WATCH) | set(previous.get("branches", []))
    changes = []
    for run, parent, child, kind in conn.execute("""
            SELECT l.run_id, parent, child, kind FROM event_links l JOIN event_runs r USING(run_id)
            WHERE r.topic_id=1 AND l.run_id>? AND r.ts<=? AND kind IN ('split','merge','revive')
            ORDER BY l.run_id,parent,child""", (since, end)):
        if parent in focus:
            focus.add(child)
            changes.append([run, parent, child, kind])
    watch, reviews = {}, []
    for cid in sorted(focus):
        series = history(conn, 1, cid, limit=24, at=end, member_limit=0)
        for review in series["forecast_review"]:
            if review["platform"] == "B站" and review["to_run"] > since:
                reviews.append(dict(review, event_id=cid))
        if cid in rows:
            watch[str(cid)] = compact(rows[cid], redact)
            watch[str(cid)]["rates"] = {
                k[1]: [round(measured[k]["current"], 5), measured[k]["last_seen"]]
                for k in sorted(members[cid] & measured.keys()) if re.fullmatch("BV[A-Za-z0-9]{10}", k[1])
            }
        elif cid in WATCH:
            watch[str(cid)] = {"name": WATCH[cid], "state": "缺少回访" if series["active"] else "本轮未成簇"}
    ranks = site_ranks(conn, topic, now)
    boards = {}
    for window in ("current", "day"):
        row = next(r for r in ranks[window] if r["platform"] == "B站")
        boards[window] = {k: row[k] for k in ("rank", "candidate_count", "sample_count", "matched_count", "hours")}
        boards[window].update(projection=row["projection"]["rank"],
                              basis=next((c["basis"] for c in row["coverage"] if c["platform"] == "B站"), None))
    leads = [compact(r, redact) for r in rows.values() if r["event_id"] not in focus
             and r["metrics"]["heat"] and r["last_revisit"] > end-HOUR][:3]
    return {"generated_at": now, "end": end, "run_id": trends["run_id"], "ranks": boards,
            "watch": watch, "changes": changes, "branches": sorted((focus-set(WATCH)) & rows.keys()),
            "reviews": reviews, "leads": leads, "last_sample": topic["last_sampled_at"]}


def compact(row, redact):
    return {"event_id": row["event_id"], "state": STATES.get(row["state"], "未分类"),
            "name": redact(row["name"])[:42], "same_works": row.get("same_works"),
            "continuity": row.get("continuity"),
            "metrics": row["metrics"], "measured": row["measured"], "paired": row["paired"],
            "last_revisit": row["last_revisit"], "top_video_share": row["top_video_share"],
            "work_id": next((r["work_id"] for r in row["examples"]
                             if re.fullmatch("BV[A-Za-z0-9]{10}", r["work_id"])), None)}


def change(row, old, comparable, branched):
    if not row.get("last_revisit"):
        return "暂无可比回访"
    if branched:
        return "成员结构变化，分支另看"
    if not old.get("last_revisit"):
        return "建立基线"
    if not comparable:
        return "观测间隔超过一小时"
    before, after = old.get("rates", {}), row.get("rates", {})
    common = [k for k in before.keys() & after.keys() if after[k][1] > before[k][1]]
    if not common:
        return "无新增同作回访"
    start = sum(before[k][0] for k in common)
    delta = sum(after[k][0] for k in common) - start
    speed = f"{delta/start:+.1%}" if start else f"{delta:+.1f}"
    return f"{len(common)} 件同作速度 {speed}"


def render(doc, previous):
    def fmt(value, spec=""):
        return format(value, spec) if value is not None else "—"

    def title(row):
        name = re.sub(r"[\r\n|<>\[\]()*_`!#\\]", " ", row["name"])
        return f'[{name}](https://www.bilibili.com/video/{row["work_id"]})' if row.get("work_id") else name

    end = doc["end"]
    lines = ["# B站 AI 选题小时跟踪", "",
             f'北京时间 {stamp(doc["generated_at"])} 更新，比较截至 {stamp(end)} 的滚动三小时窗口。'
             f'最近采集完成于 {stamp(doc["last_sample"])}。', "",
             "| 事件 | 状态 | 热度 | 活动量/小时 | 活跃作者 | 头部作者 | 最大单作 | 回访/配对 | 最后回访 | 较上轮 |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |"]
    branched = {cid for _, a, b, _ in doc["changes"] for cid in (a, b)}
    for key, row in doc["watch"].items():
        m = row.get("metrics", {})
        note = change(row, previous.get("watch", {}).get(key, {}),
                      end-previous.get("end", 0) == HOUR, int(key) in branched)
        if (row.get("continuity") or {}).get("identity_check") == "weak_overlap":
            note = "成员变化过大，单列观察"
        lines.append(f'| {title(row)} · {key} | {row["state"]} | {fmt(m.get("heat"), ".1f")} | '
                     f'{fmt(m.get("velocity"), ".1f")} | {fmt(m.get("breadth"))} | '
                     f'{fmt(m.get("concentration"), ".1%")} | {fmt(row.get("top_video_share"), ".1%")} | '
                     f'{row.get("measured", 0)}/{row.get("paired", 0)} | {stamp(row.get("last_revisit"))} | {note} |')
    lines += ["", "## 本轮变化", ""]
    recent = [r for r in doc["watch"].values() if (r.get("last_revisit") or 0) > end-HOUR]
    if recent:
        leader = max(recent, key=lambda r: r["metrics"]["heat"])
        lines.append(f'- 有新回访的追踪事件中，{title(leader)} 热度最高，'
                     f'头部作者占 {fmt(leader["metrics"]["concentration"], ".1%")}。')
        for r in recent:
            if r["metrics"]["diffusion"]:
                lines.append(f'- {title(r)} 在配对作品中新增 {r["metrics"]["diffusion"]} 位活跃作者，值得跟进。')
    else:
        lines.append("- 追踪事件在最近一个完整小时内没有新增回访，暂不判断升降。")
    for _, a, b, kind in doc["changes"]:
        lines.append(f"- {a} → {b}，{STATES[kind]}。")
    if not doc["changes"]:
        lines.append("- 暂无新的分裂、合并或复现记录。")
    for row in doc["leads"]:
        lines.append(f'- 其他活跃选题 · {title(row)}，热度 {row["metrics"]["heat"]:.1f}，'
                     f'活跃作者 {fmt(row["metrics"]["breadth"])} 人。')
    lines += ["", "## 三小时预测复盘", ""]
    for item in doc["reviews"]:
        if item.get("weak_overlap"):
            error = "成员重合过低，单列观察"
        else:
            error = "分支变化，单列观察" if item["branched"] else f'绝对误差 {item["absolute_error"]:.1f}'
        lines.append(f'- {item["event_id"]} · {stamp(item["forecast"]["end"])}，'
                     f'持平预测 {item["forecast"]["velocity"]:.1f}，实际 {item["actual"]:.1f}，{error}。')
    if not doc["reviews"]:
        lines.append("- 暂无新增到期对照。")
    lines += ["", "## AI 综合热点在 B站榜单样本中的排名", ""]
    for key, label in (("current", "当前"), ("day", "近 24 小时")):
        r = doc["ranks"][key]
        basis = {"mean": "发布以来均速", "delta": "回访增量"}.get(r["basis"], "暂无")
        lines.append(f'- {label} · 参照降权 {fmt(r["rank"])}，单簇折算 {fmt(r["projection"])}，'
                     f'候选 {r["candidate_count"]}，命中 {r["matched_count"]}/{r["sample_count"]}，'
                     f'覆盖 {r["hours"]} 小时，{basis}。')
    return "\n".join(lines) + "\n"


def publish(path, content):
    sibling = path.with_name(f".{uuid4().hex}.tmp")
    sibling.write_text(content, encoding="utf-8")
    os.replace(sibling, path)


def run(db=DEFAULT_DB):
    folder = db.parent / "hourly-ai"
    folder.mkdir(parents=True, exist_ok=True)
    now = now_ts()
    key = str(now // HOUR * HOUR)
    older = sorted(p for p in folder.glob("[0-9]*.json") if p.stem.isdecimal() and int(p.stem) < int(key))
    previous = json.loads(older[-1].read_text(encoding="utf-8")) if older else {}
    redact = vault_redactor(Vault(db.parent / "secrets.json"))
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        doc = collect(conn, now, previous, redact)
    report = render(doc, previous)
    publish(folder / (key+".json"), json.dumps(doc, ensure_ascii=False, indent=2))
    publish(folder / (key+".md"), report)
    publish(folder / "latest.md", report)


if __name__ == "__main__":
    run()
