import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from mcp.shared.memory import create_connected_server_and_client_session

from tracker.adapters.base import MetricPoint, NormalizedWork
from tracker.clustering import (CPU_MODEL, GPU_MODEL, LEXICAL_MODEL, QWEN_PREFIX, ZeroCostTopicEngine,
                                align_centroids, clean_display_title, cluster_view, cohesive_groups, lexical_vectors,
                                document_text, qwen_gpu_available, unit_vectors, zh_hashtag_tokenizer)
from tracker.db import CLUSTER_RESONANCE_COLUMNS, DAY, HOUR, Database, maintenance_status, now_ts
from tracker.mcp_server import create_mcp
from tracker.server import create_app

METRIC_KEYS = {"new_works_velocity", "views_growth_rate", "views_per_hour", "views_growth_ratio",
               "traffic_acceleration", "acceleration_ratio", "new_authors_growth", "author_growth_rate",
               "cross_platform_spread", "active_platforms", "active_platforms_count", "enabled_platforms_count",
               "small_creator_outperformance", "outperformance_basis", "supply_growth_rate", "supply_saturation_index",
               "lifecycle_stage", "lifecycle_label", "lifecycle_reason", "window_end"}


try:
    import numpy as np
    import sklearn
except ImportError:
    np = None


class TextTests(unittest.TestCase):
    def test_qwen_probe_checks_cuda_and_package_without_importing_encoder(self):
        torch = Mock()
        with (patch.dict("sys.modules", {"torch": torch, "sentence_transformers": None}),
              patch("tracker.clustering.find_spec") as find_spec):
            find_spec.return_value = None
            self.assertFalse(qwen_gpu_available())
            torch.cuda.is_available.assert_not_called()
            find_spec.return_value = object()
            torch.cuda.is_available.return_value = False
            self.assertFalse(qwen_gpu_available())
            torch.cuda.is_available.return_value = True
            self.assertTrue(qwen_gpu_available())
            find_spec.assert_called_with("sentence_transformers")

    def test_title_cleaning_and_truncation(self):
        self.assertEqual(clean_display_title("  #AI[话题]#国产芯片推理  #DeepSeek "), "国产芯片推理")
        self.assertEqual(clean_display_title("很长的作品标题" * 5), ("很长的作品标题" * 5)[:25] + "…")
        self.assertEqual(clean_display_title("#AI #标签"), "")

    def test_tokenizer_preserves_hashtags_and_drops_social_stopwords(self):
        tokens = zh_hashtag_tokenizer("#国产芯片# 真的 太强了 中国 推理   #Gemini")
        self.assertIn("#国产芯片", tokens)
        self.assertIn("#gemini", tokens)
        self.assertIn("推理", tokens)
        self.assertNotIn("真的", tokens)
        self.assertNotIn("太强了", tokens)

    def test_document_promotes_topic_tags_and_preserves_them_as_tokens(self):
        work = {"title": "停电啦，还能做生意吗？【AI全民制作人】", "description": "浣熊开店",
                "tags_json": '["AI萌宠故事", "喵星人", "浣熊", "AI Stories", "原创", "宠物·日常"]'}
        doc = document_text(work)
        self.assertEqual(doc.splitlines(), [work["title"], "#AI萌宠故事 #喵星人 #浣熊 #AI Stories# #原创 #宠物·日常#", "浣熊开店"])
        self.assertEqual(zh_hashtag_tokenizer(doc)[:6], ["#ai萌宠故事", "#喵星人", "#浣熊", "#ai stories", "#原创", "#宠物·日常"])
        self.assertEqual(document_text(work | {"tags_json": None, "description": ""}), work["title"])


@unittest.skipIf(np is None, "install requirements-cluster.txt")
class GateTests(unittest.TestCase):
    def test_cohesion_gate_and_medoid(self):
        vectors = unit_vectors([[1, .30], [1, 0], [1, -.30], [1, .10]])
        works = [{"platform": "B站", "author": author} for author in ("甲", "乙", "丙", "乙")]
        labels = np.zeros(len(works), dtype=int)
        cluster, = cohesive_groups(vectors, labels, labels, works, 4)
        self.assertEqual(cluster["medoid"], 1)
        self.assertEqual(cluster["unique_authors"], 3)
        self.assertGreater(cluster["cohesion_score"], .96)
        self.assertEqual(cohesive_groups(np.eye(4), labels, labels, works, 4), [])
        self.assertEqual(cohesive_groups(vectors, labels, labels,
                                         [work | {"author": "甲"} for work in works], 4)[0]["unique_authors"], 1)
        self.assertEqual(cohesive_groups(vectors, labels, labels,
                                         [work | {"author": "***"} for work in works], 4), [])

    def test_alignment_is_greedy_one_to_one_and_includes_point_80(self):
        existing = [{"cluster_id": 25, "dim": 2, "centroid": np.array([1, 0], dtype="<f4").tobytes()}]
        self.assertEqual(align_centroids([{"centroid": unit_vectors([.8, .6])}], existing), {0: 25})
        groups = [{"centroid": unit_vectors([.79, .613])}]
        self.assertEqual(align_centroids(groups, existing), {})
        groups = [{"centroid": unit_vectors([.9, .4])}, {"centroid": unit_vectors([1, .01])}]
        self.assertEqual(align_centroids(groups, existing), {1: 25})

    def test_gpu_prompt_and_cache_release_on_success_and_failure(self):
        model = Mock()
        model.encode.return_value = np.eye(2, dtype=np.float32)
        torch = Mock()
        torch.cuda.is_available.return_value = True
        sentence_transformers = Mock()
        sentence_transformers.SentenceTransformer.return_value = model
        with patch.dict("sys.modules", {"torch": torch, "sentence_transformers": sentence_transformers}):
            engine = ZeroCostTopicEngine(None)
            engine._encode(GPU_MODEL, ["甲", "乙"])
            self.assertEqual(sentence_transformers.SentenceTransformer.call_args.kwargs["model_kwargs"],
                             {"dtype": torch.float16})
            self.assertEqual(model.encode.call_args.kwargs["prompt"], QWEN_PREFIX)
            self.assertTrue(model.encode.call_args.kwargs["normalize_embeddings"])
            torch.cuda.empty_cache.assert_called_once()
            model.encode.side_effect = RuntimeError("GPU failed")
            with self.assertRaises(RuntimeError):
                engine._encode(GPU_MODEL, ["甲"])
            self.assertEqual(torch.cuda.empty_cache.call_count, 2)

    def test_gpu_uses_legacy_dtype_when_constructor_rejects_dtype(self):
        torch = Mock()
        torch.cuda.is_available.return_value = True
        sentence_transformers = Mock()
        model = Mock()
        sentence_transformers.SentenceTransformer.side_effect = [TypeError("unexpected keyword dtype"), model]
        with patch.dict("sys.modules", {"torch": torch, "sentence_transformers": sentence_transformers}):
            ZeroCostTopicEngine(None)._encode(GPU_MODEL, ["甲"])
        self.assertEqual([call.kwargs["model_kwargs"]
                          for call in sentence_transformers.SentenceTransformer.call_args_list],
                         [{"dtype": torch.float16}, {"torch_dtype": torch.float16}])
        model.encode.assert_called_once()
        torch.cuda.empty_cache.assert_called_once()


class Dataset:
    def __init__(self, path):
        self.db = Database(path)
        self.db.initialize()
        self.topic = self.db.topics()[0]
        self.topic_id = self.topic["id"]
        self.now = now_ts() // HOUR * HOUR
        self.engine = ZeroCostTopicEngine(self.db, min_cluster_size=5)

    def seed(self):
        with self.db.connect(write=True) as conn:
            for i in range(10):
                work_id = f"BV1AA411{i:04d}"
                writing = i < 5
                title = ("#小说# Gemini 小说写作 实战" + str(i) if writing else "国产芯片 推理 部署 " + str(i))
                work = NormalizedWork("B站", work_id, title, f"https://www.bilibili.com/video/{work_id}?token=test",
                                      author=f"作者{i % 4}", description="小说创作和人物写作" if writing else "",
                                      tags=("长篇小说",) if writing else ())
                self.db.attach(conn, self.topic_id, work, self.now - 8 * HOUR)
                for hour in range(9):
                    count = min(hour, 6) * 10 + max(0, hour - 6) * 40
                    self.db.store_metric(conn, work.platform, work_id, self.now + (hour - 8) * HOUR,
                                         MetricPoint(likes=count, comments=count, views=10 * count), "fixture")

    @staticmethod
    def encode(_model, texts):
        return unit_vectors([[1, (i % 5 - 1) * .1, 0] if "小说" in text else [0, (i % 5 - 1) * .1, 1]
                             for i, text in enumerate(texts)])

    @staticmethod
    def labels(vectors):
        fine = np.where(vectors[:, 0] > vectors[:, 2], 0, 1)
        return fine, np.zeros(len(fine), dtype=int), "EVoC fixture", None


@unittest.skipIf(np is None, "install requirements-cluster.txt")
class PipelineTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.data = Dataset(Path(folder) / "radar.sqlite")
        self.data.seed()
        self.encode = self.enterContext(patch.object(ZeroCostTopicEngine, "_encode", side_effect=Dataset.encode))
        self.enterContext(patch.object(ZeroCostTopicEngine, "_labels", side_effect=Dataset.labels))
        self.enterContext(patch.dict("sys.modules", {"turftopic": None}))
        self.gpu_available = self.enterContext(patch("tracker.clustering.qwen_gpu_available", return_value=False))

    def test_auto_prefers_qwen_when_gpu_is_available(self):
        self.gpu_available.return_value = True
        result = self.data.engine.run(self.data.topic_id, prefer_gpu_qwen=None, now=self.data.now)
        self.assertEqual(result["model_name"], GPU_MODEL)
        self.assertTrue(result["gpu_available"])
        self.assertEqual(result["guidance"], "")
        self.encode.assert_called_once()
        self.assertEqual(self.encode.call_args.args[0], GPU_MODEL)

    def test_auto_uses_cpu_without_qwen_guidance_on_cpu_only_hosts(self):
        result = self.data.engine.run(self.data.topic_id, prefer_gpu_qwen=None, now=self.data.now)
        self.assertEqual(result["model_name"], CPU_MODEL)
        self.assertFalse(result["gpu_available"])
        self.assertEqual(result["guidance"], "")
        self.encode.assert_called_once()
        self.assertEqual(self.encode.call_args.args[0], CPU_MODEL)

    def test_explicit_cpu_uses_bge_even_when_gpu_is_available(self):
        self.gpu_available.return_value = True
        result = self.data.engine.run(self.data.topic_id, prefer_gpu_qwen=False, now=self.data.now)
        self.assertEqual(result["model_name"], CPU_MODEL)
        self.assertTrue(result["gpu_available"])
        self.assertEqual(result["guidance"], "")
        self.encode.assert_called_once()
        self.assertEqual(self.encode.call_args.args[0], CPU_MODEL)

    def test_explicit_gpu_falls_back_with_guidance(self):
        def encode(model, texts):
            if model == GPU_MODEL:
                raise RuntimeError("CUDA 不可用")
            return Dataset.encode(model, texts)

        self.encode.side_effect = encode
        result = self.data.engine.run(self.data.topic_id, prefer_gpu_qwen=True, now=self.data.now)
        self.assertEqual([call.args[0] for call in self.encode.call_args_list], [GPU_MODEL, CPU_MODEL])
        self.assertEqual(result["model_name"], CPU_MODEL)
        self.assertIn("Qwen GPU 不可用", result["guidance"])

    def test_embedding_cache_medoid_curves_macro_and_hourly_id_alignment(self):
        db, topic_id, now = self.data.db, self.data.topic_id, self.data.now
        first = self.data.engine.run(topic_id, now=now)
        self.assertEqual((first["cluster_count"], first["total_works"], first["noise_count"]), (2, 10, 0))
        self.assertEqual((first["embeddings_computed"], first["embeddings_cached"]), (10, 0))
        novel = next(row for row in first["clusters"] if "写作" in row["display_title"])
        self.assertEqual(novel["display_title"], "Gemini 小说写作 实战2")
        self.assertEqual(novel["representative_work"],
                         {"platform": "B站", "work_id": "BV1AA4110002", "title": "#小说# Gemini 小说写作 实战2"})
        self.assertIn("#小说", novel["keywords"])
        self.assertEqual(len(novel["keywords"]), 4)
        self.assertEqual(novel["work_count"], 5)
        self.assertEqual(novel["unique_authors"], 4)
        self.assertEqual(novel["top_author_share"], .4)
        self.assertEqual(novel["spike_ratio"], 4.0)
        self.assertEqual(novel["leading_platform"], "B站")
        self.assertEqual(len(novel["top_works"]), 3)
        self.assertEqual(novel["series"][-2]["delta_engagement"], 800)
        self.assertLessEqual(METRIC_KEYS, set(novel["metrics"]))
        self.assertEqual(novel["lifecycle_stage"], "exploding")
        self.assertEqual((novel["metrics"]["views_per_hour"], novel["metrics"]["small_creator_outperformance"]), (2000, 4))
        self.assertEqual(first["metrics"]["views_per_hour"], 4000)
        macro, = first["macro_groups"]
        self.assertEqual((macro["work_count"], macro["unique_authors"], macro["cluster_count"]), (10, 4, 2))
        self.assertEqual(macro["series"][-2]["delta_engagement"], 1600)
        self.assertGreater(novel["series"][-2]["value"], 0)
        self.assertNotIn("token", novel["top_works"][0]["url"])
        with db.connect() as conn:
            record = conn.execute("SELECT * FROM work_embeddings WHERE work_id=?", ("BV1AA4110000",)).fetchone()
            self.assertEqual((record["model_name"], record["dim"], len(record["vector"])), (CPU_MODEL, 3, 12))
            self.assertIn("小说创作和人物写作", record["doc_text"])
            self.assertIn("#长篇小说", record["doc_text"])
            self.assertEqual(tuple(conn.execute("SELECT COUNT(*), MAX(bucket_ts) FROM cluster_timeseries").fetchone()),
                             (16, now - HOUR))
            saved = conn.execute("SELECT * FROM discovered_clusters WHERE cluster_id=?",
                                 (novel["cluster_id"],)).fetchone()
            self.assertEqual(json.loads(saved["metrics_json"]), novel["metrics"])
            for key in CLUSTER_RESONANCE_COLUMNS.keys() - {"platform_breakdown_json"}:
                self.assertEqual(saved[key], novel[key])
            self.assertEqual(json.loads(saved["platform_breakdown_json"]), novel["platform_breakdown"])
        second = self.data.engine.run(topic_id, now=now + HOUR)
        self.assertEqual((second["embeddings_computed"], second["embeddings_cached"]), (0, 10))
        self.encode.assert_called_once()
        self.assertEqual({c["cluster_id"] for c in first["clusters"]}, {c["cluster_id"] for c in second["clusters"]})
        self.assertEqual(first["macro_groups"][0]["macro_group"], second["macro_groups"][0]["macro_group"])
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM discovered_clusters").fetchone()[0], 2)
            self.assertEqual(tuple(conn.execute("SELECT COUNT(*), MAX(bucket_ts) FROM cluster_timeseries").fetchone()),
                             (16, now - HOUR))
            saved = conn.execute("SELECT metrics_json FROM discovered_clusters WHERE cluster_id=?",
                                 (novel["cluster_id"],)).fetchone()[0]
            self.assertEqual(json.loads(saved)["window_end"], now + HOUR)

    def test_event_split_merge_revival_and_frozen_members(self):
        from tracker.event_history import history
        d = self.data
        def run(hour, label):
            labels = np.array(label)
            with patch.object(d.engine, "_labels", return_value=(labels, labels, "fixture", None)):
                d.engine.run(d.topic_id, now=d.now + hour*HOUR)

        run(0, [0]*10)
        d.db.initialize()
        with d.db.connect() as conn:
            first, = history(conn, d.topic_id)["snapshots"]
        cid = first["event_id"]
        self.assertEqual(first["member_count"], 10)
        run(1, [1]*5+[2]*5)
        run(2, [0]*10)
        run(3, [-1]*10)
        run(4, [0]*10)
        with d.db.connect() as conn:
            result = history(conn, d.topic_id, cid)
            frozen = history(conn, d.topic_id, cid, at=d.now)
            self.assertEqual(frozen["snapshots"], [first])
            self.assertFalse(frozen["links"])
            self.assertEqual([s["member_count"] for s in result["snapshots"]], [10, 10, 5, 10])
            self.assertEqual(result["snapshots"][0]["state"], "revive")
            for kind in ("split", "merge"):
                self.assertEqual(sum(link["kind"] == kind for link in result["links"]), 2)
            self.assertEqual(history(conn, d.topic_id, cid, at=d.now-1)["snapshots"], [])

    def test_recover_only_recent_noise_with_a_distinct_surviving_core(self):
        from tracker.clustering import recover_noise
        d = self.data
        d.engine.run(d.topic_id, now=d.now)
        with d.db.connect() as conn:
            works = [dict(r) for r in conn.execute("SELECT * FROM tracked_works ORDER BY work_id")]
            vectors = Dataset.encode(None, [w["title"] for w in works])
            fine = np.array([0]*4+[-1]+[1]*4+[-1])
            groups = cohesive_groups(vectors, fine, fine, works, 4)
            # The last work changed direction. Its previous assignment must not override this.
            vectors[-1] = vectors[0]
            def sizes(age):
                return [g["work_count"] for g in recover_noise(conn, d.topic_id, CPU_MODEL,
                        d.now+age*HOUR, vectors, fine, fine, works, groups, 4)]
            self.assertEqual(sizes(1), [5, 4])
            self.assertEqual(sizes(7), [4, 4])

    def test_event_forecast_cannot_see_beyond_cutoff(self):
        from tracker.event_history import history
        d = self.data
        d.engine.run(d.topic_id, now=d.now-3*HOUR)
        d.engine.run(d.topic_id, now=d.now)
        with d.db.connect() as conn:
            cid = history(conn, d.topic_id)["snapshots"][0]["event_id"]
            self.assertFalse(history(conn, d.topic_id, cid, at=d.now-1)["forecast_review"])
            review, = history(conn, d.topic_id, cid)["forecast_review"]
            self.assertGreater(review["absolute_error"], 0)
            self.assertEqual(review["forecast"]["end"], d.now)

    def test_embedding_cache_refreshes_only_changed_documents(self):
        db, topic_id, now = self.data.db, self.data.topic_id, self.data.now
        engine = self.data.engine
        engine.run(topic_id, now=now)
        self.encode.reset_mock()
        key = "BV1AA4110005"
        with db.connect(write=True) as conn:
            title = conn.execute("SELECT title FROM tracked_works WHERE work_id=?", (key,)).fetchone()[0]
            db.store_semantic_metadata(conn, NormalizedWork("B站", key, title, "", tags=("AI萌宠故事", "浣熊")))
        second = engine.run(topic_id, now=now + HOUR)
        self.assertEqual((second["embeddings_computed"], second["embeddings_cached"]), (1, 9))
        self.encode.assert_called_once_with(CPU_MODEL, [f"{title}\n#AI萌宠故事 #浣熊"])
        with db.connect() as conn:
            updated, = conn.execute("SELECT work_id FROM work_embeddings WHERE sampled_at=?", (now + HOUR,))
            self.assertEqual(updated["work_id"], key)
        third = engine.run(topic_id, now=now + 2 * HOUR)
        self.assertEqual((third["embeddings_computed"], third["embeddings_cached"]), (0, 10))
        self.encode.assert_called_once()

    def test_additive_migration_preserves_existing_clusters_and_tracker_data(self):
        db, topic, now = self.data.db, self.data.topic, self.data.now
        first = self.data.engine.run(topic["id"], now=now)
        with db.connect(write=True) as conn:
            conn.execute("ALTER TABLE discovered_clusters DROP COLUMN metrics_json")
            for key in CLUSTER_RESONANCE_COLUMNS:
                conn.execute(f"ALTER TABLE discovered_clusters DROP COLUMN {key}")
            clusters = conn.execute("SELECT * FROM discovered_clusters ORDER BY cluster_id").fetchall()
            observations = conn.execute("SELECT * FROM work_metrics ORDER BY platform,work_id,ts").fetchall()
        db.initialize()
        db.initialize()
        with db.connect() as conn:
            rows = conn.execute("SELECT * FROM discovered_clusters ORDER BY cluster_id").fetchall()
            for raw, migrated in zip(clusters, rows, strict=True):
                restored = dict(migrated)
                self.assertEqual(restored.pop("metrics_json"), "{}")
                self.assertEqual(restored["drive_type"], "quiet")
                self.assertIsNone(restored["top1_work_share"])
                for key in CLUSTER_RESONANCE_COLUMNS:
                    del restored[key]
                self.assertEqual(restored, dict(raw))
            self.assertEqual(conn.execute("SELECT * FROM work_metrics ORDER BY platform,work_id,ts").fetchall(), observations)
            current = cluster_view(conn, topic, "24h", 2, now)
            self.assertEqual([cluster["metrics"] for cluster in current["clusters"]],
                             [cluster["metrics"] for cluster in first["clusters"]])
            self.assertEqual([cluster["resonance_heat_score"] for cluster in current["clusters"]],
                             [cluster["resonance_heat_score"] for cluster in first["clusters"]])

    def test_sparse_window_falls_back_to_all_and_noise_is_persisted(self):
        self.enterContext(patch.object(ZeroCostTopicEngine, "_labels",
                                       side_effect=lambda vectors: (np.full(len(vectors), -1),) * 2 + ("EVoC", None)))
        result = self.data.engine.run(self.data.topic_id, now=self.data.now + 10 * DAY, window_hours=1)
        self.assertEqual((result["window_start"], result["total_works"], result["noise_count"]), (0, 10, 10))
        with self.data.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cluster_members WHERE cluster_id=-1").fetchone()[0], 10)

    def test_missing_semantic_encoder_falls_back_to_cached_tfidf(self):
        def fallback(model, texts):
            if model == CPU_MODEL:
                raise ImportError("fastembed missing")
            return lexical_vectors(texts)

        with patch.object(ZeroCostTopicEngine, "_encode", side_effect=fallback):
            first = self.data.engine.run(self.data.topic_id, now=self.data.now)
            second = self.data.engine.run(self.data.topic_id, now=self.data.now)
        self.assertEqual(first["model_name"], LEXICAL_MODEL)
        self.assertIn("requirements-cluster.txt", first["guidance"])
        self.assertEqual(second["embeddings_cached"], 10)

    def test_rest_clusters_agent_prompt_and_maintenance(self):
        root = f"/api/topics/{self.data.topic_id}"
        with TestClient(create_app(self.data.db.path, autostart=False), base_url="http://127.0.0.1") as client:
            initial = client.get(root + "/clusters").json()
            self.assertIsNone(initial["engine"])
            self.assertIsNone(initial["model_name"])
            self.assertIs(initial["gpu_available"], False)
            self.assertEqual(client.post(root + "/cluster", json={"prefer_gpu_qwen": "false"}).status_code, 422)
            self.gpu_available.return_value = True
            response = client.post(root + "/cluster", json={})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["cluster_count"], 2)
            data = client.get(root + "/clusters?range=7d&limit=1").json()
            self.assertEqual(data["model_name"], GPU_MODEL)
            self.assertIs(data["gpu_available"], True)
            cluster, = data["clusters"]
            self.assertEqual(data["macro_groups"][0]["cluster_count"], 2)
            self.assertLessEqual(METRIC_KEYS, set(data["metrics"]))
            self.assertLessEqual(METRIC_KEYS, set(cluster["metrics"]))
            works = client.get(root + f"/clusters/{cluster['cluster_id']}/works?limit=2&offset=3").json()
            self.assertEqual((len(works["items"]), works["total"]), (2, 5))
            summary = client.get("/api/agent/summary").json()
            self.assertEqual(summary["topics"][0]["semantic_clusters"]["cluster_count"], 2)
            topic_metrics = client.get(root + "/metrics?range=7d").json()["metrics"]
            self.assertEqual(topic_metrics["views_per_hour"], data["metrics"]["views_per_hour"])
            self.assertEqual(summary["topics"][0]["metrics"], data["metrics"])
            self.assertEqual(summary["topics"][0]["lifecycle_stage"], "exploding")
            self.assertLessEqual(METRIC_KEYS, set(client.get("/api/overview").json()["topics"][0]["metrics"]))
            self.assertIn("大板块与细分子话题", summary["markdown"])
            self.assertIn("小作者超额倍数 4×（播放）", summary["markdown"])
            prompt = client.get(root + "/analysis-prompt").json()["prompt"]
            self.assertLess(prompt.index("大板块与细分子话题"), prompt.index('"summaries"'))
            self.assertIn(cluster["display_title"], prompt)
            self.assertIn("爆发期", prompt)
            self.assertIn("小作者超额倍数 4×（播放）", prompt)
            snapshot = json.loads(prompt.split("```json\n", 1)[1].split("\n```", 1)[0])
            self.assertLessEqual(METRIC_KEYS, set(snapshot["topic"]["metrics"]))
            self.assertLessEqual(METRIC_KEYS, set(snapshot["大板块与细分子话题"]["clusters"][0]["metrics"]))
            self.assertEqual(client.get("/api/maintenance/status").json()["state"], "idle")
            self.assertEqual(client.post("/api/maintenance").json()["wal_bytes_after"], 0)
            self.assertEqual(client.get("/api/maintenance/status").json()["state"], "completed")

    def test_rest_cluster_omitted_model_preference_passes_none(self):
        root = f"/api/topics/{self.data.topic_id}/cluster"
        with (TestClient(create_app(self.data.db.path, autostart=False), base_url="http://127.0.0.1") as client,
              patch.object(ZeroCostTopicEngine, "run", return_value={}) as run):
            for options in ({}, {"json": {}}, {"json": {"prefer_gpu_qwen": None}}):
                with self.subTest(options=options):
                    run.reset_mock()
                    self.assertEqual(client.post(root, **options).status_code, 200)
                    run.assert_called_once_with(self.data.topic_id, prefer_gpu_qwen=None, window_hours=72)


@unittest.skipIf(np is None, "install requirements-cluster.txt")
class ClusteringMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_deterministic_clusters(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Dataset(Path(folder) / "radar.sqlite")
            data.seed()
            with (patch("tracker.clustering.qwen_gpu_available", return_value=False),
                  patch.object(ZeroCostTopicEngine, "_encode", side_effect=Dataset.encode),
                  patch.object(ZeroCostTopicEngine, "_labels", side_effect=Dataset.labels),
                  patch.dict("sys.modules", {"turftopic": None})):
                data.engine.run(data.topic_id, now=data.now)
            async with create_connected_server_and_client_session(create_mcp(data.db.path)) as client:
                result = await client.call_tool("radar_topic_clusters", {"topic_id": data.topic_id, "limit": 1})
                self.assertFalse(result.isError, result.content)
                self.assertEqual(result.structuredContent["cluster_count"], 2)
                self.assertEqual(len(result.structuredContent["clusters"]), 1)
                self.assertLessEqual(METRIC_KEYS, set(result.structuredContent["metrics"]))
                self.assertLessEqual(METRIC_KEYS, set(result.structuredContent["clusters"][0]["metrics"]))
                summary = await client.call_tool("radar_traffic_summary", {"topic_id": data.topic_id, "top_works": 0})
                self.assertFalse(summary.isError, summary.content)
                topic, = summary.structuredContent["topics"]
                self.assertEqual(topic["metrics"]["views_per_hour"],
                                 result.structuredContent["metrics"]["views_per_hour"])
                self.assertLessEqual(METRIC_KEYS, set(topic["semantic_clusters"]["clusters"][0]["metrics"]))
                self.assertIn("小作者超额倍数", summary.structuredContent["markdown"])


class MaintenanceTests(unittest.TestCase):
    def test_prunes_logs_compacts_peaks_and_prevents_legacy_reimport(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Dataset(Path(folder) / "radar.sqlite")
            db, topic_id = data.db, data.topic_id
            old = data.now // DAY * DAY - 40 * DAY
            with db.connect(write=True) as conn:
                conn.execute("CREATE TABLE samples(platform,id,t,n,PRIMARY KEY(platform,id,t))")
                conn.executemany("INSERT INTO samples VALUES ('B站','old',?,?)",
                                 [(old + HOUR, 8), (old + 2 * HOUR, 8), (old + 3 * HOUR, 7),
                                  (old + DAY, 10), (old + DAY + HOUR, 9)])
                for ts in (old, data.now - 3, data.now - 2, data.now - 1):
                    db._insert_run(conn, topic_id, "B站", "discover", "test", ts, True, 0, 0, "", "")
                for ts in (data.now - 2, data.now - 1):
                    db.store_metric(conn, "B站", "new", ts, MetricPoint(comments=1), "test")
            db.initialize()
            stats = db.maintain(max_runs=2, only_if_due=True)
            self.assertEqual((stats["runs_deleted"], stats["metrics_compacted"], stats["wal_bytes_after"]), (2, 3, 0))
            self.assertIsNone(db.maintain(only_if_due=True))
            db.initialize()
            with db.connect() as conn:
                remaining = [row[0] for row in conn.execute("SELECT ts FROM work_metrics WHERE work_id='old' ORDER BY ts")]
                self.assertEqual(remaining, [old + 2 * HOUR, old + DAY])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM samples").fetchone()[0], 5)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM work_metrics WHERE work_id='new'").fetchone()[0], 2)
                self.assertEqual(maintenance_status(conn)["stats"]["metrics_compacted"], 3)
            with closing(sqlite3.connect(db.path)) as conn:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
