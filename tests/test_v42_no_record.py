# -*- coding: utf-8 -*-
"""V4.2 回归：服务失败不落任何记录（用户 2026-09-10 明确要求）。

语义：create_meeting 中抽取失败（ok=False）或抽取器抛未捕获异常时，
刚插入的会议行必须立即删除——回顾列表永不出现空壳记录；
仅服务成功响应后才保留记录。失败本身通过 audit_log(meeting_id=NULL) 留痕。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v42_"))
config.MOCK_MODE = True

import db as dbm  # noqa: E402
import app as webapp  # noqa: E402
from core import llm_client  # noqa: E402

RAW = "张三负责把登录接口改完，下周三前给到测试。"
TOPIC, HELD = "V42-失败不落库验证会", "2026-09-04T14:00"


class NoRecordOnFailureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config.DB_PATH = _TMP / "tracker_v42.db"
        config.MOCK_MODE = True  # 重导/设置类用例可能翻模式，这里钉死 MOCK
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    def _meeting_count(self):
        return self.conn.execute(
            "SELECT COUNT(*) c FROM meetings WHERE topic=?", (TOPIC,)).fetchone()["c"]

    def _task_count(self):
        return self.conn.execute("SELECT COUNT(*) c FROM tasks").fetchone()["c"]

    def test_01_llm_failure_leaves_no_record(self):
        """LLM 抽取失败 -> 响应 ok=False 且 meetings/tasks 均无残留。"""
        with mock.patch.object(llm_client, "extract_json",
                               side_effect=llm_client.ExtractionError(
                                   "api_timeout", "upstream 504")):
            resp = self.client.post("/api/meetings", json={
                "topic": TOPIC, "held_at": HELD, "raw_text": RAW})
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertFalse(data.get("ok"))
        self.assertNotIn("meeting_id", data)
        self.assertTrue(data.get("discarded"))
        self.assertEqual(self._meeting_count(), 0, "失败后会议行必须被删除")
        self.assertEqual(self._task_count(), 0)

    def test_02_unhandled_exception_leaves_no_record(self):
        """抽取器抛未捕获异常 -> 502 且同样无任何记录（兜底分支）。"""
        with mock.patch.object(llm_client, "extract_json",
                               side_effect=RuntimeError("boom")):
            resp = self.client.post("/api/meetings", json={
                "topic": TOPIC, "held_at": HELD, "raw_text": RAW})
        self.assertEqual(resp.status_code, 502)
        self.assertEqual(self._meeting_count(), 0)

    def test_03_failure_leaves_audit_trace(self):
        """静默失败必须留痕：失败写入 audit_log 且 meeting_id 为 NULL（FK 安全）。"""
        with mock.patch.object(llm_client, "extract_json",
                               side_effect=llm_client.ExtractionError(
                                   "bad_json", "not object")):
            self.client.post("/api/meetings", json={
                "topic": TOPIC, "held_at": HELD, "raw_text": RAW})
        rows = self.conn.execute(
            "SELECT meeting_id, stage, status, reason FROM audit_log "
            "WHERE meeting_id IS NULL AND status='failed' ORDER BY id DESC LIMIT 1"
        ).fetchall()
        self.assertTrue(rows, "失败必须写入 audit_log 留痕")
        self.assertEqual(rows[0]["stage"], "extract")

    def test_04_success_still_persists(self):
        """成功路径不受影响：正常落库且响应带 meeting_id。"""
        resp = self.client.post("/api/meetings", json={
            "topic": TOPIC, "held_at": HELD, "raw_text": RAW})
        data = resp.get_json()
        self.assertEqual(resp.status_code, 200, data)
        self.assertTrue(data.get("ok"))
        self.assertIsNotNone(data.get("meeting_id"))
        self.assertEqual(self._meeting_count(), 1)

    def test_05_failed_then_reimport_same_content_ok(self):
        """失败后同内容重导：无残留记录 -> 不再触发 409，直接成功。"""
        with mock.patch.object(llm_client, "extract_json",
                               side_effect=llm_client.ExtractionError(
                                   "api_timeout", "upstream 504")):
            r1 = self.client.post("/api/meetings", json={
                "topic": TOPIC + "2", "held_at": HELD, "raw_text": RAW})
        self.assertFalse(r1.get_json().get("ok"))
        r2 = self.client.post("/api/meetings", json={
            "topic": TOPIC + "2", "held_at": HELD, "raw_text": RAW})
        data = r2.get_json()
        self.assertEqual(r2.status_code, 200, data)
        self.assertTrue(data.get("ok"), "失败无残留后重导必须畅通")


if __name__ == "__main__":
    unittest.main(verbosity=2)
