# -*- coding: utf-8 -*-
"""validator 单测：三重反幻觉闸门（结构/人名溯源/日期表达溯源）。

对应 V2.1 §5 + T3/T10/T13 + 防坑 C3/C4/C6。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.validator import validate_extract  # noqa: E402

RAW = "张三负责下周三之前把支付接口改完，李四负责测试。现在最大的风险是第三方支付接口可能延期。"


def sample(tasks, extra=None):
    data = {
        "meeting": {"topic": "支付项目周会", "date": "2026-09-03", "participants": None},
        "tasks": tasks,
        "decisions": [],
        "risks": [],
        "pending_confirmations": [],
    }
    if extra:
        data.update(extra)
    return data


class TestStructureGate(unittest.TestCase):
    def test_not_object(self):
        r = validate_extract("oops", RAW, "t")
        self.assertFalse(r["ok"])

    def test_missing_keys_flagged(self):
        r = validate_extract({"tasks": []}, RAW, "t")
        self.assertTrue(r["ok"])
        self.assertTrue(any("missing_key" in i for i in r["issues"]))

    def test_topic_fallback_to_user_input(self):
        data = sample([])
        data["meeting"] = {}
        r = validate_extract(data, RAW, "支付项目周会")
        self.assertEqual(r["cleaned"]["meeting"]["topic"], "支付项目周会")


class TestPersonGate(unittest.TestCase):
    def test_owner_in_original_kept(self):
        data = sample([{"title": "改完支付接口", "owner": "张三", "deadline_expr": "下周三",
                        "is_task": True, "source_text": "张三负责下周三之前把支付接口改完"}])
        r = validate_extract(data, RAW, "t")
        t = r["cleaned"]["tasks"][0]
        self.assertEqual(t["owner"], "张三")
        self.assertTrue(t["owner_in_text"])

    def test_fabricated_owner_stripped(self):
        """闸2：编造负责人"王五"（原文无此人）-> 置空 + issue，禁止保留。"""
        data = sample([{"title": "改完支付接口", "owner": "王五", "is_task": True,
                        "source_text": "张三负责把支付接口改完"}])
        r = validate_extract(data, RAW, "t")
        self.assertIsNone(r["cleaned"]["tasks"][0]["owner"])
        self.assertTrue(any("owner_not_in_original" in i for i in r["issues"]))


class TestExprGate(unittest.TestCase):
    def test_expr_not_in_source_dropped(self):
        """闸3：deadline_expr"下周五"在 source 里没有 -> 丢弃，不产出绝对日期。"""
        data = sample([{"title": "改完支付接口", "owner": "张三",
                        "deadline_expr": "下周五", "is_task": True,
                        "source_text": "张三负责把支付接口改完"}])
        r = validate_extract(data, RAW, "t")
        self.assertIsNone(r["cleaned"]["tasks"][0]["deadline_expr"])
        self.assertTrue(any("expr_not_in_source" in i for i in r["issues"]))


class TestNegationAndRules(unittest.TestCase):
    def test_is_task_false_excluded(self):
        data = sample([
            {"title": "改完支付接口", "is_task": True, "source_text": "张三负责改接口"},
            {"title": "这个先不做了", "is_task": False, "source_text": "这个先不做了"},
        ])
        r = validate_extract(data, RAW, "t")
        self.assertEqual(len(r["cleaned"]["tasks"]), 1)
        self.assertEqual(r["stats"]["non_tasks"], 1)

    def test_priority_missing_is_null_not_guessed(self):
        data = sample([{"title": "改接口", "is_task": True, "source_text": "张三改接口"}])
        r = validate_extract(data, RAW, "t")
        self.assertIsNone(r["cleaned"]["tasks"][0]["priority"])

    def test_risk_level_default_flagged(self):
        data = sample([], {"risks": [{"description": "接口延期", "level": "urgent"}]})
        r = validate_extract(data, RAW, "t")
        self.assertEqual(r["cleaned"]["risks"][0]["level"], "medium")
        self.assertTrue(any("level_defaulted" in i for i in r["issues"]))

    def test_source_not_substring_flagged_kept(self):
        data = sample([{"title": "改接口", "is_task": True,
                        "source_text": "这是一句编造的摘要"}])
        r = validate_extract(data, RAW, "t")
        self.assertTrue(any("source_not_substring" in i for i in r["issues"]))
        self.assertEqual(len(r["cleaned"]["tasks"]), 1)  # 不静默丢弃但留痕


if __name__ == "__main__":
    unittest.main(verbosity=2)
