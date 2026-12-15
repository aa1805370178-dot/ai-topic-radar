"""Offline B站 rank replay and sensitivity checks. All database access is read-only."""
import argparse
import json
import math
import random
import sqlite3
from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from itertools import combinations
from pathlib import Path
from statistics import median

from .db import DEFAULT_DB, now_ts, topic_row
from .site_ranks import VERSION, evaluate, load_inputs


def checksum(payload):
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def freeze(db, topic_id, now, path):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        topic = topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())
        if not topic or "B站" not in topic["platforms"]:
            raise ValueError("请选择追踪 B站 的话题")
        topic = {key: topic[key] for key in ("id", "name", "keywords", "exclude", "platforms")}
        inputs = load_inputs(conn, topic["platforms"], now)
    # Normalize JSON keys before hashing. Never overwrite an earlier holdout.
    payload = json.loads(json.dumps({"version": VERSION, "topic": topic, "inputs": inputs}))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as fp:
        json.dump({"sha256": checksum(payload), "data": payload}, fp, ensure_ascii=False)


def read_snapshot(path):
    doc = json.loads(path.read_text(encoding="utf-8"))
    data = doc["data"]
    if checksum(data) != doc["sha256"] or data["version"] != VERSION:
        raise ValueError("输入校验失败或算法版本不符")
    return data


def agreement(a, b):
    """Rank agreement on shared labels. Boundary ties are included in both top sets."""
    def ranks(scores):
        ordered = sorted(scores, key=lambda k: (-scores[k], k))
        result = {}
        for i, key in enumerate(ordered):
            result[key] = i + 1 if not i or scores[key] != scores[ordered[i-1]] else result[ordered[i-1]]
        return result

    x, y = ranks(a), ranks(b)
    common = x.keys() & y.keys()
    top_x, top_y = [{k for k in ranks if ranks[k] <= 10} for ranks in (x, y)]
    left = right = concordance = 0
    for i, j in combinations(common, 2):
        dx, dy = x[i] - x[j], y[i] - y[j]
        left += dx != 0
        right += dy != 0
        concordance += (dx * dy > 0) - (dx * dy < 0)
    return {"shared": len(common), "top10_overlap": (len(top_x & top_y) / max(len(top_x), len(top_y))
             if min(len(x), len(y)) >= 10 else None),
            "tau_b": concordance / math.sqrt(left * right) if left * right else None,
            "median_absolute_rank_error": median(abs(x[k] - y[k]) for k in common) if common else None}


def trial(data, keep=None):
    topic = data["topic"] | {"platforms": ["B站"]}
    inputs = data["inputs"]
    batches = inputs["batches"].get("B站", {})
    if keep is not None:
        batches = {h: (ts, [x for x in items if x["id"] in keep]) for h, (ts, items) in batches.items()}
    result = evaluate(topic, inputs | {"batches": {"B站": batches}}, audit=True)
    return {period: result[period][1] for period in ("current", "day")}


def membership_quality(row, labels):
    """Evaluate only explicitly adjudicated BVs in the scored population."""
    if not isinstance(labels, dict) or any(type(v) is not bool for v in labels.values()):
        raise ValueError("标注须为 BV 号到布尔值的 JSON 对象")
    scope = {key for _, key in row["scope"]} & labels.keys()
    actual = {key for key in scope if labels[key]}
    predicted = {key for _, key in row["hits"]} & scope
    correct = len(predicted & actual)
    return {"labeled": len(scope), "positive": len(actual), "predicted": len(predicted),
            "precision": correct / len(predicted) if predicted else None,
            "recall": correct / len(actual) if actual else None}


def audit(data, repeats=30, seed=42, reference=None, labels=None):
    baseline = trial(data)
    sources = defaultdict(set)
    for _, items in data["inputs"]["batches"].get("B站", {}).values():
        for item in items:
            sources[item["id"]].update(item["sources"])
    strata = defaultdict(list)
    for key in sorted(sources):
        strata[tuple(sorted(sources[key]))].append(key)
    rng = random.Random(seed)
    trials = []
    for _ in range(repeats):
        # Keep each BV's entire time series together. The semantic map stays fixed.
        keep = {k for keys in strata.values() for k in rng.sample(keys, math.ceil(.8 * len(keys)))}
        trials.append(trial(data, keep))
    output = {"version": VERSION, "repeats": repeats, "seed": seed, "calibrated": False}
    other = None
    if reference:
        if (reference["inputs"]["now"] != data["inputs"]["now"] or
                any(reference["topic"][k] != data["topic"][k] for k in ("keywords", "exclude"))):
            raise ValueError("参照的截止时间或追踪词不一致")
        other = trial(reference)
    for period, row in baseline.items():
        report = {k: row[k] for k in ("reference_id", "hours", "matched_count", "sample_count", "reason")}
        if labels is not None:
            report["membership"] = membership_quality(row, labels)
        for mode in ("discount", "projection", "multi_projection"):
            def select(r):
                return r if mode == "discount" else r[mode]
            base = select(row)
            ranks = [select(t[period])["rank"] for t in trials]
            valid = [rank for rank in ranks if rank is not None]
            report[mode] = {"rank": base["rank"], "score": base["score"], "candidates": base["candidate_count"],
                            "valid_trials": len(valid), "min_median_max": [min(valid), median(valid), max(valid)]
                            if valid else None}
        if row["rank"]:
            comparisons = [agreement(row["raw_scores"], t[period]["raw_scores"]) for t in trials if t[period]["rank"]]
            report["subsample_medians"] = {}
            for key in ("top10_overlap", "tau_b", "median_absolute_rank_error", "shared"):
                values = [r[key] for r in comparisons if r[key] is not None]
                report["subsample_medians"][key] = median(values) if values else None
            if other and other[period]["rank"]:
                a, b = row["coverage"][0], other[period]["coverage"][0]
                if any(a[k] != b[k] for k in ("basis", "timestamps")):
                    raise ValueError("参照的窗口或计分方式不一致")
                report["reference_agreement"] = agreement(row["raw_scores"], other[period]["raw_scores"])
                report["shared_videos"] = len(set(row["scope"]) & set(other[period]["scope"]))
                for mode in ("discount", "projection", "multi_projection"):
                    ref = other[period] if mode == "discount" else other[period][mode]
                    rank = report[mode]["rank"]
                    report[mode]["absolute_gap"] = abs(rank - ref["rank"]) if rank and ref["rank"] else None
        output[period] = report
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--freeze", type=int, metavar="TOPIC_ID")
    parser.add_argument("--at", type=int)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--labels", type=Path)
    parser.add_argument("--repeats", type=int, default=30)
    args = parser.parse_args()
    if args.freeze is not None:
        freeze(args.db, args.freeze, args.at or now_ts(), args.snapshot)
    report = audit(read_snapshot(args.snapshot), args.repeats,
                   labels=json.loads(args.labels.read_text(encoding="utf-8-sig")) if args.labels else None,
                   reference=read_snapshot(args.reference) if args.reference else None)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
