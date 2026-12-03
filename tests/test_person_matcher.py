# -*- coding: utf-8 -*-
"""person_matcher 单测：别名/参与者/唯一候选/歧义（T2/T6/T7 + 防坑 C13）。"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.person_matcher import match_owner  # noqa: E402

USERS = [
    {"id": 1, "name": "王小明", "aliases": ["小王"]},
    {"id": 2, "name": "张伟", "aliases": ["张哥", "老张"]},
    {"id": 3, "name": "张三", "aliases": []},
    {"id": 4, "name": "李四", "aliases": []},
    {"id": 5, "name": "王伟", "aliases": []},
]


class TestMatcher(unittest.TestCase):
    def test_exact_name(self):
        r = match_owner("李四", USERS)
        self.assertEqual(r["status"], "matched")
        self.assertEqual(r["user_id"], 4)

    def test_alias_resolution(self):
        """T2：小王 -> 王小明。"""
        r = match_owner("小王", USERS)
        self.assertEqual(r["status"], "matched")
        self.assertEqual(r["user_id"], 1)
        self.assertEqual(r["method"], "alias")

    def test_participant_priority(self):
        """T7：张哥 + 张伟在参与者里 -> 别名/包含匹配确定。"""
        r = match_owner("张哥", USERS, participants=["张三", "张伟", "王小明"])
        self.assertEqual(r["status"], "matched")
        self.assertEqual(r["user_id"], 2)

    def test_ambiguous_duplicate_names_in_participants(self):
        """T6：同场两位王伟（不同部门）-> 无法唯一确定 -> 🟡。"""
        r = match_owner("王伟", USERS, participants=["王伟", "王伟", "张三"])
        self.assertEqual(r["status"], "unresolved")
        self.assertEqual(r["method"], "ambiguous")

    def test_contains_unique_candidate(self):
        """昵称省姓：'小明' 唯一命中王小明。"""
        r = match_owner("小明", USERS)
        self.assertEqual(r["status"], "matched")
        self.assertEqual(r["user_id"], 1)

    def test_contains_multiple_ambiguous(self):
        """'伟' 同时命中张伟/王伟 -> 歧义 🟡，禁止瞎选。"""
        r = match_owner("伟", USERS)
        self.assertEqual(r["status"], "unresolved")

    def test_unknown_person_unresolved(self):
        r = match_owner("马冬梅", USERS)
        self.assertEqual(r["status"], "unresolved")
        self.assertIsNone(r["user_id"])

    def test_participant_unrelated_not_assigned(self):
        """C13 防张冠李戴：王五不在成员表，与参与者'张三'无关 -> 绝不 assign 张三。"""
        r = match_owner("王五", USERS, participants=["张三"])
        self.assertEqual(r["status"], "unresolved")
        self.assertIsNone(r["user_id"])

    def test_participant_subname_matches(self):
        """参与者含全名，正文用简称（'小明' ⊂ 参与者'王小明'）-> 唯一则确定。"""
        r = match_owner("小明", USERS, participants=["王小明", "张三"])
        self.assertEqual(r["status"], "matched")
        self.assertEqual(r["user_id"], 1)
        self.assertEqual(r["method"], "participant")

    def test_participant_fullname_matches(self):
        """owner=参与者全名但未精确命中用户表（user 表缺该人）场景退化为参与者在场：
        仅当参会者名单里确有该全名且对应唯一用户才确定。"""
        r = match_owner("张三", USERS, participants=["张三"])
        self.assertEqual(r["status"], "matched")
        self.assertEqual(r["user_id"], 3)
        self.assertEqual(r["method"], "exact_name")

    def test_empty_owner(self):
        r = match_owner(None, USERS)
        self.assertEqual(r["status"], "unresolved")


if __name__ == "__main__":
    unittest.main(verbosity=2)
