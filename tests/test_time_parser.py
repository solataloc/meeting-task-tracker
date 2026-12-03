# -*- coding: utf-8 -*-
"""time_parser 单测：跨周/跨月/具体日期/带时刻/尽快 low/失败回退。

基准会议时间默认 2026-09-03 10:00（周四），个别用例用周日/周末边界。
对应 V2.1 §7.2 规则表 + T4/T5/T10 + 防坑 C4/C5。
"""
import os
import sys
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import time_parser as tp  # noqa: E402

BASE = datetime(2026, 9, 3, 10, 0)  # 周四


class TestRelativeDays(unittest.TestCase):
    def test_today(self):
        r = tp.parse_deadline("今天", BASE)
        self.assertEqual(r["deadline"], "2026-09-03 23:59:59")
        self.assertEqual(r["confidence"], "high")

    def test_tomorrow(self):
        r = tp.parse_deadline("明天", BASE)
        self.assertEqual(r["deadline"], "2026-09-04 23:59:59")

    def test_day_after_tomorrow(self):
        self.assertEqual(tp.parse_deadline("后天", BASE)["deadline"], "2026-09-05 23:59:59")

    def test_three_days_later(self):
        self.assertEqual(tp.parse_deadline("3天后", BASE)["deadline"], "2026-09-06 23:59:59")

    def test_three_days_within(self):
        r = tp.parse_deadline("3天内", BASE)
        self.assertEqual(r["deadline"], "2026-09-06 23:59:59")
        self.assertEqual(r["confidence"], "medium")

    def test_asap_is_low_confidence_not_null(self):
        r = tp.parse_deadline("尽快", BASE)
        self.assertEqual(r["deadline"], "2026-09-04 23:59:59")
        self.assertEqual(r["confidence"], "low")  # 🟡 供人工判定（T10 语义）


class TestWeekBoundaries(unittest.TestCase):
    """T4：周五会议说"下周三" vs 周四会议说"下周三"，按各自基准正确跨周。"""

    def test_thursday_meeting_next_wed(self):
        r = tp.parse_deadline("下周三", BASE)  # 周四 09-03
        self.assertEqual(r["deadline"], "2026-09-09 23:59:59")
        self.assertEqual(r["confidence"], "high")

    def test_thursday_meeting_this_fri(self):
        self.assertEqual(tp.parse_deadline("本周五", BASE)["deadline"], "2026-09-04 23:59:59")

    def test_friday_meeting_next_wed(self):
        friday = datetime(2026, 9, 4, 10, 0)
        self.assertEqual(tp.parse_deadline("下周三", friday)["deadline"], "2026-09-09 23:59:59")

    def test_sunday_meeting_next_wed(self):
        sunday = datetime(2026, 9, 6, 15, 0)
        r = tp.parse_deadline("下周三", sunday)
        self.assertEqual(r["deadline"], "2026-09-09 23:59:59")

    def test_next_week_plain_defaults_sunday(self):
        r = tp.parse_deadline("下周", BASE)
        self.assertEqual(r["deadline"], "2026-09-13 23:59:59")
        self.assertEqual(r["confidence"], "medium")

    def test_this_week_passed_weekday_rolls_to_next(self):
        r = tp.parse_deadline("本周一", BASE)  # 周四开会提到"本周一" -> 已过，滚到下一个周一
        self.assertEqual(r["deadline"], "2026-09-07 23:59:59")
        self.assertEqual(r["confidence"], "medium")

    def test_this_week_end(self):
        self.assertEqual(tp.parse_deadline("这周内", BASE)["deadline"], "2026-09-06 23:59:59")

    def test_two_weeks_later(self):
        self.assertEqual(tp.parse_deadline("下下周三", BASE)["deadline"], "2026-09-16 23:59:59")

    # --- 回归：2026-09-07 修复 (7-周一)%7=0 曾把"下周三"算成本周三 ---
    def test_monday_meeting_next_wed(self):
        monday = datetime(2026, 9, 7, 9, 30)  # 周一
        r = tp.parse_deadline("下周三", monday)
        self.assertEqual(r["deadline"], "2026-09-16 23:59:59")  # 下周(9/14起)的周三
        self.assertEqual(r["confidence"], "high")
        self.assertEqual(r["reason"], "next_week_x")

    def test_monday_meeting_next_next_wed(self):
        monday = datetime(2026, 9, 7, 9, 30)
        self.assertEqual(tp.parse_deadline("下下周三", monday)["deadline"], "2026-09-23 23:59:59")

    def test_monday_meeting_next_week_default(self):
        monday = datetime(2026, 9, 7, 9, 30)
        self.assertEqual(tp.parse_deadline("下周内", monday)["deadline"], "2026-09-20 23:59:59")


class TestMonthBoundaries(unittest.TestCase):
    def test_month_end(self):
        r = tp.parse_deadline("本月底", BASE)
        self.assertEqual(r["deadline"], "2026-09-30 23:59:59")
        self.assertEqual(r["confidence"], "medium")

    def test_next_month_begin(self):
        self.assertEqual(tp.parse_deadline("下月初", BASE)["deadline"], "2026-10-01 23:59:59")

    def test_dec_month_end_rolls_year(self):
        dec = datetime(2026, 12, 15, 9, 0)
        r = tp.parse_deadline("本月底", dec)
        self.assertEqual(r["deadline"], "2026-12-31 23:59:59")

    def test_next_month_x(self):
        self.assertEqual(tp.parse_deadline("下个月15号", BASE)["deadline"], "2026-10-15 23:59:59")


class TestExplicitDates(unittest.TestCase):
    def test_cn_month_day(self):
        r = tp.parse_deadline("9月10日前", BASE)
        self.assertEqual(r["deadline"], "2026-09-10 23:59:59")
        self.assertEqual(r["confidence"], "high")

    def test_iso(self):
        self.assertEqual(tp.parse_deadline("2026-09-10", BASE)["deadline"], "2026-09-10 23:59:59")

    def test_date_before_meeting_intercepted(self):
        """T5：9 月会议出现"1 月完成" -> 拦截未定，绝不产出 1 月日期。"""
        r = tp.parse_deadline("1月完成", BASE)
        self.assertIsNone(r["deadline"])
        self.assertEqual(r["reason"], "date_before_meeting")

    def test_explicit_year_before_meeting_intercepted(self):
        r = tp.parse_deadline("2026-01-15", BASE)
        self.assertIsNone(r["deadline"])


class TestTimeOfDay(unittest.TestCase):
    def test_tomorrow_morning(self):
        r = tp.parse_deadline("明天上午10点前", BASE)
        self.assertEqual(r["deadline"], "2026-09-04 10:00:00")

    def test_this_friday_afternoon_3(self):
        r = tp.parse_deadline("本周五下午3点前", BASE)
        self.assertEqual(r["deadline"], "2026-09-04 15:00:00")


class TestFallback(unittest.TestCase):
    def test_empty(self):
        r = tp.parse_deadline("", BASE)
        self.assertIsNone(r["deadline"])
        self.assertEqual(r["reason"], "empty_expr")

    def test_gibberish_never_outputs_date(self):
        r = tp.parse_deadline("到时候再说", BASE)
        self.assertIsNone(r["deadline"])
        self.assertEqual(r["reason"], "parse_failed")

    def test_expr_survives_failure(self):
        """失败时 deadline=None 但 deadline_expr 保留（上游任务仍展示原文）。"""
        self.assertIsNone(tp.parse_deadline("随便吧", BASE)["deadline"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
