# -*- coding: utf-8 -*-
"""LLM 网关加固与降级单测（离线，不依赖真实上游）。

背景（2026-09-15 实测）：上游第三方代理对 /chat/completions 硬挂死
——TCP 可连、TLS 正常、/v1/models 返回 200，但补全请求永不响应
（最小 21 字符请求亦在 200s 超时）。通道故障不可在应用侧修复，
但「通道一抖整个抽取就瘫痪」是应用侧容错缺失，必须修。

本组覆盖：
  1) 响应解析加固：markdown 围栏 / 前后噪声 / 截断 / 空输出 / 结构异常
  2) 请求参数契约：connect 与 read 超时分离、max_tokens、4xx 不重试
  3) 失败分类精确化（不再一律 parse_failed）
  4) LLM 失败 -> 本地确定性问题降级（不静默，明确标注 mode）
"""
import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config                                        # noqa: E402
from core import llm_client                          # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    """假上游：行为由 server.cfg 控制。"""

    def log_message(self, *a):                       # 静音
        pass

    def do_POST(self):
        ln = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(ln) if ln else b"{}"
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {}
        srv = self.server
        srv.requests.append({"path": self.path, "payload": payload,
                             "auth": self.headers.get("Authorization")})

        cfg = srv.cfg
        if cfg.get("delay"):
            time.sleep(cfg["delay"])
        code = cfg.get("status", 200)
        body = cfg.get("body")
        if body is None:
            body = json.dumps({
                "choices": [{"message": {"content": '{"ok": true}'},
                             "finish_reason": "stop"}]}).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass


def _chat_body(content, finish_reason="stop"):
    return json.dumps({
        "choices": [{"message": {"content": content},
                     "finish_reason": finish_reason}]}, ensure_ascii=False)


def _reset_breaker():
    """Return the llm_client circuit breaker to its closed state."""
    with llm_client._BREAKER_LOCK:
        llm_client._BREAKER.update({
            "consecutive": 0, "open_until": 0.0, "cooldown": 0.0,
        })


class _Base(unittest.TestCase):
    """起一个假上游，并把 config 指向它。"""

    def setUp(self):
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.srv.cfg = {"status": 200, "body": _chat_body('{"ok": true}')}
        self.srv.requests = []
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

        self._saved = {k: getattr(config, k, None) for k in (
            "LLM_BASE_URL", "API_KEY", "LLM_MODEL", "LLM_TIMEOUT", "MOCK_MODE",
            "LLM_CONNECT_TIMEOUT", "LLM_MAX_TOKENS", "LLM_FALLBACK")}
        config.LLM_BASE_URL = f"http://127.0.0.1:{self.port}/v1"
        config.API_KEY = "test-key"
        config.LLM_MODEL = "test-model"
        config.MOCK_MODE = False
        config.LLM_TIMEOUT = 8
        if hasattr(config, "LLM_CONNECT_TIMEOUT"):
            config.LLM_CONNECT_TIMEOUT = 3

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                if hasattr(config, k):
                    delattr(config, k)
            else:
                setattr(config, k, v)
        self.srv.shutdown()
        self.srv.server_close()
        # The circuit breaker is module-level state in llm_client. Without this
        # reset, a test that trips the breaker (which most of the failure-path
        # tests do) leaves it open and every later test fails with
        # llm_breaker_open -- a cascade that hides the real failures.
        _reset_breaker()


# ---------------------------------------------------------------------------
# 1) 响应解析加固
# ---------------------------------------------------------------------------
class TestResponseHardening(_Base):
    def test_markdown_fence_is_stripped(self):
        """模型无视 json_object 要求、返回 ```json 包裹是高频行为，
        此前直接 json.loads -> parse_failed -> 整体抽取失败。"""
        self.srv.cfg["body"] = _chat_body(
            '```json\n{"tasks": [{"title": "改接口"}]}\n```')
        data = llm_client.chat_json([{"role": "user", "content": "x"}])
        self.assertEqual(data["tasks"][0]["title"], "改接口")

    def test_bare_fence_without_lang_is_stripped(self):
        self.srv.cfg["body"] = _chat_body('```\n{"ok": true}\n```')
        self.assertTrue(llm_client.chat_json([{"role": "user", "content": "x"}])["ok"])

    def test_leading_prose_before_json_is_tolerated(self):
        """模型答"好的，结果如下：{...}"，此前同样直接失败。"""
        self.srv.cfg["body"] = _chat_body('好的，抽取结果如下：\n{"ok": true}\n以上。')
        self.assertTrue(llm_client.chat_json([{"role": "user", "content": "x"}])["ok"])

    def test_truncated_output_reported_as_truncated(self):
        """finish_reason=length 表示被 max_tokens 截断——必须与「解析失败」
        区分开，否则排查方向被误导到格式问题上。"""
        self.srv.cfg["body"] = _chat_body('{"tasks": [{"title": "改接',
                                          finish_reason="length")
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "x"}])
        self.assertEqual(cm.exception.reason, "output_truncated")

    def test_empty_content_reported(self):
        for bad in ("", "   ", None):
            with self.subTest(content=bad):
                self.srv.cfg["body"] = _chat_body(bad)
                with self.assertRaises(llm_client.ExtractionError) as cm:
                    llm_client.chat_json([{"role": "user", "content": "x"}])
                self.assertEqual(cm.exception.reason, "empty_output")

    def test_missing_choices_reported_as_bad_structure(self):
        self.srv.cfg["body"] = json.dumps({"error": {"message": "no quota"}})
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "x"}])
        self.assertEqual(cm.exception.reason, "bad_structure")

    def test_non_object_json_rejected(self):
        self.srv.cfg["body"] = _chat_body('[1, 2, 3]')
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "x"}])
        self.assertEqual(cm.exception.reason, "not_object")

    def test_garbage_content_reported_as_parse_failed(self):
        self.srv.cfg["body"] = _chat_body("这不是 JSON，模型在胡说")
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "x"}])
        self.assertEqual(cm.exception.reason, "parse_failed")


# ---------------------------------------------------------------------------
# 2) 请求参数契约
# ---------------------------------------------------------------------------
class TestRequestContract(_Base):
    def test_connect_and_read_timeout_are_separated(self):
        """单值 timeout 会让「连不上」也白等一整个 read 周期。
        必须是 (connect, read) 二元组，connect 显著更短。"""
        seen = {}
        real_post = llm_client.requests.post

        def spy(url, **kw):
            seen["timeout"] = kw.get("timeout")
            return real_post(url, **kw)

        llm_client.requests.post = spy
        try:
            llm_client.chat_json([{"role": "user", "content": "x"}])
        finally:
            llm_client.requests.post = real_post

        self.assertIsInstance(seen["timeout"], tuple,
                              "timeout 必须是 (connect, read) 二元组")
        self.assertEqual(len(seen["timeout"]), 2)
        self.assertLess(seen["timeout"][0], seen["timeout"][1],
                        "connect 超时必须小于 read 超时")

    def test_max_tokens_is_sent(self):
        """不设 max_tokens 时，长会议输出可能被默认上限截断 -> 抽取失败。"""
        llm_client.chat_json([{"role": "user", "content": "x"}])
        p = self.srv.requests[-1]["payload"]
        self.assertIn("max_tokens", p)
        self.assertIsInstance(p["max_tokens"], int)
        self.assertGreater(p["max_tokens"], 0)

    def test_json_object_mode_still_requested(self):
        llm_client.chat_json([{"role": "user", "content": "x"}])
        p = self.srv.requests[-1]["payload"]
        self.assertEqual(p.get("response_format"), {"type": "json_object"})

    def test_auth_header_present(self):
        llm_client.chat_json([{"role": "user", "content": "x"}])
        self.assertEqual(self.srv.requests[-1]["auth"], "Bearer test-key")


# ---------------------------------------------------------------------------
# 3) 失败分类
# ---------------------------------------------------------------------------
class TestFailureClassification(_Base):
    def test_read_timeout_classified(self):
        self.srv.cfg["delay"] = 3
        config.LLM_TIMEOUT = 1
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "x"}])
        self.assertEqual(cm.exception.reason, "llm_timeout")

    def test_4xx_not_retried(self):
        """401/404 重试不会变好，只会白等并多烧额度。"""
        self.srv.cfg["status"] = 401
        self.srv.cfg["body"] = '{"error": "invalid key"}'
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "x"}], max_retries=2)
        # V11j：401/403 会按响应体细分（key 无效 -> llm_bad_key，
        # 模型未授权 -> llm_model_no_access）。细分只影响文案，不影响此处契约。
        self.assertEqual(cm.exception.reason, "llm_bad_key")
        self.assertEqual(len(self.srv.requests), 1, "4xx 必须只请求一次")
        # 把语义锁死：4xx 是确定性失败，永远不得计入熔断。
        self.assertFalse(llm_client._is_upstream_down(cm.exception.reason),
                         "4xx 不得计入熔断（细分改动后也要保持）")

    def test_4xx_generic_still_keeps_numeric_reason(self):
        """没有可辨识特征的 404 仍走 llm_http_404 老形式，别把细分做成"全都吞掉"。"""
        self.srv.cfg["status"] = 404
        self.srv.cfg["body"] = '{"error": "no such route"}'
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "x"}], max_retries=2)
        self.assertEqual(cm.exception.reason, "llm_http_404")
        self.assertEqual(len(self.srv.requests), 1, "4xx 必须只请求一次")

    def test_5xx_is_retried(self):
        self.srv.cfg["status"] = 503
        self.srv.cfg["body"] = "upstream busy"
        with self.assertRaises(llm_client.ExtractionError) as cm:
            llm_client.chat_json([{"role": "user", "content": "x"}], max_retries=1)
        self.assertEqual(cm.exception.reason, "llm_http_503")
        self.assertEqual(len(self.srv.requests), 2, "5xx 应重试一次")

    def test_retry_can_recover(self):
        """第一次 5xx、第二次成功 -> 应正常返回，而不是直接失败。"""
        state = {"n": 0}
        real_post = llm_client.requests.post

        def flaky(url, **kw):
            state["n"] += 1
            if state["n"] == 1:
                self.srv.cfg["status"] = 503
                self.srv.cfg["body"] = "busy"
            else:
                self.srv.cfg["status"] = 200
                self.srv.cfg["body"] = _chat_body('{"ok": true}')
            return real_post(url, **kw)

        llm_client.requests.post = flaky
        try:
            data = llm_client.chat_json([{"role": "user", "content": "x"}],
                                        max_retries=1)
        finally:
            llm_client.requests.post = real_post
        self.assertTrue(data["ok"])


# ---------------------------------------------------------------------------
# 4) 降级：LLM 挂死时仍要给出可用产出（且绝不静默）
# ---------------------------------------------------------------------------
RAW = ("产品周会。张三负责主视觉设计稿，下周三前给到。"
       "李娜跟进场地租赁合同，明天下午3点前确认。"
       "这次预算超了，可能延期。我们决定采用方案B。")

KNOWN = ["张三", "李娜"]


class TestFallback(_Base):
    def test_llm_failure_falls_back_to_local_rules(self):
        """上游挂死时，用户不能白等 6 分钟拿 0 产出：
        降级到内置确定性规则引擎，保证链路可用。"""
        self.srv.cfg["delay"] = 3
        config.LLM_TIMEOUT = 1
        if hasattr(config, "LLM_FALLBACK"):
            config.LLM_FALLBACK = True
        res = llm_client.extract_json(RAW, "产品周会", "2026-09-15 10:00",
                                      "张三,李娜", known_names=KNOWN)
        self.assertEqual(res["mode"], "local_fallback")
        self.assertTrue(res["data"]["tasks"], "降级后仍必须产出任务")
        self.assertTrue(any("张三" in (t.get("owner") or "")
                            for t in res["data"]["tasks"]),
                        "本地规则应能识别出张三")

    def test_fallback_reports_reason_and_is_not_silent(self):
        self.srv.cfg["delay"] = 3
        config.LLM_TIMEOUT = 1
        if hasattr(config, "LLM_FALLBACK"):
            config.LLM_FALLBACK = True
        res = llm_client.extract_json(RAW, "产品周会", "2026-09-15 10:00",
                                      "张三,李娜", known_names=KNOWN)
        notes = res.get("fallback") or {}
        self.assertTrue(notes.get("reason"), "降级必须带原因分类")
        self.assertIn(notes.get("reason"), ("llm_timeout", "llm_network",
                                            "llm_http_5xx"))

    def test_fallback_can_be_disabled(self):
        self.srv.cfg["delay"] = 3
        config.LLM_TIMEOUT = 1
        if hasattr(config, "LLM_FALLBACK"):
            config.LLM_FALLBACK = False
        with self.assertRaises(llm_client.ExtractionError):
            llm_client.extract_json(RAW, "产品周会", "2026-09-15 10:00",
                                    "张三,李娜", known_names=KNOWN)

    def test_success_path_still_llm_mode(self):
        self.srv.cfg["body"] = _chat_body(json.dumps({
            "meeting": {"topic": "产品周会", "date": "2026-09-15",
                        "participants": ["张三"]},
            "tasks": [{"title": "出设计稿", "owner": "张三",
                       "deadline_expr": "下周三", "is_task": True,
                       "source_text": "张三负责主视觉设计稿"}],
            "decisions": [], "risks": [], "pending_confirmations": []},
            ensure_ascii=False))
        res = llm_client.extract_json(RAW, "产品周会", "2026-09-15 10:00",
                                      "张三,李娜", known_names=KNOWN)
        self.assertEqual(res["mode"], "llm")


# ---------------------------------------------------------------------------
# 5) 超时重试策略：别让用户白等一倍时间
# ---------------------------------------------------------------------------
class TestTimeoutRetryPolicy(_Base):
    def test_read_timeout_not_retried_when_fallback_on(self):
        """读超时 = 已经把整个 read 周期等满了。此时若已启用降级，
        再重试一次只会让用户多等一个完整周期（实测 180s -> 360s），
        而结果大概率还是一样。应立刻交给降级，别让人干等。"""
        self.srv.cfg["delay"] = 3
        config.LLM_TIMEOUT = 1
        if hasattr(config, "LLM_FALLBACK"):
            config.LLM_FALLBACK = True
        with self.assertRaises(llm_client.ExtractionError):
            llm_client.chat_json([{"role": "user", "content": "x"}], max_retries=3)
        self.assertEqual(len(self.srv.requests), 1,
                         "启用降级时读超时不应重试")

    def test_read_timeout_retried_in_strict_mode(self):
        """严格模式（无降级兜底）下，重试是拿到结果的唯一机会，必须保留。"""
        self.srv.cfg["delay"] = 3
        config.LLM_TIMEOUT = 1
        if hasattr(config, "LLM_FALLBACK"):
            config.LLM_FALLBACK = False
        with self.assertRaises(llm_client.ExtractionError):
            llm_client.chat_json([{"role": "user", "content": "x"}], max_retries=2)
        self.assertEqual(len(self.srv.requests), 3,
                         "严格模式应重试到用尽次数")

    def test_connect_timeout_still_retried(self):
        """连接超时只需 10s（LLM_CONNECT_TIMEOUT），重试很便宜，应保留。"""
        seen = {"n": 0}
        real_post = llm_client.requests.post

        def spy(url, **kw):
            seen["n"] += 1
            raise llm_client.requests.exceptions.ConnectTimeout("boom")

        llm_client.requests.post = spy
        config.LLM_FALLBACK = True
        try:
            with self.assertRaises(llm_client.ExtractionError) as cm:
                llm_client.chat_json([{"role": "user", "content": "x"}], max_retries=2)
        finally:
            llm_client.requests.post = real_post
        self.assertEqual(cm.exception.reason, "llm_connect_timeout")
        self.assertEqual(seen["n"], 3, "连接超时应重试到用尽次数")


# ---------------------------------------------------------------------------
# 6) 可观测性：LLM 调用必须留日志
# ---------------------------------------------------------------------------
class TestObservability(_Base):
    def test_success_is_logged(self):
        import logging
        recs = []

        class _H(logging.Handler):
            def emit(self, r):
                recs.append(r)

        lg = logging.getLogger("mtt.llm")
        h = _H()
        lg.addHandler(h)
        old = lg.level
        lg.setLevel(logging.DEBUG)
        try:
            llm_client.chat_json([{"role": "user", "content": "x"}])
        finally:
            lg.removeHandler(h)
            lg.setLevel(old)
        self.assertTrue(recs, "成功调用也应留日志（耗时/模型），否则线上无法定位")

    def test_failure_is_logged_with_reason(self):
        import logging
        recs = []

        class _H(logging.Handler):
            def emit(self, r):
                recs.append(r)

        lg = logging.getLogger("mtt.llm")
        h = _H()
        lg.addHandler(h)
        old = lg.level
        lg.setLevel(logging.DEBUG)
        try:
            self.srv.cfg["status"] = 401
            self.srv.cfg["body"] = '{"error":"bad key"}'
            with self.assertRaises(llm_client.ExtractionError):
                llm_client.chat_json([{"role": "user", "content": "x"}])
        finally:
            lg.removeHandler(h)
            lg.setLevel(old)
        self.assertTrue(recs, "失败必须留日志")
        self.assertTrue(any("401" in r.getMessage() or "llm_http_401" in r.getMessage()
                            for r in recs),
                        "日志里要能看到失败原因分类")


if __name__ == "__main__":
    unittest.main(verbosity=2)
