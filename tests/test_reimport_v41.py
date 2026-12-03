# -*- coding: utf-8 -*-
"""V4.1 回归：未完成导入可重导（自动替换 0 任务旧记录）+ 模型/API 设置。

背景（2026-09-10 用户报障）：导入未完成（抽取失败 / 确认中途放弃）时会议已
落库，再次导入被「同主题同时刻同内容」去重 409 卡死。修复语义：
- 只有「完整会议」（已有任务入库）才拦截 409；
- 未完成记录重导时自动删除替换，并留 audit（meeting/reimport_replaced）。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v41_"))
config.MOCK_MODE = True

import db as dbm  # noqa: E402
import app as webapp  # noqa: E402

RAW = "张三负责把登录接口改完，下周三前给到测试。李四跟进压测报告。"
TOPIC, HELD = "V41-重导验证会", "2026-09-03T10:00"


class ReimportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config.DB_PATH = _TMP / "tracker_test.db"
        # 前序用例可能把运行时切到真实模式（auto+key），重导测试必须确定性 MOCK
        config.MOCK_MODE = True
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    def _create(self, expect=200):
        resp = self.client.post("/api/meetings", json={
            "topic": TOPIC, "held_at": HELD, "raw_text": RAW,
            "participants": "张三,李四",
        })
        data = resp.get_json()
        self.assertEqual(resp.status_code, expect, data)
        return data

    def _meeting_count(self):
        return self.conn.execute(
            "SELECT COUNT(*) c FROM meetings WHERE topic=?", (TOPIC,)).fetchone()["c"]

    def test_01_incomplete_meeting_reimport_allowed(self):
        """抽取成功但从未确认（0 任务）-> 重导放行并替换旧记录。"""
        p1 = self._create()
        self.assertTrue(p1["ok"])
        mid1 = p1["meeting_id"]
        self.assertEqual(self._meeting_count(), 1)

        p2 = self._create()          # 同主题同时刻同内容再次导入
        self.assertTrue(p2["ok"])
        self.assertNotEqual(p2["meeting_id"], mid1)
        self.assertEqual(p2["replaced_meeting_id"], mid1)
        # 旧记录已删，库里只剩新记录
        self.assertEqual(self._meeting_count(), 1)
        gone = self.conn.execute(
            "SELECT COUNT(*) c FROM meetings WHERE id=?", (mid1,)).fetchone()["c"]
        self.assertEqual(gone, 0)
        # 替换动作留痕
        audit = self.conn.execute(
            "SELECT reason FROM audit_log WHERE meeting_id=? AND status='reimport_replaced'",
            (p2["meeting_id"],)).fetchone()
        self.assertIsNotNone(audit)

    def test_02_complete_meeting_still_blocked(self):
        """确认入库（有任务）后重导 -> 409 + duplicate_of + duplicate_complete。"""
        p = self._create()
        mid = p["meeting_id"]
        tasks = [{"title": t["title"], "owner_id": t["owner_id"],
                  "owner_text": t.get("owner_name") or t.get("owner") or "",
                  "deadline": t["deadline"] or "", "deadline_expr": t["deadline_expr"],
                  "priority": t["priority"], "action_type": t["action_type"],
                  "source_text": t["source_text"]} for t in p["tasks"]]
        r = self.client.post(f"/api/meetings/{mid}/confirm", json={
            "tasks": tasks,
            "extras": {"decisions": [], "risks": [], "pendings": []},
            "changes": {"added": 0, "edited": 0, "deleted": 0},
        })
        self.assertEqual(r.status_code, 201)

        dup = self._create(expect=409)
        self.assertEqual(dup["duplicate_of"], mid)
        self.assertTrue(dup.get("duplicate_complete"))
        self.assertEqual(self._meeting_count(), 1)


class LlmSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config.DB_PATH = _TMP / "tracker_settings.db"
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True
        cls._orig = (config.API_KEY, config.LLM_BASE_URL, config.LLM_MODEL,
                     config.MOCK_MODE, config.llm_mode())

    @classmethod
    def tearDownClass(cls):
        config.apply_llm_settings(api_key=cls._orig[0] or "",
                                  base_url=cls._orig[1], model=cls._orig[2],
                                  mode="auto")

    def test_01_put_and_get_masked(self):
        r = self.client.put("/api/settings", json={
            "llm": {"api_key": "sk-test-abcdef123456", "base_url": "",
                    "model": "deepseek-chat", "mode": "real"}})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(config.MOCK_MODE)          # real 模式强制真实
        self.assertEqual(config.API_KEY, "sk-test-abcdef123456")
        g = self.client.get("/api/settings").get_json()
        self.assertEqual(g["llm"]["api_key"], "••••3456")   # 只回掩码
        self.assertTrue(g["llm"]["api_key_set"])
        self.assertEqual(g["llm"]["mode"], "real")

        # 掩码回传 = 保留旧值
        r2 = self.client.put("/api/settings", json={
            "llm": {"api_key": "••••3456", "mode": "auto"}})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(config.API_KEY, "sk-test-abcdef123456")
        # auto + 有 key -> 真实模式
        self.assertFalse(config.MOCK_MODE)

    def test_02_test_llm_endpoint_mock(self):
        # 切回 mock 后 test_llm 应如实报告 MOCK 模式
        self.client.put("/api/settings", json={"llm": {"mode": "mock"}})
        r = self.client.post("/api/settings/test_llm")
        data = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["mock"])

    def test_03_invalid_mode_rejected(self):
        r = self.client.put("/api/settings", json={"llm": {"mode": "yolo"}})
        self.assertEqual(r.status_code, 422)

    def test_04_boot_load_runtime_settings(self):
        """_load_runtime_settings 能从 DB 恢复配置（重启生效路径）。"""
        self.client.put("/api/settings", json={
            "llm": {"api_key": "sk-boot-key-9876", "model": "test-model-x",
                    "mode": "real"}})
        # 模拟重启：重置运行时，再从 DB 加载
        webapp._load_runtime_settings(self.conn)
        self.assertEqual(config.API_KEY, "sk-boot-key-9876")
        self.assertEqual(config.LLM_MODEL, "test-model-x")
        self.assertFalse(config.MOCK_MODE)


class AdminRestartGuardTests(unittest.TestCase):
    """/admin/restart 只能用 token 打；本地直跑（无 WATCHER_B64）404。"""

    @classmethod
    def setUpClass(cls):
        config.DB_PATH = _TMP / "tracker_restart.db"
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    def test_01_no_watcher_env_404(self):
        old = os.environ.pop("WATCHER_B64", None)
        try:
            r = self.client.post("/admin/restart")
            self.assertEqual(r.status_code, 404)
        finally:
            if old is not None:
                os.environ["WATCHER_B64"] = old

    def test_02_wrong_token_403(self):
        os.environ["WATCHER_B64"] = "Zm9v"
        os.environ["MTT_ADMIN_TOKEN"] = "right-token"
        try:
            r = self.client.post("/admin/restart", headers={"X-MTT-Token": "wrong"})
            self.assertEqual(r.status_code, 403)
        finally:
            os.environ.pop("WATCHER_B64", None)
            os.environ.pop("MTT_ADMIN_TOKEN", None)


if __name__ == "__main__":
    unittest.main()
