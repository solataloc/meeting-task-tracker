# -*- coding: utf-8 -*-
"""后置反幻觉校验（三重闸门，全部程序化）。

对应 V2.1 §5 与防坑 C3/C4/C6：
闸1 结构：required 键齐全、tasks 元素类型正确（LLM 层已有 response_format+温度0，此处兜底）
闸2 人名：owner 必须在原文中可溯源（归一化子串）；否则置空标待确认
闸3 日期：deadline_expr 必须在 source_text 中可溯源；具体绝对日期解析交给 time_parser，
          任何"会早于会议日/解析失败"都不产出绝对日期
铁律：没说的=空+标记；source_text 必须为原文子串（软校验，违例记录 issue 不静默）
"""
from __future__ import annotations

from core.textnorm import norm_text as _norm

VALID_PRIORITY = ("P0", "P1", "P2")
VALID_ACTION = ("modify", "create", "test", "research", "follow_up", "other")
VALID_RISK_LEVEL = ("high", "medium", "low")


def _clean_str(v, limit=500) -> str:
    if not isinstance(v, str):
        return ""
    return v.strip()[:limit]


def validate_extract(data, raw_text: str, meeting_topic: str,
                     meeting_date: str = "") -> dict:
    """返回 {ok, cleaned, issues, stats}。cleaned 结构 = Schema v2 + 校验后字段。"""
    issues: list[str] = []
    nr = _norm(raw_text)

    if not isinstance(data, dict):
        return {"ok": False, "cleaned": None,
                "issues": ["output_not_object"], "stats": {}}

    cleaned: dict = {}
    for key in ("meeting", "tasks", "decisions", "risks", "pending_confirmations"):
        if key not in data:
            issues.append(f"missing_key:{key}")
        elif not isinstance(data[key], list) and key != "meeting":
            issues.append(f"wrong_type:{key}")

    # --- meeting ---
    m_in = data.get("meeting") or {}
    topic = _clean_str(m_in.get("topic")) or _clean_str(meeting_topic)
    if not topic:
        topic = "(未命名会议)"
    participants = m_in.get("participants")
    participants = [p.strip() for p in participants if isinstance(p, str) and p.strip()] \
        if isinstance(participants, list) else []
    cleaned["meeting"] = {
        "topic": topic,
        "date": _clean_str(m_in.get("date")) or meeting_date,
        "participants": participants,
    }

    # --- tasks ---
    tasks_out, non_tasks = [], 0
    for i, t in enumerate((data.get("tasks") or [])):
        if not isinstance(t, dict):
            issues.append(f"task_{i}_not_object")
            continue
        title = _clean_str(t.get("title"))
        source = _clean_str(t.get("source_text"), limit=600)
        if not title and not source:
            issues.append(f"task_{i}_empty")
            continue
        if not title:
            title = source
        if t.get("is_task") is False:
            non_tasks += 1
            continue

        owner = _clean_str(t.get("owner"))
        owner_norm = _norm(owner)
        if not owner_norm:
            # 空串/空白 -> 视同未提及（统一 null，避免 '' 与 null 混用）
            owner = None
            owner_in_text = False
        else:
            owner_in_text = owner_norm in nr
            if not owner_in_text:
                issues.append(f"task_{i}_owner_not_in_original:{owner}")
                owner = None  # 闸2：找不到原文 -> 置空待确认，禁止保留 LLM 输出人名

        expr = _clean_str(t.get("deadline_expr"))
        if expr and _norm(expr) not in _norm(source) and _norm(expr) not in nr:
            issues.append(f"task_{i}_expr_not_in_source:{expr}")
            expr = None  # 闸3：截止表达不可溯源 -> 丢弃，绝不产出绝对日期

        priority = t.get("priority")
        priority = priority if priority in VALID_PRIORITY else None  # 没提 = null，不猜
        action = t.get("action_type")
        action = action if action in VALID_ACTION else ("other" if action else None)

        # V3：置信度（仅接受三档，其余归 None 由本地派生）+ 原文依据（必须可溯源）
        confidence = t.get("confidence")
        if confidence not in ("high", "medium", "low"):
            confidence = None
        quote = _clean_str(t.get("source_quote"), limit=120)
        if quote and _norm(quote) not in nr:
            issues.append(f"task_{i}_quote_not_in_source:{quote[:20]}")
            quote = ""

        tasks_out.append({
            "title": title,
            "action_type": action,
            "owner": owner,
            "owner_in_text": bool(owner_in_text),
            "deadline_expr": expr,
            "priority": priority,
            "confidence": confidence,
            "source_quote": quote,
            "source_text": source,
            "_idx": i,
        })
        if source and _norm(source) not in nr:
            issues.append(f"task_{i}_source_not_substring")

    cleaned["tasks"] = tasks_out

    # --- decisions ---
    decisions = []
    for i, d in enumerate((data.get("decisions") or [])):
        if not isinstance(d, dict):
            continue
        content = _clean_str(d.get("content"))
        if not content:
            continue
        d_src = _clean_str(d.get("source_text"), 600)
        # 软校验：决策同样要求可溯源（此前仅 tasks 有闸门，属覆盖缺口）
        if d_src and _norm(d_src) not in nr:
            issues.append(f"decision_{i}_source_not_substring")
        # 闸门对称性（V8.2）：task.owner 有「必须可溯源」约束，decision_maker
        # 此前没有 -> LLM 编造的决策人可原样落库，绕过了反幻觉设计。
        # 这里补上同一道闸门，不可溯源即置空 + 记 issue。
        maker = _clean_str(d.get("decision_maker"))
        if maker and _norm(maker) not in nr:
            issues.append(f"decision_{i}_maker_not_in_original:{maker}")
            maker = None
        decisions.append({
            "content": content,
            "decision_maker": maker or None,
            "source_text": d_src,
        })
    cleaned["decisions"] = decisions

    # --- risks ---
    risks = []
    for i, r in enumerate((data.get("risks") or [])):
        if not isinstance(r, dict):
            continue
        desc = _clean_str(r.get("description"))
        if not desc:
            continue
        level = r.get("level")
        if level not in VALID_RISK_LEVEL:
            level = "medium"
            issues.append(f"risk_{i}_level_defaulted")
        r_src = _clean_str(r.get("source_text"), 600)
        if r_src and _norm(r_src) not in nr:
            issues.append(f"risk_{i}_source_not_substring")
        risks.append({"description": desc, "level": level, "source_text": r_src})
    cleaned["risks"] = risks

    # --- pending_confirmations ---
    pendings = []
    for i, p in enumerate((data.get("pending_confirmations") or [])):
        desc = _clean_str(p.get("description")) if isinstance(p, dict) else ""
        if desc:
            p_src = _clean_str(p.get("source_text"), 600) if isinstance(p, dict) else ""
            if p_src and _norm(p_src) not in nr:
                issues.append(f"pending_{i}_source_not_substring")
            pendings.append({"description": desc, "source_text": p_src})
    cleaned["pending_confirmations"] = pendings

    stats = {
        "tasks": len(tasks_out),
        "non_tasks": non_tasks,
        "decisions": len(decisions),
        "risks": len(risks),
        "pendings": len(pendings),
        "issues": issues,
    }
    return {"ok": True, "cleaned": cleaned, "issues": issues, "stats": stats}
