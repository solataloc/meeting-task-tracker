# -*- coding: utf-8 -*-
"""V14：绑定完整性 —— 重复绑定必须在写入这一层被拦住。

事故背景（2026-09-28 实测）：
  用户表 9 人里只有 2 人有 wecom_userid；赵敏与李娜的 mobile 都是 13800000000。
  旧代码对 mobile 只校验 `isdigit()`，对 wecom_userid 完全不校验、无唯一性。
  外部通道一旦配好，"同一手机号绑两个人"不会报任何错 ——
  它只会在**错误的人**那里出现提醒，日志里干干净净。这是错误落在收件端的静默失败。

本文件把四类语义钉死：
  重复绑定  -> 409，且错误消息必须**指认占用者**（否则用户无从修）
  格式非法  -> 422（位数 / 号段 / 全同数字 / 字符集 / 超长）
  清空      -> 允许（显式置 NULL，不是"保留"）
  保存自身原值 -> 不算冲突（`id<>uid` 必须真的生效）

另钉住 GET /api/users/bindings 的语义：三通道各缺谁、谁重复绑定，且**只读**。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config                                                    # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v14_"))

_CFG_KEYS = ("DB_PATH", "MOCK_MODE", "API_KEY", "LLM_MODEL", "LLM_BASE_URL",
             "LLM_TIMEOUT", "LLM_MAX_TOKENS", "LLM_FALLBACK", "ASR_API_URL",
             "ASR_API_KEY", "ASR_MODEL")


class BindingIntegrityTests(unittest.TestCase):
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
        # 先烧掉一次性的惰性 init_db()：它内部会跑 _seed_users()。
        # 若把这第一次请求留到用例里，setUp 清空过的用户表会被灌回 8 个种子成员，
        # 第一个用例看到 9 人、其余看到 3 人 —— 通过与否取决于执行顺序（本项目的假绿形态）。
        cls.client.get("/api/health")

    @classmethod
    def tearDownClass(cls):
        for k, v in cls._cfg_saved.items():
            setattr(config, k, v)
        # 句柄要先关：Windows 下未关闭的 sqlite 连接会占住文件，
        # 既留 ResourceWarning，也会让后续清理报 WinError 32（本项目已踩过一次）。
        try:
            cls.conn.close()
        except Exception as e:
            print("V14 tearDownClass: close failed -> %r" % e)

    # ------------------------------------------------------------------
    def setUp(self):
        self.conn.execute("DELETE FROM user_aliases")
        self.conn.execute("DELETE FROM users")
        self.conn.commit()
        self.uid = {}
        seed = [("张三", "zhangsan", "13800000001", "z@example.com"),
                ("李四", "lisi", "13800000002", ""),
                ("王五", None, None, None)]
        for name, wu, mob, email in seed:
            cur = self.conn.execute(
                "INSERT INTO users(name, department, position, wecom_userid, mobile, email) "
                "VALUES(?,?,?,?,?,?)",
                (name, "研发部", "工程师", wu, mob, email or None))
            self.uid[name] = cur.lastrowid
        self.conn.commit()

    def _put(self, name, body):
        return self.client.put("/api/users/%d" % self.uid[name], json=body)

    def _db(self, name, col):
        r = self.conn.execute("SELECT %s v FROM users WHERE id=?" % col,
                              (self.uid[name],)).fetchone()
        return r["v"] if r else "<missing>"

    def _err(self, resp):
        return (resp.get_json() or {}).get("error", "")

    # ============================ 手机号 ============================
    def test_mobile_duplicate_rejected_and_names_the_holder(self):
        """重复手机号必须 409，且消息里要出现占用者姓名 —— 不指认就等于没拦。"""
        r = self._put("王五", {"mobile": "13800000002"})
        self.assertEqual(409, r.status_code, r.get_json())
        self.assertIn("李四", self._err(r),
                      "409 却没有指认占用者，用户无从修复")
        self.assertIsNone(self._db("王五", "mobile"), "被拒的写入竟然落库了")

    def test_mobile_wrong_length_rejected(self):
        for bad in ("1380000000", "138000000012"):
            r = self._put("王五", {"mobile": bad})
            self.assertEqual(422, r.status_code, "%s 应被拒: %s" % (bad, r.get_json()))

    def test_mobile_must_start_with_1(self):
        r = self._put("王五", {"mobile": "23800000001"})
        self.assertEqual(422, r.status_code, r.get_json())

    def test_mobile_placeholder_all_same_digit_rejected(self):
        r = self._put("王五", {"mobile": "11111111111"})
        self.assertEqual(422, r.status_code, r.get_json())

    def test_mobile_non_digit_rejected(self):
        r = self._put("王五", {"mobile": "1380000000a"})
        self.assertEqual(422, r.status_code, r.get_json())

    def test_mobile_can_be_cleared(self):
        r = self._put("张三", {"mobile": ""})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertIsNone(self._db("张三", "mobile"), "清空应写 NULL，而不是保留旧值")

    def test_mobile_valid_update_lands(self):
        r = self._put("王五", {"mobile": "13900000009"})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertEqual("13900000009", self._db("王五", "mobile"))

    def test_mobile_saving_own_value_is_not_a_clash(self):
        """`id<>?` 若失效，用户连自己原来的号码都存不回去。"""
        r = self._put("张三", {"mobile": "13800000001"})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertEqual("13800000001", self._db("张三", "mobile"))

    # ========================= 企微 UserId =========================
    def test_wecom_duplicate_rejected_and_names_the_holder(self):
        r = self._put("王五", {"wecom_userid": "zhangsan"})
        self.assertEqual(409, r.status_code, r.get_json())
        self.assertIn("张三", self._err(r))
        self.assertIsNone(self._db("王五", "wecom_userid"))

    def test_wecom_invalid_charset_rejected(self):
        for bad in ("zhang san", "zhang@san", "\u5f20\u4e09", "a/b"):
            r = self._put("王五", {"wecom_userid": bad})
            self.assertEqual(422, r.status_code, "%r 应被拒: %s" % (bad, r.get_json()))

    def test_wecom_too_long_rejected(self):
        r = self._put("王五", {"wecom_userid": "a" * 65})
        self.assertEqual(422, r.status_code, r.get_json())

    def test_wecom_allowed_charset_accepted(self):
        r = self._put("王五", {"wecom_userid": "wang_wu.5-x"})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertEqual("wang_wu.5-x", self._db("王五", "wecom_userid"))

    def test_wecom_can_be_cleared(self):
        r = self._put("张三", {"wecom_userid": ""})
        self.assertEqual(200, r.status_code, r.get_json())
        self.assertIsNone(self._db("张三", "wecom_userid"))

    # ====================== 体检端点 /bindings ======================
    def _bindings(self):
        r = self.client.get("/api/users/bindings")
        self.assertEqual(200, r.status_code, r.get_json())
        return r.get_json()

    def test_bindings_reports_missing_per_channel(self):
        d = self._bindings()
        self.assertEqual(3, d["total"])
        wu = d["channels"]["wecom_userid"]
        self.assertEqual(2, wu["bound"], "企微已绑定数不对：%s" % wu)
        self.assertEqual(["王五"], [m["name"] for m in wu["missing"]])
        mob = d["channels"]["mobile"]
        self.assertEqual(["王五"], [m["name"] for m in mob["missing"]])
        mail = d["channels"]["email"]
        self.assertEqual(["李四", "王五"], sorted(m["name"] for m in mail["missing"]))

    def test_bindings_counts_unreachable(self):
        """三通道全空的人 = 提醒永远到不了的人。这个数字必须能被看见。"""
        d = self._bindings()
        self.assertEqual(1, d["unreachable"], d)
        self.assertEqual(2, d["reachable"])

    def test_bindings_detects_duplicate_mobile_legacy_row(self):
        """脏数据是历史留下的：接口会拦住「新的」重复，但旧的重复只能被检出来。"""
        self.assertEqual([], self._bindings()["duplicate_mobiles"])
        self.conn.execute("UPDATE users SET mobile=? WHERE id=?",
                          ("13800000001", self.uid["\u738b\u4e94"]))
        self.conn.commit()
        d = self._bindings()
        dups = d["duplicate_mobiles"]
        self.assertEqual(1, len(dups), d)
        self.assertEqual("13800000001", dups[0]["mobile"])
        self.assertEqual(["\u5f20\u4e09", "\u738b\u4e94"], sorted(dups[0]["names"]))

    def test_bindings_is_read_only(self):
        before = self.conn.execute(
            "SELECT id, wecom_userid, mobile, email FROM users ORDER BY id").fetchall()
        before = [tuple(r) for r in before]
        self._bindings()
        after = self.conn.execute(
            "SELECT id, wecom_userid, mobile, email FROM users ORDER BY id").fetchall()
        self.assertEqual(before, [tuple(r) for r in after], "体检端点改了数据")


if __name__ == "__main__":
    unittest.main(verbosity=2)
