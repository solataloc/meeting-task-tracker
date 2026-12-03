# -*- coding: utf-8 -*-
"""人员匹配：LLM 只给"原文人名"，user_id 只由系统查表得出。

对应 V2.1 §7.3 与防坑 C3/C13：
- 别名表精确命中 > 参与者名单包含匹配 > 唯一候选模糊匹配
- 无法唯一确定 -> 返回 unresolved（确认面板 🟡 交人工），禁止瞎选
"""
from __future__ import annotations

from typing import Optional

from core.textnorm import norm_text as _norm


def match_owner(owner_original: Optional[str],
                users: list[dict],
                participants: Optional[list[str]] = None) -> dict:
    """匹配策略链，返回 {user_id, name, method, status}。

    status: matched | ambiguous | unresolved
    users: [{"id": int, "name": str, "aliases": [str]}]
    participants: 参会人名单（全名），命中优先且用于消歧。
    """
    owner = (owner_original or "").strip()
    if not owner:
        return {"user_id": None, "name": None, "method": "none", "status": "unresolved"}
    no = _norm(owner)
    if not no:
        return {"user_id": None, "name": None, "method": "none", "status": "unresolved"}

    # 同场同名（参与者中出现重复名字）=> 一定无法唯一确定
    parts = [_norm(p) for p in (participants or []) if p and _norm(p)]
    if len(parts) != len(set(parts)):
        dup = next(p for p in parts if parts.count(p) > 1)
        if no in dup or dup in no or no == dup:
            return {"user_id": None, "name": None, "method": "ambiguous",
                    "status": "unresolved"}

    candidates: list[dict] = []

    def consider(u: dict, method: str) -> None:
        if u["id"] not in [c["user_id"] for c in candidates]:
            candidates.append({"user_id": u["id"], "name": u["name"], "method": method})

    # 1) 精确：全名 / 别名表
    for u in users:
        if no == _norm(u["name"]):
            return {"user_id": u["id"], "name": u["name"], "method": "exact_name",
                    "status": "matched"}
        for a in u.get("aliases", []):
            if no == _norm(a):
                return {"user_id": u["id"], "name": u["name"], "method": "alias",
                        "status": "matched"}

    # 2) 参与者名单匹配：owner 必须与参会者名称相关（全名相等 / 简称包含，如
    #    "小明" ⊂ "王小明"），且唯一候选才确定。
    #    防坑 C13：与参与者无关的 owner（如"王五" vs 张三）绝不 assign，
    #    避免张冠李戴（参与者名单只用于消歧，不是无脑指派人）。
    part_cands: list[dict] = []
    for p in parts:
        if no == p or (len(no) >= 2 and no in p) or p in no:
            for u in users:
                nu = _norm(u["name"])
                if p == nu or p in nu or nu in p:
                    if u["id"] not in [c["user_id"] for c in part_cands]:
                        part_cands.append({"user_id": u["id"], "name": u["name"],
                                           "method": "participant"})
    if part_cands:
        if len(part_cands) == 1:
            c = part_cands[0]
            return {"user_id": c["user_id"], "name": c["name"],
                    "method": c["method"], "status": "matched"}
        return {"user_id": None, "name": None, "method": "ambiguous",
                "status": "unresolved"}

    # 3) 全名包含（昵称/省姓，如"小明"命中"王小明"），仅当唯一
    for u in users:
        if no in _norm(u["name"]) or _norm(u["name"]) in no:
            consider(u, "contains")
    if len(candidates) == 1:
        c = candidates[0]
        return {"user_id": c["user_id"], "name": c["name"], "method": "contains",
                "status": "matched"}
    if len(candidates) > 1:
        return {"user_id": None, "name": None, "method": "ambiguous",
                "status": "unresolved"}

    # 4) 兜底：无法确定 -> 🟡 人工
    return {"user_id": None, "name": None, "method": "none", "status": "unresolved"}
