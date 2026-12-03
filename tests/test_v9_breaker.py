# -*- coding: utf-8 -*-
"""V9 熔断器单测（离线，不依赖真实上游）。

背景（2026-09-16 实测）：上游代理 /chat/completions 处于**持续**挂死状态
——/v1/models 0.13s 返回 200，而 max_tokens=3 的最小补全请求连续 3 次
全部 25s 超时，流式同样挂死。也就是说这不是「抖动」而是「通道死了」。

通道死不可修，但**每次抽取都干等满 read_timeout（180s）才降级**是可修的：
- 用户点「开始抽取」后白等 3 分钟才拿到本地兜底结果
- 连续导入 10 场会议 = 白等 30 分钟
- 上游恢复后也无从知晓，因为每次都重新等满

本组验证熔断器契约：
  1) 连续「上游不可用」达阈值 -> 熔断打开
  2) 熔断打开期间 -> **不发起 HTTP 请求**，立即抛 llm_breaker_open
  3) 冷却到期 -> 半开探针；探针成功则恢复，失败则冷却翻倍
  4) 上游恢复后 -> 自动回到真实通道，无需重启
  5) 不误伤：4xx / 解析失败 / 空输出 属确定性失败，不计入熔断
  6) 线程安全：并发调用不崩、状态自洽
"""
import json
import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config                                        # noqa: E402
from core import llm_client                          # noqa: E402

# 复用 V8 假上游
from tests.test_llm_resilience import _Base, _chat_body  # noqa: E402


class TestBreaker(_Base):
    """熔断器行为契约。"""

    BREAKER_KEYS = ("LLM_BREAKER", "LLM_BREAKER_THRESHOLD",
                    "LLM_BREAKER_COOLDOWN", "LLM_BREAKER_COOLDOWN_MAX",
                    "LLM_BREAKER_PROBE_TIMEOUT")

    def setUp(self):
        super().setUp()
        # 快照熔断相关配置，避免污染后续测试模块（此前踩过「通过与否取决于
        # 执行顺序」的假绿坑）
        self._bkp = {k: getattr(config, k, None) for k in self.BREAKER_KEYS}
        config.LLM_BREAKER = True
        config.LLM_BREAKER_THRESHOLD = 2
        config.LLM_BREAKER_COOLDOWN = 0.4        # 测试里把冷却压到亚秒级
        config.LLM_BREAKER_COOLDOWN_MAX = 2.0
        config.LLM_BREAKER_PROBE_TIMEOUT = 2
        config.LLM_TIMEOUT = 2
        config.LLM_CONNECT_TIMEOUT = 1
        config.LLM_MAX_RETRIES = 0               # 单次调用只发一个请求，便于计数
        llm_client.breaker_reset()

    def tearDown(self):
        llm_client.breaker_reset()
        for k, v in self._bkp.items():
            if v is None:
                if hasattr(config, k):
                    delattr(config, k)
            else:
                setattr(config, k, v)
        super().tearDown()

    # -- 辅助 ----------------------------------------------------------
    def _hang_upstream(self):
        """让假上游挂住不响应（read 超时）。"""
        self.srv.cfg["delay"] = 30

    def _healthy_upstream(self):
        self.srv.cfg["delay"] = 0
        self.srv.cfg["status"] = 200
        self.srv.cfg["body"] = _chat_body('{"ok": true}')

    def _call(self):
        return llm_client.chat_json([{"role": "user", "content": "x"}])

    # -- 1) 达阈值即熔断 -----------------------------------------------
    def test_opens_after_consecutive_upstream_failures(self):
        self._hang_upstream()
        for _ in range(2):
            with self.assertRaises(llm_client.ExtractionError):
                self._call()
        st = llm_client.breaker_state()
        self.assertTrue(st["open"], f"连续失败应触发熔断，实际状态 {st}")
        self.assertGreaterEqual(st["consecutive"], 2)

    # -- 2) 熔断期间不再发起 HTTP 请求（核心收益：不再白等 180s）---------
    def test_open_breaker_short_circuits_without_http_call(self):
        self._hang_upstream()
        for _ in range(2):
            with self.assertRaises(llm_client.ExtractionError):
                self._call()
        n_before = len(self.srv.requests)

        t0 = time.time()
        with self.assertRaises(llm_client.ExtractionError) as cm:
            self._call()
        dt = time.time() - t0

        self.assertEqual(cm.exception.reason, "llm_breaker_open")
        self.assertEqual(len(self.srv.requests), n_before,
                         "熔断期间不应发起任何 HTTP 请求")
        self.assertLess(dt, 0.5, f"熔断应即时返回，实测 {dt:.2f}s（仍在白等）")

    # -- 3) 冷却后半开探针成功 -> 恢复真实通道 ---------------------------
    def test_half_open_probe_recovers_when_upstream_returns(self):
        self._hang_upstream()
        for _ in range(2):
            with self.assertRaises(llm_client.ExtractionError):
                self._call()
        self.assertTrue(llm_client.breaker_state()["open"])

        self._healthy_upstream()
        time.sleep(0.6)                     # 等过冷却窗口

        data = self._call()                 # 半开探针 + 正常请求
        self.assertTrue(data["ok"])
        self.assertFalse(llm_client.breaker_state()["open"],
                         "探针成功后熔断应关闭")

    # -- 4) 冷却后探针仍失败 -> 冷却翻倍（避免高频冲击挂死的上游）--------
    def test_probe_failure_doubles_cooldown(self):
        self._hang_upstream()
        for _ in range(2):
            with self.assertRaises(llm_client.ExtractionError):
                self._call()
        cd1 = llm_client.breaker_state()["cooldown"]

        time.sleep(0.6)
        with self.assertRaises(llm_client.ExtractionError):
            self._call()                    # 探针仍失败
        st = llm_client.breaker_state()
        self.assertTrue(st["open"])
        self.assertGreater(st["cooldown"], cd1,
                           f"冷却应指数退避：{cd1} -> {st['cooldown']}")

    def test_cooldown_capped(self):
        """冷却不能无限翻倍，上限由 LLM_BREAKER_COOLDOWN_MAX 约束。"""
        self._hang_upstream()
        for _ in range(6):
            with self.assertRaises(llm_client.ExtractionError):
                self._call()
            time.sleep(0.35)
        st = llm_client.breaker_state()
        self.assertLessEqual(st["cooldown"], config.LLM_BREAKER_COOLDOWN_MAX + 0.01)

    # -- 5) 不误伤确定性失败 -------------------------------------------
    def test_4xx_does_not_trip_breaker(self):
        """key 失效 / 参数错误是配置问题，不该让整条通道被熔断，
        否则用户改完配置还要等冷却结束才生效。"""
        self.srv.cfg["status"] = 401
        self.srv.cfg["body"] = '{"error":"invalid api key"}'
        for _ in range(4):
            with self.assertRaises(llm_client.ExtractionError):
                self._call()
        st = llm_client.breaker_state()
        self.assertFalse(st["open"], f"4xx 不应触发熔断，实际 {st}")
        self.assertEqual(st["consecutive"], 0)

    def test_parse_failure_does_not_trip_breaker(self):
        """模型返回了内容只是格式不对 —— 上游是活的，熔断无意义。"""
        self.srv.cfg["status"] = 200
        self.srv.cfg["body"] = _chat_body('这不是 JSON', finish_reason="stop")
        for _ in range(4):
            with self.assertRaises(llm_client.ExtractionError):
                self._call()
        self.assertFalse(llm_client.breaker_state()["open"])
        self.assertEqual(llm_client.breaker_state()["consecutive"], 0)

    # -- 6) 成功即重置 --------------------------------------------------
    def test_success_resets_counter(self):
        self._hang_upstream()
        with self.assertRaises(llm_client.ExtractionError):
            self._call()
        self.assertEqual(llm_client.breaker_state()["consecutive"], 1)

        self._healthy_upstream()
        self._call()
        st = llm_client.breaker_state()
        self.assertEqual(st["consecutive"], 0)
        self.assertFalse(st["open"])

    # -- 7) 手动重置 ----------------------------------------------------
    def test_reset_closes_breaker(self):
        self._hang_upstream()
        for _ in range(2):
            with self.assertRaises(llm_client.ExtractionError):
                self._call()
        self.assertTrue(llm_client.breaker_state()["open"])
        llm_client.breaker_reset()
        st = llm_client.breaker_state()
        self.assertFalse(st["open"])
        self.assertEqual(st["consecutive"], 0)

    # -- 8) 关闭开关后行为回到 V8（不做熔断）-----------------------------
    def test_disabled_breaker_never_short_circuits(self):
        config.LLM_BREAKER = False
        llm_client.breaker_reset()
        self._hang_upstream()
        for _ in range(3):
            with self.assertRaises(llm_client.ExtractionError) as cm:
                self._call()
            self.assertNotEqual(cm.exception.reason, "llm_breaker_open")
        self.assertFalse(llm_client.breaker_state()["open"])

    # -- 9) 状态自洽 + 可序列化（health 要直接吐出去）---------------------
    def test_state_shape_is_health_serializable(self):
        st = llm_client.breaker_state()
        for k in ("enabled", "open", "consecutive", "cooldown",
                  "remaining", "reason", "trips"):
            self.assertIn(k, st, f"health 需要的字段缺失: {k}")
        json.dumps(st)                       # 必须可 JSON 序列化

    # -- 10) 线程安全 ---------------------------------------------------
    def test_concurrent_calls_are_safe(self):
        self._hang_upstream()
        errs = []

        def worker():
            try:
                self._call()
            except llm_client.ExtractionError as e:
                errs.append(e.reason)
            except Exception as e:           # noqa: BLE001
                errs.append("UNEXPECTED:" + type(e).__name__)

        ts = [threading.Thread(target=worker) for _ in range(12)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()

        self.assertEqual(len(errs), 12)
        self.assertFalse(any(e.startswith("UNEXPECTED") for e in errs),
                         f"并发下出现意外异常: {errs}")
        st = llm_client.breaker_state()
        self.assertTrue(st["open"], "并发失败后熔断应已打开")
        # 并发在途的请求无法被闸门拦截（它们已经发出去了），这是正常的；
        # 闸门保证的是「之后」的调用不再发起 HTTP。这里断言后续串行调用被短路。
        n_before = len(self.srv.requests)
        with self.assertRaises(llm_client.ExtractionError) as cm:
            self._call()
        self.assertEqual(cm.exception.reason, "llm_breaker_open")
        self.assertEqual(len(self.srv.requests), n_before)


class TestBreakerInExtractorPath(_Base):
    """熔断打开时，AI 抽取链路必须仍然产出结果（走本地降级），不能整体失败。"""

    def setUp(self):
        super().setUp()
        self._bkp = {k: getattr(config, k, None) for k in
                     ("LLM_BREAKER", "LLM_BREAKER_THRESHOLD", "LLM_BREAKER_COOLDOWN")}
        config.LLM_BREAKER = True
        config.LLM_BREAKER_THRESHOLD = 2
        config.LLM_BREAKER_COOLDOWN = 30
        config.LLM_TIMEOUT = 2
        config.LLM_CONNECT_TIMEOUT = 1
        config.LLM_MAX_RETRIES = 0
        llm_client.breaker_reset()

    def tearDown(self):
        llm_client.breaker_reset()
        for k, v in self._bkp.items():
            if v is None:
                if hasattr(config, k):
                    delattr(config, k)
            else:
                setattr(config, k, v)
        super().tearDown()

    def test_extract_still_returns_result_when_breaker_open(self):
        """上游挂死 + 熔断打开 -> extract_json 仍要给出结果并标注降级。"""
        self.srv.cfg["delay"] = 30
        text = "张三负责把登录接口改完，下周三前给到测试。"
        # 前两次把熔断打满
        for _ in range(2):
            try:
                llm_client.extract_json(text, "周会", "2026-09-16 10:00")
            except llm_client.ExtractionError:
                pass
        self.assertTrue(llm_client.breaker_state()["open"])

        t0 = time.time()
        res = llm_client.extract_json(text, "周会", "2026-09-16 10:00")
        dt = time.time() - t0

        self.assertIsInstance(res, dict)
        self.assertLess(dt, 1.5,
                        f"熔断后抽取应即时走本地降级，实测 {dt:.2f}s")
        mode = res.get("mode") or (res.get("_meta") or {}).get("mode") or ""
        self.assertIn("fallback", str(mode).lower(),
                      f"降级结果必须显式标注 mode，实际 mode={mode!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
