# -*- coding: utf-8 -*-
"""V8.2 回归：纪要通道降级必须可观测（此前完全不可见）。

现场（2026-09-15 实机实测发现）：
一次运行里抽取走真实模型（`mode=llm`, 171.6s）、纪要走降级
（`mode=local_fallback`, 180.0s）。但 `/api/health` 的 `degraded_24h`
纹丝不动（1 -> 1）—— 因为 `generate_minutes` 恒写
`stage='minutes', status='ok'`，降级信息只藏在 detail JSON 里，
而健康计数只统计 `stage='extract' AND status='degraded'`。

后果：**上游只坏纪要通道的日子，健康指标显示「一切正常」**。
这直接违反项目铁律「静默失败必须留痕、降级必须可观测」——
用户唯一的旁证就是这个计数，它看不到就等于没有。

修复：① 纪要降级写 `status='degraded'`（与 extractor 语义对齐）；
     ② 健康计数覆盖 extract + minutes 两条通道并**分列**，
        让「是哪条通道在坏」一眼可见。

本文件锁定这两点。测试用本地假上游，不依赖真实网络。
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_minobs_"))

RAW = ("新品发布会筹备会议现在开始。"
       "张伟负责主视觉设计稿，下周三前给到。"
       "李娜跟进场地租赁合同，明天下午3点前确认。")

EXTRACT_OK = {
    "meeting": {"topic": "发布会筹备", "date": "2026-09-15",
                "participants": ["张伟", "李娜"]},
    "tasks": [{"title": "出主视觉设计稿", "owner": "张伟",
               "deadline_expr": "下周三", "is_task": True,
               "source_text": "张伟负责主视觉设计稿"}],
    "decisions": [], "risks": [], "pending_confirmations": [],
}

MINUTES_OK = {
    "meta": {"host": "张伟", "recorder": "李娜", "topics": "发布会筹备"},
    "content": "会议就发布会筹备做了分工，张伟负责主视觉，李娜跟进场地。",
}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        ln = int(self.headers.get("Content-Length") or 0)
        if ln:
            self.rfile.read(ln)
        cfg = self.server.cfg
        if cfg.get("hang"):
            time.sleep(30)                       # 模拟网关挂死（永不响应）
            return
        inner = json.dumps(cfg.get("payload", {}), ensure_ascii=False)
        body = json.dumps({"choices": [{"message": {"content": inner},
                                        "finish_reason": "stop"}]},
                          ensure_ascii=False).encode("utf-8")
        self.send_response(cfg.get("status", 200))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass


_CFG_KEYS = ("DB_PATH", "MOCK_MODE", "API_KEY", "LLM_MODEL", "LLM_BASE_URL",
             "LLM_TIMEOUT", "LLM_CONNECT_TIMEOUT", "LLM_MAX_RETRIES",
             "LLM_FALLBACK")


class MinutesObservabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 先把 config 原样存下来，tearDownClass 还原。unittest discover 是
        # 同一进程按字母序跑，漏还原就会污染排在后面的模块 ——
        # 那种失败看起来像「别的模块有 bug」，极难定位，必须在这里堵住。
        cls._cfg_saved = {k: getattr(config, k, None) for k in _CFG_KEYS}
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.srv.cfg = {"payload": EXTRACT_OK}
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

        config.DB_PATH = _TMP / "tracker.db"
        config.MOCK_MODE = False
        config.API_KEY = "test-key"
        config.LLM_MODEL = "test-model"
        config.LLM_BASE_URL = f"http://127.0.0.1:{cls.srv.server_address[1]}/v1"
        config.LLM_TIMEOUT = 1
        config.LLM_CONNECT_TIMEOUT = 1
        config.LLM_MAX_RETRIES = 0
        config.LLM_FALLBACK = True

        import db as dbm
        import app as webapp
        cls.dbm, cls.webapp = dbm, webapp
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for _k, _v in cls._cfg_saved.items():
            setattr(config, _k, _v)

    # ------------------------------------------------------------------
    def setUp(self):
        self.conn.execute("PRAGMA foreign_keys=OFF")
        for t in ("task_events", "reminder_receipts", "tasks", "meeting_extras",
                  "audit_log", "meetings"):
            try:
                self.conn.execute(f"DELETE FROM {t}")
            except Exception:
                pass
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys=ON")
        config.LLM_FALLBACK = True
        config.MOCK_MODE = False
        config.LLM_TIMEOUT = 1
        config.LLM_MAX_RETRIES = 0
        self.srv.cfg = {"payload": EXTRACT_OK}
        self.topic = f"V82纪要可观测-{time.time_ns() % 1000000}"

    def _mk_meeting(self):
        """造一个会议（走真实模型路径，成功），返回 meeting_id。"""
        r = self.client.post("/api/meetings", json={
            "topic": self.topic, "held_at": "2026-09-15T10:00",
            "raw_text": RAW, "participants": "张伟,李娜"})
        d = r.get_json()
        self.assertEqual(r.status_code, 200, d)
        self.assertEqual(d["mode"], "llm", d)
        return d["meeting_id"]

    def _health(self):
        return self.client.get("/api/health").get_json()["llm"]

    def _minutes(self, mid):
        r = self.client.post(f"/api/meetings/{mid}/minutes/generate")
        return r.status_code, r.get_json()

    def _audit(self, mid, stage):
        return self.conn.execute(
            "SELECT status, reason FROM audit_log WHERE meeting_id=? AND stage=?"
            " ORDER BY id DESC", (mid, stage)).fetchall()

    # ------------------------------------------------------------------
    def test_health_exposes_per_channel_counters(self):
        """健康块必须分列两条通道，否则分不清是哪条在坏。"""
        h = self._health()
        for k in ("degraded_24h", "degraded_extract_24h", "degraded_minutes_24h"):
            self.assertIn(k, h, f"缺少字段 {k}：{h}")
        self.assertEqual(h["degraded_24h"],
                         h["degraded_extract_24h"] + h["degraded_minutes_24h"])

    def test_minutes_degradation_is_written_as_degraded(self):
        """纪要降级必须写 status=degraded，不能只藏在 detail 里。"""
        mid = self._mk_meeting()
        self.srv.cfg = {"hang": True}
        code, d = self._minutes(mid)
        self.assertEqual(code, 200, d)
        self.assertEqual(d["mode"], "local_fallback", d)

        rows = self._audit(mid, "minutes")
        self.assertTrue(rows, "纪要必须写审计")
        self.assertEqual(rows[0]["status"], "degraded",
                         f"纪要降级必须以 degraded 落库：{dict(rows[0])}")
        self.assertTrue(str(rows[0]["reason"] or "").startswith("local_fallback:"),
                        f"reason 应标明降级原因：{rows[0]['reason']}")

    def test_minutes_degradation_shows_up_in_health(self):
        """本用例就是现场暴露的缺口：纪要降级了但计数不动。"""
        mid = self._mk_meeting()
        before = self._health()
        self.srv.cfg = {"hang": True}
        self._minutes(mid)
        after = self._health()

        self.assertEqual(after["degraded_minutes_24h"],
                         (before["degraded_minutes_24h"] or 0) + 1,
                         f"纪要降级未计入健康计数：{before} -> {after}")
        self.assertEqual(after["degraded_24h"], (before["degraded_24h"] or 0) + 1,
                         "总降级计数也必须 +1")

    def test_extract_degradation_counted_on_its_own_channel(self):
        """抽取降级只能记在 extract 通道上，别串到 minutes。"""
        r = self.client.post("/api/meetings", json={
            "topic": self.topic, "held_at": "2026-09-15T10:00",
            "raw_text": RAW, "participants": "张伟,李娜"})  # 先探一次基线
        before = self._health()
        self.srv.cfg = {"hang": True}
        r = self.client.post("/api/meetings", json={
            "topic": self.topic + "-b", "held_at": "2026-09-15T11:00",
            "raw_text": RAW, "participants": "张伟,李娜"})
        d = r.get_json()
        self.assertEqual(d["mode"], "local_fallback", d)
        after = self._health()

        self.assertEqual(after["degraded_extract_24h"],
                         (before["degraded_extract_24h"] or 0) + 1)
        self.assertEqual(after["degraded_minutes_24h"],
                         before["degraded_minutes_24h"],
                         "抽取降级不得计入纪要通道")
        self.assertIsNotNone(r)
        self.assertIsNotNone(before)

    def test_healthy_minutes_not_marked_degraded(self):
        """通道正常时必须写 ok —— 否则「降级」这个信号本身就不可信。"""
        mid = self._mk_meeting()
        before = self._health()
        self.srv.cfg = {"payload": MINUTES_OK}
        code, d = self._minutes(mid)
        self.assertEqual(code, 200, d)
        self.assertNotEqual(d["mode"], "local_fallback", d)
        self.assertFalse(d.get("fallback"), d)

        rows = self._audit(mid, "minutes")
        self.assertEqual(rows[0]["status"], "ok", f"正常路径应为 ok：{dict(rows[0])}")
        self.assertEqual((rows[0]["reason"] or ""), "")
        after = self._health()
        self.assertEqual(after["degraded_minutes_24h"],
                         before["degraded_minutes_24h"], "正常路径不得计降级")

    def test_minutes_failure_still_marks_failed_not_degraded(self):
        """严格模式下纪要彻底失败 -> status=failed（与降级区分开）。"""
        mid = self._mk_meeting()
        config.LLM_FALLBACK = False
        self.srv.cfg = {"hang": True}
        code, d = self._minutes(mid)
        self.assertEqual(code, 502, d)
        rows = self._audit(mid, "minutes")
        self.assertEqual(rows[0]["status"], "failed",
                         f"失败与降级必须可区分：{dict(rows[0])}")
        h = self._health()
        self.assertEqual(h["degraded_minutes_24h"], 0,
                         "失败不是降级，不得计入降级计数")


if __name__ == "__main__":
    unittest.main(verbosity=2)
