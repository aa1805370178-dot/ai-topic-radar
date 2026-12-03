import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from mcp.shared.memory import create_connected_server_and_client_session

from tracker.adapters.base import MetricPoint, NormalizedWork
from tracker.analytics import aggregate_topic
from tracker.clustering import cluster_view, drive_stats
from tracker.db import DAY, HOUR, Database, now_ts
from tracker.mcp_server import create_mcp
from tracker.server import create_app


def seed(test):
    folder = test.enterContext(tempfile.TemporaryDirectory())
    db = Database(Path(folder) / "radar.sqlite")
    db.initialize()
    topic = db.topics()[0]
    now = now_ts() // HOUR * HOUR
    fixture = {
        "群体扩散": [("B站", 160), ("微博", 160), ("微博", 120), ("B站", 80)],
        "单条爆款": [("B站", 9930), ("B站", 35), ("B站", 35)],
        "头部带动": [("B站", 65), ("B站", 20), ("B站", 15)],
        "历史讨论": [("抖音", 5), ("抖音", 5), ("抖音", 5)],
    }
    with db.connect(write=True) as conn:
        for cluster_id, (title, members) in enumerate(fixture.items(), 1):
            end = now - (2 * DAY if cluster_id == 4 else 2 * HOUR)
            conn.execute("""INSERT INTO discovered_clusters(cluster_id,topic_id,model_name,keywords_json,
                display_title,centroid,dim,cohesion_score,first_seen,last_active)
                VALUES (?,?,'fixture','[]',?,X'0000803f',1,.9,?,?)""", (cluster_id, topic["id"], title, end, end))
            for i, (platform, delta) in enumerate(members):
                work_id = f"sample-{cluster_id}-{i}"
                work = NormalizedWork(platform, work_id, f"作品 {work_id}", "", author="同名", author_id=f"{i}")
                db.attach(conn, topic["id"], work, end - HOUR)
                for ts, likes in ((end - HOUR, 0), (end, delta)):
                    db.store_metric(conn, platform, work_id, ts, MetricPoint(likes=likes, views=10 * likes), "fixture")
                conn.execute("INSERT INTO cluster_members VALUES (?,?,?,?,?,?)",
                             (topic["id"], platform, work_id, cluster_id, .9, end))
        conn.execute("INSERT INTO topic_cluster_state VALUES (?,?,'fixture','fixture',?,72,'')",
                     (topic["id"], now, now - 3 * DAY))
        aggregate_topic(conn, topic)
    return db, topic, now


class DriveRulesTests(unittest.TestCase):
    def stats(self, deltas, shares=(1,), spike=1, stage="peaking", authors=None):
        breadth = len(deltas) if authors is None else authors
        return drive_stats([{"delta_engagement": value} for value in deltas], breadth, breadth,
                           {str(i): {"share_delta": share, "delta_engagement": share * sum(deltas)}
                            for i, share in enumerate(shares)}, spike, stage)

    def test_thresholds_and_cross_platform_precedence(self):
        for deltas, shares, kind in [
            ([0, 0, 0], (1,), "quiet"), ([10, 0], (1,), "single_hit"),
            ([70, 20, 10], (1,), "single_hit"), ([69, 20, 11], (1,), "mixed"),
            ([60, 20, 20], (1,), "mixed"), ([59, 21, 20], (1,), "group_resonance"),
            ([50, 50, 0], (.5, .5), "mixed"), ([950, 55, 45], (.9, .1), "single_hit"),
            ([65, 15, 10, 10], (.9, .1), "mixed"), ([65, 15, 10, 5, 5], (.9, .1), "group_resonance"),
            ([65, 15, 10, 5, 5, 0], (1, 0), "mixed"), ([70, 10, 10, 5, 5], (.9, .1), "single_hit"),
        ]:
            with self.subTest(deltas=deltas, shares=shares):
                self.assertEqual(self.stats(deltas, shares)["drive_type"], kind)
        quiet = self.stats([0, 0])
        self.assertEqual((quiet["top1_work_share"], quiet["top3_work_share"], quiet["resonance_heat_score"]),
                         (None, None, 0))

    def test_single_hit_precedes_resonance_with_a_dormant_second_platform(self):
        result = self.stats([99100, 500, 400, 0], (1, 0))
        self.assertEqual((result["distinct_platforms"], result["active_growing_platforms"],
                          result["top1_work_share"], result["drive_type"], result["drive_label"]),
                         (2, 1, .991, "single_hit", "单作驱动"))
        self.assertIn("99.1%", result["heat_verdict"])

    def test_score_rewards_crowd_breadth_spread_and_momentum(self):
        def score(*args, **kwargs):
            return self.stats(*args, **kwargs)["resonance_heat_score"]

        baseline = score([160, 160, 120, 80])
        self.assertGreater(score([320, 320, 240, 160]), baseline)
        self.assertGreater(score([160, 160, 120, 80], (.6, .4)), baseline)
        self.assertGreater(score([160, 160, 120, 80], spike=3), baseline)
        self.assertGreater(score([160, 160, 120, 80], stage="exploding"), baseline)
        self.assertLess(score([160, 160, 120, 80], authors=2), baseline)
        self.assertLess(score([9930, 35, 35]), baseline)
        self.assertLessEqual(score([10**12] * 50, (.5, .5), 1000), 100)


class ResonanceIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.db, self.topic, self.now = seed(self)
        self.root = f"/api/topics/{self.topic['id']}/clusters"
        self.enterContext(patch("tracker.clustering.qwen_gpu_available", return_value=False))

    def test_rankings_recompute_live_members_by_range(self):
        with self.db.connect() as conn:
            result = cluster_view(conn, self.topic, "24h", 20, self.now)
            group, hit, mixed, quiet = sorted(result["clusters"], key=lambda row: row["cluster_id"])
            self.assertEqual([row["drive_type"] for row in (group, hit, mixed, quiet)],
                             ["group_resonance", "single_hit", "mixed", "quiet"])
            self.assertEqual(result["clusters"][0]["cluster_id"], 1)
            self.assertEqual(cluster_view(conn, self.topic, "24h", 1, self.now, sort="total")["clusters"][0]["cluster_id"], 2)
            self.assertEqual((hit["top1_work_share"], hit["top3_work_share"], hit["non_top1_delta_engagement"],
                              hit["total_delta_engagement"], hit["active_growing_works"]), (.993, 1, 70, 10000, 3))
            self.assertEqual(hit["top_works"][0]["share_of_cluster_delta"], .993)
            self.assertEqual(group["top3_work_share"], 440 / 520)
            self.assertEqual(group["platform_breakdown"]["微博"], {
                "works": 2, "authors": 2, "delta_engagement": 280, "delta_views": 2800,
                "share_works": .5, "share_delta": 280 / 520,
            })
            self.assertEqual(group["distinct_platforms"], 2)
            self.assertIn("4 位作者齐涨", group["heat_verdict"])
            self.assertIn("99.3%", hit["heat_verdict"])
            self.assertEqual(quiet["delta_engagement"], 0)
            for window in ("7d", "30d", "all"):
                historical, = cluster_view(conn, self.topic, window, 20, self.now, platform="抖音")["clusters"]
                self.assertEqual((historical["delta_engagement"], historical["drive_type"]), (15, "group_resonance"))

    def test_rest_platform_leaderboards_drill_down_and_brief(self):
        with TestClient(create_app(self.db.path, autostart=False), base_url="http://127.0.0.1") as client:
            result = client.get(self.root, params={"platform": "微博", "sort": "discussion", "drive_type": "mixed"}).json()
            group, = result["clusters"]
            self.assertEqual(group["drive_type"], "group_resonance")
            self.assertEqual((group["platform_stats"]["drive_type"], group["platform_stats"]["delta_engagement"]), ("mixed", 280))
            self.assertEqual({work["platform"] for work in group["top_works"]}, {"微博"})
            boards = {row["label"]: row for row in result["platform_summary"]}
            self.assertEqual(set(boards), {"总榜", "B站", "微博", "抖音", "小红书"})
            self.assertEqual((boards["总榜"]["cluster_count"], boards["总榜"]["resonance_count"],
                              boards["总榜"]["single_hit_count"]), (4, 1, 1))
            self.assertEqual(boards["微博"]["top_cluster"]["work_count"], 2)
            self.assertIsNone(boards["小红书"]["top_cluster"])
            for platform in ("", "B站"):
                cross = client.get(self.root, params={"sort": "cross_platform", "platform": platform}).json()
                self.assertEqual([row["cluster_id"] for row in cross["clusters"]], [1])
            hits = client.get(self.root, params={"drive_type": "single_hit", "sort": "spike"}).json()
            self.assertEqual([row["cluster_id"] for row in hits["clusters"]], [2])
            for key in ("platform", "sort", "drive_type", "range", "limit"):
                self.assertEqual(client.get(self.root, params={key: "invalid"}).status_code, 422)

            response = client.get(self.root + "/1/works", params={"platform": "微博", "limit": 1, "offset": 1})
            self.assertEqual(response.status_code, 200, response.text)
            page = response.json()
            self.assertEqual((page["total"], page["top1_work_share"], page["drive_label"]), (2, 160 / 520, "群体共振"))
            self.assertEqual(page["platform_breakdown"], group["platform_breakdown"])
            work, = page["items"]
            self.assertEqual((work["platform"], work["share_of_cluster_delta"]), ("微博", 120 / 520))
            history_url = f"/api/works/微博/{work['work_id']}/history"
            history = client.get(history_url, params={"range": "24h"}).json()
            self.assertEqual(history["points"][-1]["deltas"]["engagement"], 120)
            self.assertEqual(history["hourly_deltas"][0]["delta_engagement"], 120)
            self.assertEqual(client.get("/api/works/抖音/sample-4-0/history?range=24h").json()["points"], [])
            self.assertEqual(len(client.get("/api/works/抖音/sample-4-0/history?range=7d").json()["points"]), 2)
            self.assertEqual(client.get(self.root + "/42/works").status_code, 404)
            self.assertEqual(client.get("/api/works/微博/missing/history?range=24h").status_code, 404)

            summary = client.get("/api/agent/summary").json()
            brief = summary["topics"][0]["decision_brief"]
            self.assertEqual(brief["layer_2_rankings"]["group_resonance_top"][0]["cluster_id"], 1)
            self.assertEqual(brief["layer_2_rankings"]["single_hit_alerts"][0]["top1_work_share"], .993)
            self.assertEqual(brief["layer_3_platform_highlights"]["微博"][0]["cluster_id"], 1)
            self.assertNotIn("抖音", brief["layer_3_platform_highlights"])
            self.assertIn("supply_status", brief["layer_1_overview"])
            self.assertEqual([step["tool"] for step in brief["layer_4_drill_down"]], [
                "radar_agent_summary", "radar_topic_clusters", "radar_cluster_works", "radar_work_history", None])
            prompt = client.get(f"/api/topics/{self.topic['id']}/analysis-prompt").json()["prompt"]
            for document in (summary["markdown"], prompt):
                for heading in ("Layer 1", "Layer 2", "Layer 3", "Layer 4", "99.3%", "勿误判为全网趋势"):
                    self.assertIn(heading, document)

    def test_cli_cluster_works_and_work_history(self):
        def call(*args):
            completed = subprocess.run([sys.executable, "radar_cli.py", "--db", str(self.db.path), *args],
                                       cwd=Path(__file__).resolve().parents[1], check=True, capture_output=True,
                                       encoding="utf-8", env=os.environ | {"PYTHONUTF8": "1"}, timeout=30)
            return json.loads(completed.stdout)

        result = call("cluster-works", "--topic-id", str(self.topic["id"]), "--cluster-id", "2", "--platform", "B站")
        work = result["items"][0]
        self.assertEqual(work["share_of_cluster_delta"], .993)
        result = call("work-history", "--platform", work["platform"], "--work-id", work["work_id"], "--range", "7d")
        self.assertEqual(result["range"], "7d")
        self.assertEqual(result["hourly_deltas"][0]["delta_engagement"], 9930)


class ResonanceMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_platform_rankings_to_works_to_history(self):
        db, topic, _ = seed(self)
        self.enterContext(patch("tracker.clustering.qwen_gpu_available", return_value=False))
        async with create_connected_server_and_client_session(create_mcp(db.path)) as client:
            async def call(name, **params):
                response = await client.call_tool(name, params)
                self.assertFalse(response.isError, response.content)
                return response.structuredContent

            rank = await call("radar_topic_clusters", topic_id=topic["id"], platform="B站", sort="total",
                              drive_type="single_hit")
            row, = rank["clusters"]
            works = await call("radar_cluster_works", topic_id=topic["id"], cluster_id=row["cluster_id"],
                               platform="B站", limit=1, offset=0)
            self.assertEqual((works["drive_label"], works["top1_work_share"]), ("单作驱动", .993))
            self.assertEqual(works["platform_breakdown"]["B站"]["works"], 3)
            work, = works["items"]
            self.assertEqual(work["share_of_cluster_delta"], .993)
            history = await call("radar_work_history", platform=work["platform"], work_id=work["work_id"], range="7d")
            self.assertEqual(history["points"][-1]["deltas"]["engagement"], 9930)
            self.assertEqual(history["hourly_deltas"][0]["delta_engagement"], 9930)
