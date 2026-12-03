# -*- coding: utf-8 -*-
"""V8 回归：转写文本简繁归一 + 模型可用性可观测（2026-09-14）。

背景（两个都是实机发现的功能缺陷，不是显示问题）
-----------------------------------------------
1) 繁体输出：faster-whisper 对普通话音频默认输出繁体（实测 small 模型
   100% 繁体）。不归一的话，转写文本里的「張偉」匹配不上通讯录里的
   「张伟」，抽取出的任务负责人会全部落空。
2) 模型可用性静默失败：Windows 上 HF 缓存建软链接失败会留下 0 字节
   model.bin，模块 import 照样成功，健康检查报「引擎可用」，
   用户直到上传音频才看到报错。

本文件锁定修复，防止回归。
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _model_files_are_readable():
    """Probe the exact shape these tests use: a nested HF cache layout written
    into a temp dir, then read back.

    A single flat file is not a sufficient probe. Endpoint-security software
    (some corporate DLP layers) lets a just-written file be read back in some
    paths and blocks it in others, so this reproduces the real directory nesting
    instead of guessing.
    """
    import tempfile as _tf
    try:
        with _tf.TemporaryDirectory() as td:
            nested = Path(td) / "hub" / "models--org--name" / "snapshots" / "abc"
            nested.mkdir(parents=True)
            probe = nested / "config.json"
            probe.write_text("{}", encoding="utf-8")
            return json.loads(probe.read_text(encoding="utf-8")) == {}
    except (OSError, ValueError, PermissionError):
        return False


_TEMP_OK = _model_files_are_readable()
requires_usable_tempdir = unittest.skipUnless(
    _TEMP_OK,
    "temp-dir model files are not readable in this environment (endpoint "
    "security layer); model-corruption detection cannot be exercised here",
)

import config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_asr_"))
config.MOCK_MODE = True
config.DB_PATH = _TMP / "asr_v8.db"

import app as webapp  # noqa: E402
from core import asr  # noqa: E402


class SimplifiedTextTests(unittest.TestCase):
    """繁体 -> 简体归一：这是让「張偉」匹配上「张伟」的关键一步。"""

    def test_traditional_to_simplified(self):
        got = asr.to_simplified("新品發布會籌備會議現在開始。張偉負責主視覺設計稿。")
        self.assertEqual(got, "新品发布会筹备会议现在开始。张伟负责主视觉设计稿。")

    def test_names_converted_for_matching(self):
        """核心诉求：繁体人名必须能对上简体通讯录。"""
        got = asr.to_simplified("林悅跟進場地報價，鄭凱對接直播服務商。")
        self.assertIn("林悦", got)
        self.assertIn("郑凯", got)
        self.assertNotIn("悅", got)
        self.assertNotIn("鄭", got)

    def test_simplified_text_untouched(self):
        src = "已经是简体中文，不需要转换。"
        self.assertEqual(asr.to_simplified(src), src)

    def test_variant_punctuation_normalised(self):
        """whisper 会吐 U+FE50 这类竖排小逗号，必须归一成中文逗号。"""
        got = asr.to_simplified("第一件事" + chr(0xFE50) + "张伟负责设计稿")
        self.assertEqual(got, "第一件事，张伟负责设计稿")
        self.assertNotIn(chr(0xFE50), got)

    def test_empty_and_none_safe(self):
        self.assertEqual(asr.to_simplified(""), "")
        self.assertIsNone(asr.to_simplified(None))

    def test_prompt_constant_present(self):
        self.assertTrue(asr._ZH_PROMPT)
        self.assertIn("简体", asr._ZH_PROMPT)


class EnginePromptContractTests(unittest.TestCase):
    """契约：三个本地引擎都必须带上 initial_prompt。

    faster-whisper / openai-whisper 是默认与备选路径，whisper CLI 是兜底，
    任一漏掉都会让用户拿到繁体文本。源码级断言，防止改回去。
    """

    def _src(self) -> str:
        return (Path(ROOT) / "core" / "asr.py").read_text(encoding="utf-8")

    def test_all_local_engines_pass_prompt(self):
        src = self._src()
        self.assertIn("initial_prompt=_ZH_PROMPT", src)      # py 系引擎
        self.assertIn('"--initial_prompt", _ZH_PROMPT', src)  # CLI 引擎

    def test_run_job_normalises_at_exit(self):
        """统一出口归一：新增引擎时也不会漏。"""
        src = self._src()
        self.assertIn("text=to_simplified(text or \"\")", src)


class ModelStatusTests(unittest.TestCase):
    """模型可用性校验：损坏必须被发现，而不是报「可用」。"""

    def test_status_shape(self):
        st = asr.model_status()
        for k in ("engine", "ready", "reason", "guide"):
            self.assertIn(k, st)
        self.assertIsInstance(st["ready"], bool)

    @requires_usable_tempdir
    def test_corrupted_model_detected(self):
        """模拟 Windows 软链接失败：model.bin 是 0 字节 -> 必须判为不可用。"""
        with tempfile.TemporaryDirectory() as td:
            snap = (Path(td) / "hub" / "models--Systran--faster-whisper-small"
                    / "snapshots" / "deadbeef")
            snap.mkdir(parents=True)
            for name in ("config.json", "tokenizer.json", "vocabulary.txt"):
                (snap / name).write_text("{}", encoding="utf-8")
            (snap / "model.bin").write_bytes(b"")     # 0 字节，正是故障特征
            old = os.environ.get("HF_HOME")
            os.environ["HF_HOME"] = td
            try:
                st = asr.model_status()
            finally:
                if old is None:
                    os.environ.pop("HF_HOME", None)
                else:
                    os.environ["HF_HOME"] = old
            self.assertFalse(st["ready"], f"0 字节 model.bin 必须判为不可用: {st}")
            self.assertEqual(st["reason"], "asr_model_corrupted")
            self.assertIn("model.bin", st["guide"])

    @requires_usable_tempdir
    def test_missing_model_detected(self):
        """模型目录整体不存在 -> 未下载，而非可用。"""
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("HF_HOME")
            os.environ["HF_HOME"] = td
            try:
                st = asr.model_status()
            finally:
                if old is None:
                    os.environ.pop("HF_HOME", None)
                else:
                    os.environ["HF_HOME"] = old
            self.assertFalse(st["ready"])
            self.assertEqual(st["reason"], "asr_model_not_downloaded")


class HealthEndpointTests(unittest.TestCase):
    """健康检查必须如实暴露模型状态（静默失败可观测）。"""

    @classmethod
    def setUpClass(cls):
        cls.conn = webapp.dbm.init_db()
        cls.addClassCleanup(cls.conn.close)
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    def test_health_exposes_asr_ready(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        asr_info = body.get("asr") or {}
        self.assertIn("ready", asr_info,
                      f"health.asr 必须带 ready 字段，实际 {list(asr_info)}")
        self.assertIn("engine", asr_info)
        self.assertIn("engines", asr_info)
        self.assertIsInstance(asr_info["ready"], bool)

    def test_health_ready_when_model_intact(self):
        """本机模型已修复，health 应报 ready=True（否则说明校验过严）。"""
        asr_info = self.client.get("/api/health").get_json().get("asr") or {}
        if asr_info.get("engine") == "faster-whisper":
            self.assertTrue(asr_info.get("ready"),
                            f"模型完好却报不可用: {asr_info}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
