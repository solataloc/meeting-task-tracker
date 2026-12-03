# -*- coding: utf-8 -*-
"""V12c：保存设置**不允许**把已存的 Key 删掉，也不允许动没传的字段。

现场（2026-09-17 亲历）：
  只带部分字段 PUT /api/settings（llm.api_key 回传掩码 ••••MFoA）后重启，
  settings 表里的 llm_api_key 行**消失**，进程退到 .env 的另一个 key
  （尾号 …745s），对网关全量 401 -> reason=llm_bad_key ->
  所有抽取降级为本地规则。该 Key 最终靠 SQLite 空闲页取证才捞回来。

根因：`if "•" in key_new: key_new = None` 用 None 表示"保留"，
但落库写的是 `if key_new: set(...) else: DELETE ...` —— "保留"被当成了"清除"。

本文件把四种语义钉死：
  掩码回传 -> 保留（DB 行必须还在，值必须一模一样）
  空串     -> 显式清除
  字段缺失 -> 运行时与 DB 都不许变
  空串（非 Key 字段）-> 仍恢复部署默认（保留既有语义，别过度修）
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config                                                    # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v12c_"))

REAL_KEY = "sk_tr_TESTONLY_0123456789abcdefghijklmnopqrstuvwxyz-MFoA"
MASK = "••••" + REAL_KEY[-4:]

_CFG_KEYS = ("DB_PATH", "MOCK_MODE", "API_KEY", "LLM_MODEL", "LLM_BASE_URL",
             "LLM_TIMEOUT", "LLM_MAX_TOKENS", "LLM_FALLBACK", "ASR_API_URL",
             "ASR_API_KEY", "ASR_MODEL")


class SettingsKeepKeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cfg_saved = {k: getattr(config, k, None) for k in _CFG_KEYS}
        config.DB_PATH = _TMP / "tracker.db"
        config.MOCK_MODE = False

        import db as dbm
        import app as webapp
        cls.dbm, cls.webapp = dbm, webapp
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        for k, v in cls._cfg_saved.items():
            setattr(config, k, v)

    def setUp(self):
        self._rt = {k: getattr(config, k, None)
                    for k in ("API_KEY", "LLM_BASE_URL", "LLM_MODEL",
                              "LLM_TIMEOUT", "MOCK_MODE", "ASR_API_KEY")}
        # PUT /api/settings writes through to the live config module. A test that
        # clears a key therefore leaves config.API_KEY empty for every test that
        # runs after it, and the next GET /api/settings correctly reports
        # api_key_set=False -- which is right, but makes the following mask
        # round-trip test fail for the wrong reason. Restore the runtime values
        # from the settings table so each test starts from the same state.
        config.API_KEY = REAL_KEY
        # 干净起点：清掉本测试关心的行
        self.conn.execute("DELETE FROM settings WHERE key IN "
                          "('llm_api_key','llm_base_url','llm_model',"
                          "'llm_mode','llm_timeout','asr_api_key')")
        self.conn.commit()
        self.dbm.set_setting(self.conn, "llm_api_key", REAL_KEY)
        self.dbm.set_setting(self.conn, "llm_base_url", "https://gw.example/v1")
        self.dbm.set_setting(self.conn, "llm_model", "m-original")
        self.conn.commit()

    def tearDown(self):
        for k, v in self._rt.items():
            setattr(config, k, v)
        # The settings round-trip tests depend on a stored API key existing, but
        # an earlier test in this class clears the settings rows in setUp. Close
        # the circuit breaker too, so a failure-path test earlier in the class
        # cannot make a later round-trip test silently take the fallback branch.
        from core import llm_client as _lc
        with _lc._BREAKER_LOCK:
            _lc._BREAKER.update(
                {"consecutive": 0, "open_until": 0.0, "cooldown": 0.0})

    # ------------------------------------------------------------------
    def _setting(self, key):
        r = self.conn.execute("SELECT value FROM settings WHERE key=?",
                              (key,)).fetchone()
        return r["value"] if r else None

    def _put(self, llm):
        return self.client.put("/api/settings", json={"llm": llm})

    # ---------------- 核心：掩码回传不得删 Key ----------------
    def test_mask_passthrough_keeps_stored_key(self):
        r = self._put({"api_key": MASK,
                       "base_url": "https://gw.example/v1",
                       "model": "m-original", "mode": "auto", "timeout": 30})
        self.assertEqual(200, r.status_code, r.get_json())
        v = self._setting("llm_api_key")
        self.assertIsNotNone(
            v, "掩码回传把已保存的 Key 删掉了 —— 重启后 Key 丢失、全量降级")
        self.assertEqual(REAL_KEY, v, "Key 被改写，不只是被保留")

    def test_mask_passthrough_repeatedly_still_keeps_key(self):
        # 设置页每保存一次都会回传掩码；反复保存不能把 Key 磨没
        for _ in range(3):
            self._put({"api_key": MASK, "base_url": "https://gw.example/v1",
                       "model": "m-original", "mode": "auto", "timeout": 30})
        self.assertEqual(REAL_KEY, self._setting("llm_api_key"))

    def test_runtime_key_unchanged_on_mask(self):
        config.API_KEY = REAL_KEY
        self._put({"api_key": MASK, "base_url": "https://gw.example/v1",
                   "model": "m-original", "mode": "auto"})
        self.assertEqual(REAL_KEY, config.API_KEY)

    def test_explicit_empty_clears_key(self):
        # 空串是"显式清除"，这条语义必须保留（用户确实要清 Key 时得能用）
        r = self._put({"api_key": "", "base_url": "https://gw.example/v1",
                       "model": "m-original", "mode": "auto"})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertIsNone(self._setting("llm_api_key"),
                          "空串应当清除 Key，否则用户没法撤销已保存的 Key")

    # ---------------- 缺失字段不得被动 ----------------
    def test_partial_update_keeps_base_url_and_model(self):
        r = self._put({"timeout": 45})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertEqual("https://gw.example/v1", self._setting("llm_base_url"),
                         "只改 timeout 却把 base_url 重置了（缺失被当成空串）")
        self.assertEqual("m-original", self._setting("llm_model"),
                         "只改 timeout 却把 model 重置了")
        self.assertEqual(REAL_KEY, self._setting("llm_api_key"),
                         "只改 timeout 却把 Key 删了")

    def test_partial_update_keeps_runtime_values(self):
        config.LLM_BASE_URL = "https://gw.example/v1"
        config.LLM_MODEL = "m-original"
        config.API_KEY = REAL_KEY
        self._put({"timeout": 45})
        self.assertEqual("https://gw.example/v1", config.LLM_BASE_URL)
        self.assertEqual("m-original", config.LLM_MODEL)
        self.assertEqual(REAL_KEY, config.API_KEY,
                         "缺失 api_key 时运行时被重置成 .env 默认")

    # ---------------- 既有语义不许被过度修改 ----------------
    def test_empty_base_url_still_restores_default(self):
        # 空串 = 恢复部署默认：这是 docstring 声明的契约，不能一起改掉
        r = self._put({"api_key": MASK, "base_url": "", "model": "",
                       "mode": "auto"})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertEqual("", self._setting("llm_base_url"))
        self.assertEqual(config._ENV_DEFAULT_BASE_URL, config.LLM_BASE_URL)

    # ---------------- ASR 同型缺陷 ----------------
    def test_asr_mask_passthrough_keeps_key(self):
        self.dbm.set_setting(self.conn, "asr_api_key", "asr-secret-1234")
        self.conn.commit()
        r = self.client.put("/api/settings", json={"asr": {
            "api_key": "••••1234", "api_url": "http://asr.local/v1",
            "model": "small"}})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertEqual("asr-secret-1234", self._setting("asr_api_key"),
                         "ASR 分支同型缺陷：掩码回传把已存 Key 删了")

    def test_asr_explicit_empty_clears_key(self):
        self.dbm.set_setting(self.conn, "asr_api_key", "asr-secret-1234")
        self.conn.commit()
        self.client.put("/api/settings", json={"asr": {
            "api_key": "", "api_url": "http://asr.local/v1", "model": "small"}})
        self.assertIsNone(self._setting("asr_api_key"))

    # ---------------- 与前端真实调用形状对齐 ----------------
    def test_full_block_roundtrip_like_frontend(self):
        """完全复刻设置页行为：GET 拿掩码 -> 原样回传 -> Key 必须还在。"""
        cur = self.client.get("/api/settings").get_json()["llm"]
        self.assertTrue(cur["api_key_set"])
        mask = cur["api_key"]
        r = self._put({"api_key": mask, "base_url": cur["base_url"],
                       "model": cur["model"], "mode": cur["mode"],
                       "timeout": 90, "fallback": cur["fallback"]})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertEqual(REAL_KEY, self._setting("llm_api_key"),
                         "设置页保存一次就把 Key 弄没了")
        self.assertTrue(self.client.get("/api/settings")
                        .get_json()["llm"]["api_key_set"])
        # settings 表里一律是 TEXT 存储，比较时别拿 int 去比
        self.assertEqual("90", self._setting("llm_timeout"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
