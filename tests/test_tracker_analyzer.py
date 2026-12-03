import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fastapi.testclient import TestClient

from tracker.analyzer import AgentConfig, AgentConfigError, parse_command, resolve_command, run_cli
from tracker.db import HOUR, Database, now_ts
from tracker.server import create_app


def template_for(script):
    return f'"{sys.executable}" "{script}" "two words"'


class AgentConfigTests(unittest.TestCase):
    def test_provider_detection_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = AgentConfig(root / "agent_cli.json")
            with patch("tracker.analyzer.resolve_command", return_value=None):
                providers = {item["id"]: item for item in config.providers()["providers"]}
                self.assertEqual(set(providers), {"agy", "codex", "claude", "dsh", "codebuddy", "custom"})
                self.assertTrue(all(not item["installed"] and not item["available"] for item in providers.values()))
            path = root / ("codex.exe" if os.name == "nt" else "codex")
            path.touch()
            with patch("tracker.analyzer.shutil.which", side_effect=lambda name: str(path) if name == path.name else None):
                self.assertEqual(resolve_command(["codex", "exec", "-"]), [str(path), "exec", "-"])

    @unittest.skipUnless(os.name == "nt", "Windows executable and npm shim resolution")
    def test_windows_npm_shims_and_localappdata(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            agy = root / "agy/bin/agy.exe"
            agy.parent.mkdir(parents=True)
            agy.touch()
            node = root / "node.exe"
            node.touch()
            codex = root / "node_modules/@openai/codex/bin/codex.js"
            claude = root / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
            paths = {"node.exe": node}
            for name, target in [("codex.cmd", codex), ("claude.cmd", claude)]:
                target.parent.mkdir(parents=True)
                target.touch()
                shim = paths[name] = root / name
                shim.write_text(f'@"%dp0%\\{target.relative_to(root)}" %*\n', encoding="utf-8")
            blocked = paths["unsafe.cmd"] = root / "unsafe.cmd"
            blocked.write_text("@echo hi", encoding="utf-8")
            with patch.dict(os.environ, {"LOCALAPPDATA": folder}), patch("tracker.analyzer.shutil.which",
                       side_effect=lambda key: str(paths[key]) if key in paths else None):
                self.assertEqual(resolve_command(["agy", "-p"]), [str(agy), "-p"])
                self.assertEqual(resolve_command(["codex", "exec", "-"]), [str(node), str(codex), "exec", "-"])
                self.assertEqual(resolve_command(["claude", "-p"]), [str(claude), "-p"])
                self.assertIsNone(resolve_command(["unsafe.cmd"]))
                agy.unlink()
                self.assertIsNone(resolve_command(["agy", "-p"]))

    def test_overrides_are_atomic_and_validated(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "agent_cli.json"
            config = AgentConfig(path)
            config.save({"codex": "codex exec -s read-only --color never -", "claude": " "}, " python --version ")
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"overrides": {"codex": "codex exec -s read-only --color never -"},
                                     "custom_command": "python --version"})
            self.assertEqual(AgentConfig(path).read(), (saved, ""))
            for command in ("python | more", "python > report.md", "python && next", "python\nnext",
                            "python ; next", "python $(next)", "cmd.exe /c x",
                            "powershell -Command x", 'python "unfinished', '"unterminated'):
                with self.subTest(command=command), self.assertRaises(AgentConfigError):
                    config.save({"codex": command}, "")
            with self.assertRaises(AgentConfigError):
                config.save({"unknown": "x"}, "")
            self.assertEqual(AgentConfig(path).read(), (saved, ""))
            config.save({}, "")
            self.assertEqual(config.read()[0], {"overrides": {}, "custom_command": ""})
            path.write_text("broken json", encoding="utf-8")
            self.assertTrue(config.providers()["config_error"])
            self.assertEqual(parse_command(r'"C:\Program Files\my agent.exe" --flag "two words"', windows=True),
                             [r"C:\Program Files\my agent.exe", "--flag", "two words"])

    def test_direct_cli_uses_utf8_and_no_shell_even_for_prompt_metacharacters(self):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "agent with spaces.py"
            script.write_text("import sys\nassert sys.argv[1] == 'two words'\n"
                              "print(sys.stdin.read(), end='')\n", encoding="utf-8")
            argv = resolve_command(parse_command(template_for(script)))
            prompt = "你好 | & > test $(anything)\n"
            with patch("tracker.analyzer.subprocess.Popen", wraps=subprocess.Popen) as popen:
                self.assertEqual(run_cli(argv, prompt, Event(), 5), (0, prompt.strip(), ""))
                self.assertIs(popen.call_args.kwargs["shell"], False)
            script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
            started = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                run_cli(argv, "hello\n" * 30000, Event(), .2)
            self.assertLess(time.monotonic() - started, 5)


class AnalyzerAPITests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.folder)
        self.path = self.root / "test.sqlite"
        self.app = create_app(self.path, autostart=False)
        self.client = self.enterContext(TestClient(self.app, base_url="http://127.0.0.1:8765"))
        topic = self.client.post("/api/topics", json={"name": "样本话题", "keywords": ["样本"], "platforms": ["B站", "微博"]})
        self.assertEqual(topic.status_code, 201, topic.text)
        self.topic_id = topic.json()["id"]
        self.topic = f"/api/topics/{self.topic_id}"
        self.config = "/api/agent/providers"

    def wait_job(self, job):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            response = self.client.get(f"/api/analyses/{job}")
            self.assertEqual(response.status_code, 200, response.text)
            record = response.json()
            if record["status"] != "running":
                return record
            time.sleep(.03)
        self.fail(f"Analysis {job} never finished")

    def test_no_cli_still_has_grounded_prompt_and_clear_api_errors(self):
        ts = now_ts() - 2 * HOUR
        url = "https://www.bilibili.com/video/BV1xx411c7mD"
        for stamp, value in ((ts, 10), (ts + HOUR, 35)):
            result = self.client.post(self.topic + "/ingest", json={"works": [
                {"platform": "B站", "work_id": "BV1xx411c7mD", "title": "样本作品", "url": url,
                 "ts": stamp, "comments": value}]})
            self.assertEqual(result.status_code, 200, result.text)
        with patch("tracker.analyzer.resolve_command", return_value=None):
            result = self.client.get(self.config)
            self.assertEqual(result.status_code, 200)
            self.assertTrue(all(not p["available"] for p in result.json()["providers"]))
            result = self.client.get(self.topic + "/analysis-prompt", params={"range": "7d", "focus": "核对早期来源"})
            self.assertEqual(result.status_code, 200, result.text)
            data = result.json()
            self.assertEqual((data["topic_id"], data["range"]), (self.topic_id, "7d"))
            prompt = data["prompt"]
            evidence = json.loads(prompt.split("\n", 4)[-1].split("\n```")[0])
            self.assertEqual(set(evidence["summaries"]), {"24h", "7d", "30d"})
            summary = evidence["summaries"]["7d"]
            self.assertTrue(summary["peaks"])
            self.assertEqual(summary["top_works"][0]["url"], url)
            self.assertEqual(summary["platform_comparison"]["B站"]["delta_comments"], 25)
            self.assertIsNone(summary["platform_comparison"]["微博"]["normalized_index"])
            self.assertEqual(evidence["focus"], "核对早期来源")
            self.assertTrue(evidence["auth_warnings"])
            self.assertIn("未决与信息缺口", prompt)
            self.assertIn("deep-research", prompt)
            result = self.client.post(self.topic + "/analyze", json={"provider": "custom"})
            self.assertEqual(result.status_code, 400, result.text)
            self.assertIn("不可用", result.json()["detail"])
        self.assertEqual(self.client.post(self.topic + "/analyze", json={"provider": "unknown"}).status_code, 400)
        self.assertEqual(self.client.get(self.topic + "/analysis-prompt?range=x").status_code, 422)
        self.assertEqual(self.client.get(self.topic + "/analyses?limit=0").status_code, 422)
        self.assertEqual(self.client.get(self.topic + "/analyses").json(), {"items": []})
        for suffix in ("/analysis-prompt", "/analyses"):
            self.assertEqual(self.client.get("/api/topics/999999" + suffix).status_code, 404)
        self.assertEqual(self.client.post("/api/topics/999999/analyze", json={"provider": "custom"}).status_code, 404)
        self.assertEqual(self.client.get("/api/analyses/999999").status_code, 404)

    def test_config_run_history_and_redaction(self):
        secret = "vault-radar-test-value"
        self.assertEqual(self.client.post("/api/auth/credentials", json={"platform": "B站",
                         "cookie": f"SESSDATA={secret}"}).status_code, 200)
        self.client.patch(self.topic, json={"notes": f"测试 {secret}"})
        script = self.root / "fake agent.py"
        script.write_text(
            "import os, sys\n"
            "assert 'RADAR_BILIBILI_COOKIE' not in os.environ\n"
            "assert sys.argv[1] == 'two words'\n"
            "prompt = sys.stdin.read()\n"
            f"assert {secret!r} not in prompt\n"
            "assert '未决与信息缺口' in prompt\n"
            f"print('## 样本报告\\n凭证 ' + {secret!r})\n", encoding="utf-8")
        command = template_for(script)
        payload = {"overrides": {"codex": command}, "custom_command": command}
        self.assertEqual(self.client.post(self.config, json=payload, headers={"origin": "https://example.invalid"}).status_code, 403)
        saved = self.client.post(self.config, json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        available = {item["id"]: item for item in saved.json()["providers"]}
        self.assertTrue(available["codex"]["available"])
        self.assertTrue(available["custom"]["available"])
        self.assertEqual(AgentConfig(self.root / "agent_cli.json").read()[0], payload)
        self.assertEqual(self.client.post(self.config, json={"custom_command": "x & y"}).status_code, 400)
        self.assertEqual(self.client.post(self.config, json={"overrides": {"custom": "x"}}).status_code, 400)
        self.assertEqual(self.client.get(self.config).json(), saved.json())
        focus = {"focus": f"传播链 {secret}"}
        output = self.client.get(self.topic + "/analysis-prompt", params=focus)
        self.assertNotIn(secret, output.text)
        self.assertIn("***", output.json()["prompt"])
        with patch.dict(os.environ, {"RADAR_BILIBILI_COOKIE": f"SESSDATA={secret}"}):
            response = self.client.post(self.topic + "/analyze", json={"provider": "custom", "range": "30d"} | focus)
            self.assertEqual(response.status_code, 202, response.text)
            job = response.json()
            self.assertEqual((job["topic_id"], job["status"]), (self.topic_id, "running"))
            complete = self.wait_job(job["id"])
        self.assertEqual((complete["range_key"], complete["provider"], complete["status"]),
                         ("30d", "custom", "completed"), complete)
        self.assertEqual(complete["markdown"], "## 样本报告\n凭证 ***")
        self.assertNotIn(secret, complete["prompt_preview"])
        self.assertGreaterEqual(complete["finished_at"], complete["created_at"])
        script.write_text(f"import sys\nprint({secret!r}, file=sys.stderr)\nsys.exit(3)\n", encoding="utf-8")
        result = self.client.post(self.topic + "/analyze", json={"provider": "codex"})
        self.assertEqual(result.status_code, 202, result.text)
        failed = self.wait_job(result.json()["id"])
        self.assertEqual(failed["status"], "failed")
        self.assertIn("***", failed["error"])
        self.assertNotIn(secret, failed["error"])
        self.assertIn("3", failed["error"])
        items = self.client.get(self.topic + "/analyses?limit=2").json()["items"]
        self.assertEqual([item["id"] for item in items], [failed["id"], job["id"]])
        self.assertEqual(len(self.client.get(self.topic + "/analyses?limit=1").json()["items"]), 1)
        db = Database(self.path)
        db.initialize()
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT markdown FROM topic_analyses WHERE id=?", (job["id"],)).fetchone()[0],
                             complete["markdown"])
        self.assertEqual(self.client.delete(self.topic).status_code, 204)
        self.assertEqual(self.client.get(f"/api/analyses/{job['id']}").status_code, 404)

    def test_worker_rejects_concurrent_jobs_persists_timeout_and_recovers_stale_row(self):
        self.app.state.analyzer.timeout = .7
        script = self.root / "slow.py"
        script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        self.client.post(self.config, json={"custom_command": template_for(script)})
        body = {"provider": "custom"}
        first = self.client.post(self.topic + "/analyze", json=body)
        self.assertEqual(first.status_code, 202)
        self.assertEqual(self.client.post(self.topic + "/analyze", json=body).status_code, 429)
        result = self.wait_job(first.json()["id"])
        self.assertEqual(result["status"], "failed")
        self.assertIn("已终止", result["error"])
        with Database(self.path).connect(write=True) as conn:
            stale = conn.execute("INSERT INTO topic_analyses (topic_id,provider,created_at) VALUES (?,?,?)",
                                 (self.topic_id, "custom", now_ts() - 3600)).lastrowid
        recovered = self.client.get(f"/api/analyses/{stale}").json()
        self.assertEqual(recovered["status"], "failed")
        self.assertGreater(recovered["finished_at"], 0)


if __name__ == "__main__":
    unittest.main()
