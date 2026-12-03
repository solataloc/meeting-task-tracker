# -*- coding: utf-8 -*-
"""V4.2 回归：会议回顾只放「已分析完成」的会议，未完成的进草稿箱。

用户 2026-09-10 要求：分析不了任务的会议不要放进会议回顾；
放进去的必须是分析完任务的会议；分析不了的进草稿箱。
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

_TMP = Path(tempfile.mkdtemp(prefix="mtt_draft_"))
config.MOCK_MODE = True

import db as dbm  # noqa: E402
import app as webapp  # noqa: E402
from core import llm_client  # noqa: E402

RAW = "张三负责把登录接口改完，下周三前给到测试。李四跟进压测报告。"
T1 = "V42-未确认会议"
T2 = "V42-确认完成会议"
T3 = "V42-抽取失败会议"
HELD = "2026-09-05T10:00"


class DraftBoxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config.DB_PATH = _TMP / "tracker_draft.db"
        config.MOCK_MODE = True
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    def _create(self, topic):
        r = self.client.post("/api/meetings", json={
            "topic": topic, "held_at": HELD, "raw_text": RAW})
        return r.status_code, r.get_json()

    def _reviewed_ids(self):
        return {m["id"] for m in self.client.get("/api/meetings").get_json()}

    def _draft_ids(self):
        return {m["id"] for m in self.client.get("/api/meetings/drafts").get_json()}

    def test_01_confirmed_meeting_in_review(self):
        """确认入库的会议 -> 进会议回顾，不在草稿箱。"""
        code, p = self._create(T2)
        self.assertEqual(code, 200, p)
        mid = p["meeting_id"]
        self.assertNotIn(mid, self._reviewed_ids(), "未确认前不应进回顾")
        self.assertIn(mid, self._draft_ids(), "未确认前应在草稿箱")

        c = self.client.post(f"/api/meetings/{mid}/confirm", json={
            "tasks": [{"title": "改登录接口", "owner_id": None,
                       "owner_text": "张三", "deadline": None,
                       "source_text": "张三负责把登录接口改完"}],
            "extras": {"decisions": [], "risks": [], "pendings": []},
            "changes": {"added": 0, "edited": 0, "deleted": 0},
        })
        self.assertEqual(c.status_code, 201, c.get_json())
        self.assertIn(mid, self._reviewed_ids(), "确认后必须进回顾")
        self.assertNotIn(mid, self._draft_ids(), "确认后应离开草稿箱")

    def test_02_unconfirmed_meeting_in_draft_not_review(self):
        """抽取成功但未确认 -> 只进草稿箱，不进回顾。"""
        code, p = self._create(T1)
        self.assertEqual(code, 200, p)
        mid = p["meeting_id"]
        self.assertNotIn(mid, self._reviewed_ids())
        self.assertIn(mid, self._draft_ids())

    def test_03_failed_extraction_no_record_anywhere(self):
        """抽取失败 -> 既不在回顾也不在草稿箱（记录已删除）。"""
        with mock.patch.object(llm_client, "extract_json",
                               side_effect=llm_client.ExtractionError("api_timeout", "x")):
            code, p = self._create(T3)
        self.assertEqual(code, 200, p)
        self.assertFalse(p.get("ok"))
        self.assertNotIn("meeting_id", p)
        rows = self.conn.execute(
            "SELECT id FROM meetings WHERE topic=?", (T3,)).fetchall()
        self.assertEqual(len(rows), 0, "失败会议不得留在库里")

    def test_04_confirm_with_zero_tasks_rejected(self):
        """确认时任务全删光 -> 422 拒绝，不产生空会议。"""
        code, p = self._create(T2 + "-空")
        mid = p["meeting_id"]
        c = self.client.post(f"/api/meetings/{mid}/confirm", json={
            "tasks": [], "extras": {"decisions": [], "risks": [], "pendings": []},
            "changes": {"added": 0, "edited": 0, "deleted": 3},
        })
        self.assertEqual(c.status_code, 422)
        self.assertNotIn(mid, self._reviewed_ids(), "0 任务不得进回顾")

    def test_05_legacy_empty_meeting_demoted(self):
        """历史脏数据：无任务的 reviewed 会议启动时降级为草稿。"""
        cur = self.conn.execute(
            "INSERT INTO meetings(topic, held_at, raw_text, status)"
            " VALUES(?,?,?,'reviewed')", ("V42-历史空壳", HELD, RAW))
        self.conn.commit()
        legacy_id = cur.lastrowid
        self.assertIn(legacy_id, self._reviewed_ids(), "插入时应可见")
        dbm._demote_empty_meetings(self.conn)      # 模拟下次启动
        self.assertNotIn(legacy_id, self._reviewed_ids(), "空壳必须降级出回顾")
        self.assertIn(legacy_id, self._draft_ids(), "应落到草稿箱")


if __name__ == "__main__":
    unittest.main(verbosity=2)
