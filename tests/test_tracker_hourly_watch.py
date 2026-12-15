import unittest

from tracker.hourly_watch import change


class HourlyWatchTests(unittest.TestCase):
    def setUp(self):
        self.old = {"last_revisit": 100, "rates": {"a": [10, 100], "b": [90, 100]}}

    def test_same_count_different_members(self):
        row = {"last_revisit": 200, "rates": {"a": [15, 200], "c": [1, 200]}}
        self.assertEqual(change(row, self.old, True, False), "1 件同作速度 +50.0%")

    def test_missing_and_stale_are_not_cooling(self):
        self.assertEqual(change({}, self.old, True, False), "暂无可比回访")
        row = {"last_revisit": 200, "rates": {"a": [2, 100], "c": [1, 200]}}
        self.assertEqual(change(row, self.old, True, False), "无新增同作回访")

    def test_branch_and_gap_suppress_change(self):
        row = {"last_revisit": 200, "rates": {"a": [2, 200]}}
        self.assertIn("分支", change(row, self.old, True, True))
        self.assertIn("间隔", change(row, self.old, False, False))
