# -*- coding: utf-8 -*-
"""V19：本地规则拆分（force_rules）契约。

背景
----
用户要一个「不依赖大模型、不依赖企微」的会议拆分能力，且要有可见产出。
实现：`POST /api/meetings` 支持 `force_rules=true`；抽取器 `run_extraction`
在该标志下**完全不碰模型**，直接调 `core.llm_client.mock_extract`
（确定性规则引擎），输出结构与真模型一致，继续走同一套
validator / time_parser / person_matcher 后处理管线。

为什么不能只断言 mode
---------------------
`config.MOCK_MODE=true`（回归测试的默认态）时，非 force_rules 路径的
`extract_json` 也返回 `mode="mock" / model="mock-rules"`，与 force_rules
分支**逐字相同**。于是「mode == mock」这条断言在两条路径上都成立 ——
它证明不了「真的跳过了模型」，是典型的**假绿**。

所以这里把 `llm_client.chat_json`（唯一的网络出海口）换成探针：
- force_rules=True  -> chat_json 一次都不许被调用；
- force_rules=False -> chat_json 必须被调用（反证探针有效，否则第一条
  断言在任何实现下都会通过，包括把 force_rules 写成空操作的那种）。

第二条是「反证用例」：少了它，第一条就是摆设。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import config  # noqa: E402

config.MOCK_MODE = True

import db as dbm          # noqa: E402
import app as webapp      # noqa: E402
from core import llm_client  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v19_"))

# 进程内共享的 config 快照键：断言里会临时翻 MOCK_MODE，必须原样还原，
# 否则会污染按字母序排在后面的模块（失败形态看起来像「别的模块有 bug」）。
_CFG_KEYS = ("DB_PATH", "MOCK_MODE", "API_KEY", "LLM_MODEL", "LLM_BASE_URL",
             "LLM_TIMEOUT", "LLM_CONNECT_TIMEOUT", "LLM_MAX_RETRIES",
             "LLM_FALLBACK")

# 一段真实形态的会议纪要：说话人前缀 + 第一人称认领 + 悬空任务（无负责人）
_MEETING = """9月28日周会
张三：登录接口改造这个事我来负责，下周三之前完成。
李四：支付模块的单元测试我接，本周五前给结果。
主持人：另外安全扫描的报告要在这周内提交，谁来做？
赵敏：需求文档我明天出。"""


class _Base(unittest.TestCase):
    """统一建库/客户端，并在每个用例前后还原全局状态与探针。"""

    @classmethod
    def setUpClass(cls):
        cls._cfg_saved_cls = {k: getattr(config, k, None) for k in _CFG_KEYS}
        config.DB_PATH = _TMP / "tracker.db"
        cls.conn = dbm.init_db()
        cls.addClassCleanup(cls.conn.close)
        webapp.app.config["TESTING"] = True
        cls.client = webapp.app.test_client()

    @classmethod
    def tearDownClass(cls):
        for k, v in cls._cfg_saved_cls.items():
            setattr(config, k, v)

    def setUp(self):
        self._cfg = {k: getattr(config, k, None) for k in _CFG_KEYS}
        self._chat_saved = llm_client.chat_json

    def tearDown(self):
        llm_client.chat_json = self._chat_saved
        for k, v in self._cfg.items():
            setattr(config, k, v)

    def _install_spy(self):
        """把模型出海口换成探针：一旦被调用就留痕并抛错（模拟上游不可用）。"""
        calls = []

        def _boom(*a, **kw):
            calls.append(1)
            raise llm_client.ExtractionError(
                "spy_blocked", "模型出海口被测试探针顶掉（不应被调用）")

        llm_client.chat_json = _boom
        return calls

    def _post(self, topic, force_rules=False, text=_MEETING):
        body = {"topic": topic, "held_at": "2026-09-28T10:00",
                "participants": "张三,李四,赵敏", "raw_text": text}
        if force_rules:
            body["force_rules"] = True
        r = self.client.post("/api/meetings", json=body)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True)[:500])
        return r.get_json()


class ForceRulesSkipsModelTests(_Base):
    """force_rules 的核心承诺：这条路**不碰模型**。"""

    def test_force_rules_never_touches_model(self):
        calls = self._install_spy()
        config.MOCK_MODE = False          # 关掉 MOCK，非 force 路径就会真打网络
        data = self._post("V19-跳过模型", force_rules=True)
        self.assertEqual(calls, [],
                         "force_rules=True 仍然调用了 chat_json，说明没跳过模型")
        self.assertEqual(data["mode"], "mock")
        self.assertEqual(data["model"], "mock-rules")
        self.assertTrue(data.get("tasks"), f"规则路径没产出任务: {data}")

    def test_without_force_rules_model_is_attempted(self):
        """反证用例：同一探针下，不带 force_rules 必须打到模型。

        没有这条，上一条在任何实现下都会通过 —— 包括把 force_rules
        写成完全空操作。这里探针抛错后应落到 local_fallback 降级。
        """
        calls = self._install_spy()
        config.MOCK_MODE = False
        data = self._post("V19-未跳过模型", force_rules=False)
        self.assertEqual(len(calls), 1,
                         "不带 force_rules 却没调用 chat_json，探针未生效（上一条是假绿）")
        self.assertEqual(data["mode"], "local_fallback",
                         f"降级模式不对: mode={data.get('mode')!r}")


class RulesAttributionTests(_Base):
    """规则路径的负责人归属与「待确认」标注。"""

    def test_owner_found_by_rules_marked_rule(self):
        data = self._post("V19-归属", force_rules=True)
        hit = [t for t in data["tasks"]
               if "登录接口改造" in (t["title"] or "") + (t["source_text"] or "")]
        self.assertTrue(hit, f"没抽到「登录接口改造」: {data['tasks']}")
        t = hit[0]
        self.assertEqual(t["owner"], "张三", f"第一人称归属错: {t['owner']!r}")
        self.assertEqual(t["owner_match_status"], "已匹配")
        self.assertEqual(t["extraction_source"], "rule",
                         "规则路径下被找到的人应标 rule 来源")
        self.assertEqual(t["owner_confirmed"], 1)

    def test_no_owner_task_kept_as_pending(self):
        """「说话人：悬空任务」必须**抽出**，只是负责人待人工确认。

        改动前：这类没有明确负责人的任务被整条静默丢弃 —— 用户实测的高频
        形态（「另外 X 要提交，谁来做？」）直接消失。现在要求抽出、负责人
        留空、状态待确认，绝不静默吞掉。
        """
        data = self._post("V19-悬空任务", force_rules=True)
        hit = [t for t in data["tasks"]
               if "安全扫描" in (t["title"] or "") + (t["source_text"] or "")]
        self.assertTrue(hit, f"悬空任务被丢弃了，本应抽出待确认: {data['tasks']}")
        t = hit[0]
        self.assertFalse(t["owner"], f"无主任务不该有负责人: {t['owner']!r}")
        self.assertEqual(t["owner_match_status"], "待确认")
        self.assertEqual(t["extraction_source"], "none")
        self.assertEqual(t["owner_confirmed"], 0)
        self.assertTrue(t["amber"], "待确认任务必须标黄，提醒人工处理")

    def test_no_owner_task_does_not_capture_speaker_as_owner(self):
        """无主任务的负责人不能错填成说话人（否则「待确认」形同虚设）。"""
        data = self._post("V19-无主不误填", force_rules=True)
        for t in data["tasks"]:
            if "安全扫描" in (t["title"] or "") + (t["source_text"] or ""):
                self.assertNotEqual(t["owner"], "主持人")
                self.assertNotEqual(t["owner_name"], "主持人")


class RulesParityTests(_Base):
    """规则路径与既有 MOCK 降级路径必须**同源**，不能各写一套规则。"""

    def _tasks_sig(self, data):
        return [(t["title"], t["owner"], t["deadline_expr"], t["action_type"])
                for t in data["tasks"]]

    def test_force_rules_matches_default_mock_path(self):
        a = self._post("V19-同源-A", force_rules=True)
        b = self._post("V19-同源-B", force_rules=False)   # MOCK_MODE=True -> 同走规则
        self.assertEqual(self._tasks_sig(a), self._tasks_sig(b),
                         "force_rules 与默认 MOCK 路径产出不一致：规则被复制成了两份")


if __name__ == "__main__":
    unittest.main(verbosity=2)
