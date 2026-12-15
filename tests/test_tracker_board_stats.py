import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tracker.adapters.base import BoardEntry
from tracker.analytics import (agent_topic_summary, aggregate_topic, board_signal, calculate_buckets, curves,
                               topic_heat, topic_summary, COVERAGE)
from tracker.board_clusters import compute, view
from tracker.board_stats import board_report
from tracker.clustering import GPU_MODEL, ZeroCostTopicEngine, drive_stats, traffic_rollup
from tracker.db import DAY, HOUR, Database, now_ts


class BoardReportTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Database(Path(root) / "test.sqlite")
        self.db.initialize()
        self.topic = self.db.create_topic(name="模拟", keywords=["游戏"], exclude=["排除"], platforms=["B站", "微博"])
        self.now = now_ts() // HOUR * HOUR + 300

    def test_multiple_first_places_repeated_samples_and_exact_cutoff(self):
        ts = self.now - 120
        self.db.save_boards([
            BoardEntry("B站", self.now - DAY - 1, "游戏过期", 1, board="主榜"),
            BoardEntry("B站", ts, "游戏甲", 1, 10, board="主榜"),
            BoardEntry("B站", ts + 1, "游戏甲", 1, 5, board="主榜"),
            BoardEntry("B站", ts + 2, "游戏乙", 1, 20, board="主榜"),
            BoardEntry("B站", ts + 2, "游戏丙", 1, 30, board="分榜"),
            BoardEntry("B站", ts + 2, "游戏排除", 1, board="分榜"),
            BoardEntry("B站", self.now + 1, "游戏未来", 1, board="分榜"),
            BoardEntry("微博", ts + 2, "其他话题", 3),
        ])
        with self.db.connect(write=True) as conn:
            aggregate_topic(conn, self.topic)
            summary = topic_summary(conn, self.topic, self.now, include_metrics=False)
            self.assertIsNone(summary["board_best_rank"])
            report = summary["board_report"]
            self.assertEqual(report["first_place_count"], 3)
            main, extra, empty = report["boards"]
            self.assertEqual((main["first_place_count"], extra["first_place_count"], empty["matched_count"]), (2, 1, 0))
            self.assertEqual(main["median_snapshot_seconds"], 1)
            self.assertIsNone(extra["median_snapshot_seconds"])
            previous = main["items"][1]
            self.assertEqual(previous["first_place_samples"], 2)
            self.assertEqual(previous["heat_at_best"], 5)
            self.assertIsNone(previous["latest_rank"])
            paged = board_report(conn, self.topic, self.now-DAY, self.now, board="主榜", limit=1, offset=1)
            self.assertEqual(paged["boards"][0]["items"], [previous])
            chart = curves(conn, self.topic, "24h", "hour", "board_rank", ["B站"], self.now)
            self.assertEqual(chart["series"]["B站"], [])
            self.assertEqual(chart["board_series"][0]["points"][0]["titles"], ["游戏甲", "游戏乙"])
            agent = agent_topic_summary(conn, self.topic, "24h", 3, self.now, include_clusters=False)
            self.assertIsNone(agent["platform_comparison"]["B站"]["board_best_rank"])
            self.assertEqual(agent["board_report"], report)

    def test_topic_heat_compares_same_windows_and_does_not_rank_missing_data(self):
        def point(platform, ago, score):
            return {"bucket_ts": self.now - ago * HOUR, "platform": platform, "normalized_index": score,
                    "coverage": COVERAGE["delta_engagement"]}

        rows = [point("B站", 1, 40), point("微博", 1, 60), point("B站", 24, 80),
                point("微博", 0, 99), point("微博", 25, 99), point("抖音", 2, 0)]
        result = topic_heat(rows, ["B站", "微博", "抖音", "小红书"], self.now)
        current, day = result["current"], result["day"]
        self.assertEqual(current["index"], 50)
        self.assertEqual(current["platforms"][0]["platform"], "微博")
        self.assertEqual([row["rank"] for row in current["platforms"]], [1, 2, None, None])
        self.assertEqual(day["index"], 40)
        self.assertEqual(day["platforms"][0]["platform"], "B站")
        self.assertEqual([row["score"] for row in day["platforms"]], [120, 60, 0, None])
        self.assertIsNone(topic_heat([], ["B站"], self.now)["current"]["index"])

    def test_current_peak_and_other_boards_stay_separate(self):
        from tracker.sections import cache_boards

        chart = "综合排行榜"
        self.db.save_boards([
            BoardEntry("B站", self.now-1800, "游戏甲", 22, board=chart),
            BoardEntry("B站", self.now-1800, "游戏乙", 30, board=chart),
            BoardEntry("B站", self.now-1800, "游戏丙", 3, board="热门榜"),
            BoardEntry("微博", self.now-1800, "游戏丁", 1),
        ])
        with self.db.connect(write=True) as conn:
            cache_boards(conn, [
                BoardEntry("B站", self.now-60, "游戏乙", 27, board=chart),
                BoardEntry("B站", self.now-60, "游戏戊", 1, board="分区榜·游戏"),
            ])
            def read(end):
                return board_report(conn, self.topic, self.now-DAY, end, limit=1)
            report = read(self.now)
            self.assertEqual(len(report["boards"]), 3)
            main = next(b for b in report["boards"] if b["board"] == chart)
            self.assertEqual(main["snapshot_count"], 2)
            self.assertEqual(main["items"][0]["title"], "游戏甲")
            self.assertEqual(main["current_leader"]["title"], "游戏乙")
            self.assertEqual(main["current_leader"]["rank"], 27)
            self.assertEqual(main["peak_leader"]["rank"], 22)
            self.assertEqual(report["first_place_count"], 1)
            stale = read(self.now+4*HOUR)
            self.assertTrue(all(b["current_leader"] is None for b in stale["boards"]))
            cache_boards(conn, [BoardEntry("B站", self.now, "其他内容", 1, board=chart)])
            latest = next(b for b in read(self.now)["boards"] if b["board"] == chart)
            self.assertIsNone(latest["current_leader"])
            self.assertEqual(latest["peak_leader"]["rank"], 22)

    def test_popular_feed_is_not_a_first_place_rank(self):
        self.db.save_boards([BoardEntry("B站", self.now, "游戏热门", 1, board="热门榜")])
        with self.db.connect() as conn:
            result = topic_summary(conn, self.topic, self.now, include_metrics=False)
        board, = result["board_report"]["boards"]
        self.assertEqual(board["position_kind"], "list_position")
        self.assertEqual(board["current_leader"]["rank"], 1)
        self.assertEqual(board["first_place_count"], 0)
        self.assertEqual(board["items"][0]["first_place_samples"], 0)
        self.assertIsNone(result["board_best_rank"])

    def test_no_synthetic_best_title(self):
        self.db.save_boards([BoardEntry("B站", self.now, "游戏甲", 1, 0),
                             BoardEntry("B站", self.now, "游戏乙", 50, 1000000)])
        with self.db.connect() as conn:
            row, = calculate_buckets(conn, self.topic, "hour")
        self.assertEqual(row["board_signal"], max(board_signal(1, 0, 100000), board_signal(50, 1000000, 100000)))

    def test_global_semantics_ignore_keywords_and_reuse_vectors(self):
        try:
            import numpy as np
            import sklearn  # noqa: F401
        except ImportError:
            self.skipTest("optional semantic packages")
        self.db.save_boards([BoardEntry("微博", self.now-600, "天气变化", 1),
                             BoardEntry("B站", self.now-600, "台风预警", 1),
                             BoardEntry("B站", self.now-600, "新品发布", 2)])
        with (patch("tracker.board_clusters.prefer_qwen", return_value=False),
              patch.object(ZeroCostTopicEngine, "_encode", return_value=np.array([[1,0],[0,1],[1,0]])) as encode):
            compute(self.db)
            compute(self.db)
            encode.assert_called_once()
        result = view(self.db)
        self.assertEqual((result["status"], result["input_count"], result["ungrouped"]), ("ready", 3, 1))
        self.assertEqual(view(self.db, "微博")["clusters"][0]["score"], 100)
        self.db.save_boards([BoardEntry("微博", self.now-400, "其他", 1)])
        self.assertEqual(view(self.db)["status"], "outdated")


class RankingTests(unittest.TestCase):
    def test_single_creator_cannot_make_group_and_spike_needs_baseline(self):
        stats = drive_stats([{"delta_engagement": 5}] * 3, 1, 1,
                            {"微博": {"delta_engagement": 15, "share_delta": 1}}, None, "quiet")
        self.assertEqual(stats["drive_type"], "mixed")
        self.assertIsNone(traffic_rollup({}, [], now_ts())[1])

    def test_oom_batch_halves(self):
        torch, st = Mock(), Mock()
        torch.cuda.is_available.return_value = True
        st.SentenceTransformer.return_value.encode.side_effect = [RuntimeError("CUDA out of memory"), [[1]]]
        with (patch.dict("sys.modules", {"torch": torch, "sentence_transformers": st}),
              patch.dict("os.environ", {"RADAR_GPU_BATCH_SIZE": "4"})):
            ZeroCostTopicEngine(None)._encode(GPU_MODEL, ["标题"])
        self.assertEqual([call.kwargs["batch_size"] for call in st.SentenceTransformer.return_value.encode.call_args_list],
                         [4, 2])
