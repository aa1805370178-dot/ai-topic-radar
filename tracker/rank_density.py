"""Optional offline HDBSCAN trial using the model-specific local title cache."""
import argparse
import json
import random
import sqlite3
from contextlib import closing
from pathlib import Path

from .board_clusters import digest
from .db import DEFAULT_DB
from .rank_audit import read_snapshot
from .site_ranks import matches


def density_trial(data, db, seed=42, min_cluster_size=3):
    import hdbscan
    import numpy as np

    batches = data["inputs"]["batches"].get("B站", {})
    if not batches:
        raise ValueError("快照没有 B站榜单视频")
    stamp, items = max(batches.values(), key=lambda batch: batch[0])
    titles = {digest(item["title"]): item["title"] for item in items}
    models = data["inputs"]["semantic"]["models"]
    if len(models) != 1:
        raise ValueError("需要单一语义模型的冻结样本")
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        vectors = {key: np.frombuffer(blob, dtype="<f4") for key, blob in conn.execute(
            "SELECT digest,vector FROM section_vectors WHERE model=?", (models[0],)) if key in titles}
    keys = sorted(vectors)
    if min_cluster_size < 2 or len(keys) < max(10, 2 * min_cluster_size):
        raise ValueError("可用向量不足，或最小簇大小不适用")
    # Deduplicate by title before the split. No tracking keyword is used during training.
    random.Random(seed).shuffle(keys)
    held = len(keys) // 5
    matrix = np.asarray([vectors[k] for k in keys], dtype=np.float64)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    if not np.isfinite(matrix).all() or (norms == 0).any():
        raise ValueError("缓存向量无效")
    matrix /= norms
    model = hdbscan.HDBSCAN(min_cluster_size=min_cluster_size, min_samples=2, metric="euclidean",
                            prediction_data=True, core_dist_n_jobs=1).fit(matrix[held:])
    labels, strengths = hdbscan.approximate_predict(model, matrix[:held])
    hits = np.asarray([matches(titles[key], data["topic"]) for key in keys[:held]])
    assigned = labels >= 0
    return {"model": models[0], "sample_ts": stamp, "title_count": len(titles), "cached": len(keys),
            "seed": seed, "min_cluster_size": min_cluster_size, "train": len(keys)-held,
            "clusters": len(set(model.labels_) - {-1}), "train_noise": int((model.labels_ < 0).sum()),
            "held_out": held, "assigned": int(assigned.sum()), "held_hits": int(hits.sum()),
            "assigned_hits": int((assigned & hits).sum()),
            "median_assigned_strength": float(np.median(strengths[assigned])) if assigned.any() else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--min-cluster-size", type=int, default=3)
    args = parser.parse_args()
    try:
        result = density_trial(read_snapshot(args.snapshot), args.db, args.seed, args.min_cluster_size)
    except (ImportError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
