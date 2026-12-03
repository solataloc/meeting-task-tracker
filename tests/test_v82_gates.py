# -*- coding: utf-8 -*-
"""V8.2 缺陷回归：反幻觉闸门不对称 + 重导分支审计静默删除。

两个缺陷都属「静默失败 / 证据被抹掉」类，与项目铁律直接冲突：
  1) validator 对 task.owner 有「必须在原文可溯源」闸门，对
     decisions[].decision_maker 却没有 -> LLM 编造的决策人可原样落库。
  2) app.create_meeting 的重复导入替换分支里 DELETE FROM audit_log
     静默清掉被替换会议的全部审计，且不留「谁被删了」的痕迹
     （delete_meeting 已修，此处是同源遗漏）。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402

_TMP = Path(tempfile.mkdtemp(prefix="mtt_v82_"))

from core.validator import validate_extract  # noqa: E402

RAW = "张三负责下周三之前把支付接口改完，李四负责测试。我们决定采用方案B。"
RAW_WITH_MAKER = "张三拍板决定采用方案B，李四负责测试。"


def sample(tasks, extra=None):
    data = {
        "meeting": {"topic": "支付项目周会", "date": "2026-09-03", "participants": None},
        "tasks": tasks,
        "decisions": [],
        "risks": [],
        "pending_confirmations": [],
    }
    if extra:
        data.update(extra)
    return data


class DecisionMakerGateTests(unittest.TestCase):
    """闸门对称性：owner 有的溯源约束，decision_maker 必须也有。"""

    def test_fabricated_decision_maker_stripped(self):
        data = sample([], extra={"decisions": [
            {"content": "采用方案B", "decision_maker": "王五",
             "source_text": "我们决定采用方案B"}]})
        r = validate_extract(data, RAW, "t")
        d = r["cleaned"]["decisions"][0]
        self.assertIsNone(d["decision_maker"],
                          "编造的决策人必须置空，不得原样落库")
        self.assertTrue(any("maker_not_in_original" in i for i in r["issues"]),
                        f"必须记 issue，实际 {r['issues']}")

    def test_genuine_decision_maker_kept(self):
        data = sample([], extra={"decisions": [
            {"content": "采用方案B", "decision_maker": "张三",
             "source_text": "张三拍板决定采用方案B"}]})
        r = validate_extract(data, RAW_WITH_MAKER, "t")
        self.assertEqual(r["cleaned"]["decisions"][0]["decision_maker"], "张三")

    def test_empty_decision_maker_stays_none(self):
        data = sample([], extra={"decisions": [
            {"content": "采用方案B", "source_text": "我们决定采用方案B"}]})
        r = validate_extract(data, RAW, "t")
        self.assertIsNone(r["cleaned"]["decisions"][0]["decision_maker"])

    def test_role_word_not_treated_as_person(self):
        """'产品经理' 这类角色词若原文本就出现，属于可溯源，应保留；
        但原文没有的角色词必须被拦。"""
        data = sample([], extra={"decisions": [
            {"content": "采用方案B", "decision_maker": "产品总监",
             "source_text": "我们决定采用方案B"}]})
        r = validate_extract(data, RAW, "t")
        self.assertIsNone(r["cleaned"]["decisions"][0]["decision_maker"])


class ReimportAuditTrailTests(unittest.TestCase):
    """重导替换旧会议时，必须留下「旧会议被删除」的痕迹。"""

    @classmethod
    def setUpClass(cls):
        config.DB_PATH = _TMP / "tracker.db"
        config.MOCK_MODE = True
        import db as dbm
        import app as webapp
        cls.conn = dbm.init_db()
        cls.client = webapp.app.test_client()
        webapp.app.config["TESTING"] = True

    def setUp(self):
        # 隔离临时库的清场：audit_log / tasks / meeting_extras 都引用 meetings，
        # 有外键时删除顺序很脆，测试清场直接关闸更稳（库本身是 tempfile）。
        self.conn.execute("PRAGMA foreign_keys=OFF")
        for t in ("task_events", "reminder_receipts", "tasks", "meeting_extras",
                  "audit_log", "meetings"):
            try:
                self.conn.execute(f"DELETE FROM {t}")
            except Exception:
                pass
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys=ON")

    def _create(self):
        return self.client.post("/api/meetings", json={
            "topic": "V82-重导留痕会", "held_at": "2026-09-15T10:00",
            "raw_text": "张三负责改接口，下周三前给到。李四跟进压测报告。",
            "participants": "张三,李四"}).get_json()

    def test_replaced_meeting_leaves_deletion_audit(self):
        p1 = self._create()
        self.assertTrue(p1["ok"], p1)
        mid1 = p1["meeting_id"]

        p2 = self._create()          # 同内容重导 -> 替换旧的未完成记录
        self.assertTrue(p2["ok"], p2)
        self.assertEqual(p2["replaced_meeting_id"], mid1)

        # 旧会议的带 meeting_id 的审计会被清（设计如此，避免悬挂外键），
        # 但**必须**有一条 meeting_id 为 NULL 的痕迹记录被删的会议 id。
        rows = self.conn.execute(
            "SELECT meeting_id, stage, status, reason, detail FROM audit_log "
            "WHERE meeting_id IS NULL AND status='replaced_removed'").fetchall()
        self.assertTrue(rows, "重导替换必须留痕，不能静默删审计")
        import json as _json
        hit = None
        for r in rows:
            det = r["detail"] or ""
            try:
                obj = _json.loads(det)
            except Exception:
                obj = {}
            if obj.get("removed_meeting_id") == mid1:
                hit = (r, obj)
                break
        self.assertIsNotNone(hit, f"未找到记录 removed_meeting_id={mid1} 的留痕："
                                  f"{[dict(r) for r in rows]}")
        r, obj = hit
        self.assertEqual(r["stage"], "meeting")
        self.assertIn("topic", obj)
        # 痕迹本身必须挂在 NULL 上，否则会被紧随的 DELETE 连带清掉
        self.assertIsNone(r["meeting_id"])

    def test_new_meeting_still_records_reimport_replaced(self):
        """原有正向留痕（新会议上的 reimport_replaced）不能被改坏。"""
        self._create()
        p2 = self._create()
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE meeting_id=? "
            "AND status='reimport_replaced'", (p2["meeting_id"],)).fetchone()
        self.assertEqual(row["c"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
