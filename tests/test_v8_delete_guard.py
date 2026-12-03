# -*- coding: utf-8 -*-
"""V8 回归：会议删除保护（此前只有成员删除保护的测试，会议这条是缺口）。

设计意图（app.py delete_meeting）
--------------------------------
- 无 ?force=1 且会议已有任务入库 -> 409，防误删。
- 无 ?force=1 且会议尚无任务（草稿/抽取失败遗留）-> 允许删除，便于清理。
- 带 ?force=1 -> 级联删除该会议的任务及其事件/提醒日志/回执/审计。

为什么补：实机验证脚本不敢拿真实业务数据做删除实验，这条保护此前
在自动化里没有覆盖；而它一旦失效就是不可逆的数据丢失。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_delguard_"))
config.MOCK_MODE = True
config.DB_PATH = _TMP / "delguard.db"

import app as webapp  # noqa: E402
import db as dbm  # noqa: E402

RAW = (
    "会议内容：\n"
    "张伟负责整理发布材料，9月25日前提交。\n"
    "李四负责回归测试，9月26日前完成。\n"
)


class MeetingDeleteGuardTests(unittest.TestCase):
    """删除保护的三条路径 + 不存在资源。"""

    @classmethod
    def setUpClass(cls):
        cls.conn = dbm.init_db()
        cls.addClassCleanup(cls.conn.close)
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True
        cls._ensure_user("张伟")
        cls._ensure_user("李四")

    @classmethod
    def _ensure_user(cls, name):
        r = cls.client.post("/api/users", json={"name": name})
        if r.status_code in (200, 201):
            return r.get_json().get("id")
        if r.status_code == 409:
            return r.get_json().get("user_id")
        raise AssertionError(r.get_data(as_text=True))

    def _mk_confirmed_meeting(self, topic):
        """建会议并确认入库（MOCK 模式，确定性）。返回 mid。"""
        r = self.client.post("/api/meetings", json={
            "topic": topic, "held_at": "2026-09-14T10:00",
            "participants": "张伟,李四", "raw_text": RAW,
        })
        self.assertEqual(200, r.status_code, r.get_data(as_text=True))
        data = r.get_json()
        self.assertTrue(data.get("meeting_id"), f"抽取未成功: {data}")
        mid = data["meeting_id"]
        tasks = data.get("tasks") or []
        body = [{"title": t["title"], "owner_id": t.get("owner_id"),
                 "owner_text": t.get("owner_name") or "",
                 "deadline": t.get("deadline") or "",
                 "deadline_expr": t.get("deadline_expr"),
                 "action_type": t.get("action_type"),
                 "source_text": t.get("source_text")} for t in tasks]
        cf = self.client.post(f"/api/meetings/{mid}/confirm",
                              json={"tasks": body,
                                    "extras": {"decisions": [], "risks": [], "pendings": []}})
        self.assertEqual(201, cf.status_code, cf.get_data(as_text=True))
        return mid, len(tasks)

    # ------------------------------------------------------------------
    def test_delete_meeting_with_tasks_rejected_409(self):
        """有任务的会议不带 force 删除 -> 409，且数据仍在。"""
        mid, n = self._mk_confirmed_meeting("V8 删除保护·有任务")
        self.assertGreaterEqual(n, 1, "前置条件：该会议应有任务入库")
        r = self.client.delete(f"/api/meetings/{mid}")
        self.assertEqual(409, r.status_code, r.get_data(as_text=True))
        self.assertEqual(n, (r.get_json() or {}).get("task_count"),
                         "响应应告知被保护的任务数")
        # 数据仍在
        self.assertEqual(200, self.client.get(f"/api/meetings/{mid}").status_code)

    def test_delete_empty_meeting_allowed(self):
        """尚无任务的会议（草稿）允许删除，便于清理。"""
        r = self.client.post("/api/meetings", json={
            "topic": "V8 删除保护·空会议", "held_at": "2026-09-14T11:00",
            "participants": "张伟",
            "raw_text": "今天只聊了天气，没有需要跟进的事项。",
        })
        # MOCK 下可能抽出 0 任务但仍返回 meeting_id（草稿）
        body = r.get_json() or {}
        mid = body.get("meeting_id")
        if not mid:
            self.skipTest("MOCK 未产出 meeting_id，无法验证空会删除")
        conn = dbm.get_conn()
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) c FROM tasks WHERE meeting_id=? AND deleted_at IS NULL",
                (mid,)).fetchone()["c"]
        finally:
            conn.close()
        if cnt:
            self.skipTest(f"该样本意外产出 {cnt} 个任务，非空会场景")
        r2 = self.client.delete(f"/api/meetings/{mid}")
        self.assertEqual(200, r2.status_code, r2.get_data(as_text=True))
        self.assertEqual(404, self.client.get(f"/api/meetings/{mid}").status_code)

    def test_force_delete_cascades(self):
        """force=1 级联删除：会议、任务、回执/日志/事件一并清掉。"""
        mid, n = self._mk_confirmed_meeting("V8 删除保护·强制清理")
        conn = dbm.get_conn()
        try:
            tids = [r["id"] for r in conn.execute(
                "SELECT id FROM tasks WHERE meeting_id=?", (mid,))]
        finally:
            conn.close()
        self.assertTrue(tids)
        r = self.client.delete(f"/api/meetings/{mid}?force=1")
        self.assertEqual(200, r.status_code, r.get_data(as_text=True))
        self.assertTrue((r.get_json() or {}).get("forced"))
        conn = dbm.get_conn()
        try:
            left_t = conn.execute(
                "SELECT COUNT(*) c FROM tasks WHERE meeting_id=?", (mid,)).fetchone()["c"]
            left_m = conn.execute(
                "SELECT COUNT(*) c FROM meetings WHERE id=?", (mid,)).fetchone()["c"]
            left_r = conn.execute(
                "SELECT COUNT(*) c FROM reminder_receipts WHERE task_id IN (%s)"
                % ",".join("?" * len(tids)), tids).fetchone()["c"]
        finally:
            conn.close()
        self.assertEqual(0, left_m, "会议未删除")
        self.assertEqual(0, left_t, "任务未级联删除")
        self.assertEqual(0, left_r, "回执未级联删除")

    def test_delete_missing_meeting_404(self):
        r = self.client.delete("/api/meetings/999999")
        self.assertEqual(404, r.status_code)


if __name__ == "__main__":
    unittest.main(verbosity=2)
