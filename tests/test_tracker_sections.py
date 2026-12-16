import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock

from fastapi.testclient import TestClient

from tracker import sections
from tracker.adapters.bilibili import Bilibili, recent_partition
from tracker.adapters.douyin import Douyin
from tracker.adapters.weibo import Weibo
from tracker.adapters.public_boards import archive_heat
from tracker.adapters.base import Unavailable
from tracker.adapters.base import BoardEntry, Collection
from tracker.db import Database, HOUR, now_ts
from tracker.server import create_app


class SectionTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db = Database(Path(folder) / "radar.sqlite")
        self.db.initialize()
        self.now = now_ts()

    def test_rankings_normalize_platforms_and_preserve_native_labels(self):
        self.db.save_boards([
            BoardEntry("B站", self.now, "完全没有关键词", 1, category="手机游戏"),
            BoardEntry("B站", self.now, "另一条", 2, category="单机游戏"),
            BoardEntry("微博", self.now, "电影首映", 1, 9000000),
            BoardEntry("抖音", self.now - 4 * HOUR, "电影开播", 1),
        ])
        result = sections.rankings(self.db, self.now)
        self.assertEqual(result["platform_count"], 2)
        games, films = result["sections"]
        self.assertEqual((games["section"], games["score"], films["score"]), ("游戏", 50, 50))
        self.assertEqual(films["items"][0]["method"], "标题推断")
        self.assertIn("?q=", films["items"][0]["url"])
        rows = sections.rankings(self.db, self.now, "B站")["sections"]
        self.assertEqual(rows[0]["section"], "手机游戏")
        self.assertGreater(rows[0]["score"], rows[1]["score"])

    def test_concurrent_charts_keep_each_position_but_count_a_video_once(self):
        adapter = object.__new__(Bilibili)
        video = {"title": "游戏", "bvid": "BV1234567890"}
        film = {"title": "电影", "bvid": "BV1234567891"}
        adapter._web = Mock(side_effect=[{"list": [film, video]}, {"list": [video]}])
        entries = adapter.board(self.now, "public")
        self.assertEqual(len(entries), 3)
        self.db.save_boards(entries)
        data = sections.rankings(self.db, self.now)
        self.assertEqual(data["item_count"], 2)
        source = next(s for s in data["sources"] if s["platform"] == "B站")
        self.assertEqual(source["board_counts"], {"综合排行榜": 2})
        games = next(s for s in data["sections"] if s["section"] == "游戏")
        self.assertAlmostEqual(games["score"], 38.69, places=2)
        self.assertEqual(games["items"][0]["ranks"], {"综合排行榜": 2})
        self.assertEqual(sections.curves(self.db, self.now, "游戏", "", "24h")["series"]["B站"][0]["value"], 38.69)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM board_snapshots").fetchone()[0], 3)
        for responses in ([OSError(), {"list": [film]}], [{"list": [film]}, OSError()]):
            adapter._web = Mock(side_effect=responses)
            self.assertEqual(len(adapter.board(self.now, "public")), 1)

    def test_expanded_boards_do_not_change_category_shares(self):
        url = "https://www.bilibili.com/video/BV1234567890"
        self.db.save_boards([BoardEntry("B站", self.now, "游戏", 3, url=url, board="综合排行榜"),
                             BoardEntry("B站", self.now, "游戏", 1, url=url, board="分区榜·游戏"),
                             BoardEntry("B站", self.now, "电影", 1, board="分区榜·影视")])
        data = sections.rankings(self.db, self.now)
        self.assertEqual(data["item_count"], 1)
        self.assertEqual(data["sections"][0]["items"][0]["rank"], 3)
        sources, entries = sections.snapshot_data(self.db, self.now, expanded=True)
        self.assertEqual(next(s["partition_count"] for s in sources if s["platform"] == "B站"), 2)
        self.assertEqual(len(entries), 2)
        self.assertEqual(next(x["ranks"] for x in entries if x["url"] == url), {"综合排行榜": 3, "分区榜·游戏": 1})
        self.assertAlmostEqual(sum(x["weight"] for x in entries), 1)
        self.db.save_boards([BoardEntry("B站", self.now+10, "电影新片", 2, board="综合排行榜")])
        self.assertEqual(len(sections.snapshot_data(self.db, self.now+10, expanded=True)[1]), 3)
        self.assertEqual(sections.snapshot_data(self.db, self.now+4*HOUR, expanded=True)[1], [])

    def test_partition_rejects_retired_chart_with_successful_response(self):
        recent = {"pubdate": self.now - HOUR, "title": "新", "bvid": "BV1234567890"}
        old = recent | {"pubdate": self.now - HOUR*24*200}
        self.assertFalse(recent_partition([old, recent], self.now))
        self.assertFalse(recent_partition([{}, {}], self.now))
        self.assertTrue(recent_partition([old, recent, recent], self.now))
        adapter = object.__new__(Bilibili)
        adapter._web = Mock(side_effect=[{"list": [old]}, {"list": [recent]}])
        charts = [("分区榜·影视", "ranking/v2", {}), ("分区榜·游戏", "ranking/v2", {})]
        entries = adapter._charts(self.now, "public", charts, extended=True)
        self.assertEqual([entry.board for entry in entries], ["分区榜·游戏"])

    def test_partition_priority_diagnostics_and_stop_on_block(self):
        from unittest.mock import patch
        adapter = object.__new__(Bilibili)
        recent = {"pubdate": self.now - HOUR, "title": "新", "bvid": "BV1234567890"}
        adapter._web = Mock(side_effect=[OSError(), {"list": [recent]}, Unavailable(blocked=True)])
        with patch("tracker.adapters.bilibili.time.sleep"):
            rows = adapter.partition_boards(self.now, {"分区榜·影视": self.now-100})
        self.assertEqual(rows[0].board, "分区榜·音乐")
        self.assertEqual(adapter._web.call_count, 3)
        log = adapter.partition_log
        self.assertEqual(log["分区榜·影视"]["status"], "skipped")
        self.assertEqual(log["分区榜·娱乐"]["status"], "network")
        self.assertEqual(log["分区榜·音乐"]["status"], "partial")
        self.assertEqual(log["分区榜·舞蹈"]["status"], "blocked")

    def test_partial_round_keeps_initial_chart_and_survives_new_scheduler(self):
        from unittest.mock import patch
        from types import SimpleNamespace
        from contextlib import nullcontext
        from tracker.adapters.base import MetricPoint
        video = BoardEntry("B站", self.now, "样本", 1, board="综合排行榜",
                           url="https://www.bilibili.com/video/BV1234567890",
                           metrics=MetricPoint(views=10), published=self.now-1000)
        adapter = object.__new__(Bilibili)
        adapter.blocked = set()
        adapter.collect = Mock(return_value=Collection([video], "public", (), True))
        adapter._web = Mock(side_effect=Unavailable(blocked=True))
        adapter.recent_uploads = Mock()
        other = Mock()
        other.collect.return_value = Collection([], "public", (), False)
        scheduler = SimpleNamespace(db=self.db, partition_attempt={}, vault=Mock(), browser=None,
                                    board_fetch=lambda t: {},
                                    adapter_factory=lambda name,*_: nullcontext(adapter if name=="B站" else other))
        scheduler.vault.redactor.return_value = str
        with patch("tracker.adapters.bilibili.time.sleep"):
            sections.refresh(scheduler, self.now)
            self.assertEqual(scheduler.partition_attempt["status"], "blocked")
            scheduler.partition_attempt = {}
            sections.refresh(scheduler, self.now+400)
        self.assertEqual(scheduler.partition_attempt["status"], "blocked")
        self.assertEqual(scheduler.next_partition_at, self.now+HOUR)
        adapter._web.assert_called_once()
        adapter.recent_uploads.assert_not_called()
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM bili_reference").fetchone()[0], 1)

    def _shared_scheduler(self):
        from tracker.scheduler import Scheduler
        scheduler = Scheduler(self.db, Mock(), None)
        self.addCleanup(scheduler.stop)
        scheduler.vault.redactor.return_value = str
        return scheduler

    def _shared_adapter(self):
        adapter = object.__new__(Bilibili)
        adapter.blocked = set()
        adapter.cookie = None
        adapter.browser_page = None
        adapter.partition_boards = Mock(return_value=[])
        adapter.recent_uploads = Mock(return_value=[])
        adapter._web = Mock(side_effect=lambda path, *_: {"list": [
            {"title": "GPT 测试", "bvid": "BV1234567890", "stat": {"view": 30},
             "pubdate": self.now-600}] if path == "ranking/v2" else []})
        return adapter

    def test_bili_panel_subscription_and_public_discovery_share_one_snapshot(self):
        from threading import Event
        from unittest.mock import patch
        adapter = self._shared_adapter()
        panel, worker = self._shared_scheduler(), self._shared_scheduler()
        sections.bili_boards(panel, adapter, self.now, str)
        topic = self.db.create_topic(name="模型", keywords=["GPT"], platforms=["B站"])
        with patch("tracker.scheduler.now_ts", return_value=self.now+1200):
            worker._board(topic, "B站", adapter, Event(), str)
        self.assertEqual(adapter.discover(topic, "public"), [])
        self.assertEqual(sum(call.args[0] == "ranking/v2" for call in adapter._web.call_args_list), 1)
        with self.db.connect() as conn:
            for table in ("section_samples", "board_snapshots", "bili_reference", "bili_chart_attempts"):
                self.assertEqual([r[0] for r in conn.execute(f"SELECT ts FROM {table}")], [self.now])
            self.assertEqual(conn.execute("SELECT count(*) FROM work_metrics").fetchone()[0], 0)
        self.assertEqual(worker.bili_attempt["scope"], "hourly")

    def test_bili_throttle_foreground_does_not_delay_hourly_sampling(self):
        scheduler, adapter = self._shared_scheduler(), self._shared_adapter()
        for offset in [0, 300, 900, 1900, 2850, HOUR]:
            sections.bili_boards(scheduler, adapter, self.now+offset, str)
        self.assertEqual(adapter.partition_boards.call_count, 2)
        with self.db.connect() as conn:
            self.assertEqual([r[0]-self.now for r in conn.execute("SELECT ts FROM section_samples ORDER BY ts")],
                             [0, 900, 1900, HOUR])
            self.assertEqual(conn.execute("SELECT count(*) FROM bili_reference").fetchone()[0], 2)

    def test_bili_ranking_page_is_request_local_and_public(self):
        from unittest.mock import patch
        vault = Mock()
        vault.credentials.return_value = {"cookie": "private"}
        with Bilibili(vault, None) as adapter, patch.object(adapter.session, "request") as request:
            response = request.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_content.return_value = [b'{"code":0,"data":{"list":[]}}']
            for rid, page in ((0, "all"), (1001, "cinephile")):
                adapter._web("ranking/v2", {"rid": rid})
                self.assertEqual(request.call_args.kwargs["headers"],
                                 {"Referer": "https://www.bilibili.com/v/popular/rank/" + page})
            adapter._web("popular")
            self.assertEqual(request.call_args.kwargs["headers"], {"Referer": adapter.home})

    def test_rank_tabs_fetch_each_rid_once_and_only_accept_expected_responses(self):
        from tracker.adapters.bilibili import ranking_rid, RANK_PAGES, PARTITIONS
        self.assertEqual(set(RANK_PAGES), set(PARTITIONS) | {0})
        adapter = object.__new__(Bilibili)
        adapter.rank_requested = set()
        adapter.rank_display = {}
        adapter.rank_expected = 0
        def visit(rid):
            route = Mock()
            route.request.url = adapter.api + "ranking/v2?type=all&rid=" + str(rid)
            adapter._route_rank(route)
            return route
        visit(0).continue_.assert_called_once()
        visit(0).abort.assert_called_once()
        adapter.rank_display = {0: b'{"code":0}'}
        adapter.rank_expected = 1003
        previous = visit(0)
        previous.fulfill.assert_called_once()
        previous.continue_.assert_not_called()
        visit(1001).abort.assert_called_once()
        visit(1003).continue_.assert_called_once()
        self.assertEqual(adapter.rank_requested, {0, 1003})
        self.assertIsNone(ranking_rid("https://other.example/x/web-interface/ranking/v2?rid=0"))
        self.assertIsNone(ranking_rid(adapter.api + "ranking/v2"))
        self.assertIsNone(ranking_rid(adapter.api + "popular?rid=1003"))

    def test_browser_denial_does_not_fall_through_to_direct_or_resample_credentials(self):
        vault = Mock()
        vault.credentials.return_value = {"cookie": "private"}
        with Bilibili(vault, None) as adapter:
            adapter.http = Mock()
            adapter.rank_page = MagicMock()
            adapter.rank_requested = set()
            adapter.rank_display = {}
            adapter.rank_page.url = "about:blank"
            response = adapter.rank_page.expect_response.return_value.__enter__.return_value.value
            response.status = 200
            response.headers = {}
            response.body.return_value = b'{"code":-352,"data":{"v_voucher":"private"}}'
            result = adapter.collect("board", self.now)
            self.assertFalse(result.items)
            adapter.http.assert_not_called()
            self.assertTrue(adapter.chart_errors[0]["voucher_present"])
            self.assertNotIn("private", str(adapter.chart_errors))
            self.assertFalse(adapter.rank_display)

    def test_operator_reschedule_is_claimed_once_and_visible_to_other_workers(self):
        from unittest.mock import patch
        worker, other = self._shared_scheduler(), self._shared_scheduler()
        adapter = self._shared_adapter()
        adapter._web.side_effect = Unavailable(blocked=True)
        sections.bili_boards(worker, adapter, self.now, str)
        ok = self._shared_adapter()
        with self.assertRaises(ValueError):
            sections.bili_boards(other, ok, self.now+60, str, retry_of=self.now)
        ok._web.assert_not_called()
        when = self.now + 1800
        sections.bili_boards(other, ok, when, str, retry_of=self.now)
        ok.partition_boards.assert_called_once()
        with self.assertRaises(ValueError):
            sections.bili_boards(worker, adapter, when+60, str, retry_of=self.now)
        with patch("tracker.scheduler.os_schedule", return_value={}):
            self.assertEqual(worker.schedule_status()["partition_attempt"]["ts"], when)
        self.assertEqual(sections.refresh_policy(worker)["bili_attempt"]["retry_of"], self.now)
        sections.bili_boards(worker, adapter, self.now+HOUR, str, subscription=True)
        adapter._web.assert_called_once()
        with self.db.connect() as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT ts FROM bili_reference")], [when])

    def test_bili_block_only_records_voucher_presence_and_stops_the_batch(self):
        from unittest.mock import patch
        import json
        scheduler = self._shared_scheduler()
        for index, (body, header) in enumerate([(True, False), (False, True), (False, False)]):
            vault = Mock()
            vault.credentials.return_value = {}
            with Bilibili(vault, None) as adapter, patch.object(adapter.session, "request") as request:
                response = request.return_value.__enter__.return_value
                response.status_code = 200
                response.headers = {"x-bili-gaia-vvoucher": "header-private"} if header else {}
                payload = {"v_voucher": "body-private"} if body else None
                response.iter_content.return_value = [json.dumps({"code": -352, "data": payload}).encode()]
                sections.bili_boards(scheduler, adapter, self.now + index * HOUR, str)
                request.assert_called_once()
                self.assertEqual(scheduler.bili_attempt["status"], "blocked")
                self.assertIs(scheduler.bili_attempt["errors"][0]["voucher_present"], body or header)
        with self.db.connect() as conn:
            saved = [r[0] for r in conn.execute("SELECT result FROM bili_chart_attempts")]
        self.assertEqual(len(saved), 3)
        self.assertNotIn("private", str(saved))

    def test_bili_cooldown_shared_across_restart_with_safe_error_codes(self):
        scheduler, adapter = self._shared_scheduler(), self._shared_adapter()
        sections.bili_boards(scheduler, adapter, self.now, str)
        del adapter._web
        adapter.http = Mock(return_value={"code": -352, "message": "private"})
        sections.bili_boards(scheduler, adapter, self.now+900, str)
        worker = self._shared_scheduler()
        unused = self._shared_adapter()
        cached = sections.bili_boards(worker, unused, self.now+1200, str, subscription=True)
        self.assertEqual([row.ts for row in cached.items], [self.now])
        held = sections.bili_boards(worker, unused, self.now+HOUR, str, subscription=True)
        self.assertFalse(held.items)
        unused._web.assert_not_called()
        self.assertEqual(worker.bili_attempt["errors"][0]["code"], -352)
        self.assertNotIn("private", str(worker.bili_attempt))
        self.assertEqual(worker.next_partition_at, self.now+900+HOUR)
        self.assertEqual(worker.partition_attempt["ts"], self.now)
        sections.bili_boards(worker, unused, worker.next_partition_at, str)
        unused.partition_boards.assert_called_once()

    def test_bili_concurrent_claim_and_http_diagnostics(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        first, second = self._shared_scheduler(), self._shared_scheduler()
        a, b = self._shared_adapter(), self._shared_adapter()
        entered, release = Event(), Event()

        def slow(*args, **kwargs):
            entered.set()
            release.wait(5)
            raise Unavailable("HTTP 429", blocked=True)

        del a._web
        a.http = slow
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(sections.bili_boards, first, a, self.now, str, subscription=True)
            try:
                self.assertTrue(entered.wait(3))
                self.assertFalse(sections.bili_boards(second, b, self.now, str).items)
                b._web.assert_not_called()
            finally:
                release.set()
            pending.result()
        self.assertEqual(first.bili_attempt["errors"][0]["http"], 429)
        self.assertEqual(first.bili_attempt["status"], "blocked")
        a.partition_boards.assert_not_called()

    def test_partition_budget_is_visible(self):
        from unittest.mock import patch
        adapter = object.__new__(Bilibili)
        with patch("tracker.adapters.bilibili.time.monotonic", side_effect=[0,19]):
            self.assertEqual(adapter.partition_boards(self.now), [])
        self.assertEqual(adapter.partition_log["分区榜·影视"]["status"], "budget")
        self.assertEqual(adapter.partition_log["分区榜·游戏"]["status"], "skipped")

    def test_day_view_has_separate_latest_and_best_with_pagination(self):
        self.db.save_boards([BoardEntry("小红书", self.now-25*HOUR, "已过期", 1),
                             BoardEntry("小红书", self.now-HOUR, "第一", 1, 100),
                             BoardEntry("小红书", self.now-HOUR, "第二", 2),
                             BoardEntry("小红书", self.now, "第二", 1, 200)])
        data = sections.sample_history(self.db, self.now, "小红书", limit=1)
        self.assertEqual(data["boards"][0]["distinct_count"], 2)
        self.assertEqual(data["items"][0]["latest_rank"], 1)
        self.assertTrue(data["has_more"])
        data = sections.sample_history(self.db, self.now, "小红书", "公开热榜", offset=1)
        self.assertIsNone(data["items"][0]["latest_rank"])
        self.assertEqual(data["items"][0]["heat"], 100)
        self.assertFalse(data["has_more"])

    def test_snapshot_frequency_and_chart_changes_are_independent(self):
        def observe(seconds_ago, names, heat):
            self.db.save_boards([BoardEntry("微博", self.now-seconds_ago, title, index, heat)
                                 for index, title in enumerate(names, 1)])
            return sections.sample_history(self.db, self.now, "微博")["boards"][0]

        first = observe(3600, "甲乙", 100)
        self.assertIsNone(first["median_snapshot_seconds"])
        self.assertIsNone(first["last_position_change_at"])
        duplicate = observe(3600, "甲乙", 120)
        self.assertEqual(duplicate["snapshot_count"], 1)
        heat_only = observe(3000, "甲乙", 200)
        self.assertEqual(heat_only["median_snapshot_seconds"], 600)
        self.assertIsNone(heat_only["last_position_change_at"])
        reordered = observe(2400, "乙甲", 200)
        self.assertEqual(reordered["last_position_change_at"], self.now-2400)
        unchanged = observe(0, "乙甲", 300)
        self.assertEqual(unchanged["median_snapshot_seconds"], 600)
        self.assertEqual(unchanged["last_position_change_at"], self.now-2400)

    def test_douyin_clock_and_mirror_use_no_credentials(self):
        adapter = object.__new__(Douyin)
        adapter.http = Mock(return_value={"status_code": 0, "active_time": "2025-01-01 08:00:00",
                                          "word_list": [{"word": "游戏", "hot_value": 100}]})
        result = adapter.board(1735689600, "public")
        self.assertEqual((result[0].ts, result[0].heat), (1735689600, 100))
        with self.assertRaises(Unavailable):
            adapter.board(1735689600 + 4 * HOUR, "public")
        wb = object.__new__(Weibo)
        wb.http = Mock(return_value={"code": 200, "data": [{"title": "电影", "hot_value": 20}]})
        entry, = wb.board(self.now, "public")
        self.assertEqual((entry.title, entry.heat), ("电影", 20))
        self.assertNotIn("credential", wb.http.call_args.kwargs)
        self.assertEqual(archive_heat({"score": "947.5w"}), 9475000)
        self.assertIsNone(archive_heat({"score": "NaNw"}))

    def test_hour_retains_newest_only_and_gap_is_not_zero(self):
        hour = self.now // HOUR * HOUR - HOUR
        for ts, title in [(hour-2*HOUR, "游戏"), (hour+60, "电影"), (hour, "游戏")]:
            self.db.save_boards([BoardEntry("微博", ts, title, 1)])
        series = sections.curves(self.db, self.now, "游戏", "", "24h")["series"]
        self.assertEqual([(p["ts"], p["value"]) for p in series["微博"]], [(hour-2*HOUR, 100), (hour, 0)])
        self.assertFalse(series["B站"])
        self.assertEqual(sections.rankings(self.db, self.now)["sections"][0]["section"], "影视综艺")

    def test_no_topic_required_and_no_keyword_analytics_writes(self):
        with self.db.connect(write=True) as conn:
            conn.execute("DELETE FROM topics")
        public = Mock(side_effect=OSError())
        adapter = Mock()
        adapter.collect.return_value = Collection([BoardEntry("B站", self.now, "游戏直播", 1)], "public", (), True)
        factory = Mock()
        factory.return_value.__enter__ = Mock(return_value=adapter)
        factory.return_value.__exit__ = Mock(return_value=False)
        app = create_app(self.db.path, autostart=False, adapter_factory=factory, board_fetch=public)
        with TestClient(app, base_url="http://127.0.0.1") as client:
            with self.db.connect(write=True) as conn:
                conn.execute("DELETE FROM topics")
            self.assertEqual(client.get("/api/sections").json()["sections"], [])
            for _ in range(2):
                data = client.get("/api/sections?refresh=true").json()
                self.assertEqual(data["sections"][0]["section"], "游戏")
            policy = data["refresh_policy"]
            self.assertEqual(policy["foreground_seconds"], 300)
            self.assertEqual(policy["background_seconds"], HOUR)
            self.assertEqual(policy["partition_seconds"], HOUR)
            self.assertFalse(policy["background_enabled"])
            self.assertEqual(policy["checked_at"], data["checked_at"])
            self.assertEqual(client.get("/api/sections/samples").json()["refresh_policy"], policy)
            public.assert_called_once()
            self.assertEqual(client.get("/api/sections?platform=不存在").status_code, 422)
            self.assertEqual(client.get("/api/sections/curves?section=游戏").json()["series"]["B站"][0]["value"], 100)
        with self.db.connect() as conn:
            self.assertFalse(conn.execute("SELECT 1 FROM board_snapshots").fetchone())
            self.assertFalse(conn.execute("SELECT 1 FROM topics").fetchone())

    def test_backfill_ignores_partial_legacy_matches_and_external_boards(self):
        with self.db.connect(write=True) as conn:
            for platform, board, count in [("B站", "综合排行榜", 10), ("微博", "公开热榜", 3), ("抖音", "外部热榜", 10)]:
                self.db._store_boards(conn, [BoardEntry(platform, self.now, f"游戏{i}", i, board=board)
                                             for i in range(1, count + 1)])
        sections.backfill(self.db, self.now)
        series = sections.curves(self.db, self.now, "游戏", "", "24h")["series"]
        self.assertEqual(series["B站"][0]["value"], 100)
        self.assertTrue(series["B站"][0]["inferred"])
        self.assertEqual(series["微博"], [])
        self.assertEqual(series["抖音"], [])
