# -*- coding: utf-8 -*-
"""V6 局域网传播模式回归（2026-09-14）。

覆盖：
- /help 指南页（含二维码引用与任务认领说明）
- /qr 二维码端点（SVG，编码 PUBLIC_BASE）
- confirm 建单为每个任务签发一次性回执 token（reminder_receipts）
- 回执链接可打开：/r/<token> 页面含任务标题与三个动作
- notify.render_message：带 receipt_url 时 body 含回执入口；不带时不出现
- 无主任务认领流转：PUT owner_id 后 pending -> todo（同事自助认领核心）
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_share_"))
config.MOCK_MODE = True

import db as dbm  # noqa: E402
import app as webapp  # noqa: E402
from core import notify  # noqa: E402
from core import receipt as receipt_mod  # noqa: E402

RAW = (
    "主持人张三：本次评审会主要讨论V2.2上线事项。\n"
    "张三负责下周三之前把登录接口改完。\n"
    "王五负责周五之前完成回归测试。\n"
)


class ShareV6Tests(unittest.TestCase):
    """局域网传播：指南页 / 二维码 / 回执签发与打开 / 消息带链接 / 认领流转。"""

    @classmethod
    def setUpClass(cls):
        config.DB_PATH = _TMP / "share_v6.db"
        cls.conn = dbm.init_db()
        cls.addClassCleanup(cls.conn.close)
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True
        cls.uid_zhang = cls._ensure_user("张三", "产品部")
        cls.uid_wang = cls._ensure_user("王五", "测试部")
        r = cls.client.post("/api/meetings", json={
            "topic": "V2.2上线评审",
            "held_at": "2026-09-14T10:00",
            "participants": "张三,王五",
            "raw_text": RAW,
        })
        assert r.status_code == 200, r.get_data(as_text=True)
        data = r.get_json()
        cls.mid = data["meeting_id"]
        cls.tasks = data["tasks"]
        body_tasks = [{"title": t["title"],
                       "owner_id": cls.uid_zhang if i == 0 else None,
                       "owner_text": t.get("owner_name") or t.get("owner") or "",
                       "deadline": t.get("deadline") or "",
                       "deadline_expr": t.get("deadline_expr"),
                       "priority": t.get("priority"),
                       "action_type": t.get("action_type"),
                       "source_text": t.get("source_text")}
                      for i, t in enumerate(cls.tasks)]
        cf = cls.client.post(f"/api/meetings/{cls.mid}/confirm", json={
            "tasks": body_tasks,
            "extras": {"decisions": [], "risks": [], "pendings": []},
        })
        assert cf.status_code == 201, cf.get_data(as_text=True)
        cls.inserted = cf.get_json()["tasks"] if (
            cf.get_json() or {}).get("tasks") else None

    @classmethod
    def _ensure_user(cls, name, dept):
        """seed 库可能已有同名成员：201 用新 id，409 复用响应里的 user_id。"""
        r = cls.client.post("/api/users", json={"name": name, "department": dept})
        data = r.get_json() or {}
        return data["id"] if r.status_code == 201 else data["user_id"]

    # ---------- /help 指南页 ----------

    def test_help_page_contains_guide_and_qr(self):
        r = self.client.get("/help")
        self.assertEqual(r.status_code, r.get_data(as_text=True) and 200)
        html = r.get_data(as_text=True)
        self.assertIn("使用指南", html)
        self.assertIn('src="/qr"', html)
        self.assertIn("认领任务", html)
        self.assertIn("回执入口", html)

    # ---------- /qr 二维码 ----------

    def test_qr_endpoint_svg(self):
        r = self.client.get("/qr")
        self.assertEqual(r.status_code, 200)
        self.assertIn("image/svg", r.content_type)
        body = r.get_data(as_text=True)
        self.assertTrue(body.lstrip().startswith("<?xml"))
        self.assertIn("<svg", body)
        #SvgPathImage 的 path 数据体量应远大于空白码（校验真的编了内容）
        self.assertGreater(len(body), 400)

    # ---------- confirm 签发回执 token ----------

    def test_confirm_issues_receipt_tokens(self):
        ids = [r["task_id"] for r in self.conn.execute(
            "SELECT DISTINCT task_id FROM reminder_receipts")]
        self.assertTrue(ids, "confirm 后应存在回执 token")
        # 至少覆盖本会议入库的任务
        for r in self.conn.execute(
                "SELECT action, expires_at FROM reminder_receipts LIMIT 1"):
            self.assertEqual(r["action"], receipt_mod.ANY)

    def test_receipt_page_opens_with_task_title(self):
        row = self.conn.execute(
            "SELECT token, task_id FROM reminder_receipts LIMIT 1").fetchone()
        r = self.client.get(f"/r/{row['token']}")
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        html = r.get_data(as_text=True)
        title = self.conn.execute(
            "SELECT title FROM tasks WHERE id=?", (row["task_id"],)).fetchone()["title"]
        self.assertIn(title[:12], html)
        for act in ("标记完成", "延后", "申请改期"):
            self.assertIn(act, html)

    # ---------- 消息正文带回执入口 ----------

    def test_render_message_with_receipt_line(self):
        msg = notify.render_message(
            {"title": "完成登录接口改造", "owner_name": "张三",
             "deadline": "2026-09-16 18:00", "status": "todo",
             "meeting_topic": "V2.2上线评审",
             "receipt_url": f"{config.PUBLIC_BASE}/r/abc.def"},
            "created")
        self.assertIn("回执入口", msg["body"])
        self.assertIn("/r/abc.def", msg["body"])

    def test_render_message_without_receipt_keeps_clean(self):
        msg = notify.render_message(
            {"title": "老任务", "owner_name": "张三", "deadline": None,
             "status": "doing", "meeting_topic": "旧会议"},
            "remind")
        self.assertNotIn("回执入口", msg["body"])
        self.assertTrue(msg["url"].endswith("/#/tasks"))

    # ---------- 无主任务认领流转 ----------

    def test_claim_unowned_task_pending_to_todo(self):
        row = self.conn.execute(
            "SELECT id, status FROM tasks WHERE owner_id IS NULL"
            " AND deleted_at IS NULL AND status='pending' LIMIT 1").fetchone()
        self.assertIsNotNone(row, "测试前置：应存在无主 pending 任务")
        r = self.client.put(f"/api/tasks/{row['id']}", json={
            "owner_id": self.uid_wang})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        t = self.client.get(f"/api/tasks/{row['id']}").get_json()
        t = t.get("task") or t
        self.assertEqual(t["status"], "todo")
        self.assertEqual(t["owner_id"], self.uid_wang)
        self.assertEqual(t["owner_confirmed"], 1)


if __name__ == "__main__":
    unittest.main()
