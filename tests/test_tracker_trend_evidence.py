import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tracker.adapters.base import MetricPoint, NormalizedWork
from tracker.analytics import work_history
from tracker.db import Database, HOUR
from tracker.event_history import continuity, history
from tracker.platform_trends import platform_trends
from tracker.trend_audit import walk_events
from tracker.trend_evidence import (board_gaps, comparable_rates, enroll_board_hits, round_windows,
                                    slower_visits, summarize_cohort, summarize_slower)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now = 500000*HOUR
        self.db = Database(Path(self.enterContext(TemporaryDirectory())) / "test.sqlite")
        self.db.initialize()
        self.topic = self.db.create_topic(name="示例", keywords=["Astra"], exclude=["广告"], platforms=["B站"])
        self.tid = self.topic["id"]
        self.conn = self.enterContext(self.db.connect(write=True))
        self.starts = [self.now-i*HOUR-600 for i in (2, 1, 0)]
        for start in self.starts:
            self.conn.execute("""INSERT INTO collector_runs(topic_id,platform,stage,adapter,started_at,
                finished_at,ok,items_found,items_sampled,auth_status,message)
                VALUES (?,'B站','resample','api',?,?,1,0,1,'','')""", (self.tid, start, start+120))

    def test_elapsed_time_mid_round_visits_and_missing_data(self):
        windows = round_windows(self.conn, self.tid, "B站", self.now)
        points = [(t, {"views": n}, "api") for t, n in zip(self.starts, (1, 11, 31))]
        points.insert(2, (self.starts[1]+1200, {"views": 16}, "api"))
        self.assertEqual(comparable_rates(points, windows, "B站"), (10, 20))
        self.assertIsNone(comparable_rates(points[1:], windows, "B站"))
        for counter, provider in [({"views": 9}, "api"), ({"likes": 10}, "api"), ({"views": 31}, "other")]:
            self.assertIsNone(comparable_rates(points[:-1]+[(self.starts[-1], counter, provider)], windows, "B站"))
        self.conn.execute("UPDATE collector_runs SET ok=0 WHERE started_at=?", (self.starts[1],))
        self.assertEqual(round_windows(self.conn, self.tid, "B站", self.now), [])

    def test_multi_work_creators_and_zero_baseline(self):
        panel = {"a": ("A", (0, 10)), "b": ("A", (10, 0)), "c": ("B", (0, 3)), "d": (None, (0, 1))}
        data = summarize_cohort(panel, panel)
        self.assertEqual(data["authors"], {"up": 1, "down": 0, "flat": 1})
        self.assertEqual(data["works"], {"up": 3, "down": 1, "flat": 0})
        self.assertEqual(data["current_per_hour"], 14)
        self.assertIsNone(summarize_cohort(["a"], panel)["growth_pct"])
        self.assertIsNone(summarize_cohort(["absent"], panel))

    def snapshot(self, run, cid, keys, signal=None):
        self.conn.execute("INSERT OR IGNORE INTO event_runs VALUES (?,?,?,?,?)",
                          (run, self.tid, self.now+run-2, "test", "lineage-v1"))
        self.conn.execute("INSERT INTO event_snapshots VALUES (?,?,?,?,?,?,?,?)",
                          (run, cid, f"label {cid}", "[]", 1, json.dumps([["B站", k, .9] for k in keys]),
                           json.dumps(signal or {}), "continue"))

    def test_old_misassigned_id_is_visible_without_scoring_forecast(self):
        self.assertFalse(continuity(2, 80, 6, .92)[0])
        self.assertFalse(continuity(0, 10, 10, .99)[0])
        self.assertFalse(continuity(1, 3, 3, .99)[0])
        self.assertTrue(continuity(4, 8, 4, None)[0])
        self.assertTrue(continuity(2, 6, 6, .91)[0])
        self.snapshot(1, 7, range(80), {"platforms": {"B站": {"forecast": {"velocity": 1, "end": 2}}}})
        self.snapshot(2, 7, range(78, 84), {"platforms": {"B站": {"velocity": 2}}, "window_end": 2})
        self.conn.execute("INSERT INTO event_links VALUES (2,1,7,7,'continue',2,.92)")
        result = history(self.conn, self.tid, 7)
        self.assertEqual(result["links"][0]["identity_check"], "weak_overlap")
        self.assertIsNone(result["forecast_review"][0]["absolute_error"])
        self.assertFalse(history(self.conn, self.tid, 7, at=self.now-1)["links"])

    def test_rank_and_focus_use_frozen_members_and_matched_subset(self):
        for i, (title, values) in enumerate([("Astra tools", (0, 10, 30)), ("Astra design", (0, 20, 50)),
                                              ("Other app", (0, 0, 1)), ("Example", (0, 1, 100))]):
            self.db.attach(self.conn, self.tid, NormalizedWork("B站", str(i), title, "", author=f"a{i}"), self.starts[0])
            for t, v in zip(self.starts, values):
                self.db.store_metric(self.conn, "B站", str(i), t, MetricPoint(views=v), "api")
        self.snapshot(2, 4, ["0", "1", "2", "never_visited"])
        self.snapshot(2, 7, ["3"])
        self.snapshot(3, 4, ["3"])
        def first(order):
            return platform_trends(self.conn, "B站", self.tid, self.now, 1, 1, order)["events"][0]
        current = platform_trends(self.conn, "B站", self.tid, self.now+120, 1, 1, "accelerating_authors")
        self.assertEqual(current["run_id"], 2)
        self.assertEqual(current["next_call"]["args"]["at"], self.now)
        row = first("accelerating_authors")
        self.assertEqual(row["event_id"], 4)
        self.assertEqual(row["members"], 4)
        self.assertEqual(row["same_works"]["authors"]["up"], 3)
        self.assertEqual(row["title_focus"]["term"], "astra")
        self.assertEqual(row["title_focus"]["count"], 2)
        self.assertEqual(row["title_focus"]["current_per_hour"], 50)
        self.assertEqual(first("rate_gain")["event_id"], 7)
        self.assertEqual(first("revisit_rate")["event_id"], 7)
        # Later membership cannot move work 3 into event 4 for this replay.
        for i in range(4):
            for delta, count in [(1, 100), (2, 120)]:
                self.db.store_metric(self.conn, "B站", str(i), self.now+delta*HOUR, MetricPoint(views=count), "api")
        window, = walk_events(self.conn, self.tid, self.now+3*HOUR)
        self.assertEqual(window["run"], 2)
        self.assertEqual({r["name"]: r["future_views"] for r in window["rows"]}, {4: 60, 7: 20})
        full, = walk_events(self.conn, self.tid, self.now+3*HOUR, outcome="event")
        self.assertEqual({r["name"]: r["members"] for r in full["rows"]}, {4: 4, 7: 1})

    def test_follow_up_uses_only_newly_revisited_works_without_reranking(self):
        for i, name in enumerate(("Astra example", "Astra model", "GPT6.3Astra", "astral body")):
            self.db.attach(self.conn, self.tid, NormalizedWork("B站", str(i), name, "", author=str(i)), self.starts[0])
            for t, v in zip(self.starts, (0, 10, 30)):
                self.db.store_metric(self.conn, "B站", str(i), t, MetricPoint(views=v), "api")
        self.snapshot(2, 4, ["0", "1", "2", "3"])
        frozen = platform_trends(self.conn, "B站", self.tid, self.now)
        self.assertNotIn("follow_up", frozen["events"][0])
        self.assertEqual(frozen["events"][0]["title_focus"]["count"], 3)
        t = self.starts[-1]+HOUR
        self.conn.execute("""INSERT INTO collector_runs(topic_id,platform,stage,adapter,started_at,
            finished_at,ok,items_found,items_sampled,auth_status,message)
            VALUES (?,'B站','resample','api',?,?,1,4,1,'','')""", (self.tid, t, t+120))
        self.db.store_metric(self.conn, "B站", "2", t, MetricPoint(views=35), "api")
        later = platform_trends(self.conn, "B站", self.tid, t+121)
        row = later["events"][0]
        self.assertEqual(row["same_works"], frozen["events"][0]["same_works"])
        self.assertEqual(row["metrics"], frozen["events"][0]["metrics"])
        self.assertEqual(row["follow_up"]["count"], 1)
        self.assertEqual(row["follow_up"]["prior_per_hour"], 20)
        self.assertEqual(row["follow_up"]["current_per_hour"], 5)
        self.assertEqual(row["follow_up"]["largest_change"]["work_id"], "2")

    def test_slow_visits_do_not_mix_intervals_or_cross_cutoff(self):
        keys = set()
        for k, ages in enumerate([(14, 8, 2), (49, 25, 1), (18, 12, 6), (14, 10, 2), (55, 50, 0), (66, 42, 18)]):
            key = "B站", str(k)
            keys.add(key)
            self.db.attach(self.conn, self.tid, NormalizedWork(*key, "Test", ""), self.now-72*HOUR)
            for i, age in enumerate(ages):
                views = [0, 60, 30 if k == 2 else 180][i]
                self.db.store_metric(self.conn, *key, self.now-age*HOUR, MetricPoint(views=views),
                                     "other" if k == 5 and i == 1 else "api")
            self.db.store_metric(self.conn, *key, self.now+1, MetricPoint(views=10000), "api")
        result = summarize_slower(keys, slower_visits(self.conn, keys, self.now))
        self.assertEqual(result["3_to_9h"]["count"], 1)
        self.assertEqual(result["3_to_9h"]["current_per_hour"], 20)
        self.assertEqual(result["18_to_30h"]["count"], 1)
        self.assertEqual(result["18_to_30h"]["current_per_hour"], 5)

    def test_board_history_and_automatic_enrolment_do_not_copy_counters(self):
        key = "BV1234567890"
        for t, count in zip(self.starts, (100, 110, 107)):
            row = {"id": key, "metrics": {"views": count}, "published": t-3600,
                   "title": "Astra tools", "source": "综合排行榜"}
            data = [row, dict(row, id="BV1234567893", source="热门榜"),
                    dict(row, id="BV1234567891", source="新投稿"), dict(row, id="BV1234567892", title="Astra 广告")]
            self.conn.execute("INSERT INTO bili_reference VALUES (?,?)", (t, json.dumps({"videos": data})))
        self.assertEqual(board_gaps(self.conn, self.topic, self.now, 10)["count"], 1)
        self.assertEqual(enroll_board_hits(self.db, self.conn, self.topic, self.now), 1)
        self.assertEqual(enroll_board_hits(self.db, self.conn, self.topic, self.now), 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM work_metrics").fetchone()[0], 0)
        data = work_history(self.conn, "B站", key, "24h", self.now)
        self.assertEqual(data["source"], "board")
        self.assertEqual(data["points"][1]["deltas"]["views"], 10)
        self.assertFalse(data["points"][2]["deltas"])
        self.assertAlmostEqual(sum(x["delta_views"] for x in data["hourly_deltas"]), 10)
        for t, count in zip(self.starts, (200, 300)):
            self.db.store_metric(self.conn, "B站", key, t, MetricPoint(views=count), "api")
        data = work_history(self.conn, "B站", key, "24h", self.now)
        self.assertEqual(data["source"], "tracked")
        self.assertEqual(len(data["points"]), 2)
        self.assertEqual(data["points"][-1]["deltas"]["views"], 100)
