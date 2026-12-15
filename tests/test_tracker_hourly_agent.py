import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tracker.db import Database, HOUR
from tracker.hourly_agent import LABEL, run


class HourlyAgentTests(unittest.TestCase):
    def setUp(self):
        self.db = Database(Path(self.enterContext(TemporaryDirectory())) / "radar.sqlite")
        self.db.initialize()
        with self.db.connect(write=True) as conn:
            conn.execute("UPDATE topics SET status='active' WHERE id=1")
        self.now = self.enterContext(patch("tracker.hourly_agent.now_ts", return_value=500000*HOUR+1200))
        self.enterContext(patch("tracker.hourly_agent.resolve_command", return_value=["codex"]))
        self.cli = self.enterContext(patch("tracker.hourly_agent.run_cli", return_value=(0, "只看同作回访", "")))
        self.page = self.enterContext(patch("tracker.hourly_agent.read_dashboard", return_value=["B站榜单"]))
        self.folder = self.db.path.parent / "hourly-ai"
        self.folder.mkdir()

    def source(self):
        end = self.now.return_value // HOUR * HOUR
        doc = dict(end=end, generated_at=end+1080, run_id=1, watch={}, changes=[], ranks={"day": {"hours": 2}})
        (self.folder / f"{end}.json").write_text(json.dumps(doc), encoding="utf8")
        (self.folder / f"{end}.md").write_text("本轮小时数据", encoding="utf8")

    def test_one_review_per_hour_and_previous_result_passed_forward(self):
        self.source()
        run(self.db.path)
        run(self.db.path)
        self.cli.assert_called_once()
        self.assertIn("B站榜单", self.cli.call_args.args[1])
        self.now.return_value += HOUR
        self.source()
        self.page.side_effect = OSError()
        run(self.db.path)
        self.assertIn("只看同作回访", self.cli.call_args.args[1])
        self.assertIn("仅小时记录", (self.folder / "agent-latest.md").read_text(encoding="utf8"))
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM topic_analyses WHERE command_label=? AND status='completed'",
                                          (LABEL,)).fetchone()[0], 2)

    def test_paused_topic_never_invokes_agent(self):
        with self.db.connect(write=True) as conn:
            conn.execute("UPDATE topics SET status='paused' WHERE id=1")
        run(self.db.path)
        self.cli.assert_not_called()

    def test_cli_failure_keeps_diagnostics_private(self):
        self.source()
        self.cli.return_value = (1, "", "private stderr")
        with self.assertRaises(RuntimeError):
            run(self.db.path)
        with self.db.connect() as conn:
            r = conn.execute("SELECT error,status FROM topic_analyses").fetchone()
            self.assertEqual(r["status"], "failed")
            self.assertNotIn("private", r["error"])
