import json
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tracker.db import Database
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
                self.assertEqual(set(tools), {"radar_traffic_summary", "radar_topic_curves", "radar_list_topics",
                                             "radar_manage_topic", "radar_pin_work", "radar_run_sample",
                                             "radar_schedule_status", "radar_auth_status"})
                self.assertNotIn("ctx", tools["radar_traffic_summary"].inputSchema["properties"])

                async def call(tool, **arguments):
                    result = await client.call_tool("radar_"+tool, arguments)
                    self.assertFalse(result.isError, result.content)
                    self.assertNotIn(secret, result.model_dump_json())
                    return result.structuredContent

                topics = await call("list_topics")
                self.assertEqual(topics["result"][0]["status"], "paused")
                created = await call("manage_topic", action="create", name="MCP 测试话题",
                                     keywords=["人工智能"], platforms=["B站"], status="paused")
                topic_id = created["id"]
                self.assertEqual((await call("manage_topic", action="update", topic_id=topic_id,
                                             interval_minutes=20))["interval_minutes"], 20)
                self.assertTrue((await call("pin_work", topic_id=topic_id,
                                           url="https://www.bilibili.com/video/BV1Ab411c7ZZ?token=synthetic"))["pinned"])
                self.assertEqual((await call("topic_curves", topic_id=topic_id))["range"], "24h")
                summary = await call("traffic_summary", topic_id=topic_id)
                self.assertEqual(summary["topics"][0]["trend_phase"], "quiet")
                self.assertIn("24 小时", summary["markdown"])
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
                self.assertIn("radar_traffic_summary", prompt.messages[0].content.text)
                self.assertEqual(await call("manage_topic", action="delete", topic_id=topic_id), {"ok": True})
                missing = await client.call_tool("radar_traffic_summary", {"topic_id": topic_id})
                self.assertTrue(missing.isError)
