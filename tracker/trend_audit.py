"""Walk-forward evaluation of B站 topic order with a strictly later playback window."""
import argparse
import json
import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict
from contextlib import closing
from itertools import groupby, pairwise
from math import fsum, log2
from pathlib import Path
from statistics import mean

from . import METRICS
from .creator_metrics import author_key
from .db import DEFAULT_DB, HOUR, now_ts
from .platform_trends import decide, measure
from .rank_audit import agreement
from .site_ranks import reference_groups

WIDTH = 3 * HOUR
METHODS = ("heat", "velocity", "acceleration", "breadth")


def ndcg(scores, gains, k=3):
    """Linear gain, expected position value for ties including ties across the cutoff."""
    weights = [1 / log2(i+2) for i in range(min(k, len(gains)))]
    ideal = fsum(w * v for w, v in zip(weights, sorted(gains, reverse=True)))
    if not ideal:
        return None
    expected = []
    for _, pairs in groupby(sorted(zip(scores, gains), reverse=True), key=lambda p: p[0]):
        values = [v for _, v in pairs]
        expected.extend([mean(values)] * len(values))
    return fsum(w * v for w, v in zip(weights, expected)) / ideal


def future_views(points):
    """Only intervals wholly inside the outcome window. Missing revisits remain missing."""
    seconds = views = 0
    for (left, a, source), (right, b, channel) in pairwise(points):
        if source != channel or not 0 < right - left <= WIDTH or "views" not in a or "views" not in b:
            continue
        if a["views"] > b["views"]:
            continue
        seconds += right - left
        views += b["views"] - a["views"]
    return views * HOUR / seconds if seconds >= HOUR else None


def predict(titles, authors, points, end):
    """Deliberately omit live cluster IDs. Build reference groups using only the observed cohort."""
    measured = measure(titles, authors, points, "B站", end, WIDTH)
    for name, members in reference_groups(titles, {}).items():
        keys = sorted(members & measured.keys())
        row = decide(members, measured)
        if row["paired"] and row["metrics"]["breadth"] is not None:
            yield name, keys, {k: row["metrics"][k] for k in METHODS}


def walk(conn, topic_id, end, windows=72):
    start = end - windows * WIDTH
    all_titles, authors, added = {}, {}, {}
    for row in conn.execute("""SELECT w.*,s.author_id,t.added_at FROM topic_works t
            JOIN tracked_works w USING(platform,work_id)
            LEFT JOIN work_semantic_metadata s USING(platform,work_id)
            WHERE t.topic_id=? AND t.platform='B站'""", (topic_id,)):
        key = "B站", row["work_id"]
        all_titles[key] = row["title"]
        authors[key] = author_key(dict(row))
        added[key] = max(row["added_at"], row["first_seen"])
    points, times = defaultdict(list), defaultdict(list)
    for row in conn.execute("""SELECT m.* FROM work_metrics m JOIN topic_works t USING(platform,work_id)
            WHERE t.topic_id=? AND t.platform='B站' AND m.ts BETWEEN ? AND ? ORDER BY m.work_id,m.ts""",
            (topic_id, start - 3 * WIDTH, end)):
        key = "B站", row["work_id"]
        if key not in added or row["ts"] < added[key]:
            continue
        points[key].append((row["ts"], {k: row[k] for k in METRICS if row[k] is not None}, row["raw_source"]))
        times[key].append(row["ts"])
    for cutoff in range(start, end, WIDTH):
        past, titles, after = {}, {}, {}
        for key, stamps in times.items():
            first = bisect_left(stamps, cutoff - 3 * WIDTH)
            last = bisect_right(stamps, cutoff)
            if last <= first or stamps[last-1] < cutoff - 2 * WIDTH:
                continue
            titles[key] = all_titles[key]
            past[key] = points[key][first:last]
            after[key] = points[key][bisect_left(stamps, cutoff):bisect_right(stamps, cutoff + WIDTH)]
        records, candidates = [], 0
        for name, members, scores in predict(titles, authors, past, cutoff):
            candidates += 1
            rates = defaultdict(float)
            views = []
            for key in members:
                rate = future_views(after[key])
                if rate is not None:
                    views.append(rate)
                    if authors[key]:
                        rates[authors[key]] += rate
            if len(views) * 2 < len(members) or not rates:
                continue
            records.append({"name": name, **scores, "future_authors": sum(v > 0 for v in rates.values()),
                            "future_views": fsum(views)})
        yield {"cutoff": cutoff, "eligible": candidates, "rows": records}


EVENT_METHODS = ("heat", "velocity", "breadth", "accelerating_authors", "rate_gain", "views_per_hour")


def walk_events(conn, topic_id, end, *, outcome="panel"):
    """Freeze event IDs and membership before each non-overlapping three-hour outcome."""
    from .platform_trends import observations
    from .trend_evidence import round_windows, summarize_cohort

    first = conn.execute("SELECT MIN(ts) FROM event_runs WHERE topic_id=?", (topic_id,)).fetchone()[0]
    if first is None:
        return
    for cutoff in reversed(range(end-WIDTH, first-1, -WIDTH)):
        run = conn.execute("""SELECT MAX(run_id) FROM event_runs WHERE topic_id=? AND ts BETWEEN ? AND ?""",
                           (topic_id, cutoff-WIDTH, cutoff)).fetchone()[0]
        windows = round_windows(conn, topic_id, "B站", cutoff)
        if not run or not windows:
            continue
        panel = {}
        _, measured, _, _ = observations(conn, topic_id, "B站", cutoff, WIDTH, cohort=(windows, panel))
        authors = {("B站", r["work_id"]): author_key(dict(r)) for r in conn.execute("""
            SELECT w.platform,w.work_id,w.author,s.author_id FROM topic_works t
            JOIN tracked_works w USING(platform,work_id)
            LEFT JOIN work_semantic_metadata s USING(platform,work_id)
            WHERE t.topic_id=? AND t.platform='B站' AND t.added_at<=?""", (topic_id, cutoff))}
        after = defaultdict(list)
        for key, ts, views, source in conn.execute("""SELECT work_id,ts,views,raw_source FROM work_metrics
                WHERE platform='B站' AND ts>? AND ts<=? ORDER BY ts""", (cutoff, cutoff+WIDTH)):
            after["B站", key].append((ts, {"views": views} if views is not None else {}, source))
        outcomes = {k: future_views(points) for k, points in after.items()}
        records, eligible = [], 0
        for cid, raw in conn.execute("SELECT event_id,members FROM event_snapshots WHERE run_id=?", (run,)):
            keys = {(p, k) for p, k, _ in json.loads(raw) if p == "B站"}
            same = summarize_cohort(keys, panel)
            if not same or not sum(same["authors"].values()):
                continue
            metrics = decide(keys, measured)["metrics"]
            if metrics["breadth"] is None or metrics["heat"] is None:
                continue
            eligible += 1
            matched = keys if outcome == "event" else keys.intersection(panel)
            rates = {k: outcomes[k] for k in matched if outcomes.get(k) is not None}
            if len(rates)*2 < len(matched) or not any(authors.get(k) for k in rates):
                continue
            active = {authors[k] for k in rates if rates[k] > 0 and authors.get(k)}
            records.append({"name": cid, "heat": metrics["heat"], "velocity": metrics["velocity"],
                            "breadth": metrics["breadth"], "accelerating_authors": same["authors"]["up"],
                            "rate_gain": same["change_per_hour"], "views_per_hour": same["current_per_hour"],
                            "members": len(matched), "observed": len(rates),
                            "future_authors": len(active), "future_views": fsum(rates.values())})
        yield {"cutoff": cutoff, "run": run, "eligible": eligible, "rows": records}


def summarize(windows, target="future_authors", methods=METHODS):
    result = {"windows": len(windows), "eligible": sum(w["eligible"] for w in windows),
              "evaluated": sum(len(w["rows"]) for w in windows)}
    metrics = {}
    for method in methods:
        ranks, taus, overlaps = [], [], []
        for w in windows:
            rows = w["rows"]
            if len(rows) < 4:
                continue
            score = ndcg([r[method] for r in rows], [r[target] for r in rows])
            if score is not None:
                ranks.append(score)
            result_rank = agreement({r["name"]: r[method] for r in rows}, {r["name"]: r[target] for r in rows})
            if result_rank["top10_overlap"] is not None:
                overlaps.append(result_rank["top10_overlap"])
            tau = result_rank["tau_b"]
            if tau is not None:
                taus.append(tau)
        metrics[method] = {"ndcg3": round(mean(ranks), 5) if ranks else None, "n": len(ranks),
                           "top10_overlap": round(mean(overlaps), 5) if overlaps else None, "top10_n": len(overlaps),
                           "tau_b": round(mean(taus), 5) if taus else None, "tau_n": len(taus)}
    return result | {"methods": metrics}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--topic-id", type=int, required=True)
    parser.add_argument("--events", action="store_true", help="Replay only frozen event memberships")
    parser.add_argument("--outcome", choices=("panel", "event"), default="panel",
                        help="Future observations of the same works or the full frozen event (--events)")
    parser.add_argument("--end", type=int)
    parser.add_argument("--save", type=Path)
    args = parser.parse_args()
    if not args.events and args.outcome != "panel":
        parser.error("--outcome event requires --events")
    step = HOUR if args.events else WIDTH
    end = (args.end or now_ts()) // step * step
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        windows = list(walk_events(conn, args.topic_id, end, outcome=args.outcome) if args.events
                       else walk(conn, args.topic_id, end))
    if args.save:
        args.save.parent.mkdir(parents=True, exist_ok=True)
        with args.save.open("x", encoding="utf8") as stream:
            json.dump(windows, stream, ensure_ascii=False)
    if args.events:
        print(json.dumps({"end": end, "outcome": args.outcome, "authors": summarize(windows, methods=EVENT_METHODS),
                          "views": summarize(windows, "future_views", EVENT_METHODS)}, indent=2))
        return
    dev, test = windows[:-24], windows[-24:]
    print(json.dumps({"end": end, "holdout_start": test[0]["cutoff"], "development": summarize(dev),
                      "holdout": summarize(test), "holdout_views": summarize(test, "future_views")}, indent=2))


if __name__ == "__main__":
    main()
