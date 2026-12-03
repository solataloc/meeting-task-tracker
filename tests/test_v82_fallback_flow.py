# -*- coding: utf-8 -*-
"""V8.2 端到端：上游挂死时的完整降级链路（不静默、有产出、留痕）。

这是本轮修复的验收核心。修复前：上游挂死 -> 抽取整体失败 -> 会议记录被删 ->
用户白等 6 分钟拿 0 产出。修复后：快速失败 -> 降级到本地规则 -> 有产出 +
显式告知降级 + 审计留痕，用户可继续完成确认保存全流程。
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

import config
from core import llm_client as _llm_client  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v82flow_"))

RAW = ("新品发布会筹备会议现在开始。"
       "张伟负责主视觉设计稿，下周三前给到。"
       "李娜跟进场地租赁合同，明天下午3点前确认。"
       "这次预算超了，可能延期。"
       "我们决定采用方案B。")


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        ln = int(self.headers.get("Content-Length") or 0)
        if ln:
            self.rfile.read(ln)
        cfg = self.server.cfg
        time.sleep(cfg.get("delay", 0))
        if cfg.get("hang"):
            time.sleep(30)                      # 模拟网关挂死（永不响应）
            return
        body = json.dumps(cfg.get("payload", {})).encode("utf-8")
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


class FallbackFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 先把 config 原样存下来，tearDownClass 还原。unittest discover 是
        # 同一进程按字母序跑，漏还原就会污染排在后面的模块 ——
        # 那种失败看起来像「别的模块有 bug」，极难定位，必须在这里堵住。
        cls._cfg_saved = {k: getattr(config, k, None) for k in _CFG_KEYS}
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.srv.cfg = {"delay": 0}
        cls.srv.daemon_threads = True
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.port = cls.srv.server_address[1]

        config.DB_PATH = _TMP / "tracker.db"
        config.MOCK_MODE = False
        config.API_KEY = "test-key"
        config.LLM_MODEL = "test-model"
        config.LLM_BASE_URL = f"http://127.0.0.1:{cls.port}/v1"
        config.LLM_TIMEOUT = 1
        config.LLM_CONNECT_TIMEOUT = 1
        config.LLM_MAX_RETRIES = 0
        config.LLM_FALLBACK = True

        import db as dbm
        import app as webapp
        cls.dbm = dbm
        cls.webapp = webapp
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        for _k, _v in cls._cfg_saved.items():
            setattr(config, _k, _v)
        # The llm_client circuit breaker is module-level state. A failing-path
        # test in this class can leave it open, which would make the next test
        # fall back to local rules and fail for the wrong reason.
        with _llm_client._BREAKER_LOCK:
            _llm_client._BREAKER.update(
                {"consecutive": 0, "open_until": 0.0, "cooldown": 0.0})

    def setUp(self):
        # The first tests in this class are failure-path tests, so they trip the
        # llm_client circuit breaker. Tests that come after them expect a healthy
        # upstream, so the breaker has to be closed before each one -- otherwise
        # they silently take the fallback branch and fail for the wrong reason.
        with _llm_client._BREAKER_LOCK:
            _llm_client._BREAKER.update(
                {"consecutive": 0, "open_until": 0.0, "cooldown": 0.0})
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
        self.srv.cfg = {"delay": 0}
        # 每个用例唯一主题，避免撞上「重复导入」逻辑
        self.topic = f"V82降级验证-{time.time_ns() % 1000000}"

    def _create(self, expect=200):
        r = self.client.post("/api/meetings", json={
            "topic": self.topic, "held_at": "2026-09-15T10:00",
            "raw_text": RAW, "participants": "张伟,李娜"})
        data = r.get_json()
        self.assertEqual(r.status_code, expect, data)
        return data

    # ------------------------------------------------------------------
    def test_upstream_hang_still_yields_usable_result(self):
        """上游挂死 -> 降级 -> 用户仍拿到可确认的任务（修复前是 0 产出）。"""
        self.srv.cfg = {"hang": True}
        t0 = time.time()
        p = self._create()
        dt = time.time() - t0

        self.assertTrue(p["ok"], p)
        self.assertEqual(p["mode"], "local_fallback", p)
        self.assertTrue(p.get("meeting_id"), "降级后会议记录必须保留")
        self.assertTrue(p["tasks"], "降级后必须有任务产出")
        self.assertLess(dt, 30, f"不应长时间挂死：{dt:.1f}s")
        owners = {t.get("owner") for t in p["tasks"]}
        self.assertTrue({"张伟", "李娜"} & owners, f"本地规则应识别到负责人：{owners}")

    def test_degradation_is_announced_not_silent(self):
        """改用本地规则必须显式告知（否则用户以为拿到的是模型结果）。"""
        self.srv.cfg = {"hang": True}
        p = self._create()
        joined = " ".join(p.get("warnings") or [])
        self.assertIn("本地规则", joined,
                      f"警告里必须说明结果来自本地规则：{p.get('warnings')}")
        self.assertIn("llm_", joined, f"警告里应带失败原因：{p.get('warnings')}")

    def test_degradation_written_to_audit(self):
        """降级必须留痕，供事后统计「通道到底坏了几次」。"""
        self.srv.cfg = {"hang": True}
        p = self._create()
        row = self.conn.execute(
            "SELECT status, reason, detail FROM audit_log "
            "WHERE meeting_id=? AND stage='extract' AND status='degraded'",
            (p["meeting_id"],)).fetchone()
        self.assertIsNotNone(row, "降级必须写审计（status=degraded）")
        self.assertTrue(str(row["reason"]).startswith("local_fallback:"))

    def test_5xx_also_falls_back(self):
        self.srv.cfg = {"status": 503,
                        "payload": {"error": "service unavailable"}}
        p = self._create()
        self.assertTrue(p["ok"])
        self.assertEqual(p["mode"], "local_fallback")

    def test_strict_mode_still_fails_loudly(self):
        """LLM_FALLBACK=false 时照旧失败，且不留空壳记录（V4.2 语义保持）。"""
        config.LLM_FALLBACK = False
        self.srv.cfg = {"hang": True}
        p = self._create()
        self.assertFalse(p["ok"])
        self.assertTrue(p.get("discarded"))
        n = self.conn.execute(
            "SELECT COUNT(*) c FROM meetings WHERE topic=?",
            (self.topic,)).fetchone()["c"]
        self.assertEqual(n, 0, "严格模式下失败不得留下会议记录")

    def test_healthy_upstream_uses_llm_not_fallback(self):
        """通道正常时绝不能误走降级分支。"""
        self.srv.cfg = {"payload": {"choices": [{"message": {"content": json.dumps({
            "meeting": {"topic": self.topic, "date": "2026-09-15",
                        "participants": ["张伟"]},
            "tasks": [{"title": "出主视觉设计稿", "owner": "张伟",
                       "deadline_expr": "下周三", "is_task": True,
                       "source_text": "张伟负责主视觉设计稿"}],
            "decisions": [], "risks": [], "pending_confirmations": []},
            ensure_ascii=False)}, "finish_reason": "stop"}]}}
        p = self._create()
        self.assertTrue(p["ok"], p)
        self.assertEqual(p["mode"], "llm", p)
        self.assertEqual(len(p["tasks"]), 1)

    def test_markdown_wrapped_response_accepted(self):
        """模型返回 ```json 包裹时不能再判失败（修复前必挂）。"""
        inner = json.dumps({
            "meeting": {"topic": self.topic, "date": "2026-09-15",
                        "participants": ["张伟"]},
            "tasks": [{"title": "出主视觉设计稿", "owner": "张伟",
                       "deadline_expr": "下周三", "is_task": True,
                       "source_text": "张伟负责主视觉设计稿"}],
            "decisions": [], "risks": [], "pending_confirmations": []},
            ensure_ascii=False)
        self.srv.cfg = {"payload": {"choices": [
            {"message": {"content": f"```json\n{inner}\n```"},
             "finish_reason": "stop"}]}}
        p = self._create()
        self.assertTrue(p["ok"], p)
        self.assertEqual(p["mode"], "llm")
        self.assertEqual(len(p["tasks"]), 1)

    def test_degraded_result_can_be_confirmed_and_persisted(self):
        """降级产出必须能走完「确认保存」全流程，链路才算真的可用。"""
        self.srv.cfg = {"hang": True}
        p = self._create()
        tasks = [{"title": t["title"], "owner_id": t["owner_id"],
                  "owner_text": t.get("owner_name") or t.get("owner") or "",
                  "deadline": t["deadline"] or "",
                  "deadline_expr": t["deadline_expr"],
                  "priority": t["priority"], "action_type": t["action_type"],
                  "source_text": t["source_text"]} for t in p["tasks"]]
        r = self.client.post(f"/api/meetings/{p['meeting_id']}/confirm",
                             json={"tasks": tasks})
        self.assertIn(r.status_code, (200, 201), r.get_json())
        n = self.conn.execute(
            "SELECT COUNT(*) c FROM tasks WHERE meeting_id=? AND deleted_at IS NULL",
            (p["meeting_id"],)).fetchone()["c"]
        self.assertGreater(n, 0, "确认后任务应入库")

    def test_settings_exposes_resilience_params(self):
        r = self.client.get("/api/settings")
        llm = r.get_json()["llm"]
        for k in ("timeout", "connect_timeout", "max_tokens",
                  "max_retries", "fallback"):
            self.assertIn(k, llm, f"/api/settings 未暴露 llm.{k}")

    def test_settings_can_tune_timeout(self):
        r = self.client.put("/api/settings", json={"llm": {"timeout": 240}})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertEqual(config.LLM_TIMEOUT, 240)
        r = self.client.put("/api/settings", json={"llm": {"timeout": 1}})
        self.assertEqual(r.status_code, 422, "越界值必须被拦")

    # ------------------------------------------------------------------
    # 失败计数准确性（产出数量警戒线的地基）
    # ------------------------------------------------------------------
    def test_failure_counted_once_not_twice(self):
        """一次抽取失败只能产生**一条** extract/failed。

        此前 extractor 与 create_meeting 各写一条（reason 分别是 llm_timeout 与
        extraction_failed:llm_timeout），导致失败数被系统性翻倍（实测 46 vs 23），
        直接污染「产出数量警戒线」的判断依据。
        """
        config.LLM_FALLBACK = False
        self.srv.cfg = {"hang": True}
        p = self._create()
        self.assertFalse(p["ok"])

        n = self.conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE stage='extract' "
            "AND status='failed'").fetchone()["c"]
        self.assertEqual(n, 1, f"一次失败不该写 {n} 条 extract/failed")

    def test_discard_still_recorded_separately(self):
        """失败导致的「记录被丢弃」仍要留痕，但归到独立事件，不混入失败计数。"""
        config.LLM_FALLBACK = False
        self.srv.cfg = {"hang": True}
        p = self._create()
        self.assertFalse(p["ok"])
        row = self.conn.execute(
            "SELECT stage, status FROM audit_log "
            "WHERE stage='ingest' AND status='discarded'").fetchone()
        self.assertIsNotNone(row, "记录被丢弃这件事必须留痕（不能被静默吞掉）")


if __name__ == "__main__":
    unittest.main(verbosity=2)
