"""Local semantic clustering and windowed traffic analysis for stages 2 and 3."""
import hashlib
import json
import logging
import os
import re
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from functools import lru_cache
from importlib.util import find_spec
from math import expm1, fsum, log1p
from typing import Literal

from .adapters.base import HASHTAG, HASHTAG_WORD, normalized_tags, valid_id, work_url
from .analytics import bucket_at, empty_bucket, lifecycle_fields, normalized_index, range_start, work_buckets
from .creator_metrics import TopicDynamics, author_key
from .db import CLUSTER_RESONANCE_COLUMNS, HOUR, now_ts, safe_url

CPU_MODEL = "BAAI/bge-small-zh-v1.5"
GPU_MODEL = "Qwen/Qwen3-Embedding-0.6B"
LEXICAL_MODEL = "hashed-tf-v1"
ClusterSort = Literal["resonance", "total", "cross_platform", "spike", "discussion"]
DriveType = Literal["group_resonance", "single_hit", "mixed", "quiet"]
DRIVE_LABELS = {"group_resonance": "群体共振", "single_hit": "单作驱动", "mixed": "头部带动", "quiet": "存量讨论"}
QWEN_PREFIX = "Instruct: 根据讨论的具体新闻事件或创作母题进行聚类，忽略情绪化感叹词\nQuery: "
INSTALL_GUIDANCE = "安装 CPU 语义依赖：python -m pip install -r requirements-cluster.txt"
WORDS = re.compile(r"[a-z][a-z0-9]*(?:[.+-][a-z0-9]+)*|[\u3400-\u9fff]+", re.I)
STOPWORDS = frozenset("""这个 那个 什么 怎么 如何 为什么 还是 就是 不是 没有 可以 真的 其实
    已经 现在 今天 以及 大家 一起 一个 一下 各位 终于 直接 竟然 震惊 离谱 哈哈哈
    家人们 绝绝子 太强了 视频 投稿 个人 原创 分享 必看 点赞 关注 收藏 三连 欢迎
    教你 关于 一种 自己 你的 我的 我们 你们 they the and for with from this""".split())
logger = logging.getLogger(__name__)


class ClusteringBusy(RuntimeError):
    pass


class ClusteringUnavailable(RuntimeError):
    pass


def qwen_gpu_available() -> bool:
    """Check the local GPU prerequisites without importing the encoder or loading weights."""
    try:
        if find_spec("sentence_transformers") is None:
            return False
        import torch

        return torch.cuda.is_available()
    except (ImportError, OSError, RuntimeError, ValueError):
        return False


def prefer_qwen():
    return os.environ.get("RADAR_DEVICE", "auto").lower() != "cpu" and qwen_gpu_available()


def qwen_batch_size(torch):
    override = os.environ.get("RADAR_GPU_BATCH_SIZE", "")
    if override.isdecimal() and 1 <= int(override) <= 64:
        return int(override)
    try:
        free, _ = torch.cuda.mem_get_info()
        return 8 if free >= 6 * 2**30 else 4 if free >= 4 * 2**30 else 2
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return 2


def clean_display_title(title):
    text = " ".join(HASHTAG.sub(" ", title).split()).strip(" #＃·-_—:：,，。！!|｜")
    return text if len(text) <= 26 else text[:25].rstrip(" ，、：·-_—|｜") + "…"


@lru_cache(maxsize=1)
def chinese_segmenter():
    try:
        import jieba
    except ImportError:
        return None
    return jieba.lcut


def zh_hashtag_tokenizer(text):
    text = text.lower()
    tokens = [f"#{tag}" for tag in HASHTAG.findall(text)]
    cut = chinese_segmenter()
    for word in WORDS.findall(HASHTAG.sub(" ", text)):
        if word.isascii():
            parts = [word]
        elif cut:
            parts = cut(word, HMM=False)
        else:
            parts = [word[i:i + 2] for i in range(len(word) - 1)]
        tokens.extend(part for part in parts if len(part) > 1 and part not in STOPWORDS)
    return tokens


def document_text(work):
    tags = normalized_tags(json.loads(work["tags_json"] or "[]") or [])
    tag_line = " ".join(f"#{tag}" if re.fullmatch(HASHTAG_WORD, tag) else f"#{tag}#" for tag in tags)
    return "\n".join(dict.fromkeys(text for raw in (work["title"], tag_line, work["description"])
                                  if raw and (text := " ".join(raw.split()))))


def unit_vectors(vectors):
    import numpy as np

    vectors = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(vectors, axis=-1, keepdims=True)
    return vectors / np.where(norms > 0, norms, 1)


def lexical_vectors(texts):
    import numpy as np

    vectors = np.zeros((len(texts), 1024), dtype=np.float32)
    for row, text in zip(vectors, texts):
        for term in zh_hashtag_tokenizer(text):
            key = int.from_bytes(hashlib.blake2s(term.encode(), digest_size=4).digest(), "little")
            row[key % len(row)] += 1
    return np.log1p(vectors)


def cohesive_groups(vectors, fine, coarse, works, min_cluster_size):
    import numpy as np

    groups = []
    for label in sorted(set(fine) - {-1}):
        indices = np.flatnonzero(fine == label)
        authors = Counter(key for i in indices if (key := author_key(works[i])))
        if len(indices) < min_cluster_size or not authors:
            continue
        subset = vectors[indices]
        centroid = unit_vectors(subset.mean(axis=0))
        similarities = np.clip(subset @ centroid, -1, 1)
        mean = float(similarities.mean())
        if mean < 0.62:
            continue
        medoid = int(indices[similarities.argmax()])
        macro_votes = Counter(int(coarse[i]) for i in indices)
        macro = macro_votes.most_common(1)[0][0]
        groups.append({"label": int(label), "indices": indices, "centroid": centroid, "similarities": similarities,
                       "cohesion_score": mean, "medoid": medoid, "macro": macro,
                       "unique_authors": len(authors), "work_count": len(indices)})
    return groups


def recover_noise(conn, topic_id, model_name, now, vectors, fine, coarse, works, groups, minimum):
    """Return only unassigned prior members to a surviving, independently detected core."""
    import numpy as np
    from .event_history import align

    if not groups or not np.any(fine == -1):
        return groups
    prior = {(p, k): cid for p, k, cid in conn.execute("""SELECT m.platform,m.work_id,m.cluster_id
        FROM cluster_members m JOIN discovered_clusters c USING(cluster_id,topic_id)
        WHERE m.topic_id=? AND c.model_name=? AND c.status='active' AND m.similarity>=.8
        AND m.updated_at BETWEEN ? AND ?""", (topic_id, model_name, now-6*HOUR, now))}
    if not prior:
        return groups
    keys = [(w["platform"], w["work_id"]) for w in works]
    for group in groups:
        group["keys"] = [keys[i] for i in group["indices"]]
    matches, _ = align(conn, topic_id, groups, model_name, now)
    cores = {cid: i for i, cid in matches.items()
             if sum(prior.get(k) == cid for k in groups[i]["keys"]) >= 2}
    candidates = [i for i in np.flatnonzero(fine == -1) if prior.get(keys[i]) in cores]
    if not candidates:
        return groups
    similarities = vectors[candidates] @ np.stack([g["centroid"] for g in groups]).T
    labels = fine.copy()
    for i, row in zip(candidates, similarities):
        target = cores[prior[keys[i]]]
        if row[target] >= .8 and row[target] == row.max() and np.count_nonzero(row == row.max()) == 1:
            labels[i] = groups[target]["label"]
    if np.array_equal(labels, fine):
        return groups
    return cohesive_groups(vectors, labels, coarse, works, minimum)


def align_centroids(groups, existing, threshold=0.80):
    import numpy as np

    pairs = []
    for index, group in enumerate(groups):
        vector = group["centroid"]
        for old in existing:
            if old["dim"] == len(vector):
                score = float(vector @ np.frombuffer(old["centroid"], dtype="<f4"))
                if score >= threshold:
                    pairs.append((score, index, old["cluster_id"]))
    matches, used = {}, set()
    for _, index, cluster_id in sorted(pairs, key=lambda pair: (-pair[0], pair[1], pair[2])):
        if index not in matches and cluster_id not in used:
            matches[index] = cluster_id
            used.add(cluster_id)
    return matches


def traffic_rollup(histories, keys, now):
    buckets = defaultdict(dict)
    authors = defaultdict(set)
    platform_scores = Counter()
    current = bucket_at(now, HOUR)
    last_measured = -1
    growth = Counter()
    measured = set()
    for key in keys:
        work, totals, deltas = histories[key]
        platform = work["platform"]
        last_measured = max(last_measured, max(deltas, default=-1))
        for ts in totals.keys() | deltas.keys():
            changes = deltas.get(ts, {})
            if "engagement" in changes:
                measured.add(ts)
            row = buckets[ts].setdefault(platform, empty_bucket(platform, ts))
            for metric in ("engagement", "views", "comments"):
                row[f"delta_{metric}"] += changes.get(metric, 0)
            if (author := author_key(work)) is not None:
                authors[ts].add(author)
    series = []
    for ts, platforms in sorted(buckets.items()):
        if ts > last_measured:
            break
        scores = {platform: normalized_index(platform, row) for platform, row in platforms.items()}
        deltas = [sum(row[f"delta_{metric}"] for row in platforms.values())
                  for metric in ("engagement", "views", "comments")]
        if current - 24 * HOUR <= ts <= current:
            platform_scores.update(scores)
        growth[ts] = deltas[0]
        series.append((ts, *deltas, max(scores.values()), len(authors[ts])))
    # Use complete hourly buckets so a partially observed current hour cannot suppress a spike.
    recent = sum(growth[ts] for ts in range(current - 2 * HOUR, current, HOUR)) / 2
    baseline = sum(growth[ts] for ts in range(current - 8 * HOUR, current - 2 * HOUR, HOUR)) / 6
    full = all(ts in measured for ts in range(current - 8 * HOUR, current, HOUR))
    ratio = round(recent / baseline, 3) if baseline > 0 and full else None
    leading = max(platform_scores, key=platform_scores.get) if any(platform_scores.values()) else ""
    return series, ratio, leading


class ZeroCostTopicEngine:
    def __init__(self, db, *, min_cluster_size=5):
        if min_cluster_size < 2:
            raise ValueError("最小聚类大小必须至少为 2")
        self.db = db
        self.min_cluster_size = min_cluster_size

    def _encode(self, model_name, texts):
        if model_name == CPU_MODEL:
            from fastembed import TextEmbedding

            model = TextEmbedding(CPU_MODEL, threads=min(4, os.cpu_count() or 1),
                                  providers=["CPUExecutionProvider"])
            return unit_vectors(list(model.embed(texts, batch_size=32)))
        if model_name == GPU_MODEL:
            import torch
            from sentence_transformers import SentenceTransformer

            if not torch.cuda.is_available():
                raise ClusteringUnavailable("CUDA 不可用")
            model = None
            try:
                try:
                    model = SentenceTransformer(GPU_MODEL, device="cuda", model_kwargs={"dtype": torch.float16},
                                                trust_remote_code=False)
                except TypeError:
                    model = SentenceTransformer(GPU_MODEL, device="cuda",
                                                model_kwargs={"torch_dtype": torch.float16}, trust_remote_code=False)
                model.max_seq_length = 512
                batch = qwen_batch_size(torch)
                while True:
                    try:
                        return model.encode(texts, prompt=QWEN_PREFIX, batch_size=batch, normalize_embeddings=True,
                                            show_progress_bar=False, convert_to_numpy=True)
                    except RuntimeError as exc:
                        if batch <= 1 or "out of memory" not in str(exc).lower():
                            raise
                    batch //= 2
                    torch.cuda.empty_cache()
            finally:
                del model
                torch.cuda.empty_cache()
        return lexical_vectors(texts)

    def _embeddings(self, works, model_name, token, now):
        import numpy as np

        with self.db.connect() as conn:
            existing = {(row["platform"], row["work_id"]): row for row in conn.execute("""
                SELECT e.* FROM work_embeddings e JOIN topic_works tw USING(platform,work_id)
                WHERE tw.topic_id=? AND model_name=?""", (works[0]["topic_id"], model_name))}
        keys = [(work["platform"], work["work_id"]) for work in works]
        changed = []
        for work, key in zip(works, keys):
            doc = document_text(work)
            if key not in existing or existing[key]["doc_text"] != doc:
                changed.append((work, doc))
        if changed:
            documents = [doc for _, doc in changed]
            encoded = np.asarray(self._encode(model_name, documents), dtype="<f4")
            if encoded.ndim != 2 or len(encoded) != len(changed) or not encoded.shape[1] or not np.isfinite(encoded).all():
                raise ClusteringUnavailable("编码器返回了无效向量")
            if model_name != LEXICAL_MODEL:
                encoded = unit_vectors(encoded).astype("<f4", copy=False)
            rows = [(work["platform"], work["work_id"], model_name, work["author"],
                     clean_display_title(work["title"]), doc, vector.tobytes(), len(vector), now)
                    for (work, doc), vector in zip(changed, encoded)]
            with self.db.connect(write=True) as conn:
                self._renew(conn, token)
                conn.executemany("INSERT OR REPLACE INTO work_embeddings VALUES (?,?,?,?,?,?,?,?,?)", rows)
            for platform, work_id, _, _, title, doc, vector, _, _ in rows:
                existing[platform, work_id] = {"clean_title": title, "doc_text": doc, "vector": vector}
        records = [existing[key] for key in keys]
        vectors = np.stack([np.frombuffer(row["vector"], dtype="<f4") for row in records])
        if model_name == LEXICAL_MODEL:
            idf = 1 + np.log((1 + len(vectors)) / (1 + np.count_nonzero(vectors, axis=0)))
            vectors = unit_vectors(vectors * idf)
        return vectors, records, len(changed)

    def _labels(self, vectors):
        import numpy as np

        fine = np.full(len(vectors), -1, dtype=int)
        coarse = fine.copy()
        eligible = np.any(vectors, axis=1)
        vectors = vectors[eligible]
        n = len(vectors)
        if n < self.min_cluster_size:
            return fine, coarse, "insufficient-works", None
        if np.all(vectors == vectors[0]):
            fine[eligible] = 0
            return fine, coarse, "identical-vectors", None
        try:
            from evoc import EVoC
        except ImportError:
            from sklearn.cluster import DBSCAN

            fine[eligible] = DBSCAN(eps=0.38, min_samples=self.min_cluster_size, metric="cosine").fit_predict(vectors)
            return fine, coarse, "cosine-dbscan", None
        from numba import get_num_threads, set_num_threads

        threads = get_num_threads()
        clusterer = EVoC(base_min_cluster_size=self.min_cluster_size, max_layers=2, random_state=42,
                         n_neighbors=min(15, n - 1), min_samples=min(5, self.min_cluster_size, n - 1),
                         node_embedding_dim=min(4, vectors.shape[1]))
        model = self._topic_model(clusterer)
        try:
            set_num_threads(min(threads, 4))
            if model is None:
                clusterer.fit_predict(vectors)
            else:
                # Drive Turftopic's configured fit steps directly to retain both density layers
                # and apply soft memberships after the cohesion gate.
                reduced = model.dimensionality_reduction.fit_transform(vectors)
                model.clustering.fit_predict(reduced)
        finally:
            set_num_threads(threads)
        layers = clusterer.cluster_layers_
        fine[eligible] = layers[0]
        if len(layers) > 1:
            coarse[eligible] = layers[-1]
        return fine, coarse, "EVoC", model

    def _topic_model(self, clusterer):
        from sklearn.feature_extraction.text import CountVectorizer
        from sklearn.preprocessing import FunctionTransformer

        try:
            from turftopic import ClusteringTopicModel
        except (ImportError, OSError, RuntimeError):
            return None
        return ClusteringTopicModel(encoder=self, vectorizer=CountVectorizer(
            tokenizer=zh_hashtag_tokenizer, token_pattern=None, min_df=2), clustering=clusterer,
            dimensionality_reduction=FunctionTransformer(), feature_importance="soft-c-tf-idf")

    def _keywords(self, documents, vectors, groups, model):
        import numpy as np
        from sklearn.feature_extraction.text import CountVectorizer

        if not groups:
            return
        vectorizer = model.vectorizer if model is not None else CountVectorizer(
            tokenizer=zh_hashtag_tokenizer, token_pattern=None, min_df=2)
        try:
            terms = vectorizer.fit_transform(documents)
        except ValueError as exc:
            if not any(message in str(exc) for message in ("empty vocabulary", "After pruning", "max_df corresponds")):
                raise
            for group in groups:
                group["keywords"] = []
            return
        weights = np.zeros((len(vectors), len(groups) + 1), dtype=np.float32)
        weights[:, -1] = 1
        for i, group in enumerate(groups):
            idx = group["indices"]
            weights[idx, i] = np.maximum(group["similarities"], 0)
            weights[idx, -1] = 1 - weights[idx, i]
        if model is not None:
            from turftopic.feature_importance import soft_ctf_idf

            scores = soft_ctf_idf(weights, terms)
        else:
            frequency = weights.T @ terms
            eps = np.finfo(float).eps
            tf = frequency / (frequency.sum(axis=1, keepdims=True) + eps)
            scores = tf * np.log(len(documents) / (frequency.sum(axis=0) + eps))
        vocabulary = vectorizer.get_feature_names_out()
        for group, row in zip(groups, scores):
            group["keywords"] = [str(vocabulary[i]) for i in np.argsort(-row, kind="stable")[:4] if row[i] > 0]

    def encode(self, documents, **_):
        # ClusteringTopicModel requires an encoder interface. This path always receives cached vectors.
        raise RuntimeError("话题模型使用预计算的语义向量")

    @staticmethod
    def _renew(conn, token):
        if not conn.execute("UPDATE tracker_clustering SET expires_at=? WHERE id=1 AND token=?",
                            (now_ts() + HOUR, token)).rowcount:
            raise ClusteringBusy("语义聚类运行状态已变更，请重试")

    def run(self, topic_id, *, prefer_gpu_qwen=None, window_hours=72, now=None):
        if window_hours < 1:
            raise ValueError("聚类窗口必须至少为 1 小时")
        topic = self.db.topic(topic_id)
        if topic is None:
            raise LookupError("话题不存在")
        with self.lease() as token:
            return self._run(topic, token, prefer_gpu_qwen, window_hours, now_ts() if now is None else now)

    @contextmanager
    def lease(self):
        token = uuid.uuid4().hex
        with self.db.connect(write=True) as conn:
            start = now_ts()
            if not conn.execute("""INSERT INTO tracker_clustering VALUES (1,?,?)
                ON CONFLICT(id) DO UPDATE SET token=excluded.token,expires_at=excluded.expires_at
                WHERE tracker_clustering.expires_at<=?""", (token, start + HOUR, start)).rowcount:
                raise ClusteringBusy("正在运行语义聚类，请稍后重试")
        try:
            yield token
        finally:
            with self.db.connect(write=True) as conn:
                conn.execute("DELETE FROM tracker_clustering WHERE id=1 AND token=?", (token,))

    def _run(self, topic, token, prefer_gpu, window_hours, now):
        try:
            import sklearn  # noqa: F401
        except ImportError:
            raise ClusteringUnavailable(INSTALL_GUIDANCE) from None
        lower = max(0, bucket_at(now - window_hours * HOUR, HOUR))
        with self.db.connect() as conn:
            rows = [dict(row) for row in conn.execute("""SELECT w.*,tw.topic_id,tw.added_at,tw.last_tracked_at,
                m.description,m.tags_json,m.author_id FROM topic_works tw JOIN tracked_works w USING(platform,work_id)
                LEFT JOIN work_semantic_metadata m USING(platform,work_id)
                WHERE tw.topic_id=? ORDER BY w.platform,w.work_id""", (topic["id"],))
                if row["platform"] in topic["platforms"]]
        recent = [row for row in rows if max(row["added_at"], row["last_tracked_at"], row["last_seen"]) >= lower]
        if len(recent) < 2 * self.min_cluster_size:
            recent, lower = rows, 0
        guidance, groups, cached, computed = [], [], 0, 0
        model_name, engine = "", ""
        if len(recent) >= self.min_cluster_size:
            if prefer_gpu is None:
                prefer_gpu = prefer_qwen()
            models = (GPU_MODEL, CPU_MODEL, LEXICAL_MODEL) if prefer_gpu else (CPU_MODEL, LEXICAL_MODEL)
            for model_name in models:
                try:
                    vectors, records, computed = self._embeddings(recent, model_name, token, now)
                except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
                    if isinstance(exc, ClusteringBusy) or model_name == LEXICAL_MODEL:
                        raise
                    logger.info("Local encoder %s unavailable (%s)", model_name, type(exc).__name__)
                    guidance.append("Qwen GPU 不可用，请检查 CUDA、模型缓存和 requirements-gpu.txt。"
                                    if model_name == GPU_MODEL else INSTALL_GUIDANCE + "，或检查本地模型缓存。")
                else:
                    break
            cached = len(recent) - computed
            fine, coarse, engine, model = self._labels(vectors)
            groups = cohesive_groups(vectors, fine, coarse, recent, self.min_cluster_size)
            with self.db.connect() as conn:
                groups = recover_noise(conn, topic["id"], model_name, now, vectors, fine, coarse, recent,
                                       groups, self.min_cluster_size)
            # Keep sparse corpora usable even when no term occurs in two documents.
            self._keywords([row["doc_text"] for row in records], vectors, groups, model)
            if model is not None:
                engine += " + Turftopic"
            for group in groups:
                title = records[group["medoid"]]["clean_title"]
                group["title"] = title or clean_display_title(" ".join(group["keywords"])) or "未命名子话题"
        else:
            engine = "insufficient-works"
        keys = [(row["platform"], row["work_id"]) for row in recent]
        available = set(keys)
        with self.db.connect() as conn:
            upper = bucket_at(now, HOUR) + HOUR
            histories = {(work["platform"], work["work_id"]): (work, totals, growth)
                         for work, totals, growth in work_buckets(conn, topic, topic["platforms"], HOUR,
                             min(lower, range_start("24h", HOUR, now)), upper, observed_through=now,
                             include_creators=True)
                         if (work["platform"], work["work_id"]) in available}
            dynamics = TopicDynamics(conn, topic, now)
        for group in groups:
            group["keys"] = [keys[i] for i in group["indices"]]
            group["metrics"] = dynamics.metrics(group["keys"])
            stats, (_, _, group["series"]) = cluster_activity(histories, dict.fromkeys(group["keys"], 0),
                                                               range_start("24h", HOUR, now), now, dynamics,
                                                               group["metrics"])
            group.update(spike_ratio=stats["spike_ratio"] if stats["spike_ratio"] is not None else 1.0, leading_platform=stats["leading_platform"])
            stats["platform_breakdown_json"] = json.dumps(stats["platform_breakdown"], ensure_ascii=False)
            group["resonance"] = tuple(stats[key] for key in CLUSTER_RESONANCE_COLUMNS)
        with self.db.connect(write=True) as conn:
            self._renew(conn, token)
            self._save(conn, topic["id"], groups, keys, histories, model_name, engine, lower, window_hours,
                       " ".join(guidance), now)
        with self.db.connect() as conn:
            result = cluster_view(conn, topic, "24h", 100, now, dynamics=dynamics, include_rankings=True,
                                  snapshots={group["id"]: group["metrics"] for group in groups})
        return result | {"embeddings_computed": computed, "embeddings_cached": cached}

    def _save(self, conn, topic_id, groups, keys, histories, model_name, engine, lower, window_hours, guidance, now):
        existing = {row["cluster_id"]: row for row in conn.execute("""SELECT * FROM discovered_clusters
            WHERE topic_id=? AND model_name=? AND status='active'""", (topic_id, model_name))}
        from .event_history import align, save_history
        matches, edges = align(conn, topic_id, groups, model_name, now)
        conn.execute("UPDATE discovered_clusters SET status='inactive' WHERE topic_id=? AND status='active'", (topic_id,))
        conn.execute("DELETE FROM cluster_members WHERE topic_id=?", (topic_id,))
        memberships = dict.fromkeys(keys, (-1, 0.0))
        macros = defaultdict(list)
        resonance_columns = ",".join(CLUSTER_RESONANCE_COLUMNS)
        resonance_assignments = ",".join(f"{key}=?" for key in CLUSTER_RESONANCE_COLUMNS)
        resonance_slots = ",".join("?" for _ in CLUSTER_RESONANCE_COLUMNS)
        for i, group in enumerate(groups):
            vector = group["centroid"]
            values = (json.dumps(group["keywords"], ensure_ascii=False), group["title"], vector.astype("<f4").tobytes(),
                      len(vector), group["cohesion_score"], group["work_count"], group["unique_authors"],
                      group["spike_ratio"], group["leading_platform"], now, json.dumps(group["metrics"], ensure_ascii=False),
                      *group["resonance"])
            cluster_id = matches.get(i)
            if cluster_id is not None:
                conn.execute(f"""UPDATE discovered_clusters SET model_name=?,keywords_json=?,display_title=?,centroid=?,dim=?,
                    cohesion_score=?,work_count=?,unique_authors=?,spike_ratio=?,leading_platform=?,last_active=?,metrics_json=?,
                    {resonance_assignments},status='active' WHERE cluster_id=?""", (model_name, *values, cluster_id))
            else:
                cluster_id = conn.execute(f"""INSERT INTO discovered_clusters
                    (keywords_json,display_title,centroid,dim,cohesion_score,work_count,unique_authors,spike_ratio,
                     leading_platform,last_active,metrics_json,{resonance_columns},topic_id,model_name,first_seen)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,{resonance_slots},?,?,?)""", (*values, topic_id, model_name, now)).lastrowid
            group["id"] = cluster_id
            macros[group["macro"]].append(group)
            memberships.update((key, (cluster_id, float(sim))) for key, sim in zip(group["keys"], group["similarities"]))
            conn.execute("DELETE FROM cluster_timeseries WHERE cluster_id=? AND bucket_ts>=?", (cluster_id, lower))
            conn.executemany("""INSERT OR REPLACE INTO cluster_timeseries VALUES (?,?,?,?,?,?,?)""",
                             ((cluster_id, *point) for point in group["series"] if point[0] >= lower))
        conn.executemany("INSERT INTO cluster_members VALUES (?,?,?,?,?,?)",
                         ((topic_id, *key, *assignment, now) for key, assignment in memberships.items()))
        used_macros = set()
        next_macro = conn.execute("""SELECT COALESCE(MAX(macro_group),0)+1 FROM discovered_clusters
            WHERE topic_id=?""", (topic_id,)).fetchone()[0]
        for macro, members in sorted(macros.items(), key=lambda item: (-sum(g["work_count"] for g in item[1]), item[0])):
            old_macros = Counter(existing[g["id"]]["macro_group"] for g in members if g["id"] in existing)
            macro_id = 0
            if macro >= 0:
                macro_id = next((old for old, _ in old_macros.most_common() if old and old not in used_macros), next_macro)
                if macro_id == next_macro:
                    next_macro += 1
            used_macros.add(macro_id)
            representative = max(members, key=lambda group: group["work_count"])
            label = "未归并" if not macro_id else " · ".join(representative["keywords"][:2]) or representative["title"]
            conn.executemany("UPDATE discovered_clusters SET macro_group=?,macro_label=? WHERE cluster_id=?",
                             ((macro_id, label, group["id"]) for group in members))
            series, _, _ = traffic_rollup(histories, [key for group in members for key in group["keys"]], now)
            conn.execute("DELETE FROM macro_timeseries WHERE topic_id=? AND macro_group=? AND bucket_ts>=?",
                         (topic_id, macro_id, lower))
            conn.executemany("INSERT OR REPLACE INTO macro_timeseries VALUES (?,?,?,?,?,?,?,?)",
                             ((topic_id, macro_id, *point) for point in series if point[0] >= lower))
        conn.execute("INSERT OR REPLACE INTO topic_cluster_state VALUES (?,?,?,?,?,?,?)",
                     (topic_id, now, engine, model_name, lower, window_hours, guidance))
        save_history(conn, topic_id, now, model_name, groups, edges)


def traffic_series(series, lower, limit=72):
    rows = [row for row in series if row[0] >= lower]
    if len(rows) > limit:
        # Keep the local peak of each time slice, including both ends of the curve.
        interior, sections = len(rows) - 2, limit - 2
        rows = [rows[0], *(max(rows[1 + i * interior // sections:1 + (i + 1) * interior // sections],
                               key=lambda row: row[4]) for i in range(sections)), rows[-1]]
    return [{"ts": ts, "value": round(value, 3), "delta_engagement": round(delta, 2),
             "delta_views": round(views, 2), "delta_comments": round(comments, 2), "active_authors": authors}
            for ts, delta, views, comments, value, authors in rows]


def member_activity(conn, topic, lower, now, members):
    upper = bucket_at(now, HOUR) + HOUR
    return {(work["platform"], work["work_id"]): (work, totals, growth)
            for work, totals, growth in work_buckets(conn, topic, topic["platforms"], HOUR,
                min(lower, range_start("24h", HOUR, now)), upper, observed_through=now, include_creators=True)
            if (work["platform"], work["work_id"]) in members}


def ranked_works(histories, members, lower):
    works = []
    for key, similarity in members.items():
        if key not in histories:
            continue
        work, _, growth = histories[key]
        deltas = {f"delta_{metric}": fsum(row.get(metric, 0) for ts, row in growth.items() if ts >= lower)
                  for metric in ("engagement", "views", "comments")}
        url = safe_url(work["url"])
        if (not url or "*" in url) and valid_id(*key):
            url = work_url(*key)
        works.append({field: work[field] for field in ("platform", "work_id", "title", "author")}
                     | deltas | {"url": url, "similarity": round(similarity, 4)})
    return sorted(works, key=lambda row: (-row["delta_engagement"], -row["delta_views"], -row["similarity"],
                                          row["platform"], row["work_id"]))


def drive_stats(works, authors, growing_authors, breakdown, spike, lifecycle_stage):
    deltas = sorted((work["delta_engagement"] for work in works), reverse=True)
    total = fsum(deltas)
    top1 = deltas[0] / total if total > 0 else None
    top3 = fsum(deltas[:3]) / total if total > 0 else None
    growing = sum(value > 0 for value in deltas)
    crowd = max(0.0, total - max(deltas, default=0.0))
    platforms = len(breakdown)
    growing_platforms = sum(row["delta_engagement"] > 0 for row in breakdown.values())
    spread = 1 - max(row["share_delta"] for row in breakdown.values()) if total > 0 and platforms >= 2 else 0.0
    kind = "quiet"
    if total > 0:
        if top1 >= .70 or growing == 1:
            kind = "single_hit"
        elif growing_authors >= 2 and ((top1 < .60 and growing >= 3) or
                                       (top1 < .70 and growing >= 5 and growing_platforms >= 2)):
            kind = "group_resonance"
        else:
            kind = "mixed"
    label = DRIVE_LABELS[kind]
    heat, verdict = 0.0, label
    if total > 0:
        # Logarithmic inputs with smooth saturation. Crowd growth carries four times the weight of raw growth.
        momentum = max(log1p(max(0.0, (spike or 0) - 1.2)), log1p(1.0) if lifecycle_stage == "exploding" else 0.0)
        strength = (.105 * log1p(crowd) + .026 * log1p(total) + .045 * log1p(authors)
                    + .04 * log1p(growing) + .70 * spread + .08 * momentum)
        heat = -100 * expm1(-strength)
        if kind == "single_hit":
            heat *= .55 + .10 * (1 - top1) / .30
            verdict = f"单作驱动（Top1 占 {top1:.1%}），勿误判为全网趋势"
        elif kind == "group_resonance":
            verdict = f"{growing_platforms} 平台群体共振 · {growing_authors} 位作者齐涨"
        else:
            verdict = f"头部带动（Top1 占 {top1:.1%}） · {growing} 件作品增长"
    return {"total_delta_engagement": total, "delta_engagement": total, "drive_type": kind, "drive_label": label,
            "top1_work_share": top1, "top3_work_share": top3, "active_growing_works": growing,
            "active_growing_platforms": growing_platforms, "growing_authors": growing_authors,
            "non_top1_delta_engagement": crowd, "distinct_platforms": platforms, "platform_breakdown": breakdown,
            "non_leading_platform_share": spread, "resonance_heat_score": round(heat, 2), "heat_verdict": verdict}


def activity_scope(histories, works, breakdown, now, dynamics, metrics=None):
    keys = [(work["platform"], work["work_id"]) for work in works]
    authors = Counter(author for key in keys if (author := author_key(histories[key][0])))
    growing_authors = {author for work, key in zip(works, keys) if work["delta_engagement"] > 0
                       and (author := author_key(histories[key][0]))}
    series, spike, leading = traffic_rollup(histories, keys, now)
    metrics = dynamics.metrics(keys) if metrics is None else metrics
    stats = drive_stats(works, len(authors), len(growing_authors), breakdown, spike, metrics["lifecycle_stage"])
    return stats | lifecycle_fields(metrics) | {
        "work_count": len(keys), "unique_authors": len(authors), "spike_ratio": spike, "leading_platform": leading,
        "top_author_share": round(max(authors.values(), default=0) / len(keys), 4) if keys else 0,
        "delta_views": fsum(work["delta_views"] for work in works),
        "delta_comments": fsum(work["delta_comments"] for work in works),
    }, series


def cluster_activity(histories, members, lower, now, dynamics, metrics=None):
    works = ranked_works(histories, members, lower)
    by_platform = defaultdict(list)
    for work in works:
        by_platform[work["platform"]].append(work)
    total = fsum(work["delta_engagement"] for work in works)
    breakdown = {}
    for platform, items in by_platform.items():
        delta = fsum(work["delta_engagement"] for work in items)
        authors = {author for work in items if (author := author_key(histories[platform, work["work_id"]][0]))}
        breakdown[platform] = {
            "works": len(items), "authors": len(authors), "delta_engagement": delta,
            "delta_views": fsum(work["delta_views"] for work in items),
            "share_works": len(items) / len(works), "share_delta": delta / total if total > 0 else 0.0,
        }
        for work in items:
            work["share_of_cluster_delta"] = work["delta_engagement"] / total if total > 0 else None
    stats, series = activity_scope(histories, works, breakdown, now, dynamics, metrics)
    return stats, (works, by_platform, series)


def cluster_works(conn, topic, cluster_id, period="24h", limit=20, offset=0, now=None, *, platform=""):
    now = now_ts() if now is None else now
    lower = range_start(period, HOUR, now)
    cluster = conn.execute("""SELECT display_title FROM discovered_clusters
        WHERE topic_id=? AND cluster_id=? AND status='active'""", (topic["id"], cluster_id)).fetchone()
    if cluster is None:
        raise LookupError("子话题不存在或已退出当前聚类")
    members = {(row["platform"], row["work_id"]): row["similarity"] for row in conn.execute("""
        SELECT platform,work_id,similarity FROM cluster_members WHERE topic_id=? AND cluster_id=?""",
        (topic["id"], cluster_id))}
    histories = member_activity(conn, topic, lower, now, members)
    dynamics = TopicDynamics(conn, topic, now)
    stats, (works, by_platform, _) = cluster_activity(histories, members, lower, now, dynamics)
    selected = by_platform.get(platform, []) if platform else works
    return stats | {"topic_id": topic["id"], "cluster_id": cluster_id, "display_title": cluster["display_title"],
                    "range": period, "platform": platform, "total": len(selected), "offset": offset,
                    "items": selected[offset:offset + limit]}


def rank_clusters(clusters, sort):
    fields = {
        "resonance": ("resonance_heat_score", "delta_engagement", "work_count"),
        "cross_platform": ("active_growing_platforms", "resonance_heat_score", "delta_engagement", "work_count"),
        "total": ("delta_engagement", "work_count"),
        "spike": ("spike_ratio", "delta_engagement", "work_count"),
        "discussion": ("growing_authors", "active_growing_works", "delta_engagement"),
    }[sort]
    return sorted(clusters, key=lambda row: (*(-row[key] if row[key] is not None else float("inf") for key in fields), row["cluster_id"]))


def ranking_entry(row):
    keys = ("display_title", "cluster_id", "resonance_heat_score", "drive_label", "drive_type", "work_count",
            "unique_authors", "growing_authors", "delta_engagement", "delta_views", "spike_ratio", "lifecycle_label", "top1_work_share",
            "platform_breakdown", "heat_verdict", "active_growing_platforms")
    return {key: row[key] for key in keys} | {"title": row["display_title"]}


def cluster_view(conn, topic, period="24h", limit=20, now=None, *, platform="", sort="resonance", drive_type=None,
                 include_series=True, dynamics=None, snapshots=None, include_rankings=False):
    now = now_ts() if now is None else now
    lower = range_start(period, HOUR, now)
    topic_id = topic["id"]
    state = conn.execute("SELECT * FROM topic_cluster_state WHERE topic_id=?", (topic_id,)).fetchone()
    dynamics = TopicDynamics(conn, topic, now) if dynamics is None else dynamics
    platforms = dict.fromkeys(("", *topic["platforms"]))
    boards = {name: [] for name in platforms}
    result = {"topic_id": topic_id, "range": period, "platform": platform, "sort": sort, "drive_type": drive_type,
              "engine": None, "model_name": None, "gpu_available": qwen_gpu_available(),
              "prefer_gpu": prefer_qwen(), "ranking_scope": "overall" if not platform or sort == "cross_platform" else "platform_stats",
              "membership_basis": "最近一次聚类的成员，按所选范围重算增量。生命周期使用最近完整小时窗口。",
              "noise_count": 0, "total_works": 0, "noise_ratio": 0.0, **lifecycle_fields(dynamics.metrics())}
    members = defaultdict(dict)
    rows = []
    if state is not None:
        result.update({key: state[key] for key in ("engine", "model_name", "clustered_at", "window_start",
                                                   "window_hours", "guidance")})
        for row in conn.execute("SELECT * FROM cluster_members WHERE topic_id=?", (topic_id,)):
            if not platform or row["platform"] == platform:
                result["total_works"] += 1
                result["noise_count"] += row["cluster_id"] == -1
            if row["cluster_id"] != -1:
                members[row["cluster_id"]][row["platform"], row["work_id"]] = row["similarity"]
        if result["total_works"]:
            result["noise_ratio"] = round(result["noise_count"] / result["total_works"], 4)
        rows = list(conn.execute("""SELECT cluster_id,display_title,keywords_json,macro_group,macro_label,
            cohesion_score,first_seen,last_active
            FROM discovered_clusters WHERE topic_id=? AND status='active'""", (topic_id,)))
    histories = member_activity(conn, topic, lower, now, {key for group in members.values() for key in group}) if rows else {}
    details = {}
    for raw in rows:
        row = dict(raw)
        cluster_id = row["cluster_id"]
        row.update(keywords=json.loads(row.pop("keywords_json")), cohesion_score=round(row["cohesion_score"], 4))
        stats, (works, by_platform, series) = cluster_activity(histories, members[cluster_id], lower, now, dynamics,
                                                              (snapshots or {}).get(cluster_id))
        boards[""].append(row | stats)
        details[cluster_id, ""] = works, series
        for name, items in by_platform.items():
            if stats["distinct_platforms"] == 1:
                scoped, scoped_series = stats, series
            else:
                breakdown = {name: stats["platform_breakdown"][name] | {
                    "share_works": 1.0, "share_delta": float(any(work["delta_engagement"] > 0 for work in items))}}
                scoped, scoped_series = activity_scope(histories, items, breakdown, now, dynamics)
            boards[name].append(row | scoped)
            details[cluster_id, name] = items, scoped_series

    ranked = {name: rank_clusters(board, "resonance") for name, board in boards.items()}
    result["platform_summary"] = [{
        "platform": name, "label": name or "总榜", "cluster_count": len(board),
        "resonance_count": sum(row["drive_type"] == "group_resonance" for row in board),
        "single_hit_count": sum(row["drive_type"] == "single_hit" for row in board),
        "top_cluster": ranking_entry(board[0]) if board else None,
    } for name, board in ranked.items()]
    if include_rankings:
        result["rankings"] = {
            "group_resonance": [ranking_entry(row) for row in ranked[""] if row["drive_type"] == "group_resonance"][:5],
            "single_hit": [ranking_entry(row) for row in rank_clusters(boards[""], "total")
                           if row["drive_type"] == "single_hit"][:3],
            "discussion": [ranking_entry(row) for row in rank_clusters(boards[""], "discussion")[:5]],
            "platforms": {name: [ranking_entry(row) for row in board[:3]] for name, board in ranked.items()
                          if name and board},
        }

    overall = {row["cluster_id"]: row for row in boards[""]}
    selected = boards.get(platform, [])
    if sort == "cross_platform":
        # Use full-cluster scores when asking how a selected platform overlaps with cross-platform topics.
        selected = [overall[row["cluster_id"]] for row in selected
                    if overall[row["cluster_id"]]["active_growing_platforms"] >= 2 and row["delta_engagement"] > 0
                    and (not drive_type or row["drive_type"] == drive_type)]
    elif drive_type:
        selected = [row for row in selected if row["drive_type"] == drive_type]
    selected = rank_clusters(selected, sort)
    scoped_by_id = {row["cluster_id"]: row for row in boards.get(platform, [])}
    clusters, macros = [], {}
    for i, row in enumerate(selected):
        cluster_id = row["cluster_id"]
        works, series = details[cluster_id, platform]
        macro = macros.setdefault(row["macro_group"], {"macro_group": row["macro_group"], "macro_label": row["macro_label"],
                                                       "cluster_count": 0, "keys": []})
        macro["cluster_count"] += 1
        macro["keys"].extend((work["platform"], work["work_id"]) for work in works)
        if i < limit:
            cluster = overall[cluster_id] | {"top_works": works[:3]}
            if platform:
                cluster["platform_stats"] = scoped_by_id[cluster_id]
            if include_series:
                cluster["series"] = traffic_series(series, lower)
                similarities = members[cluster_id]
                if similarities:
                    # The clustering input is sorted by (platform, work_id), including medoid ties.
                    key = min(similarities, key=lambda key: (-similarities[key], key))
                    work = histories[key][0] if key in histories else {}
                    cluster["representative_work"] = {
                        "platform": key[0], "work_id": key[1], "title": work.get("title") or row["display_title"],
                    }
            clusters.append(cluster)
    for macro in macros.values():
        keys = macro.pop("keys")
        series, spike, leading = traffic_rollup(histories, keys, now)
        authors = Counter(author for key in keys if (author := author_key(histories[key][0])))
        macro.update(work_count=len(keys), unique_authors=len(authors),
                     top_author_share=round(max(authors.values(), default=0) / len(keys), 4) if keys else 0,
                     leading_platform=leading, spike_ratio=spike)
        for index, metric in enumerate(("delta_engagement", "delta_views", "delta_comments"), 1):
            macro[metric] = round(fsum(point[index] for point in series if point[0] >= lower), 2)
        if include_series:
            macro["series"] = traffic_series(series, lower)
    return result | {"cluster_count": len(selected), "clusters": clusters, "macro_groups": sorted(macros.values(),
                     key=lambda row: (-row["delta_engagement"], -row["work_count"], row["macro_group"]))}
