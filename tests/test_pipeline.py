# -*- coding: utf-8 -*-
"""端到端流水线测试（Flask test_client + 临时 SQLite + MOCK 模式）。

覆盖：创建->抽取->确认入库 全链路 / C8 重复导入拦截 / C9 逾期派生 /
C12 审计不回存全文 / C14 pending 不判逾期 / T15 人工修改审计 / 导出 BOM /
会议回顾（M9）/ 回归集跑分（golden S01-S10）。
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

_TMP = Path(tempfile.mkdtemp(prefix="mtt_test_"))
config.DB_PATH = _TMP / "tracker_test.db"
config.MOCK_MODE = True  # 回归必须确定性，强制规则模式

import db as dbm  # noqa: E402
import app as webapp  # noqa: E402

GOLDEN = Path(ROOT) / "tests" / "samples" / "golden"
GOLDEN_EXP = Path(ROOT) / "tests" / "samples" / "golden_expected"

S01_TEXT = "张三负责下周三之前把支付接口改完，李四负责测试。"


class ApiFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 运行时重设 DB_PATH：模块级赋值仅在 import 时执行一次，
        # 其他测试文件在各自 setUpClass 里切换后，这里必须跟上，防止共库
        config.DB_PATH = _TMP / "tracker_test.db"
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    def _create(self, topic, held, raw, participants="", expect=200):
        resp = self.client.post("/api/meetings", json={
            "topic": topic, "held_at": held, "participants": participants,
            "raw_text": raw,
        })
        data = resp.get_json()
        self.assertEqual(resp.status_code, expect, data)
        return data

    def _confirm(self, mid, tasks, extras=None, changes=None):
        return self.client.post(f"/api/meetings/{mid}/confirm", json={
            "tasks": tasks, "extras": extras or {"decisions": [], "risks": [],
                                                  "pendings": []},
            "changes": changes or {"added": 0, "edited": 0, "deleted": 0},
        })

    def test_01_extract_confirm_dup_and_audit(self):
        # 创建 + 抽取（张三/李四两条任务，下周三 -> 09-09）
        p = self._create("T1-支付接口改造", "2026-09-03T10:00", S01_TEXT,
                         "张三,李四")
        self.assertTrue(p["ok"])
        self.assertEqual(p["mode"], "mock")
        self.assertEqual(len(p["tasks"]), 2)
        t0, t1 = p["tasks"][0], p["tasks"][1]
        self.assertEqual(t0["owner_original"], "张三")
        self.assertEqual(t0["owner_confirmed"], 1)
        self.assertEqual(t0["deadline"], "2026-09-09 23:59:59")
        self.assertEqual(t0["deadline_expr"], "下周三")
        self.assertEqual(t1["owner_original"], "李四")
        self.assertIsNone(t1["deadline"])
        mid = p["meeting_id"]

        # 人工修改：第一条任务标题被主持人改过（T15 -> audit human_edited）
        t0["title"] = "完成支付接口改造(主持人修订)"
        tasks = [{"title": t["title"], "owner_id": t["owner_id"],
                  "owner_text": t["owner_name"] or t["owner"],
                  "deadline": t["deadline"] or "", "deadline_expr": t["deadline_expr"],
                  "priority": t["priority"], "action_type": t["action_type"],
                  "source_text": t["source_text"]} for t in p["tasks"]]
        r = self._confirm(mid, tasks, changes={"added": 0, "edited": 1,
                                                "deleted": 0})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.get_json()["inserted"], 2)

        audit = self.conn.execute(
            "SELECT detail, reason FROM audit_log WHERE meeting_id=? AND stage='confirm'",
            (mid,)).fetchone()
        self.assertIsNotNone(audit)
        self.assertEqual(audit["reason"], "human_edited")
        det = json.loads(audit["detail"])
        self.assertEqual(det["edited"], 1)
        self.assertEqual(det["inserted"], 2)

        # C12：审计 detail 不得包含纪要原文
        full = self.conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE detail LIKE '%张三负责%' OR"
            " detail LIKE '%支付接口改完%'").fetchone()["c"]
        self.assertEqual(full, 0)

        # 详情可见 + 无同主题历史会议
        d = self.client.get(f"/api/meetings/{mid}").get_json()
        self.assertEqual(len(d["tasks"]), 2)
        self.assertEqual(d["tasks"][0]["title"], "完成支付接口改造(主持人修订)")
        self.assertIsNone(d["prev_meeting_id"])

        # C8：同主题同时刻同内容重复导入 -> 409 且返回 duplicate_of
        dup = self._create("T1-支付接口改造", "2026-09-03T10:00", S01_TEXT,
                           "张三,李四", expect=409)
        self.assertEqual(dup["duplicate_of"], mid)
        # 同内容不同主题 -> 允许
        self._create("T1-另一次评审", "2026-09-03T10:00", S01_TEXT, "")

    def test_02_overdue_live_and_pending_excluded(self):
        # 确认一条已过期任务（张三，昨天截止）
        p = self._create("T2-逾期", "2026-09-03T10:00",
                         "张三负责完成历史数据清理。", "张三")
        mid = p["meeting_id"]
        self._confirm(mid, [{
            "title": "完成历史数据清理", "owner_id": p["tasks"][0]["owner_id"],
            "owner_text": "张三", "deadline": "2026-08-20 23:59:59",
            "deadline_expr": "", "priority": "P1", "action_type": "other",
            "source_text": "张三负责完成历史数据清理。"}])
        od = self.client.get("/api/tasks?overdue=1").get_json()
        tid = next(t["id"] for t in od if "历史数据" in t["title"])
        self.assertTrue(od)

        # C9：完成即不逾期；完成时间落库
        self.client.put(f"/api/tasks/{tid}", json={"status": "doing"})
        self.client.put(f"/api/tasks/{tid}", json={"status": "done"})
        row = self.conn.execute(
            "SELECT status, completed_at FROM tasks WHERE id=?", (tid,)).fetchone()
        self.assertEqual(row["status"], "done")
        self.assertIsNotNone(row["completed_at"])
        # V4.1 修复时间炸弹：原断言要求全局 overdue 为空，但共享库中
        # test_01 的任务截止 2026-09-09，自 09-10 起真实逾期导致恒挂。
        # 收窄为「本用例任务完成后不再出现在逾期列表」，语义等价且对时钟免疫。
        od_after = self.client.get("/api/tasks?overdue=1").get_json()
        self.assertFalse(any("历史数据" in t["title"] for t in od_after))

        # C14：负责人未确认的过期任务不计逾期、不进 reminders
        p2 = self._create("T2b-未确认负责人", "2026-09-03T10:00",
                          "李四负责跟进老系统的兼容性。", "李四")
        self._confirm(p2["meeting_id"], [{
            "title": "跟进老系统兼容性", "owner_id": None, "owner_text": "李四",
            "deadline": "2020-01-01 23:59:59", "deadline_expr": "", "priority": "",
            "action_type": "follow_up", "source_text": "李四负责跟进老系统的兼容性。"}])
        unconf = self.client.get("/api/tasks?unconfirmed=1").get_json()
        self.assertEqual(unconf[0]["status"], "pending")
        od2 = self.client.get("/api/tasks?overdue=1").get_json()
        self.assertFalse(any("老系统" in t["title"] for t in od2))
        rem = self.client.get("/api/reminders").get_json()
        self.assertFalse(any("老系统" in t["title"] for t in rem["overdue"]))

    def test_03_status_machine_and_export(self):
        p = self._create("T3-状态机", "2026-09-03T10:00", "陈静负责设计新版首页。",
                         "陈静")
        mid = p["meeting_id"]
        self._confirm(mid, [{
            "title": "设计新版首页", "owner_id": p["tasks"][0]["owner_id"],
            "owner_text": "陈静", "deadline": "", "deadline_expr": "", "priority": "",
            "action_type": "create", "source_text": "陈静负责设计新版首页。"}])
        tasks = self.client.get("/api/tasks?meeting_id=%d" % mid).get_json()
        self.assertEqual(tasks[0]["status"], "todo")
        tid = tasks[0]["id"]
        for st in ("doing", "blocked", "todo"):
            self.client.put(f"/api/tasks/{tid}", json={"status": st})
        self.client.put(f"/api/tasks/{tid}", json={"status": "done"})
        self.client.put(f"/api/tasks/{tid}", json={"status": "cancelled"})
        row = self.conn.execute(
            "SELECT completed_at FROM tasks WHERE id=?", (tid,)).fetchone()
        self.assertIsNone(row["completed_at"])  # 非完成态清空完成时间

        # 导出：CSV 带 BOM（C1），MD 为表格
        csv_raw = self.client.get("/api/export/tasks.csv").data
        self.assertTrue(csv_raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn("任务".encode("utf-8"), csv_raw)
        md_raw = self.client.get("/api/export/tasks.md").data.decode("utf-8")
        self.assertIn("|", md_raw)

    def test_04_no_task_audit_and_review(self):
        # C6：纯寒暄纪要 -> 0 任务 + audit(no_task_found) + 接口正常
        p = self._create("T4-寒暄", "2026-09-03T10:00",
                         "大家早上好。这次会议主要是同步整体进展，大家按日常节奏推进。没有特别要跟进的事。")
        self.assertTrue(p["ok"])
        self.assertEqual(p["tasks"], [])
        row = self.conn.execute(
            "SELECT status, reason FROM audit_log WHERE meeting_id=? "
            "AND stage='extract' ORDER BY id DESC LIMIT 1", (p["meeting_id"],)).fetchone()
        self.assertEqual(row["status"], "empty")
        self.assertEqual(row["reason"], "no_task_found")

        # M9 回顾：同主题第二次会议能看到上次统计
        p2 = self._create("T4-寒暄", "2026-09-10T10:00",
                          "张三负责补一份项目回顾文档。", "张三")
        mid2 = p2["meeting_id"]
        self._confirm(mid2, [{
            "title": "补项目回顾文档", "owner_id": p2["tasks"][0]["owner_id"],
            "owner_text": "张三", "deadline": "", "deadline_expr": "", "priority": "",
            "action_type": "create", "source_text": "张三负责补一份项目回顾文档。"}])
        rev = self.client.get(f"/api/meetings/{mid2}/review").get_json()
        self.assertEqual(rev["prev_meeting_id"], p["meeting_id"])
        self.assertEqual(rev["stats"]["total"], 0)  # 上次会议无任务
        self.assertIn("上次会议回顾", rev["markdown"])
        self.assertIn("已完成 0", rev["markdown"])

    def test_05_stats_and_health(self):
        h = self.client.get("/api/health").get_json()
        self.assertTrue(h["ok"])
        self.assertTrue(h["mock"])
        s = self.client.get("/api/stats").get_json()
        for k in ("total", "todo", "done", "overdue", "due_today", "meetings"):
            self.assertIn(k, s)
        u = self.client.post("/api/users", json={"name": "测试新成员",
                                                  "department": "QA",
                                                  "aliases": ["小测"]})
        self.assertEqual(u.status_code, 201)
        got = self.client.get("/api/users").get_json()
        self.assertTrue(any(x["name"] == "测试新成员" for x in got))


class GoldenRegression(unittest.TestCase):
    """回归集跑分：golden/*.txt + golden_expected/*.json（V2.1 §9 指标口径）。"""

    @classmethod
    def setUpClass(cls):
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        cls.fails = []

    def test_golden_suite(self):
        files = sorted(GOLDEN.glob("S*.txt"))
        self.assertGreaterEqual(len(files), 8)  # M12：≥20 未来扩充，起步 10
        for txt_path in files:
            name = txt_path.stem
            exp_path = GOLDEN_EXP / f"{name}.json"
            if not exp_path.exists():
                self.fails.append(f"{name}: 缺少期望标注")
                continue
            with open(txt_path, encoding="utf-8") as f:
                raw = f.read()
            exp = json.loads(exp_path.read_text(encoding="utf-8"))
            try:
                self._run_case(name, raw, exp)
            except AssertionError as e:
                self.fails.append(f"{name}: {e}")
        if self.fails:
            self.fail("golden failures:\n" + "\n".join(self.fails))

    def _run_case(self, name, raw, exp):
        p = self._create(exp.get("topic", name), exp.get("held_at", "2026-09-03T10:00"),
                         raw, exp.get("participants", ""))
        self.assertTrue(p["ok"], f"{name} ok")
        self.assertEqual(len(p["tasks"]), exp["task_count"],
                         f"{name} task_count")
        for c in exp.get("checks", []):
            t = p["tasks"][c["idx"]]
            if "owner_original" in c:
                self.assertEqual(t["owner_original"], c["owner_original"], name)
            if "owner_resolved" in c:
                self.assertEqual(t["owner_name"], c["owner_resolved"], name)
            if "owner_confirmed" in c:
                self.assertEqual(t["owner_confirmed"], c["owner_confirmed"], name)
            if "deadline_expr" in c:
                self.assertEqual(t["deadline_expr"], c["deadline_expr"], name)
            if "deadline" in c and c["deadline"] is not None:
                self.assertEqual(t["deadline"], c["deadline"], name)
            if c.get("deadline_null"):
                self.assertIsNone(t["deadline"], name)
            if "confidence" in c:
                self.assertEqual(t["deadline_confidence"], c["confidence"], name)
        if "risk_min" in exp:
            self.assertGreaterEqual(len(p["risks"]), exp["risk_min"], name)
        if exp.get("audit_no_task"):
            row = self.conn.execute(
                "SELECT status FROM audit_log WHERE meeting_id=? AND stage='extract'"
                " ORDER BY id DESC LIMIT 1", (p["meeting_id"],)).fetchone()
            self.assertEqual(row["status"], "empty", name)

    def _create(self, topic, held, raw, participants="", expect=200):
        resp = self.client.post("/api/meetings", json={
            "topic": topic, "held_at": held, "participants": participants,
            "raw_text": raw,
        })
        data = resp.get_json()
        self.assertEqual(resp.status_code, expect, data)
        return data


if __name__ == "__main__":
    unittest.main(verbosity=2)
