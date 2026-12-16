"""Cohort checks independent of the hourly activity index and cluster display title."""
import json
import re
import unicodedata
from collections import defaultdict
from itertools import pairwise
from math import fsum

from . import METRICS, engagement
from .adapters.base import NormalizedWork, valid_id, work_url
from .board_stats import matches
from .board_sources import ranked_video
from .db import DAY, HOUR
from .sections import MAX_AGE


def round_windows(conn, topic_id, platform, end):
    """Close each visit at its following discovery, without using an unfinished round."""
    rounds = conn.execute("""SELECT started_at, finished_at, ok FROM collector_runs
        WHERE topic_id=? AND platform=? AND stage='resample' AND finished_at BETWEEN ? AND ?
        ORDER BY finished_at DESC, id DESC LIMIT 3""",
        (topic_id, platform, end-4*MAX_AGE, end)).fetchall()
    if len(rounds) < 3 or not all(r[2] for r in rounds) or end-rounds[0][1] > MAX_AGE:
        return []
    windows = []
    for start, finish, _ in reversed(rounds):
        discovery = conn.execute("""SELECT finished_at FROM collector_runs WHERE topic_id=? AND platform=?
                AND stage='discover' AND ok=1 AND started_at BETWEEN ? AND ? AND finished_at<=?
                ORDER BY started_at LIMIT 1""", (topic_id, platform, finish, finish+5, end)).fetchone()
        windows.append((start, discovery[0] if discovery else finish))
    if any(first[1] >= second[0] or not HOUR/2 <= second[1]-first[1] <= MAX_AGE
           for first, second in pairwise(windows)):
        return []
    return windows


def comparable_rates(points, windows, platform):
    """Use two real, non-overlapping consecutive intervals with the same three observations."""
    if len(windows) != 3:
        return None
    chosen = []
    for start, stop in windows:
        hit = next((p for p in reversed(points) if start <= p[0] <= stop), None)
        if not hit:
            return None
        chosen.append(hit)
    rates = []
    for (left, a, source), (right, b, channel) in pairwise(chosen):
        if source != channel or not HOUR/2 <= right-left <= MAX_AGE:
            return None
        if platform == "B站":
            if "views" not in a or "views" not in b or b["views"] < a["views"]:
                return None
            delta = b["views"]-a["views"]
        else:
            if a.keys() != b.keys() or any(v < a[k] for k, v in b.items()):
                return None
            delta = engagement({k: v-a[k] for k, v in b.items()})
            if delta is None:
                return None
        rates.append(delta*HOUR/(right-left))
    return tuple(rates)


def distribution(rows):
    up = sum(b > a for a, b in rows)
    down = sum(b < a for a, b in rows)
    return {"up": up, "down": down, "flat": len(rows)-up-down}


def summarize_cohort(keys, panel):
    votes = defaultdict(lambda: [0., 0.])
    rates = []
    for key in sorted(keys):
        if key not in panel:
            continue
        author, pair = panel[key]
        rates.append(pair)
        if author:
            votes[author][0] += pair[0]
            votes[author][1] += pair[1]
    if not rates:
        return None
    prior, current = map(fsum, zip(*rates))
    return {"count": len(rates), "works": distribution(rates), "authors": distribution(list(votes.values())),
            "prior_per_hour": round(prior, 3), "current_per_hour": round(current, 3),
            "change_per_hour": round(current-prior, 3),
            "growth_pct": round(100*(current/prior-1), 1) if prior else None,
            "top_author_share": round(max(v[1] for v in votes.values())/current, 4) if votes and current else None}


def title_focus(names, groups, rows, panel):
    """Report the observed part tied to a recurring title term, without relabeling the event."""
    from .topic_methods import cluster_keywords
    selected = {r["event_id"] for r in rows if r["same_works"]}
    by_id = {cid: keys for (cid, _), keys in groups.items()}
    terms = cluster_keywords(names, by_id, selected, limit=3)
    for row in rows:
        cid = row["event_id"]
        if cid not in selected:
            continue
        keys = by_id[cid].intersection(panel)
        total = row["same_works"]["current_per_hour"]
        choices = []
        for term in terms[cid]:
            # Version numbers often touch the model name. Exclude unrelated
            # Latin words containing a short term, but allow adjacent digits.
            text = re.escape(term)
            if term[0].isascii() and term[0].isalpha():
                text = "(?<![a-z])" + text
            if term[-1].isascii() and term[-1].isalpha():
                text += "(?![a-z])"
            pattern = re.compile(text)
            matched = {key for key in keys if pattern.search(unicodedata.normalize("NFKC", names[key]).casefold())}
            if len(matched) < 2:
                continue
            rates = summarize_cohort(matched, panel)
            choices.append({"term": term, "count": len(matched), "prior_per_hour": rates["prior_per_hour"],
                            "current_per_hour": rates["current_per_hour"], "authors": rates["authors"],
                            "share": round(rates["current_per_hour"]/total, 4) if total else None})
        row["title_focus"] = max(choices, key=lambda r: r["current_per_hour"], default=None)


def chart_rows(conn, lower, end):
    for ts, raw in conn.execute("SELECT ts,items FROM bili_reference WHERE ts BETWEEN ? AND ? ORDER BY ts DESC",
                                (lower, end)):
        data = json.loads(raw)
        rows = data if isinstance(data, list) else data["videos"]
        yield ts, [r for r in rows if r["source"] != "新投稿"]


def missing_chart_items(conn, topic, now):
    """Surface fresh keyword matches that the topic's discovery search has not yet covered."""
    tracked = {r[0] for r in conn.execute("SELECT work_id FROM topic_works WHERE topic_id=? AND platform='B站'",
                                        (topic["id"],))}
    for ts, rows in chart_rows(conn, now-MAX_AGE, now):
        if rows:
            return ts, [v for r in rows if (v := ranked_video(r)) and r["id"] not in tracked
                        and valid_id("B站", r["id"]) and matches(r["title"], topic)]
    return None, []


def board_gaps(conn, topic, now, limit):
    ts, absent = missing_chart_items(conn, topic, now)
    return {"as_of": ts, "count": len(absent) if ts is not None else None,
            "examples": [{"work_id": r["id"], "title": r["title"][:80], "source": r["source"]}
                         for r in absent[:limit]]}


def enroll_board_hits(db, conn, topic, now):
    """Queue only metadata. Measurements must come from regular, budgeted revisits."""
    _, items = missing_chart_items(conn, topic, now)
    for item in items:
        key = item["id"]
        if conn.execute("SELECT 1 FROM tracked_works WHERE platform='B站' AND work_id=?", (key,)).fetchone():
            conn.execute("""INSERT OR IGNORE INTO topic_works(topic_id,platform,work_id,source,added_at)
                            VALUES (?,'B站',?,'board',?)""", (topic["id"], key, now))
        else:
            work = NormalizedWork("B站", key, item["title"], work_url("B站", key), published=item["published"])
            db.attach(conn, topic["id"], work, now, source="board")
    return len(items)


def chart_history(conn, key, period, now):
    """Independent public observations. Never subtract a board counter from a tracked counter."""
    from .site_ranks import counters
    from .analytics import bucket_deltas

    if not valid_id("B站", key):
        return None
    points = []
    for ts, rows in chart_rows(conn, now-DAY, now):
        item = next((r for r in rows if r["id"] == key), None)
        if not item:
            continue
        if not points:
            work = {"platform": "B站", "work_id": key, "title": item["title"],
                    "published": item.get("published"), "url": work_url("B站", key), "author": ""}
        values = counters(item)
        points.append({"ts": ts, **{k: values.get(k) for k in METRICS}, "deltas": {},
                       "engagement": values.get("engagement", engagement(values)), "raw_source": "board"})
    if not points:
        return None
    points.reverse()
    buckets = defaultdict(lambda: defaultdict(float))

    def mask(point):
        return {k for k in METRICS if point[k] is not None}

    for a, b in pairwise(points):
        fields = mask(a)
        if (not HOUR/2 <= b["ts"]-a["ts"] <= MAX_AGE or not fields or fields != mask(b)
                or any(b[k] < a[k] for k in fields)):
            continue
        b["deltas"] = {k: b[k]-a[k] for k in fields}
        b["deltas"]["engagement"] = engagement(b["deltas"])
        for ts, values in bucket_deltas([a, b], HOUR, 0, now+1, MAX_AGE, include_zero=True).items():
            for metric, value in values.items():
                buckets[ts][metric] += value
    return {"work": work, "source": "board", "range": period, "available_hours": 24,
            "bucket_seconds": HOUR, "points": points,
            "hourly_deltas": [{"ts": ts, **{"delta_"+k: v for k, v in row.items()}}
                              for ts, row in sorted(buckets.items())]}


def slower_visits(conn, keys, end):
    """Keep slower, disjoint revisit cohorts separate from the latest hourly comparison."""
    cohorts = {"3_to_9h": {}, "18_to_30h": {}}
    for key in sorted(keys):
        points = conn.execute("""SELECT ts,views,raw_source FROM work_metrics
            WHERE platform=? AND work_id=? AND ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT 3""",
                              (*key, end-90*HOUR, end)).fetchall()
        if len(points) != 3 or len({r[2] for r in points}) != 1 or any(r[1] is None for r in points):
            continue
        last, mid, first = points
        if not last[1] >= mid[1] >= first[1]:
            continue
        prior, current = mid[0]-first[0], last[0]-mid[0]
        if max(prior, current) > 1.5*min(prior, current):
            continue
        for name, low, high in (("3_to_9h", 3, 9), ("18_to_30h", 18, 30)):
            if (low*HOUR < min(prior, current) and max(prior, current) <= high*HOUR
                    and end-last[0] <= high*HOUR):
                cohorts[name][key] = ((mid[1]-first[1])*HOUR/prior, (last[1]-mid[1])*HOUR/current, last[0])
    return cohorts


def summarize_slower(keys, cohorts):
    result = {}
    for name, data in cohorts.items():
        rows = [data[k] for k in sorted(keys.intersection(data))]
        if rows:
            result[name] = {"count": len(rows), "works": distribution([(a, b) for a, b, _ in rows]),
                            "prior_per_hour": round(fsum(a for a, _, _ in rows), 3),
                            "current_per_hour": round(fsum(b for _, b, _ in rows), 3),
                            "revisits": [min(t for _, _, t in rows), max(t for _, _, t in rows)]}
    return result


def follow_up(conn, topic_id, platform, now, windows, panel):
    """Revisit the frozen works after the hour, without letting new points change the ranking."""
    if not panel or now <= windows[-1][1]:
        return None, {}
    recent = round_windows(conn, topic_id, platform, now)
    if not recent or recent[:2] != windows[1:]:
        return None, {}
    points = defaultdict(list)
    for r in conn.execute("""SELECT * FROM work_metrics WHERE platform=? AND ts BETWEEN ? AND ? ORDER BY ts""",
                          (platform, recent[0][0], recent[-1][1])):
        key = platform, r["work_id"]
        if key in panel:
            points[key].append((r["ts"], {k: r[k] for k in METRICS if r[k] is not None}, r["raw_source"]))
    result = {}
    for key, rows in points.items():
        pair = comparable_rates(rows, recent, platform)
        if pair is not None:
            result[key] = panel[key][0], pair
    return recent[-1], result


def follow_up_summary(keys, names, panel):
    summary = summarize_cohort(keys, panel)
    if summary is None:
        return None
    driver = max(sorted(keys.intersection(panel)), key=lambda k: abs(panel[k][1][1]-panel[k][1][0]))
    prior, current = panel[driver][1]
    if prior != current:
        summary["largest_change"] = {"work_id": driver[1], "title": names[driver][:80],
                                     "prior_per_hour": round(prior, 3), "current_per_hour": round(current, 3)}
    return summary
