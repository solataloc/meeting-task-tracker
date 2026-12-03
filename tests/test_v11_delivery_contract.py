# -*- coding: utf-8 -*-
"""V11：提醒「送达口径」契约。

背景（2026-09-17 实测，非推测）
--------------------------------
库中 25 条 `reminder_logs` **全部** `channel='inbox'` 且 `result='ok'`，
`channel<>'inbox'` 的 **0 条** —— 企微一条都没发出去过。
三个外部通道（wecom_webhook / wecom_app / email）全部 `enabled=0` 且配置为空。

但当时所有口径都显示「正常」：
  - `inbox` 在 `_send_msg` 里直接 `{"ok": True}`，永远成功；
  - `dispatch*` 把 inbox 的成功一并算进 `sent`；
  - `/api/reminders/run` 把 `sent` 回给前端，界面报「推送 N 条」。

连带后果最严重：reminder_engine 的警戒线 2「有命中却零成功推送 -> 静默失败
告警」写成 `summary["sent"] == 0` —— `sent` 永远 > 0，这道本该兜底的防线
**从来没有可能触发**。`_silent_days()` 同样按 `result='ok'` 数天数，把 inbox
的 ok 也算成「那天推送成功」，静默天数恒为 0。

本文件把这些口径钉死：外部送达必须与站内兜底分开计量，且在 API 与前端
两处都不得再混为一谈。
"""
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
SCRIPTS = os.path.join(ROOT, "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import db as dbm                      # noqa: E402
from core import notify               # noqa: E402
import reminder_engine                # noqa: E402


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class DeliverySplitTests(unittest.TestCase):
    """dispatch* 的返回值必须把「站内」和「外部」分开。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mtt_v11c_")
        self.conn = dbm.init_db(os.path.join(self.tmp, "contract.db"))

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:                     # noqa: BLE001
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _mk_task(self) -> dict:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meetings(topic, held_at, raw_text, content_hash)"
                " VALUES('契约会','2026-09-17 10:00','x','v11contracthash')")
            mid = self.conn.execute("SELECT MAX(id) m FROM meetings").fetchone()["m"]
            self.conn.execute(
                "INSERT INTO tasks(meeting_id, title, source_text, status,"
                " owner_confirmed) VALUES(?,?,'x','todo',1)", (mid, "契约任务"))
            tid = self.conn.execute("SELECT MAX(id) m FROM tasks").fetchone()["m"]
        return {"id": tid, "title": "契约任务", "owner_name": "张三",
                "owner_confirmed": 1, "status": "todo", "deadline": "2026-09-17 23:59:59"}

    def test_dispatch_result_exposes_delivery_split(self):
        """返回值必须同时给出 sent_external 与 sent_inbox。

        只给 sent（总数）时，调用方无法区分「发到了企微」和「只写了站内」——
        这正是用户看到「推送成功」却一条没收到消息的原因。
        """
        r = notify.dispatch(self.conn, self._mk_task(), "due_today", "2026-09-17")
        self.assertIn("sent_external", r, f"缺少 sent_external: {r}")
        self.assertIn("sent_inbox", r, f"缺少 sent_inbox: {r}")

    def test_no_external_channel_means_zero_external(self):
        """未配置外部通道时：站内有数，外部必须为 0 —— 不许把 inbox 算成外部送达。"""
        r = notify.dispatch(self.conn, self._mk_task(), "due_today", "2026-09-17")
        self.assertEqual(notify.count_configured(self.conn), 0)
        self.assertEqual(r["sent_inbox"], 1, f"站内应记 1 条: {r}")
        self.assertEqual(r["sent_external"], 0,
                         f"没有外部通道却报了外部送达: {r}")

    def test_batch_and_escalation_also_split(self):
        """dispatch_batch / dispatch_escalation 同样要拆口径（不能只有 dispatch 改）。"""
        src = _read("core/notify.py")
        for fn in ("def dispatch_batch", "def dispatch_escalation"):
            i = src.find(fn)
            self.assertGreater(i, 0, f"找不到 {fn}")
            body = src[i:i + 4000]
            self.assertIn('sent_external', body, f"{fn} 未拆分 sent_external")
            self.assertIn('sent_inbox', body, f"{fn} 未拆分 sent_inbox")


class SilenceAlarmTests(unittest.TestCase):
    """静默失败告警必须按「外部通道」判定，否则永远不触发。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mtt_v11d_")
        self.conn = dbm.init_db(os.path.join(self.tmp, "contract.db"))

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:                     # noqa: BLE001
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_silent_days_does_not_count_inbox(self):
        """昨天只有 inbox 的 ok，不算「那天推送成功」。

        修复前 `_silent_days` 按 `result='ok'` 数，inbox 永远 ok ->
        静默天数恒为 0 -> 警戒线 2 形同虚设。
        """
        with self.conn:
            self.conn.execute(
                "INSERT INTO meetings(topic, held_at, raw_text, content_hash)"
                " VALUES('契约会','2026-09-17 10:00','x','h1')")
            mid = self.conn.execute("SELECT MAX(id) m FROM meetings").fetchone()["m"]
            self.conn.execute(
                "INSERT INTO tasks(meeting_id, title, source_text, status,"
                " owner_confirmed) VALUES(?,?,'x','todo',1)", (mid, "契约任务"))
            tid = self.conn.execute("SELECT MAX(id) m FROM tasks").fetchone()["m"]
            y = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            self.conn.execute(
                "INSERT INTO reminder_logs(task_id, channel, remind_type, title,"
                " payload, result, reason, dedup_key, at)"
                " VALUES(?,?,'due_today','T','B','ok','',?,?)",
                (tid, "inbox", f"{tid}:due_today:inbox:{y}", y + " 09:00:00"))

        days = reminder_engine._silent_days(self.conn, datetime.now())
        self.assertGreaterEqual(
            days, 1,
            "inbox 的 ok 被当成了「当天推送成功」，静默天数会恒为 0，"
            "静默失败告警彻底失效")

    def test_alarm_uses_external_counter(self):
        """警戒线 2 的判据必须是 sent_external，不能是 sent。"""
        src = _read("scripts/reminder_engine.py")
        self.assertIn('summary["sent_external"] == 0', src,
                      "警戒线 2 仍在用 sent（含 inbox）判定 -> 永不触发")
        self.assertNotIn('summary["sent"] == 0', src,
                         "警戒线 2 还在用 sent 判定")

    def test_scan_summary_declares_split_and_delivery(self):
        """summary 必须带 sent_external / sent_inbox / delivery 三个字段。"""
        src = _read("scripts/reminder_engine.py")
        for key in ('"sent_external": 0', '"sent_inbox": 0', '"delivery": ""'):
            self.assertIn(key, src, f"summary 缺少 {key}")


class ApiAndUiContractTests(unittest.TestCase):
    """API 与两个前端都不得再把 inbox 的成功报成「推送」。"""

    def test_api_returns_delivery_fields(self):
        src = _read("app.py")
        i = src.find("def run_reminders")
        self.assertGreater(i, 0)
        body = src[i:i + 1600]
        for key in ("sent_external", "sent_inbox", "delivery"):
            self.assertIn(key, body, f"/api/reminders/run 未返回 {key}")

    def test_web_ui_no_raw_sent_claim(self):
        """web 端不得再用裸 sent 报「推送 N 条」。

        sent 含站内兜底，报它就是「提醒已发出」的假象。
        """
        src = _read("web/static/app.js")
        self.assertNotIn("推送 ${r.sent} 条", src,
                         "web 端仍在用裸 sent 报推送条数")
        self.assertIn("sent_external", src, "web 端未使用新的送达口径")

    def test_desktop_ui_no_raw_sent_claim(self):
        src = _read("web/desktop/desktop.js")
        self.assertNotIn("推送 ${r.sent} 条", src,
                         "桌面端仍在用裸 sent 报推送条数")
        self.assertIn("sent_external", src, "桌面端未使用新的送达口径")

    def test_unconfigured_channel_is_surfaced(self):
        """未配置外部通道时，扫描结果必须显式说明「外部一条都没发出」。"""
        src = _read("scripts/reminder_engine.py")
        self.assertIn("inbox_only", src, "未标记 delivery=inbox_only")
        self.assertIn("一条都没发出", src, "未向调用方说明「外部一条都没发出」")


if __name__ == "__main__":
    unittest.main(verbosity=2)
