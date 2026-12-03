# -*- coding: utf-8 -*-
"""V12：抽取异常的两个独立根因 + 探针误导性披露（离线，不依赖真实上游）。

现场（2026-09-17 实测，tokenrhythm.studio / deepseek-flash）：
  线上 LLM_TIMEOUT=10s、LLM_MAX_TOKENS=4096。
  · 短纪要（8 行）：真实抽取耗时 5.9~10.1s → 10s 读超时**掐死约 1/3**，
    reason=llm_timeout，静默降级到规则引擎 → 抽取质量崩。
  · 长纪要（2930 字）：max_tokens=4096 → **2/2 失败**
    （reason=empty_output，finish_reason=length）；8192 → 1/2；
    16384 → 2/2 成功且抽到 8 条任务。
  两者互相掩盖：把 timeout 抬到 300s 才暴露第二个。

  而设置页「测试连接」的探针只跑约 10 token，2.5s 通过并显示
  「连接正常」——**探针绿、业务红**，用户据此完全无从下手。

本文件锁死四件事：
  1) 默认输出上限已抬到实测安全值，且不许被改回（防回退）
  2) 降级提示必须含「下一步动作」，不能只说现象
  3) 探针风险判定（_llm_risk_note）正确
  4) /api/health 与 /api/settings/test_llm 必须暴露 max_tokens 并如实披露探针覆盖面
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

import config                                                    # noqa: E402
from core import extractor, llm_client                           # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v12_"))

# 实测阈值，测试断言直接引用，避免"改代码不改测试"
MEASURED_SAFE = 16384


class _Handler(BaseHTTPRequestHandler):
    """假上游：200 + 合法 JSON，用来让探针与 chat_json 都走"成功"分支。"""

    def log_message(self, *a):
        pass

    def do_POST(self):
        ln = int(self.headers.get("Content-Length") or 0)
        if ln:
            self.rfile.read(ln)
        self.server.requests.append(self.path)
        inner = '{"ok": true}'
        body = json.dumps({"choices": [{"message": {"content": inner},
                                        "finish_reason": "stop"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass


_CFG_KEYS = ("DB_PATH", "MOCK_MODE", "API_KEY", "LLM_MODEL", "LLM_BASE_URL",
             "LLM_TIMEOUT", "LLM_CONNECT_TIMEOUT", "LLM_MAX_TOKENS",
             "LLM_MAX_TOKENS_SAFE", "LLM_MAX_RETRIES", "LLM_FALLBACK")


# ---------------------------------------------------------------------------
# A. 配置默认值：防回退
# ---------------------------------------------------------------------------
class ConfigDefaultTests(unittest.TestCase):
    """默认输出上限是这轮事故的元凶之一，必须钉死，不许悄悄改回去。"""

    def test_source_default_is_16384(self):
        src = (Path(ROOT) / "config.py").read_text(encoding="utf-8")
        self.assertIn('_get("LLM_MAX_TOKENS", "16384")', src,
                      "默认输出上限被改回小值 —— 长会议抽取会再度 100% 失败")
        self.assertIn("except ValueError:\n    LLM_MAX_TOKENS = 16384", src,
                      "fallback 分支没跟着改，解析失败时仍会退到小值")

    def test_safe_threshold_defined(self):
        self.assertTrue(hasattr(config, "LLM_MAX_TOKENS_SAFE"),
                        "缺少实测安全阈值，探针无法给出风险判定")
        self.assertEqual(MEASURED_SAFE, config.LLM_MAX_TOKENS_SAFE)

    def test_effective_value_covers_safe_bar(self):
        # 若 .env 把 LLM_MAX_TOKENS 覆盖成小值，这条会红 —— 这是**如实暴露**，
        # 不是测试啰嗦：线上正是这个值导致的失败。
        self.assertGreaterEqual(
            config.LLM_MAX_TOKENS, config.LLM_MAX_TOKENS_SAFE,
            "当前生效的输出上限低于实测安全值，长会议抽取会因截断失败")


# ---------------------------------------------------------------------------
# B. 降级提示必须含「下一步动作」
# ---------------------------------------------------------------------------
class FallbackHintActionableTests(unittest.TestCase):
    """只描述现象不给动作的提示，等于把排查成本甩给用户（V12 前的状态）。"""

    def test_output_truncated_says_what_to_do(self):
        h = extractor._fallback_hint("output_truncated")
        self.assertIn("LLM_MAX_TOKENS", h, "没说改哪个参数")
        self.assertIn("分段", h, "没给备选动作")

    def test_empty_output_says_what_to_do(self):
        h = extractor._fallback_hint("empty_output")
        self.assertIn("LLM_MAX_TOKENS", h, "空输出的主因是截断，必须指到这里")
        self.assertIn("测试连接", h, "空输出也可能是网关丢内容，要给出验证通道的动作")

    def test_hint_reports_current_limit(self):
        # 提示里带上当前实际值，用户不用再去翻配置
        h = extractor._fallback_hint("output_truncated")
        self.assertIn(str(config.LLM_MAX_TOKENS), h)

    def test_unknown_reason_returns_empty(self):
        # 不认识的 reason 不许瞎编文案（宁可空，也不误导）
        self.assertEqual("", extractor._fallback_hint("something_new"))

    def test_existing_reasons_not_broken(self):
        for r in ("llm_timeout", "llm_model_no_access", "llm_bad_key"):
            self.assertTrue(extractor._fallback_hint(r).startswith("，"), r)


# ---------------------------------------------------------------------------
# C. 探针风险判定（纯函数）
# ---------------------------------------------------------------------------
class RiskNoteTests(unittest.TestCase):
    """探针只跑约 10 token，必须自己说破覆盖面，否则就是「绿探针 + 红业务」。"""

    def setUp(self):
        self._saved = {k: getattr(config, k, None)
                       for k in ("LLM_MAX_TOKENS", "LLM_MAX_TOKENS_SAFE",
                                 "LLM_TIMEOUT")}
        import app as webapp
        self.app = webapp

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(config, k, v)

    def _note(self, latency_ms, max_tokens, timeout_s, safe=None):
        config.LLM_MAX_TOKENS = max_tokens
        config.LLM_MAX_TOKENS_SAFE = MEASURED_SAFE if safe is None else safe
        config.LLM_TIMEOUT = timeout_s
        return self.app._llm_risk_note(latency_ms)

    def test_low_max_tokens_flags_risk(self):
        n = self._note(500, 4096, 90)
        self.assertIn("4096", n)
        self.assertIn("LLM_MAX_TOKENS", n)
        self.assertIn("截断", n)

    def test_adequate_max_tokens_no_limit_risk(self):
        n = self._note(500, MEASURED_SAFE, 90)
        self.assertNotIn("截断", n, "已达安全值还报截断风险 = 假警报")

    def test_slow_probe_flags_timeout_risk(self):
        # 探针耗时已达读超时一半 -> 真实抽取（长输入+长输出）必然超时
        n = self._note(45_000, MEASURED_SAFE, 90)
        self.assertIn("超时", n)
        # 文案给的是「读超时 90s」与「耗时 45000ms」，两边的单位各自保留
        # （读超时配置本来就是秒，探针耗时本来就是毫秒），别强行统一。
        self.assertIn("90s", n, "应报出读超时配置值")
        self.assertIn("45000ms", n, "应报出探针实测耗时")

    def test_fast_probe_no_timeout_risk(self):
        self.assertEqual("", self._note(2_500, MEASURED_SAFE, 90))

    def test_boundary_exactly_half_is_flagged(self):
        # 边界按 >= 判定：正好一半就要报，宁可早报
        self.assertIn("超时", self._note(45_000, MEASURED_SAFE, 90))
        self.assertNotIn("超时", self._note(44_999, MEASURED_SAFE, 90))

    def test_both_risks_combine(self):
        n = self._note(50_000, 4096, 90)
        self.assertIn("截断", n)
        self.assertIn("超时", n)


# ---------------------------------------------------------------------------
# D/E. 端点必须暴露 max_tokens 并如实披露
# ---------------------------------------------------------------------------
class EndpointDisclosureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cfg_saved = {k: getattr(config, k, None) for k in _CFG_KEYS}
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.srv.daemon_threads = True
        cls.srv.requests = []
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

        config.DB_PATH = _TMP / "tracker.db"
        config.MOCK_MODE = False
        config.API_KEY = "test-key"
        config.LLM_MODEL = "test-model"
        config.LLM_BASE_URL = f"http://127.0.0.1:{cls.srv.server_address[1]}/v1"
        config.LLM_TIMEOUT = 90
        config.LLM_CONNECT_TIMEOUT = 2
        config.LLM_MAX_RETRIES = 0
        config.LLM_FALLBACK = True
        config.LLM_MAX_TOKENS = MEASURED_SAFE
        config.LLM_MAX_TOKENS_SAFE = MEASURED_SAFE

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
        for k, v in cls._cfg_saved.items():
            setattr(config, k, v)

    def setUp(self):
        # 熔断是进程内全局状态；run_all.py 会逐用例复位，这里再兜一层，
        # 保证本文件被单独执行时结论也一致。
        llm_client.breaker_reset("test_v12_isolation")
        config.LLM_MAX_TOKENS = MEASURED_SAFE
        config.LLM_MAX_TOKENS_SAFE = MEASURED_SAFE
        config.LLM_TIMEOUT = 90
        config.LLM_FALLBACK = True
        config.MOCK_MODE = False

    # ---------------- /api/health ----------------
    def _health_llm(self):
        r = self.client.get("/api/health")
        self.assertEqual(200, r.status_code)
        return r.get_json()["llm"]

    def test_health_exposes_max_tokens(self):
        h = self._health_llm()
        self.assertIn("max_tokens", h,
                      "不暴露输出上限，健康页看不出长会议必失败的原因")
        self.assertEqual(MEASURED_SAFE, h["max_tokens"])

    def test_health_exposes_safe_threshold(self):
        self.assertIn("max_tokens_safe", self._health_llm())

    def test_health_still_has_legacy_fields(self):
        # 防回退：加字段不许把既有字段挤掉（前端与验证脚本都在读）
        h = self._health_llm()
        for k in ("model", "timeout", "connect_timeout", "fallback",
                  "degraded_24h", "degraded_extract_24h",
                  "degraded_minutes_24h", "failed_24h", "breaker"):
            self.assertIn(k, h, f"健康字段 {k} 丢失")

    # ---------------- /api/settings/test_llm ----------------
    def _test_llm(self):
        r = self.client.post("/api/settings/test_llm")
        self.assertEqual(200, r.status_code)
        return r.get_json()

    def test_probe_success_discloses_scope(self):
        d = self._test_llm()
        self.assertTrue(d["ok"])
        # V17：提示文案由「本次只验证了极小往返」改为「本次只发了一个极小的
        # 测试请求」——「往返」是网络术语，用户看不懂。契约不变：必须说清
        # 它只覆盖极小负载，否则就是「绿探针 + 红业务」这轮误诊的根源。
        self.assertIn("极小的测试请求", d["message"],
                      "测试通过却不说清它只覆盖极小负载，就是这轮误诊的根源")

    def test_probe_success_reports_limits(self):
        d = self._test_llm()
        self.assertEqual(MEASURED_SAFE, d["max_tokens"])
        self.assertEqual(90, d["timeout"])

    def test_probe_success_reports_no_risk_at_safe_values(self):
        d = self._test_llm()
        self.assertNotIn("风险", d["message"],
                         "配置达标还报警 = 狼来了，真出问题时没人信")

    def test_probe_success_flags_low_max_tokens(self):
        config.LLM_MAX_TOKENS = 4096            # 复现线上事故配置
        d = self._test_llm()
        self.assertTrue(d["ok"], "配置偏低不影响探针通过 —— 正是它危险的地方")
        self.assertIn("风险", d["message"])
        self.assertIn("LLM_MAX_TOKENS", d["message"])
        self.assertEqual(4096, d["max_tokens"])

    def test_probe_failure_reports_limits_too(self):
        # 失败分支字段形状必须与成功分支一致，否则前端取值会 undefined
        srv_cfg_backup = getattr(self.srv, "cfg", None)
        self.srv.cfg = srv_cfg_backup
        dead = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = dead.server_address[1]
        dead.server_close()                      # 关掉 -> 必然连不上
        config.LLM_BASE_URL = f"http://127.0.0.1:{port}/v1"
        try:
            d = self._test_llm()
            self.assertFalse(d["ok"])
            self.assertIn("max_tokens", d)
            self.assertIn("timeout", d)
        finally:
            config.LLM_BASE_URL = (
                f"http://127.0.0.1:{self.srv.server_address[1]}/v1")

    def test_probe_failure_does_not_claim_connected(self):
        dead = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = dead.server_address[1]
        dead.server_close()
        config.LLM_BASE_URL = f"http://127.0.0.1:{port}/v1"
        try:
            d = self._test_llm()
            self.assertFalse(d["ok"])
            self.assertNotIn("连接正常", d["message"])
        finally:
            config.LLM_BASE_URL = (
                f"http://127.0.0.1:{self.srv.server_address[1]}/v1")

    def test_mock_mode_still_returns_limits(self):
        config.MOCK_MODE = True
        try:
            d = self._test_llm()
            self.assertTrue(d["mock"])
            self.assertIn("max_tokens", d)
            self.assertIn("timeout", d)
        finally:
            config.MOCK_MODE = False


if __name__ == "__main__":
    unittest.main(verbosity=2)
