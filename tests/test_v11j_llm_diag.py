# -*- coding: utf-8 -*-
"""V11j：上游失败原因的**如实**归类（离线，不依赖真实上游）。

背景（2026-09-17 实测）：
    网关 GET /v1/models 200/0.17s，只列出一个 `auto`；
    而 POST /v1/chat/completions 对 glm-5.3-flash / glm-4-flash / deepseek-chat
    / gpt-4o-mini **全部秒回 403**「This token has no access to model X」。
    设置页「测试连接」却报「上游无响应：探针 0s 内未返回…补全接口已挂死」——
    把「模型名没授权」这个配置问题说成了「接口挂死」，用户会去等上游自愈。

本组验证：
  1) _classify_http_failure 能把 403/401/429 按响应体细分
  2) **熔断记账行为不变**：新增 reason 对 _is_upstream_down 仍为 False，
     与改动前的 llm_http_403 完全一致（这是本次改动唯一的"不许变"的地方）
  3) _probe_upstream 返回诊断字典，且字段如实反映上游行为
  4) _fallback_hint 为新增 reason 给出可执行文案（含模型名 / 指向设置）
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config                                                   # noqa: E402
from core import extractor, llm_client                          # noqa: E402
from tests.test_llm_resilience import _Base                     # noqa: E402

# 真实抓到的上游报文，别改写成"看起来像"的版本
REAL_403_MODEL = ('{"error":{"code":"","message":"This token has no access to '
                  'model glm-5.3-flash (request id: 202609170213102526446638268'
                  'd9d6s3DXw4zy)","type":"new_api_error"}}')


class ClassifyHttpFailureTests(unittest.TestCase):
    """纯函数：响应码 + 响应体 -> 可据此行动的 reason。"""

    def test_403_model_no_access(self):
        self.assertEqual("llm_model_no_access",
                         llm_client._classify_http_failure(403, REAL_403_MODEL))

    def test_403_other_stays_generic(self):
        # 403 但原因不是模型授权 -> 不许冒充 llm_model_no_access，
        # 否则文案会教用户去改模型名，而真实原因可能是 IP 白名单
        self.assertEqual("llm_http_403",
                         llm_client._classify_http_failure(403, '{"error":"forbidden"}'))

    def test_401_is_bad_key(self):
        self.assertEqual("llm_bad_key",
                         llm_client._classify_http_failure(401, ""))

    def test_400_invalid_key_text(self):
        self.assertEqual("llm_bad_key",
                         llm_client._classify_http_failure(400, "Invalid API key"))

    def test_429_is_quota(self):
        self.assertEqual("llm_quota", llm_client._classify_http_failure(429, ""))

    def test_402_insufficient(self):
        self.assertEqual("llm_quota",
                         llm_client._classify_http_failure(402, "insufficient quota"))

    def test_5xx_keeps_numeric_reason(self):
        # 5xx 必须保留 llm_http_5xx 形式：_is_upstream_down 靠数字段识别
        self.assertEqual("llm_http_503", llm_client._classify_http_failure(503, ""))

    def test_model_not_found_text(self):
        self.assertEqual("llm_model_no_access",
                         llm_client._classify_http_failure(404, "model not found"))


class BreakerAccountingUnchangedTests(unittest.TestCase):
    """本次改动唯一的硬约束：熔断记账口径不许变。"""

    def test_new_reasons_are_not_upstream_down(self):
        for r in ("llm_model_no_access", "llm_bad_key", "llm_quota"):
            self.assertFalse(llm_client._is_upstream_down(r),
                             f"{r} 是确定性失败，不该计入熔断")

    def test_real_403_classification_trips_nothing(self):
        # 改动前 reason 是 llm_http_403 -> _is_upstream_down=False；
        # 改动后是 llm_model_no_access -> 必须同样是 False。
        # 这条断言就是"行为等价"的证据，别删。
        before = llm_client._is_upstream_down("llm_http_403")
        after = llm_client._is_upstream_down(
            llm_client._classify_http_failure(403, REAL_403_MODEL))
        self.assertEqual(before, after, "分类改动改变了熔断记账口径")
        self.assertFalse(after)

    def test_5xx_still_counts(self):
        self.assertTrue(llm_client._is_upstream_down("llm_http_500"))
        self.assertTrue(llm_client._is_upstream_down(
            llm_client._classify_http_failure(500, "")))

    def test_timeout_reasons_still_count(self):
        for r in ("llm_timeout", "llm_connect_timeout", "llm_network"):
            self.assertTrue(llm_client._is_upstream_down(r))


class ProbeDiagnosisTests(_Base):
    """探针必须如实报告"为什么不通"，而不是一律说挂死。"""

    BREAKER_KEYS = ("LLM_BREAKER", "LLM_BREAKER_THRESHOLD",
                    "LLM_BREAKER_COOLDOWN", "LLM_BREAKER_PROBE_TIMEOUT")

    def setUp(self):
        super().setUp()
        # 熔断状态是进程内全局的：别的模块把熔断打开后，这里的 chat_json
        # 会被 _breaker_gate 直接短路成 llm_breaker_open，测不出本组要测的东西。
        # 先快照熔断相关 config，再复位到一个确定的干净状态。
        self._bkp_breaker = {k: getattr(config, k, None)
                             for k in self.BREAKER_KEYS}
        config.LLM_BREAKER = True
        config.LLM_BREAKER_THRESHOLD = 2
        config.LLM_BREAKER_PROBE_TIMEOUT = 2
        llm_client.breaker_reset("v11j_setUp")

    def tearDown(self):
        llm_client.breaker_reset("v11j_tearDown")
        for k, v in self._bkp_breaker.items():
            setattr(config, k, v)
        super().tearDown()

    def test_probe_ok_shape(self):
        d = llm_client.probe_upstream_public()
        self.assertTrue(d["ok"])
        self.assertEqual(200, d["status"])
        self.assertEqual("", d["reason"])
        self.assertEqual("test-model", d["model"])
        self.assertGreaterEqual(d["elapsed_ms"], 0)

    def test_probe_403_no_access(self):
        self.srv.cfg = {"status": 403, "body": REAL_403_MODEL}
        d = llm_client.probe_upstream_public()
        self.assertFalse(d["ok"])
        self.assertEqual(403, d["status"])
        self.assertEqual("llm_model_no_access", d["reason"])
        self.assertIn("no access to model", d["detail"].lower())

    def test_probe_401(self):
        self.srv.cfg = {"status": 401, "body": "unauthorized"}
        d = llm_client.probe_upstream_public()
        self.assertEqual("llm_bad_key", d["reason"])

    def test_probe_500(self):
        self.srv.cfg = {"status": 500, "body": "boom"}
        d = llm_client.probe_upstream_public()
        self.assertEqual("llm_http_500", d["reason"])

    def test_probe_read_timeout(self):
        # 上游接受连接但不返回 —— 这是"真的挂死"，reason 必须是 llm_timeout
        config.LLM_BREAKER_PROBE_TIMEOUT = 1
        self.srv.cfg = {"status": 200, "delay": 3, "body": "{}"}
        d = llm_client.probe_upstream_public()
        self.assertFalse(d["ok"])
        self.assertEqual("llm_timeout", d["reason"])
        self.assertIsNone(d["status"])
        self.assertGreaterEqual(d["elapsed_ms"], 900)

    def test_403_body_reaches_extraction_reason(self):
        """端到端前半段：chat_json 抛出的 reason 必须是细分后的值。"""
        self.srv.cfg = {"status": 403, "body": REAL_403_MODEL}
        config.LLM_MAX_RETRIES = 0
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "hi"}])
        self.assertEqual("llm_model_no_access", cm.exception.reason)

    def test_500_body_keeps_5xx_reason(self):
        self.srv.cfg = {"status": 500, "body": "boom"}
        config.LLM_MAX_RETRIES = 0
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "hi"}])
        self.assertEqual("llm_http_500", cm.exception.reason)


class FallbackHintTests(unittest.TestCase):
    """降级文案要能"据此做决定"，不能只是把 reason 抄一遍。"""

    def test_model_no_access_names_model_and_points_to_settings(self):
        h = extractor._fallback_hint("llm_model_no_access")
        self.assertIn(config.LLM_MODEL, h)
        self.assertIn("设置", h)
        # 必须说清"等不会自愈"，否则用户会去等上游恢复
        self.assertTrue(any(w in h for w in ("不会自愈", "不是网络问题")), h)

    def test_bad_key_and_quota_non_empty(self):
        # V17：界面标签已由「API Key」改为「密钥」，提示里的措辞随之统一
        self.assertIn("密钥", extractor._fallback_hint("llm_bad_key"))
        self.assertIn("额度", extractor._fallback_hint("llm_quota"))

    def test_legacy_reasons_still_mapped(self):
        # 老 reason 的文案不许在本次改动里丢掉
        for r in ("llm_breaker_open", "llm_timeout", "llm_connect_timeout",
                  "llm_network", "llm_http_500", "llm_http_403", "parse_failed",
                  "not_object", "output_truncated", "empty_output"):
            self.assertTrue(extractor._fallback_hint(r),
                            f"{r} 没有对应文案了")


if __name__ == "__main__":
    unittest.main(verbosity=2)
