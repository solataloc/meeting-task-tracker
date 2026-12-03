# -*- coding: utf-8 -*-
"""V15：交付文案去机器话 + 折叠态告警可见。

问题（2026-09-28 实测）：
  1. /api/notifications 把 reminder_logs 的原始枚举（inbox / ok / overdue）
     原样吐给前端，app.js 两处时间线直接渲染。库里 41 条记录全是
     inbox+ok，界面上就重复了 41 遍「inbox · ok」。
  2. .nav-badge 折叠态 opacity:0 —— 而折叠态正是页面默认状态，
     「工作台有 3 条逾期」这个告警在默认视角里根本不存在。

本文件把两件事钉死：
  A. 标签必须由 core.notify 单一持有，经 API 下发；前端只消费。
     未知取值原样回退，绝不猜（猜错比不认识更糟）。
  B. 折叠态角标必须可见、有空值守卫、语义色区分告警与普通计数。

注意：A 组同时断言「原始枚举字段仍保留」—— 这是防止下游被顺手打断。
"""
import io
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config                                                    # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v15_"))

_CFG_KEYS = ("DB_PATH", "MOCK_MODE", "API_KEY", "LLM_MODEL", "LLM_BASE_URL",
             "LLM_TIMEOUT", "LLM_MAX_TOKENS", "LLM_FALLBACK", "ASR_API_URL",
             "ASR_API_KEY", "ASR_MODEL")

CSS_PATH = Path(ROOT) / "web" / "static" / "style.css"
JS_PATH = Path(ROOT) / "web" / "static" / "app.js"

# 旧实现里把原始枚举直接印到界面上的两处特征串（去机器话后必须消失）
MACHINE_JS = (
    "escapeHtml(n.channel || '')",
    "escapeHtml(n.result || '')",
    "escapeHtml(n.remind_type || '')",
)


def _read_flat(path):
    """读文本并归一化换行。本仓库文件多为 CRLF，写死 \\n 的断言会假绿/假红。"""
    with io.open(path, encoding="utf-8") as fh:      # 必须带 with：
        return fh.read().replace("\r\n", "\n")       # 裸 io.open 会留 ResourceWarning


class DeliveryLanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cfg_saved = {k: getattr(config, k, None) for k in _CFG_KEYS}
        config.DB_PATH = _TMP / "tracker.db"
        config.MOCK_MODE = False

        import db as dbm
        import app as webapp
        from core import notify
        cls.dbm, cls.webapp, cls.notify = dbm, webapp, notify
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True
        # 烧掉一次性的惰性 init_db()（内部会跑 _seed_users），
        # 否则第一次请求会把种子成员灌回来，污染 setUp 的清空结果。
        cls.client.get("/api/health")

    @classmethod
    def tearDownClass(cls):
        for k, v in cls._cfg_saved.items():
            setattr(config, k, v)
        try:
            cls.conn.close()
        except Exception as e:
            print("V15 tearDownClass: close failed -> %r" % e)

    def setUp(self):
        self.conn.execute("DELETE FROM reminder_logs")
        self.conn.commit()

    def _log(self, channel="inbox", result="ok", remind_type="overdue",
             title="[已逾期] 张三：1 个任务待处理"):
        self.conn.execute(
            "INSERT INTO reminder_logs(task_id, channel, remind_type, to_user,"
            " title, payload, result, reason, dedup_key)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (None, channel, remind_type, "张三", title, "{}", result, "",
             "t:%s" % channel))
        self.conn.commit()

    def _items(self, limit=20):
        r = self.client.get("/api/notifications?limit=%d" % limit)
        self.assertEqual(200, r.status_code)
        return (r.get_json() or {}).get("items") or []

    # ======================= A. 标签由后端单一持有 =======================
    def test_inbox_is_rendered_as_chinese(self):
        """inbox 必须以中文出现 —— 这才是让用户不用读日志的那一步。"""
        self._log(channel="inbox")
        it = self._items()[0]
        self.assertEqual("站内提醒", it["channel_label"])
        self.assertNotEqual("inbox", it["channel_label"])

    def test_ok_is_rendered_as_chinese(self):
        self._log(result="ok")
        self.assertEqual("已送达", self._items()[0]["result_label"])

    def test_fail_is_rendered_as_chinese(self):
        """失败态同样要中文：fail 是用户唯一必须看懂的那个值。"""
        self._log(result="fail")
        self.assertEqual("发送失败", self._items()[0]["result_label"])

    def test_remind_type_is_rendered_as_chinese(self):
        self._log(remind_type="overdue")
        self.assertEqual("已逾期", self._items()[0]["remind_label"])

    def test_all_known_channels_have_labels(self):
        """通道枚举新增时这里会亮 —— 防止新通道又裸奔到界面上。"""
        for raw in ("inbox", "wecom_webhook", "wecom_app", "email"):
            with self.subTest(channel=raw):
                self._log(channel=raw)
                it = self._items()[0]
                self.assertEqual(self.notify.CHANNEL_LABELS[raw],
                                 it["channel_label"])
                self.conn.execute("DELETE FROM reminder_logs")
                self.conn.commit()

    def test_raw_enum_fields_are_kept(self):
        """原始枚举必须保留：下游（导出、审计、旧客户端）还在用。"""
        self._log(channel="inbox", result="ok", remind_type="overdue")
        it = self._items()[0]
        self.assertEqual("inbox", it["channel"])
        self.assertEqual("ok", it["result"])
        self.assertEqual("overdue", it["remind_type"])

    def test_unknown_value_falls_back_to_raw_not_guessed(self):
        """不认识的取值原样返回。猜一个中文比显示英文串更危险。"""
        self._log(channel="sms_gateway_v9", result="weird_state",
                  remind_type="custom_kind")
        it = self._items()[0]
        self.assertEqual("sms_gateway_v9", it["channel_label"])
        self.assertEqual("weird_state", it["result_label"])
        self.assertEqual("custom_kind", it["remind_label"])

    def test_describe_handles_empty_input(self):
        d = self.notify.describe("", "", "")
        self.assertEqual({"channel": "", "result": "", "remind": ""}, d)

    def test_labels_are_not_duplicated_in_app_py(self):
        """单一来源守卫：app.py 不得自带一份通道名字典。

        本项目吃过「同一逻辑写两份、得出相反结论」的亏
        （见 mtt_service.py 顶部注释）。一旦 app.py 里出现
        "站内提醒" 这种字面量，就说明有人又抄了一份。
        """
        src = _read_flat(Path(ROOT) / "app.py")
        for label in self.notify.CHANNEL_LABELS.values():
            self.assertNotIn('"%s"' % label, src,
                             "app.py 自带了通道名「%s」——标签应只由 core/notify.py 持有"
                             % label)

    def test_empty_log_returns_empty_items(self):
        self.assertEqual([], self._items())

    # ======================= B. 前端不再吐枚举 =======================
    def test_frontend_has_no_raw_enum_rendering(self):
        src = _read_flat(JS_PATH)
        for frag in MACHINE_JS:
            self.assertNotIn(frag, src,
                             "app.js 仍在裸吐枚举：%s" % frag)

    def test_frontend_consumes_backend_labels(self):
        src = _read_flat(JS_PATH)
        self.assertGreaterEqual(src.count("n.channel_label || n.channel"), 2,
                                "工作台与提醒中心两处都应改用后端标签")

    def test_success_result_is_not_repeated_per_row(self):
        """「已送达」不该逐行重复 —— 那是噪声；只有失败才需要逐行喊。"""
        src = _read_flat(JS_PATH)
        self.assertGreaterEqual(src.count("n.result !== 'ok'"), 2,
                                "两处时间线都要按「非 ok 才显示结果」渲染")

    def test_dialog_does_not_repeat_remind_label(self):
        """标题已带 [类型] 时，标签不得再写一遍类型。

        这是 V15 改中文时自己引入的冗余（截图实测发现），不是既有问题。
        没有 >=1 的守卫会让它悄悄回来 —— 所以必须钉住。
        """
        src = _read_flat(JS_PATH)
        self.assertIn("const redundant =", src,
                      "提醒中心缺少「类型前缀去重」守卫，[已逾期] 会被说两遍")

    # ======================= C. 折叠态告警可见 =======================
    def test_badge_block_is_present(self):
        self.assertIn(".nav-badge {", _read_flat(CSS_PATH))

    def test_collapsed_badge_is_not_hidden(self):
        """折叠态默认不能是 opacity:0 —— 那等于默认视角里没有告警。

        这里断言的是不变量（可见 / 浮层定位 / 尺寸不喧宾夺主），不是具体像素：
        折叠态角标做过两轮收紧（16px -> 14px），钉死 px 会让每次微调都变红。
        """
        block = self._css_block(".nav-badge {")
        self.assertNotIn("opacity: 0", block,
                         "折叠态角标被隐藏：默认视角看不到逾期数")
        self.assertIn("position: absolute", block)
        m = re.search(r"min-width:\s*(\d+)px", block)
        self.assertIsNotNone(m, "角标缺少 min-width，尺寸不可控")
        self.assertLessEqual(int(m.group(1)), 16,
                             "角标做过 16px：在 40px 宽、22px 图标的导航项里会盖住图标")

    def test_badge_has_empty_guard(self):
        """计数为 0 时不占位（JS 写空串）。

        必须 display:none 而不是只压透明度：折叠态角标是绝对定位，看不见
        也无妨；但展开态它是行内元素，只设 opacity:0 会在行尾留一段空白。
        """
        flat = _read_flat(CSS_PATH)
        i = flat.find(".nav-badge:empty")
        self.assertNotEqual(-1, i, "缺少空值守卫规则")
        rule = flat[i:i + 90]
        self.assertIn("display: none", rule, "空角标仍会占位：%s" % rule)

    def test_workbench_badge_uses_danger_semantics(self):
        """告警用危险色，普通总数保持中性 —— 全是红色就等于没有重点。"""
        flat = _read_flat(CSS_PATH)
        self.assertIn("#nav-badge-workbench { background: var(--danger); }", flat)
        self.assertNotIn("#nav-badge-tasks { background: var(--danger); }", flat,
                         "任务总数是中性计数，不该用危险色")

    def test_badge_absolute_position_is_scoped_to_collapsed(self):
        """展开态必须回到内联，否则角标会飘在行尾之外。"""
        flat = _read_flat(CSS_PATH)
        idx = flat.find(".sidebar:hover .nav-badge")
        self.assertNotEqual(-1, idx, "缺少展开态复位规则")
        self.assertIn("position: static", flat[idx:idx + 400])

    # ---------------------------------------------------------------- helpers
    def _css_block(self, selector):
        flat = _read_flat(CSS_PATH)
        i = flat.find(selector)
        self.assertNotEqual(-1, i, "找不到选择器 %s" % selector)
        j = flat.find("\n}", i)
        return flat[i:j]


if __name__ == "__main__":
    unittest.main(verbosity=2)
