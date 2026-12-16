import json
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tracker.db import HOUR, Database, now_ts
from tracker.vault import Vault


class TrackerMCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_tools_resources_and_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Database(Path(directory) / "radar.sqlite")
            db.initialize()
            for topic in db.topics():
                db.update_topic(topic["id"], {"status": "paused"})
            secret = "synthetic-mcp-test-token"
            Vault(db.path.parent / "secrets.json").save("tikhub", {"token": secret})
            root = Path(__file__).resolve().parents[1]
            process = StdioServerParameters(command=sys.executable, cwd=root,
                                            args=["-m", "tracker.mcp_server", "--db", str(db.path)])
            async with stdio_client(process) as streams, ClientSession(*streams) as client:
                self.assertEqual((await client.initialize()).serverInfo.name, "ai-topic-radar")
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                self.assertEqual(set(tools), {"radar_agent_summary", "radar_traffic_summary", "radar_topic_curves", "radar_topic_clusters",
                                              "radar_cluster_works", "radar_work_history", "radar_platform_trends", "radar_event_history",
                                             "radar_list_topics", "radar_topic_boards", "radar_board_clusters", "radar_chart_samples", "radar_section_rankings", "radar_section_curves",
                                             "radar_manage_topic", "radar_pin_work", "radar_ingest_metrics", "radar_run_sample",
                                             "radar_schedule_status", "radar_auth_status", "radar_bili_topics", "radar_bili_terms"})
                self.assertNotIn("ctx", tools["radar_traffic_summary"].inputSchema["properties"])

                async def call(tool, **arguments):
                    result = await client.call_tool("radar_"+tool, arguments)
                    self.assertFalse(result.isError, result.content)
                    self.assertNotIn(secret, result.model_dump_json())
                    return result.structuredContent

                self.assertTrue(tools["radar_bili_terms"].annotations.readOnlyHint)
                terms = await call("bili_terms", keyword="GPT", limit=5)
                self.assertEqual(terms["counts"], {"candidates": 0, "verified": 0})
                self.assertFalse(terms["affects_ranking"])
                self.assertTrue(tools["radar_bili_topics"].annotations.readOnlyHint)
                self.assertEqual((await call("bili_topics", platform_topic_id=3957))["uncached_ids"], [3957])
                self.assertEqual((await call("chart_samples"))["boards"], [])
                board = await call("section_rankings", refresh=False)
                self.assertEqual(board["sections"], [])
                self.assertEqual((await call("board_clusters"))["status"], "missing")
                self.assertEqual((await call("section_curves", section="游戏"))["series"]["B站"], [])
                topics = await call("list_topics")
                self.assertEqual(topics["result"][0]["status"], "paused")
                created = await call("manage_topic", action="create", name="MCP 测试话题",
                                     keywords=["人工智能"], platforms=["B站"], status="paused")
                topic_id = created["id"]
                self.assertTrue(tools["radar_platform_trends"].annotations.readOnlyHint)
                trends = await call("platform_trends", platform="B站", topic_id=topic_id)
                self.assertEqual(trends["overall"]["measured"], 0)
                self.assertEqual((await call("event_history", topic_id=topic_id))["links"], [])
                self.assertEqual((await call("platform_trends", platform="微博"))["scope"], "hot_terms")
                self.assertEqual((await call("manage_topic", action="update", topic_id=topic_id,
                                             interval_minutes=20))["interval_minutes"], 20)
                self.assertTrue((await call("pin_work", topic_id=topic_id,
                                           url="https://www.bilibili.com/video/BV1Ab411c7ZZ?token=synthetic"))["pinned"])
                self.assertEqual((await call("topic_curves", topic_id=topic_id))["range"], "24h")
                self.assertEqual((await call("topic_clusters", topic_id=topic_id))["clusters"], [])
                summary = await call("agent_summary", topic_id=topic_id)
                self.assertEqual(summary["topics"][0]["trend_phase"], "quiet")
                self.assertEqual(summary["topics"][0]["metrics"]["lifecycle_stage"], "quiet")
                self.assertIn("24 小时", summary["markdown"])

                ts = now_ts() - 2 * HOUR
                work = {"platform": "B站", "work_id": "BV1Ab411c7ZZ", "title": "人工智能作品"}
                board = {"platform": "B站", "title": "人工智能热点", "ts": ts, "rank": 2}
                ingest = await call("ingest_metrics", topic_id=topic_id, boards=[board],
                                    works=[work | {"comments": 2, "ts": ts},
                                           work | {"comments": 5, "ts": ts + HOUR}])
                self.assertEqual(ingest["source"], "mcp_ingest")
                report = await call("topic_boards", topic_id=topic_id)
                self.assertEqual(report["boards"][0]["items"][0]["best_rank"], 2)
                self.assertEqual((ingest["works_ingested"], ingest["metrics_written"], ingest["boards_ingested"]),
                                 (2, 2, 1))
                self.assertGreater(ingest["timeseries_updated"], 0)
                curve = await call("topic_curves", topic_id=topic_id, metric="delta_comments", granularity="raw")
                self.assertEqual(curve["series"]["B站"], [{"ts": ts, "value": None}, {"ts": ts + HOUR, "value": 3}])
                for arguments in ({}, {"works": [work | {"views": "4"}]}, {"works": [], "boards": []}):
                    result = await client.call_tool("radar_ingest_metrics", {"topic_id": topic_id} | arguments)
                    self.assertTrue(result.isError)
                with db.connect() as conn:
                    samples = conn.execute("SELECT raw_source FROM work_metrics ORDER BY ts").fetchall()
                    self.assertEqual([row[0] for row in samples], ["ingest:mcp_ingest"] * 2)
                self.assertEqual(db.runs()[0]["adapter"], "mcp_ingest")

                self.assertEqual((await call("auth_status"))["tikhub"]["masked_preview"], "token=***")
                self.assertEqual((await call("schedule_status", limit_runs=1))["active_topics"], 0)
                self.assertEqual(await call("run_sample"), {"tasks": []})
                resources = {str(resource.uri) for resource in (await client.list_resources()).resources}
                self.assertEqual(resources, {"radar://overview", "radar://summary/24h"})
                overview, = (await client.read_resource("radar://overview")).contents
                self.assertNotIn(secret, overview.text)
                self.assertEqual(json.loads(overview.text)["auth"]["tikhub"]["masked_preview"], "token=***")
                markdown, = (await client.read_resource("radar://summary/24h")).contents
                self.assertIn("24 小时", markdown.text)
                self.assertNotIn(secret, markdown.text)
                prompt = await client.get_prompt("daily_topic_briefing")
                briefing = prompt.messages[0].content.text
                for phrase in ("radar_traffic_summary", "radar_topic_curves", "deep-research",
                               "可点击的原始 URL", "未决与信息缺口"):
                    self.assertIn(phrase, briefing)
                self.assertEqual(await call("manage_topic", action="delete", topic_id=topic_id), {"ok": True})
                missing = await client.call_tool("radar_traffic_summary", {"topic_id": topic_id})
                self.assertTrue(missing.isError)
