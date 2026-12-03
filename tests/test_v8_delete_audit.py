# -*- coding: utf-8 -*-
"""V8 回归：会议删除必须留痕（此前删除是「静默」的）。

背景（2026-09-15 实机验证时暴露）
--------------------------------
app.py delete_meeting 里有一句：

    conn.execute("DELETE FROM audit_log WHERE meeting_id=?", (mid,))

它会连带清掉该会议的全部审计，**同时不写任何「这个会议被删除」的记录**。
后果：一次数据删除事件事后完全无法追溯（谁删的、何时删的、删的是什么），
违背项目铁律「静默失败/静默动作必须留痕、原因可分类」。

实测事故：实机验证前后会议总数 9 -> 8，因为审计被连带清掉，
连「少了哪一个会议」都查不出来（只能靠历史备份反推）。

本测试锁定的契约
----------------
1. 删除成功 -> 必写一条 stage='meeting_delete' 的审计；
   该条 meeting_id 必须为 NULL（否则会被同一次 DELETE 连带清掉，等于没写）。
2. 留痕要能事后认人：detail 里带 topic / held_at / 任务数 / 被清掉的审计条数。
3. 原有行为不回归：该会议关联的历史审计仍应被清掉（避免脏数据）。
   例外（V9 补）：status='degraded' 的降级留痕只解绑 meeting_id、
   不物理删除，因为它是 /api/health 降级计数的数据源，删了会让
   健康指标随数据清理回退。契约见 test_v9_degraded_survives_delete.py。
4. 删除不存在的会议 -> 404，不应留下 delete 留痕。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_delaudit_"))
config.MOCK_MODE = True
config.DB_PATH = _TMP / "delaudit.db"

import app as webapp  # noqa: E402
import db as dbm  # noqa: E402

RAW = (
    "会议内容：\n"
    "张伟负责整理发布材料，9月25日前提交。\n"
    "李四负责回归测试，9月26日前完成。\n"
)

STAGE = "meeting_delete"


class MeetingDeleteAuditTests(unittest.TestCase):
    """删除留痕的三类路径 + 边界。"""

    @classmethod
    def setUpClass(cls):
        cls.conn = dbm.init_db()
        cls.addClassCleanup(cls.conn.close)
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    # -- helpers -------------------------------------------------------
    def _mk_meeting(self, topic, confirm=False):
        """建会议；confirm=True 时确认入库。返回 (mid, task_n)。"""
        r = self.client.post("/api/meetings", json={
            "topic": topic, "held_at": "2026-09-14T10:00",
            "participants": "张伟,李四", "raw_text": RAW,
        })
        self.assertEqual(200, r.status_code, r.get_data(as_text=True))
        js = r.get_json()
        self.assertTrue(js.get("meeting_id"), "抽取未成功（MOCK 模式应稳定成功）")
        mid = js["meeting_id"]
        tasks = js.get("tasks") or []
        if not confirm:
            return mid, 0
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

    def _audits(self, mid):
        return self.conn.execute(
            "SELECT id, stage, status, reason, detail FROM audit_log WHERE meeting_id=?",
            (mid,)).fetchall()

    def _delete_marks(self, keyword=None):
        rows = self.conn.execute(
            "SELECT meeting_id, stage, status, reason, detail FROM audit_log"
            " WHERE stage=? ORDER BY id", (STAGE,)).fetchall()
        if keyword is None:
            return rows
        return [r for r in rows
                if keyword in (r["detail"] or "")]

    # -- 契约 ----------------------------------------------------------
    def test_delete_empty_meeting_writes_audit(self):
        """删除空会议必须留下一条 meeting_delete 留痕。"""
        mid, _ = self._mk_meeting("V8 留痕·空会议")
        before = len(self._delete_marks())
        r = self.client.delete(f"/api/meetings/{mid}")
        self.assertEqual(200, r.status_code, r.get_data(as_text=True))
        after = self._delete_marks()
        self.assertEqual(before + 1, len(after),
                         "删除会议后应新增且仅新增一条 meeting_delete 审计")
        row = after[-1]
        self.assertIsNone(row["meeting_id"],
                          "留痕的 meeting_id 必须为 NULL，否则会被同一次 "
                          "DELETE FROM audit_log 连带清掉，等于没写")
        self.assertEqual("ok", row["status"])

    def test_delete_audit_is_identifiable(self):
        """留痕要能事后认人：detail 里带 topic / held_at / 计数。"""
        topic = "V8 留痕·可辨识主题"
        mid, _ = self._mk_meeting(topic)
        self.client.delete(f"/api/meetings/{mid}")
        rows = self._delete_marks(topic)
        self.assertEqual(1, len(rows), f"应按 topic 找到留痕，实得 {len(rows)} 条")
        d = json.loads(rows[0]["detail"])
        for key in ("meeting_id", "topic", "held_at", "task_rows", "audit_rows"):
            self.assertIn(key, d, f"留痕 detail 缺字段 {key}")
        self.assertEqual(mid, d["meeting_id"])
        self.assertEqual(topic, d["topic"])

    def test_force_delete_audit_counts_tasks(self):
        """force 级联删除：留痕要标明任务数与被清掉的审计条数。"""
        topic = "V8 留痕·带任务强删"
        mid, n = self._mk_meeting(topic, confirm=True)
        self.assertGreaterEqual(n, 1, "前置条件：该会议应有任务入库")
        audit_before = len(self._audits(mid))
        self.assertGreaterEqual(audit_before, 1,
                                "前置条件：确认入库应已产生审计（extract/confirm 等）")
        r = self.client.delete(f"/api/meetings/{mid}?force=1")
        self.assertEqual(200, r.status_code, r.get_data(as_text=True))
        rows = self._delete_marks(topic)
        self.assertEqual(1, len(rows))
        d = json.loads(rows[0]["detail"])
        self.assertEqual(n, d["task_rows"], "留痕里的任务数应与实际删除一致")
        self.assertEqual(audit_before, d["audit_rows"],
                         "留痕里的 audit_rows 应等于被清掉的历史审计条数")
        self.assertEqual("force", rows[0]["reason"])

    def test_original_audit_still_purged(self):
        """原有行为不回归：该会议关联的历史审计仍应被清掉。

        注意断言用的是 WHERE meeting_id=? —— 降级留痕在 V9 改为解绑
        （meeting_id 置 NULL）而非删除，故本条依然成立。
        """
        mid, _ = self._mk_meeting("V8 留痕·历史审计清理", confirm=True)
        self.assertGreaterEqual(len(self._audits(mid)), 1)
        self.client.delete(f"/api/meetings/{mid}?force=1")
        self.assertEqual([], self._audits(mid),
                         "会议删除后不应残留它名下的历史审计")
        # 但删除事件本身必须还在（这是本次修复的核心）
        self.assertEqual(1, len(self._delete_marks("V8 留痕·历史审计清理")))

    def test_delete_missing_meeting_no_audit(self):
        """删除不存在的会议 -> 404，不应留下 delete 留痕。"""
        before = len(self._delete_marks())
        r = self.client.delete("/api/meetings/999999?force=1")
        self.assertEqual(404, r.status_code)
        self.assertEqual(before, len(self._delete_marks()),
                         "失败路径不应写成功留痕（否则留痕不可信）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
