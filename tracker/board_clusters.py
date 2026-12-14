"""Semantic clustering over all currently observed chart titles, independent of tracked topics."""
import hashlib
import json
from collections import defaultdict

from .clustering import CPU_MODEL, GPU_MODEL, ClusteringUnavailable, ZeroCostTopicEngine, prefer_qwen, unit_vectors
from .db import now_ts
from .sections import snapshot_data

MIN_SIMILARITY = .80


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def signature(entries):
    return digest(json.dumps(sorted((x["platform"], x["board"], x["title"]) for x in entries)))


def encode(engine, model, texts):
    import numpy as np

    with engine.db.connect() as conn:
        cache = {d: np.frombuffer(v, dtype="<f4") for d, v in
                 conn.execute("SELECT digest,vector FROM section_vectors WHERE model=?", (model,))}
    missing = {digest(title): title for title in texts if digest(title) not in cache}
    if missing:
        vectors = np.asarray(engine._encode(model, list(missing.values())), dtype="<f4")
        if (vectors.ndim != 2 or len(vectors) != len(missing) or not np.isfinite(vectors).all()
                or not np.all(np.linalg.norm(vectors, axis=1) > 0)):
            raise ClusteringUnavailable("无效向量")
        cache.update(zip(missing, vectors))
    return unit_vectors([cache[digest(title)] for title in texts])


def compute(db):
    try:
        from sklearn.cluster import AgglomerativeClustering
    except ImportError:
        raise ClusteringUnavailable("未安装语义模块，请按部署指南安装 requirements-cluster.txt。") from None
    engine = ZeroCostTopicEngine(db)
    with engine.lease() as token:
        _, entries = snapshot_data(db, now_ts(), expanded=True)
        if len(entries) < 2:
            raise ClusteringUnavailable("有效榜单条目不足，请先刷新榜单。")
        texts = list(dict.fromkeys(entry["title"] for entry in entries))
        for model in ([GPU_MODEL, CPU_MODEL] if prefer_qwen() else [CPU_MODEL]):
            try:
                vectors = encode(engine, model, texts)
                break
            except (ImportError, OSError, RuntimeError, TypeError, ValueError):
                if model == CPU_MODEL:
                    raise ClusteringUnavailable("向量化失败，请用 doctor 检查模型和显存。") from None
        labels = [0] if len(texts) == 1 else AgglomerativeClustering(
            n_clusters=None, metric="cosine", linkage="complete",
            distance_threshold=1 - MIN_SIMILARITY).fit_predict(vectors)
        groups = defaultdict(list)
        for index, label in enumerate(labels):
            groups[int(label)].append(index)
        mapping = {}
        for indices in groups.values():
            center = vectors[indices].mean(axis=0)
            medoid = indices[int((vectors[indices] @ center).argmax())]
            for i in indices:
                mapping[digest(texts[i])] = texts[medoid]
        result = {"model_name": model, "mapping": mapping}
        with db.connect(write=True) as conn:
            engine._renew(conn, token)
            conn.execute("DELETE FROM section_vectors")
            conn.executemany("INSERT INTO section_vectors VALUES(?,?,?)",
                             [(model, digest(t), v.astype("<f4").tobytes()) for t, v in zip(texts, vectors)])
            conn.execute("INSERT OR REPLACE INTO section_groups VALUES(1,?,?,?)",
                         (signature(entries), now_ts(), json.dumps(result, ensure_ascii=False)))


def view(db, platform="", limit=20):
    sources, entries = snapshot_data(db, now_ts(), expanded=True)
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM section_groups WHERE id=1").fetchone()
    result = {"platform": platform, "unit": "%", "generated_at": now_ts(), "sources": sources, "input_count": len(entries), "clusters": [],
              "method": "综合类榜单和B站分区榜分别取近3小时最新有效快照，同站同一作品跨榜取最佳名次计一次，全局向量聚类后按平台筛选。完整链接聚类，组内余弦相似度至少 0.80。"
                        "分数为榜位加权占比（%），各有效平台等权。独立条目留在分母。相似标题需核验，分区榜配额影响占比，不能推断全站传播。"}
    if not row or row["signature"] != signature(entries):
        return result | {"status": "outdated" if row else "missing"}
    doc = json.loads(row["result"])
    groups = defaultdict(list)
    for item in entries:
        groups[doc["mapping"][digest(item["title"])]].append(item)
    count = sum(s["available"] for s in sources if not platform or s["platform"] == platform)
    rows = []
    total = sum(not platform or item["platform"] == platform for item in entries)
    for title, group in groups.items():
        items = [x for x in group if not platform or x["platform"] == platform]
        if len(group) < 2 or not items:
            continue
        score = sum(item["weight"] for item in items) * 100 / count
        rows.append({"title": title, "count": len(items), "global_count": len(group),
                     "global_platforms": list(dict.fromkeys(item["platform"] for item in group)),
                     "score": round(score, 3), "items": sorted(items, key=lambda x: -x["weight"])})
    rows.sort(key=lambda item: (-item["score"], -item["count"], item["title"]))
    return result | {"status": "ready", "model_name": doc["model_name"], "clustered_at": row["ts"],
                     "item_count": total, "ungrouped": total - sum(c["count"] for c in rows),
                     "truncated": len(rows) > limit, "cluster_count": len(rows), "clusters": rows[:limit]}
