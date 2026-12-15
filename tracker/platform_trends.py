"""Compact platform and creator trend decisions for agent clients."""
import json
from collections import defaultdict
from itertools import pairwise
from math import fsum, log
from typing import Literal

from . import METRICS, WEIGHTS
from .analytics import BASELINES
from .creator_metrics import author_key
from .db import HOUR, topic_row
from .event_history import identity_check
from .trend_evidence import (board_gaps, comparable_rates, follow_up, follow_up_summary, round_windows,
                             slower_visits, summarize_cohort, summarize_slower, title_focus)
from .sections import MAX_AGE
from .site_ranks import counters, load_inputs, platform_sample, reference_groups

TrendSort = Literal["heat", "velocity", "acceleration", "breadth", "diffusion", "concentration",
                    "novelty", "persistence", "saturation", "accelerating_authors", "rate_gain", "revisit_rate"]


def panel_rate(points, platform, end, width):
    """Use adjacent, comparable observations. Prorate boundary intervals by elapsed time."""
    factors = WEIGHTS | {"views": BASELINES[platform][1], "engagement": 1}
    start = end - 2 * width
    totals, seconds = [0., 0.], [0, 0]
    intervals, active_hours = set(), set()
    valid = 0
    last_seen = 0
    heat = 0.
    for (t0, old, source), (t1, new, channel) in pairwise(points):
        if not 0 < t1 - t0 <= MAX_AGE or t1 <= start or t1 > end:
            continue
        if source != channel or not new or old.keys() != new.keys() or any(v < old[k] for k, v in new.items()):
            continue
        delta = fsum((v - old[k]) * factors[k] for k, v in new.items())
        valid += 1
        intervals.add((channel, frozenset(new)))
        for i, left in enumerate((start, end - width)):
            a, b = max(t0, left), min(t1, left + width)
            if b <= a:
                continue
            totals[i] += delta * (b - a) / (t1 - t0)
            seconds[i] += b - a
            if i:
                last_seen = max(last_seen, b)
            if i and delta:
                # Integrate exponential decay over the interval, with half-life one window.
                heat += delta * width / ((t1-t0)*log(2)) * (2**((b-end)/width) - 2**((a-end)/width))
                active_hours.update(range(a//HOUR, (b-1)//HOUR+1))
    if not seconds[1]:
        return None
    paired = min(seconds) >= width / 2 and len(intervals) == 1 and valid >= 2
    return {"prior": totals[0]*HOUR/seconds[0] if paired else None,
            "current": totals[1]*HOUR/seconds[1], "heat": heat, "active_hours": active_hours,
            "seconds": seconds[1], "last_seen": last_seen}


def decide(members, measured, hours=3, *, published=None, end=0, novelty=None):
    """One contribution per work. Only creator-level descriptors pool by author."""
    panel = sorted((measured[k] for k in sorted(members) if k in measured), key=lambda r: -r["current"])
    active = [r for r in panel if r["current"] > 0]
    paired = [r for r in panel if r["prior"] is not None]
    creators = defaultdict(float)
    for item in active:
        if item["author"]:
            creators[item["author"]] += item["current"]
    velocity = fsum(r["current"] for r in active)
    before = {r["author"] for r in paired if r["prior"] and r["author"]}
    after = {r["author"] for r in paired if r["current"] and r["author"]}
    change = fsum(r["current"] - r["prior"] for r in paired)
    supply = [k for k in members if published and published.get(k)]
    new = sum(end-hours*HOUR < published[k] <= end for k in supply)
    metrics = {
        "heat": round(fsum(r["heat"] for r in panel), 3) if panel else None,
        "velocity": round(velocity, 3) if panel else None,
        "acceleration": round(change/hours, 3) if paired else None,
        "breadth": len(creators) if not active or creators else None,
        "diffusion": len(after-before) if any(r["author"] for r in paired) else None,
        "concentration": round(max(creators.values())/velocity, 4) if creators else None,
        "novelty": novelty,
        "persistence": len(set().union(*(r["active_hours"] for r in active))) if panel else None,
        "saturation": round(1000*new/velocity, 4) if supply and velocity else None,
    }
    if not panel:
        metrics["breadth"] = None
    examples = [{"work_id": r["id"], "title": r["title"][:80], "activity_per_hour": round(r["current"], 2)}
                for r in active[:2]]
    labels = {}
    for example, work in zip(examples, active):
        author = work["author"]
        example["author_group"] = labels.setdefault(author, len(labels)+1) if author else None
        example["share"] = round(work["current"]/velocity, 4)
    return {"metrics": metrics, "observed": len(members), "measured": len(panel), "paired": len(paired),
            "growing_works": len(active), "new_publications": new if supply else None,
            "top_video_share": round(active[0]["current"]/velocity, 4) if active else None,
            "last_revisit": max((r.get("last_seen", 0) for r in panel), default=None),
            "observed_hours_per_work": round(fsum(r.get("seconds", 0) for r in panel)/HOUR/len(panel), 3)
            if panel else None, "examples": examples}


def measure(names, authors, history, platform, end, width):
    result = {}
    for key, points in history.items():
        rate = panel_rate(points, platform or key[0], end, width)
        if rate:
            result[key] = rate | {"author": authors.get(key), "id": key[1], "title": names[key]}
    return result


def observations(conn, topic_id, platform, end, width, *, cohort=None):
    where = " AND tw.platform=?" if platform else ""
    windows, panel = cohort or ([], {})
    lower = end - 2*width - MAX_AGE
    args = [topic_id, min(lower, windows[0][0]) if windows else lower, end]
    if platform:
        args.append(platform)
    rows = conn.execute("""SELECT m.*,w.title,w.author,w.published,s.author_id,cm.cluster_id
        FROM topic_works tw JOIN work_metrics m USING(platform,work_id)
        JOIN tracked_works w USING(platform,work_id)
        LEFT JOIN work_semantic_metadata s USING(platform,work_id)
        LEFT JOIN cluster_members cm ON cm.topic_id=tw.topic_id AND cm.platform=tw.platform AND cm.work_id=tw.work_id
        WHERE tw.topic_id=? AND m.ts BETWEEN ? AND ?""" + where + " ORDER BY m.platform,m.work_id,m.ts", args)
    names, authors, points, groups, published = {}, {}, defaultdict(list), defaultdict(set), {}
    for r in rows:
        key = r["platform"], r["work_id"]
        if r["ts"] >= end - 2 * width:
            names[key] = r["title"]
            authors[key] = author_key(dict(r))
            published[key] = r["published"]
            if (r["cluster_id"] or 0) > 0:
                groups[r["cluster_id"]].add(key)
        points[key].append((r["ts"], {k: r[k] for k in METRICS if r[k] is not None}, r["raw_source"]))
    measured = measure(names, authors, {k: points[k] for k in names}, platform, end, width)
    if windows:
        for key in names:
            pair = comparable_rates(points[key], windows, platform)
            if pair is not None:
                panel[key] = authors.get(key), pair
    return names, measured, groups, published


def snapshot_signals(group, data, end, state):
    _, measured, _, published = data
    signals = {}
    for platform in sorted({k[0] for k in group["keys"]}):
        keys = {k for k in group["keys"] if k[0] == platform}
        row = decide(keys, measured, published=published, end=end, novelty=state == "new")
        metrics = row.pop("metrics")
        row.pop("examples")
        signals[platform] = row | metrics
        if row["measured"]:
            signals[platform]["forecast"] = {"end": end+3*HOUR, "velocity": metrics["velocity"],
                                              "method": "persistence-v1"}
    return {"window_end": end, "hours": 3, "platforms": signals}


def summarize(names, measured, groups, limit, width, end, sort_by, published=None, identity=None, panel=None):
    def signals(keys, novelty=None):
        row = decide(keys, measured, width//HOUR, published=published, end=end, novelty=novelty)
        if panel is not None:
            row["same_works"] = summarize_cohort(keys, panel)
        return row
    rows = []
    assigned = set()
    for (cid, label), keys in groups.items():
        assigned.update(keys)
        state = (identity or {}).get(cid)
        novel = state == "new" if state and state != "baseline" else None
        rows.append({"event_id": cid, "name": label[:80], "state": state} | signals(keys, novel))

    def order(row):
        cohort = row.get("same_works") or {}
        if sort_by == "accelerating_authors":
            dist = cohort.get("authors", {})
            value = dist.get("up") if sum(dist.values()) else None
        elif sort_by == "revisit_rate":
            value = cohort.get("current_per_hour")
        elif sort_by == "rate_gain":
            value = cohort.get("change_per_hour")
        else:
            value = row["metrics"][sort_by]
        return value is None, -(value or 0), row["name"]

    rows.sort(key=order)
    leads = sorted(names.keys()-assigned, key=lambda k: (-measured.get(k, {}).get("heat", -1),
                                                          -(published or {}).get(k, 0), k))
    return {"overall": signals(names), "sort_by": sort_by, "event_count": len(rows), "events": rows[:limit],
            "unclustered": [{"work_id": k[1], "title": names[k][:80],
                             "velocity": round(measured[k]["current"], 3) if k in measured else None}
                            for k in leads[:limit]]}


def tracked(conn, topic_id, platform, end, width, now, limit, sort_by):
    windows, panel = round_windows(conn, topic_id, platform, end), {}
    names, measured, _, published = observations(conn, topic_id, platform, end, width, cohort=(windows, panel))
    identity, groups, frozen = {}, {}, {}
    run = conn.execute("SELECT MAX(run_id) FROM event_runs WHERE topic_id=? AND ts<=?", (topic_id, end)).fetchone()[0]
    # Resolve historical identities from that run, even if live clustering has since moved a work.
    for cid, title, state, raw in conn.execute(
            "SELECT event_id,title,state,members FROM event_snapshots WHERE run_id=?", (run,)):
        keys = {(p, key) for p, key, _ in json.loads(raw) if p == platform}
        frozen[cid] = keys
        if present := keys.intersection(names):
            identity[cid] = state
            groups[cid, title] = present
    result = summarize(names, measured, groups, limit, width, end, sort_by, published, identity, panel)
    title_focus(names, groups, result["events"], panel)
    next_round, next_panel = follow_up(conn, topic_id, platform, now, windows, panel)
    all_keys = set().union(*frozen.values())
    slower = slower_visits(conn, all_keys-panel.keys(), end) if platform == "B站" else {}
    if platform == "B站":
        result["event_coverage"] = {"members": len(all_keys), "same_works": len(all_keys.intersection(panel)),
                                    "slower": {name: len(data) for name, data in slower.items()}}
    for row in result["events"]:
        keys = frozen[row["event_id"]]
        row["members"] = len(keys)
        if next_round:
            row["follow_up"] = follow_up_summary(keys, names, next_panel)
        if extra := summarize_slower(keys, slower):
            row["slower"] = extra
        if check := identity_check(conn, run, row["event_id"]):
            row["continuity"] = check
    result.update(run_id=run, name_basis="cluster_label", comparison={
        "basis": "last_three_completed_rounds", "rounds": windows, "follow_up_round": next_round,
        "metric": "views_per_hour" if platform == "B站" else "engagement_per_hour"})
    if platform == "B站":
        topic = topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())
        result["board_gaps"] = board_gaps(conn, topic, now, limit)
    return result


def public(conn, platform, end, width, now, limit, sort_by):
    inputs = load_inputs(conn, [platform], now)
    batches = sorted(inputs["batches"].get(platform, {}).values())
    samples = [batch for batch in batches if now - batch[0] <= MAX_AGE]
    mapping = inputs["semantic"]["mapping"]
    names, weights, groups, coverage = platform_sample(platform, samples[-1:], mapping, False)
    leaders = []
    for name, keys in groups.items():
        total = fsum(weights[k] for k in keys)
        if not total:
            continue
        row = {"name": name[:80], "count": len(keys), "score": round(100 * total, 4)}
        if platform == "B站":
            top = max(weights[k] for k in keys)
            row["top_video_share"] = round(top / total, 4)
        if row["score"]:
            leaders.append(row)
    leaders.sort(key=lambda r: (-r["score"], r["name"]))
    info = {"scope": "board_videos" if platform == "B站" else "hot_terms",
            "as_of": coverage["latest"], "basis": coverage["basis"], "current": leaders[:limit]}
    if platform != "B站":
        # A list position is comparable only on the same chart, never across fallback providers.
        moves = []
        if samples:
            latest, terms = samples[-1]
            previous = [s for s in batches if abs(s[0] - (latest-width)) <= min(width / 2, HOUR)
                        and s[1][0]["source"] == terms[0]["source"]]
            if previous:
                before, old = min(previous, key=lambda s: abs(s[0] - (latest-width)))
                ranks = {r["id"]: r["rank"] for r in old if "rank" in r}
                for row in terms:
                    if row["id"] in ranks and ranks[row["id"]] > row["rank"]:
                        moves.append({"title": row["title"][:80], "rank": row["rank"],
                                      "up": ranks[row["id"]] - row["rank"]})
                info.update(board=terms[0]["source"], previous_at=before)
        info["climbing_terms"] = sorted(moves, key=lambda r: (-r["up"], r["rank"]))[:limit]
        return info
    titles, authors, history = {}, {}, defaultdict(list)
    for stamp, items in batches:
        if stamp < end - 2 * width - MAX_AGE:
            continue
        for row in items:
            key = platform, row["id"]
            if end - 2 * width <= stamp <= end:
                titles[key] = row["title"]
                authors[key] = row.get("creator")
            history[key].append((stamp, counters(row), "board"))
    measured = measure(titles, authors, {k: history[k] for k in titles}, platform, end, width)
    clusters = {(None, label): keys for label, keys in reference_groups(titles, mapping).items()}
    return info | summarize(titles, measured, clusters, limit, width, end, sort_by)


def platform_trends(conn, platform, topic_id, now, hours=3, limit=5, sort_by="heat"):
    width = hours * HOUR
    end = now // HOUR * HOUR
    if topic_id is None:
        result = public(conn, platform, end, width, now, limit, sort_by)
    else:
        result = tracked(conn, topic_id, platform, end, width, now, limit, sort_by) | {"scope": "tracked_works"}
    if topic_id is not None and result["events"]:
        drill = {"tool": "radar_event_history", "args": {"topic_id": topic_id,
                 "event_id": result["events"][0]["event_id"], "at": end, "limit": 4, "member_limit": 3}}
    elif topic_id is not None and result["overall"]["examples"]:
        drill = {"tool": "radar_work_history", "args": {"platform": platform,
                 "work_id": result["overall"]["examples"][0]["work_id"], "range": "24h"}}
    elif topic_id is not None:
        drill = {"tool": "radar_schedule_status", "args": {"limit_runs": 3}}
    else:
        drill = {"tool": "radar_chart_samples", "args": {"platform": platform, "limit": 5}}
    return {"platform": platform, "topic_id": topic_id, "generated_at": now, "hours": hours,
            "windows": {"prior_start": end - 2 * width, "current_start": end - width, "end": end},
            **result, "next_call": drill}
