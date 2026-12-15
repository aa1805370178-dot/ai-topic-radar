"""Recluster a sample of the latest cached vectors without writing to the tracker."""
import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from .clustering import LEXICAL_MODEL, ZeroCostTopicEngine, cohesive_groups, recover_noise, unit_vectors
from .db import DEFAULT_DB
from .event_history import align


def audit(conn, topic_id, repeats=5, keep=.8, seed=42):
    import numpy as np

    current = conn.execute("SELECT * FROM event_runs WHERE topic_id=? ORDER BY run_id DESC LIMIT 1",
                           (topic_id,)).fetchone()
    if not current:
        raise ValueError("请先保存一轮事件快照")
    rows = [dict(r) for r in conn.execute("""SELECT cm.*,e.vector,w.author,s.author_id
        FROM cluster_members cm JOIN tracked_works w USING(platform,work_id)
        LEFT JOIN work_semantic_metadata s USING(platform,work_id)
        LEFT JOIN work_embeddings e ON e.platform=cm.platform AND e.work_id=cm.work_id AND e.model_name=?
        WHERE cm.topic_id=? ORDER BY cm.platform,cm.work_id""", (current["model"], topic_id))]
    if not rows or any(r["vector"] is None for r in rows):
        raise ValueError("需要本轮所有作品的缓存向量")
    vectors = np.stack([np.frombuffer(r.pop("vector"), dtype="<f4") for r in rows])
    engine = ZeroCostTopicEngine(None)
    rng = np.random.default_rng(seed)
    for trial in range(repeats):
        ix = np.sort(rng.choice(len(rows), round(keep*len(rows)), replace=False))
        selected = [rows[i] for i in ix]
        sample = vectors[ix]
        if current["model"] == LEXICAL_MODEL:
            idf = 1 + np.log((1 + len(sample)) / (1 + np.count_nonzero(sample, axis=0)))
            sample = unit_vectors(sample * idf)
        fine, coarse, method, _ = engine._labels(sample)
        groups = cohesive_groups(sample, fine, coarse, selected, engine.min_cluster_size)
        keys = [(r["platform"], r["work_id"]) for r in selected]
        old = {k: r["cluster_id"] for k, r in zip(keys, selected) if r["cluster_id"] > 0}
        eligible = {cid for cid, n in Counter(old.values()).items() if n >= engine.min_cluster_size}
        for group in groups:
            group["keys"] = [keys[i] for i in group["indices"]]
        base, _ = align(conn, topic_id, groups, current["model"], current["ts"])
        before = {k: base.get(i) for i, g in enumerate(groups) for k in g["keys"]}
        groups = recover_noise(conn, topic_id, current["model"], current["ts"], sample, fine, coarse,
                               selected, groups, engine.min_cluster_size)
        for group in groups:
            group["keys"] = [keys[i] for i in group["indices"]]
        matched, links = align(conn, topic_id, groups, current["model"], current["ts"])
        aligned = {key: matched.get(i) for i, g in enumerate(groups) for key in g["keys"]}
        same = Counter(cid for k, cid in old.items() if aligned.get(k) == cid)
        yield {"run": current["run_id"], "trial": trial, "method": method, "keep": keep, "seed": seed,
               "sample": len(keys), "eligible_events": len(eligible), "retained_events": len(eligible & same.keys()),
               "before_recovery": sum(before.get(k) == cid for k, cid in old.items()),
               "changed_assignments": sum(before[k] != aligned.get(k) for k in before),
               "prior_members": len(old), "retained_members": sum(same.values()),
               "unassigned": len(old.keys()-aligned.keys()), "detected": len(groups),
               "links": dict(Counter(link[3] for link in links))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--topic-id", required=True, type=int)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--keep", type=float, default=.8)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    if not 0 < args.keep <= 1 or args.repeats < 1:
        parser.error("keep must be in (0,1] and repeats must be positive")
    with closing(sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        for report in audit(conn, args.topic_id, args.repeats, args.keep, args.seed):
            print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
