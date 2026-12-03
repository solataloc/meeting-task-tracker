# -*- coding: utf-8 -*-
"""V5 纪要与到人提醒回归（2026-09-09 黄婧需求落地项）。

覆盖：
- schema v5 迁移：meetings 新增 6 列（bg_* 3 + minutes_* 3）
- create_meeting：会议背景持久化（bg_topic/bg_directions/bg_logic）
- 纪要生成（MOCK 确定性、level/topics 兜底）+ 审计 stage=minutes
- 纪要人工编辑保存 + 审计 reason=minutes_edited + 空正文 422
- minutes.md 导出：BDRD-XZ-002 模板头部 / 任务表实时渲染（责任人/状态标签）
- notify.wecom_app_touser：到人路由优先级（userid > to_user > @all）
- notify._payload_for：webhook @人（mentioned_list / mentioned_mobile_list）
- reminder_engine._fetch_tasks：查询带出 wecom_userid（到人路由数据源）
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_minutes_"))
# 注意：DB_PATH 不在模块级设置——unittest 先加载全部模块再运行测试，
# 模块级赋值会被后加载的文件覆盖导致共库。各测试类在 setUpClass 里显式切换。
config.MOCK_MODE = True

import db as dbm  # noqa: E402
import app as webapp  # noqa: E402
from core import notify  # noqa: E402
from scripts import reminder_engine  # noqa: E402

RAW = (
    "主持人张三：本次评审会主要讨论V2.1上线事项。\n"
    "张三负责下周三之前把支付接口改完。\n"
    "李四负责周五之前提交测试报告。\n"
)


class MinutesV5Tests(unittest.TestCase):
    """纪要模板 + 会议背景 + 到人提醒（黄婧需求四条中的 2/3/4 条）。"""

    @classmethod
    def setUpClass(cls):
        config.DB_PATH = _TMP / "minutes_v5.db"
        cls.conn = dbm.init_db()
        cls.addClassCleanup(cls.conn.close)
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True
        p = cls.client.post("/api/meetings", json={
            "topic": "V2.1上线评审",
            "held_at": "2026-09-09T10:00",
            "participants": "张三,李四",
            "raw_text": RAW,
            "background": {
                "topic": "V2.1 版本上线决策",
                "directions": "评估接口改造与测试就绪度",
                "logic": "先结论后风险，逐条确认责任人",
            },
        })
        assert p.status_code == 200, p.get_data(as_text=True)
        data = p.get_json()
        cls.mid = data["meeting_id"]
        cls.tasks = data["tasks"]

    # ---------- schema v5 与会议背景 ----------

    def test_schema_v5_new_columns(self):
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(meetings)")}
        for c in ("bg_topic", "bg_directions", "bg_logic",
                  "minutes_meta", "minutes_content", "minutes_updated_at"):
            self.assertIn(c, cols)
        self.assertEqual(
            self.conn.execute("PRAGMA user_version").fetchone()[0], dbm.SCHEMA_VERSION)

    def test_background_persisted(self):
        row = self.conn.execute(
            "SELECT bg_topic, bg_directions, bg_logic FROM meetings WHERE id=?",
            (self.mid,)).fetchone()
        self.assertEqual(row["bg_topic"], "V2.1 版本上线决策")
        self.assertEqual(row["bg_directions"], "评估接口改造与测试就绪度")
        self.assertEqual(row["bg_logic"], "先结论后风险，逐条确认责任人")

    # ---------- 纪要生成 / 编辑 / 导出 ----------

    def test_minutes_generate_mock_deterministic(self):
        r1 = self.client.post(f"/api/meetings/{self.mid}/minutes/generate")
        self.assertEqual(r1.status_code, 200, r1.get_data(as_text=True))
        d1 = r1.get_json()
        self.assertEqual(d1["mode"], "mock")
        self.assertEqual(d1["minutes"]["meta"]["level"], "内部公开类")
        self.assertEqual(d1["minutes"]["meta"]["topics"], "V2.1上线评审")
        self.assertIn("要点摘录", d1["minutes"]["content"])
        self.assertTrue(d1["minutes_updated_at"])
        r2 = self.client.post(f"/api/meetings/{self.mid}/minutes/generate")
        d2 = r2.get_json()
        self.assertEqual(d2["minutes"]["content"], d1["minutes"]["content"])
        # 审计：stage=minutes 且带模板 prompt 版本（防止静默无痕生成）
        row = self.conn.execute(
            "SELECT status, prompt_ver FROM audit_log"
            " WHERE meeting_id=? AND stage='minutes' ORDER BY id DESC LIMIT 1",
            (self.mid,)).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "ok")
        self.assertEqual(row["prompt_ver"], "minutes_bdrd_xz002_v1")

    def test_minutes_put_edit_and_audit(self):
        cur = self.conn.execute(
            "SELECT minutes_meta FROM meetings WHERE id=?",
            (self.mid,)).fetchone()
        minutes = json.loads(cur["minutes_meta"])
        minutes["content"] = (
            "议题：V2.1上线评审\n\n结论：按期上线，风险已知。\n（人工编辑）")
        r = self.client.put(f"/api/meetings/{self.mid}/minutes",
                            json={"minutes": minutes})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        row = self.conn.execute(
            "SELECT reason FROM audit_log WHERE meeting_id=? AND stage='minutes'"
            " ORDER BY id DESC LIMIT 1", (self.mid,)).fetchone()
        self.assertEqual(row["reason"], "minutes_edited")
        # 编辑 -> 导出往返：人工修改的正文必须出现在 minutes.md
        md = self.client.get(f"/api/meetings/{self.mid}/minutes.md").get_data(as_text=True)
        self.assertIn("（人工编辑）", md)
        self.assertIn("结论：按期上线，风险已知。", md)

    def test_minutes_put_empty_content_422(self):
        cur = self.conn.execute(
            "SELECT minutes_meta FROM meetings WHERE id=?",
            (self.mid,)).fetchone()
        minutes = json.loads(cur["minutes_meta"])
        minutes["content"] = "   "
        r = self.client.put(f"/api/meetings/{self.mid}/minutes",
                            json={"minutes": minutes})
        self.assertEqual(r.status_code, 422)

    def test_minutes_md_template_and_task_table(self):
        """导出必须含模板头部 + 实时任务表（责任人/状态标签）。"""
        tasks = [{"title": t["title"], "owner_id": t["owner_id"],
                  "owner_text": t["owner_name"] or t["owner"],
                  "deadline": t["deadline"] or "",
                  "deadline_expr": t["deadline_expr"],
                  "priority": t["priority"],
                  "action_type": t["action_type"],
                  "source_text": t["source_text"]} for t in self.tasks]
        cf = self.client.post(f"/api/meetings/{self.mid}/confirm", json={
            "tasks": tasks,
            "extras": {"decisions": [], "risks": [], "pendings": []},
            "changes": {"added": 0, "edited": len(tasks), "deleted": 0},
        })
        self.assertEqual(cf.status_code, 201, cf.get_data(as_text=True))
        r = self.client.get(f"/api/meetings/{self.mid}/minutes.md")
        self.assertEqual(r.status_code, 200)
        md = r.get_data(as_text=True)
        self.assertIn("# 会 议 记 录", md)
        self.assertIn("## 会后需落实和跟进的工作事项", md)
        self.assertIn("| 序号 | 主要内容 | 责任人 | 完成时间 | 完成情况检查 |", md)
        self.assertIn("文件编号：BDRD-XZ-002 V1.1", md)
        self.assertIn("确认签名", md)
        self.assertIn("张三", md)          # 责任人列实时取自任务库
        self.assertIn("未开始", md)        # 完成情况检查 = 状态标签(todo)

    # ---------- 到人提醒 ----------

    def test_wecom_app_touser_priority(self):
        """到人路由优先级：负责人 userid > 通道 to_user > @all。"""
        f = notify.wecom_app_touser
        self.assertEqual(f({"wecom_userid": " zhang "}, {}), "zhang")
        self.assertEqual(f({"wecom_userid": ""},
                           {"to_user": "boss|zhang"}), "boss|zhang")
        self.assertEqual(f({"wecom_userid": None}, {}), "@all")
        self.assertEqual(f({}, {}), "@all")
        self.assertEqual(f({"wecom_userid": "zhang"},
                           {"to_user": "boss"}), "zhang")

    def test_payload_for_mentioned(self):
        """webhook @人：有 userid/手机号走 text + mentioned_list，并回报「已 @ 到人」。"""
        p, mentioned = notify._payload_for({"title": "T", "body": "B"},
                                          mobile="13800000000", userid="zhangsan")
        self.assertEqual(p["msgtype"], "text")
        self.assertEqual(p["text"]["mentioned_list"], ["zhangsan"])
        self.assertEqual(p["text"]["mentioned_mobile_list"], ["13800000000"])
        self.assertTrue(mentioned, "有 @ 目标时应回报已 @ 到人")

    def test_payload_for_without_target_reports_unmentioned(self):
        """没绑 userid 也没绑手机号：消息会进群，但谁也 @ 不到，必须如实回报。

        这是「提醒看似发出、实际没点到人」的唯一可观测信号 ——
        _send_wecom_webhook 据此写 reason='mention_none' 落进 reminder_logs。
        谎报为已 @ 到人，等于把「没提醒到本人」也当成成功。
        """
        p2, mentioned2 = notify._payload_for({"title": "T", "body": "B"})
        self.assertEqual(p2["msgtype"], "markdown")
        self.assertFalse(mentioned2, "无 @ 目标时不得谎报已 @ 到人")

    def test_payload_for_mobile_only_still_mentions(self):
        """只绑手机号也要能 @（mentioned_mobile_list），不要求必须有 userid。"""
        p, mentioned = notify._payload_for({"title": "T", "body": "B"},
                                          mobile="13800000000")
        self.assertEqual(p["msgtype"], "text")
        self.assertNotIn("mentioned_list", p["text"])
        self.assertEqual(p["text"]["mentioned_mobile_list"], ["13800000000"])
        self.assertTrue(mentioned)

    def test_fetch_tasks_returns_wecom_userid(self):
        """提醒引擎扫描行必须带出负责人企微 userid（到人路由数据源）。"""
        users = {u["name"]: u for u in
                 self.client.get("/api/users").get_json()}
        zhang = users["张三"]
        r = self.client.put(f"/api/users/{zhang['id']}",
                            json={"wecom_userid": "zhangsan_qy"})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        # 直接建一条已确认待办任务（命中提醒引擎扫描条件）
        dl = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d 23:59:59")
        cur = self.conn.execute(
            "INSERT INTO tasks(meeting_id, title, source_text, status,"
            " owner_id, owner_confirmed, deadline, deadline_expr)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (self.mid, "提醒扫描任务", "张三负责提醒扫描任务", "todo",
             zhang["id"], 1, dl, ""))
        self.conn.commit()
        rows = reminder_engine._fetch_tasks(self.conn)
        hit = [t for t in rows if t["id"] == cur.lastrowid]
        self.assertTrue(hit, rows)
        self.assertEqual(hit[0]["wecom_userid"], "zhangsan_qy")


if __name__ == "__main__":
    unittest.main()
