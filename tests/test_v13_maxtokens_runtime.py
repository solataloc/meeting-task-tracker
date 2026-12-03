# -*- coding: utf-8 -*-
"""V13：llm_max_tokens 必须是「运行时设置」——设置页可改，不必改文件重启。

背景（2026-09-17 实测）：
  LLM_MAX_TOKENS=4096 时，2930 字中文纪要抽取 2/2 失败
  （finish_reason=length，输出被截断成非 JSON）；8192 -> 1/2；16384 -> 2/2。
  它是「长会议 100% 失败」的独立根因，此前只能在 config.py / .env 里改，
  用户从设置页无从下手，健康页也只把它当只读展示。

本文件覆盖三类容易静默失败的点：
  1) 白名单加了键、但 SQL 占位符没跟着改 —— 会少读/报错，且不报在明面上
  2) 新分支连带改动无关字段（timeout / fallback / **Key**）—— V12c 的
     「保存设置把 Key 删掉」事故正是这类；新增分支必须重验这条
  3) 边界与脏输入：范围外、非整数、空串、字段缺失，各自语义不同
"""
import atexit
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config                                                    # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v13_"))
# 模块级建的临时目录必须自己清掉：unittest 不会替你删，而 run_all 每跑一次
# 就新建一个 —— 2026-09-18 清出 28 个残留（27 个测试用 tracker.db），
# 违反「验证脚本自身零残留」这条铁律。用 atexit 而不是 tearDownClass：
# 后者只覆盖正常路径，测试异常退出时不会执行，残骸照样留下。
atexit.register(lambda: shutil.rmtree(_TMP, ignore_errors=True))

REAL_KEY = "sk_tr_TESTONLY_0123456789abcdefghijklmnopqrstuvwxyz-MFoA"

_CFG_KEYS = ("DB_PATH", "MOCK_MODE", "API_KEY", "LLM_MODEL", "LLM_BASE_URL",
             "LLM_TIMEOUT", "LLM_MAX_TOKENS", "LLM_FALLBACK", "ASR_API_URL",
             "ASR_API_KEY", "ASR_MODEL")


class MaxTokensRuntimeTests(unittest.TestCase):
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
        # 关掉连接再删临时目录：Windows 下被占据的文件不允许删除，而 atexit
        # 里那条兜底清理执行时连接往往还没被 GC 回收 —— rmtree 抛 WinError 32、
        # 被 ignore_errors 吞掉，于是静默攒下 28 个残骸（2026-09-18 实测）。
        # 兜底那条留着，覆盖异常退出的路径。
        try:
            cls.conn.close()
        except Exception:
            pass
        shutil.rmtree(_TMP, ignore_errors=True)

    def setUp(self):
        self._rt = {k: getattr(config, k, None)
                    for k in ("API_KEY", "LLM_BASE_URL", "LLM_MODEL",
                              "LLM_TIMEOUT", "LLM_MAX_TOKENS", "LLM_FALLBACK",
                              "MOCK_MODE", "ASR_API_URL", "ASR_API_KEY",
                              "ASR_MODEL")}
        self.conn.execute("DELETE FROM settings WHERE key IN "
                          "('llm_api_key','llm_base_url','llm_model',"
                          "'llm_mode','llm_timeout','llm_max_tokens',"
                          "'llm_fallback')")
        self.conn.commit()
        self.dbm.set_setting(self.conn, "llm_api_key", REAL_KEY)
        self.dbm.set_setting(self.conn, "llm_base_url", "https://gw.example/v1")
        self.dbm.set_setting(self.conn, "llm_model", "m-original")
        self.dbm.set_setting(self.conn, "llm_timeout", "42")
        self.dbm.set_setting(self.conn, "llm_max_tokens", "16384")
        self.dbm.set_setting(self.conn, "llm_fallback", "1")
        self.conn.commit()

    def tearDown(self):
        for k, v in self._rt.items():
            setattr(config, k, v)

    # ------------------------------------------------------------------
    def _setting(self, key):
        r = self.conn.execute("SELECT value FROM settings WHERE key=?",
                              (key,)).fetchone()
        return r["value"] if r else None

    def _put(self, llm):
        return self.client.put("/api/settings", json={"llm": llm})

    # ---------------- 1) 白名单与 SQL 占位符必须同步 ----------------
    def test_key_registered_in_runtime_whitelist(self):
        self.assertIn("llm_max_tokens", self.webapp._RUNTIME_SETTING_KEYS,
                      "llm_max_tokens 不在白名单里 -> 重启后 DB 值读不回来")

    def test_placeholder_count_matches_key_count(self):
        """加键忘改占位符必须被抓到，且要抓在**真实实现**上。

        初版这条是自己拼 SQL 去查 —— 那只是自证算术，把实现改回写死的
        `(?,?,?,?,?,?,?,?,?)` 它照样绿（假绿）。改成驱动
        `_load_runtime_settings` 并检查**首尾两个键**的落地效果：
        占位符少了会直接 ProgrammingError；即使侥幸不报错，
        也必然有一端的键读不回来。
        """
        self.conn.execute("DELETE FROM settings")
        pairs = (("llm_api_key", "sk-marker"), ("llm_base_url", "https://u/v1"),
                 ("llm_model", "m-marker"), ("llm_mode", "auto"),
                 ("llm_timeout", "77"), ("llm_fallback", "0"),
                 ("llm_max_tokens", "8192"),
                 ("asr_api_url", ""), ("asr_api_key", "asr-marker"),
                 ("asr_model", "small-marker"))
        self.assertEqual(len(self.webapp._RUNTIME_SETTING_KEYS), len(pairs),
                         "白名单与用例覆盖面不一致，用例需同步更新")
        for k, v in pairs:
            self.conn.execute(
                "INSERT INTO settings(key,value) VALUES(?,?)", (k, v))
        self.conn.commit()

        config.LLM_MAX_TOKENS = 1          # 便于分辨「读到了」还是「保持原值」
        config.ASR_MODEL = "untouched"
        self.webapp._load_runtime_settings(self.conn)     # 占位符不匹配在此抛错
        self.assertEqual(8192, config.LLM_MAX_TOKENS,
                         "白名单末端的键没被读回 —— 占位符数量与键数不一致")
        self.assertEqual("small-marker", config.ASR_MODEL,
                         "白名单首端的键没被读回 —— 占位符数量与键数不一致")

    # ---------------- 2) 重启回放 ----------------
    def test_restart_replays_max_tokens_from_db(self):
        # 先把运行时的值破坏掉：否则「DB 里是 16384、文件默认也是 16384」
        # 会让断言变成同义反复 —— 回放整段被删掉时值看着也对
        # （变异验证 M2 实测到过这个假绿）。
        config.LLM_MAX_TOKENS = 1
        self.webapp._load_runtime_settings(self.conn)
        self.assertEqual(16384, config.LLM_MAX_TOKENS,
                         "重启后 DB 里的 max_tokens 没有被回放")

    def test_restart_replays_custom_value(self):
        self.dbm.set_setting(self.conn, "llm_max_tokens", "8192")
        self.conn.commit()
        config.LLM_MAX_TOKENS = 16384          # 模拟文件默认
        self.webapp._load_runtime_settings(self.conn)
        self.assertEqual(8192, config.LLM_MAX_TOKENS)

    def test_corrupt_db_value_does_not_crash_boot(self):
        """库里存了脏值不能让启动炸掉 —— 宁可退回默认。"""
        self.dbm.set_setting(self.conn, "llm_max_tokens", "not-a-number")
        self.conn.commit()
        before = config.LLM_MAX_TOKENS
        self.webapp._load_runtime_settings(self.conn)     # 不得抛异常
        self.assertEqual(before, config.LLM_MAX_TOKENS,
                         "脏值应视为「不变」，而不是把值改坏")

    # ---------------- 3) PUT 热更新 + 落库 ----------------
    def test_put_sets_runtime_and_persists(self):
        r = self._put({"max_tokens": 8192})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertEqual(8192, config.LLM_MAX_TOKENS, "运行时没有热更新")
        self.assertEqual("8192", self._setting("llm_max_tokens"), "没有落库")

    def test_put_only_max_tokens_leaves_everything_else_alone(self):
        """阴险用例：新增分支就在 Key 处理之后，绝不能连带改动别的字段。"""
        before = {k: getattr(config, k) for k in
                  ("API_KEY", "LLM_BASE_URL", "LLM_MODEL",
                   "LLM_TIMEOUT", "LLM_FALLBACK")}
        r = self._put({"max_tokens": 4096})
        self.assertEqual(200, r.status_code, r.get_json())
        for k, v in before.items():
            self.assertEqual(v, getattr(config, k),
                             "只改 max_tokens，%s 却被改动了" % k)
        self.assertEqual(REAL_KEY, self._setting("llm_api_key"),
                         "只改 max_tokens 却把 Key 弄丢了（V12c 同类事故）")
        self.assertEqual("42", self._setting("llm_timeout"))

    def test_repeated_put_never_loses_key(self):
        for mt in (8192, 4096, 16384, 32768):
            self.assertEqual(200, self._put({"max_tokens": mt}).status_code)
        self.assertEqual(REAL_KEY, self._setting("llm_api_key"),
                         "反复保存把 Key 磨没了")

    # ---------------- 4) 边界与脏输入 ----------------
    def test_accepts_exact_bounds(self):
        lo = getattr(config, "_LLM_MAX_TOKENS_MIN", 256)
        hi = getattr(config, "_LLM_MAX_TOKENS_MAX", 128000)
        self.assertEqual(200, self._put({"max_tokens": lo}).status_code)
        self.assertEqual(lo, config.LLM_MAX_TOKENS)
        self.assertEqual(200, self._put({"max_tokens": hi}).status_code)
        self.assertEqual(hi, config.LLM_MAX_TOKENS)

    def test_rejects_out_of_range(self):
        lo = getattr(config, "_LLM_MAX_TOKENS_MIN", 256)
        hi = getattr(config, "_LLM_MAX_TOKENS_MAX", 128000)
        for bad in (lo - 1, hi + 1, 0, -1, 10 ** 9):
            r = self._put({"max_tokens": bad})
            self.assertEqual(422, r.status_code,
                             "越界值 %s 未被拒绝" % bad)

    def test_rejects_non_integer(self):
        for bad in ("abc", "8k", [], {}):
            r = self._put({"max_tokens": bad})
            self.assertEqual(422, r.status_code,
                             "非整数 %r 未被拒绝" % (bad,))

    def test_empty_string_means_unchanged(self):
        self.assertEqual(200, self._put({"max_tokens": ""}).status_code)
        self.assertEqual(16384, config.LLM_MAX_TOKENS, "空串不应改动运行时")
        self.assertEqual("16384", self._setting("llm_max_tokens"),
                         "空串不应改动库")

    def test_missing_field_means_unchanged(self):
        self.assertEqual(200, self._put({"timeout": 60}).status_code)
        self.assertEqual(16384, config.LLM_MAX_TOKENS)
        self.assertEqual("16384", self._setting("llm_max_tokens"))

    def test_numeric_string_is_accepted(self):
        # 表单提交的是字符串，不能因此 422
        self.assertEqual(200, self._put({"max_tokens": "8192"}).status_code)
        self.assertEqual(8192, config.LLM_MAX_TOKENS)

    # ---------------- 5) GET 回显 ----------------
    def test_get_returns_max_tokens_and_safe_bound(self):
        d = self.client.get("/api/settings").get_json()["llm"]
        self.assertEqual(16384, d["max_tokens"])
        self.assertEqual(getattr(config, "LLM_MAX_TOKENS_SAFE", 16384),
                         d["max_tokens_safe"],
                         "GET 没给安全下限，前端无法对填得太小给告警")
        self.assertEqual(getattr(config, "_LLM_MAX_TOKENS_MIN", 256),
                         d["max_tokens_min"])
        self.assertEqual(getattr(config, "_LLM_MAX_TOKENS_MAX", 128000),
                         d["max_tokens_max"])

    def test_health_reports_actual_value_not_default(self):
        """健康页必须报**实际生效值**：它是长会议失败的沉默元凶。"""
        self._put({"max_tokens": 4096})
        h = self.client.get("/api/health").get_json()["llm"]
        self.assertEqual(4096, h["max_tokens"])
        self.assertEqual(getattr(config, "LLM_MAX_TOKENS_SAFE", 16384),
                         h["max_tokens_safe"],
                         "4096 低于安全下限，健康页必须能表达这一点")

    # ---------------- 6) config 层 clamp 与容错 ----------------
    def test_apply_clamps_out_of_range(self):
        config.apply_llm_resilience(max_tokens=1)
        self.assertEqual(getattr(config, "_LLM_MAX_TOKENS_MIN", 256),
                         config.LLM_MAX_TOKENS)
        config.apply_llm_resilience(max_tokens=10 ** 9)
        self.assertEqual(getattr(config, "_LLM_MAX_TOKENS_MAX", 128000),
                         config.LLM_MAX_TOKENS)

    def test_apply_none_keeps_value(self):
        config.LLM_MAX_TOKENS = 20480
        config.apply_llm_resilience(max_tokens=None)
        self.assertEqual(20480, config.LLM_MAX_TOKENS)
        config.apply_llm_resilience()
        self.assertEqual(20480, config.LLM_MAX_TOKENS)

    def test_apply_tolerates_string_and_garbage(self):
        config.apply_llm_resilience(max_tokens="8192")
        self.assertEqual(8192, config.LLM_MAX_TOKENS)
        config.apply_llm_resilience(max_tokens="abc")
        self.assertEqual(8192, config.LLM_MAX_TOKENS, "垃圾输入应视为不变")

    def test_apply_does_not_touch_mock_mode(self):
        """apply_llm_resilience 不得重算 MOCK_MODE。

        阴险点：曾顺手在里面加 _recompute_mock()，在 auto 模式下它会按
        API_KEY 重算 MOCK_MODE，把测试/调用方显式设置的 MOCK 翻掉。
        """
        config.MOCK_MODE = True
        config.apply_llm_resilience(max_tokens=8192, timeout=60, fallback=True)
        self.assertTrue(config.MOCK_MODE,
                        "apply_llm_resilience 擅自重算了 MOCK_MODE")


if __name__ == "__main__":
    unittest.main(verbosity=2)
