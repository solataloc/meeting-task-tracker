# -*- coding: utf-8 -*-
# V17B-PLAIN-WORDING: 面向用户的文案改为通俗书面语（2026-09-28）
# V18-FUSION: 规则引擎人名级交叉确认（2026-09-28）
"""抽取编排管线。

对应 V2.1 §7.1 主流程与验收指标：
预处理(长度警告) -> LLM/规则抽取 -> 结构校验 -> 反幻觉校验 -> time_parser -> person_matcher
-> 生成确认面板数据。空结果 = audit(no_task_found) + UI 提示，绝不静默（C6）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

import config
from core import audit
from core import llm_client
from core import person_matcher
from core import prompts
from core import time_parser
from core import validator
from core.textnorm import norm_text as _norm_owner
from db import text_hash


def parse_held_at(held_at: str) -> datetime | None:
    """'YYYY-MM-DD HH:MM:SS' / 'YYYY-MM-DDTHH:MM' -> datetime；非法返回 None。

    修复记录：此前解析失败静默兜底 datetime.now()，相对时间基准悄然漂移
    （"下周三"按错误日期计算且无任何提示）。现返回 None，由调用方决定
    拦截（API 入口 422）或显式降级（run_extraction 记审计 + 警告）。
    """
    s = (held_at or "").strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _load_users(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT u.id, u.name, "
        "(SELECT GROUP_CONCAT(alias, ',') FROM user_aliases a WHERE a.user_id=u.id) AS aliases "
        "FROM users u ORDER BY u.id"
    ).fetchall()
    return [
        {"id": r["id"], "name": r["name"],
         "aliases": [a for a in (r["aliases"] or "").split(",") if a]}
        for r in rows
    ]


def _norm(s: str) -> str:
    """与 person_matcher 对齐的最小归一（统一走 core/textnorm）。"""
    return _norm_owner(s)


def _ensure_owner_users(conn: sqlite3.Connection, users: list[dict],
                        tasks: list[dict], participants: list[str]) -> list[str]:
    """『原文被点名当负责人、但系统无同名/同别名档案、且是参会人』-> 建档占位用户。

    解决一期痛点：李娜/王强这类新人被指派后因无档案而长期"待认领"、无法下拉指派。
    只对 participants（LLM 从原文推断 + 用户填写，已归一）内出现的 owner 建档，
    避免把"法务/供应商"等角色词或外部称谓误建成用户；建档失败不阻断抽取。
    返回新建的名字列表（供 UI 提示与 audit）。
    """
    known = {_norm_owner(u["name"]) for u in users}
    for u in users:
        known.update(_norm_owner(a) for a in u.get("aliases", []))
    parts = {_norm_owner(p) for p in participants if _norm_owner(p)}
    provisioned: list[str] = []
    for t in tasks:
        owner = (t.get("owner") or "").strip()
        no = _norm_owner(owner)
        if not no or no in known or no not in parts:
            continue
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO users(name) VALUES (?)", (owner,))
            if cur.rowcount:
                new_id = cur.lastrowid
                users.append({"id": new_id, "name": owner, "aliases": []})
                known.add(no)
                provisioned.append(owner)
        except sqlite3.Error:
            continue  # 建档失败 -> 保持 unresolved，走确认面板人工处理
    return provisioned


def _fallback_hint(reason: str) -> str:
    """把降级 reason 翻成「用户能据此做决定」的一句话。

    原文只给 llm_breaker_open 这种标识符，用户既看不懂也不知道要不要处理；
    自动化脚本也无法区分「上游真的挂了」和「我们主动熔断」。
    """
    r = (reason or "").strip()
    if r == "llm_breaker_open":
        return "，模型服务一直没有回应，已暂停调用它，期间直接用本地规则识别"
    if r == "llm_timeout":
        return "，模型服务在等待时间内没有返回任何内容"
    if r == "llm_connect_timeout":
        return "，无法连接到模型服务地址"
    if r == "llm_network":
        return "，访问模型服务时网络异常"
    if r.startswith("llm_http_5"):
        return "，模型服务报错"
    if r == "llm_model_no_access":
        return (f"，模型服务不允许使用当前模型 {config.LLM_MODEL}"
                "（当前密钥没有这个模型的权限）—— 这不是网络问题，等不会自愈，"
                "请到「设置」把模型名改成允许的值")
    if r == "llm_bad_key":
        return "，密钥无效或已过期，请在「设置」更新密钥"
    if r == "llm_quota":
        return "，模型额度不足或被限流，请检查账户余额"
    if r.startswith("llm_http_4"):
        return "，模型服务拒绝了本次请求（多为密钥、模型名或额度问题）"
    if r in ("parse_failed", "not_object", "bad_structure"):
        return "，模型返回的内容不是规定格式"
    if r == "output_truncated":
        # 只说「被截断」用户不知道怎么办 —— 必须给下一步动作。
        return (f"，模型输出超过上限（{config.LLM_MAX_TOKENS} token）而被截断，"
                "长会议会稳定复现；请调大 LLM_MAX_TOKENS 或把纪要分段导入")
    if r == "empty_output":
        # 空输出多半也是截断的另一种表现（finish_reason=length 且 content 为空），
        # 不点破的话会被当成偶发抖动而反复重试。
        return ("，模型没有返回内容（常见原因是输出超过长度上限，或者中间环节把内容弄丢了）——"
                "若反复出现请调大 LLM_MAX_TOKENS，并到「设置」测试连接确认是否正常")
    return ""


def run_extraction(conn: sqlite3.Connection, meeting_id: int, topic: str,
                   held_at: str, raw_text: str,
                   participants_str: str = "",
                   background: dict | None = None,
                   force_rules: bool = False) -> dict:
    """返回确认面板载荷：
    {ok, mode, model, warnings, meeting, tasks[], decisions[], risks[], pendings[]}
    tasks[i] 附带: owner_id/owner_name/owner_method/owner_confirmed/deadline/
             deadline_confidence/deadline_expr/priority/source_text/amber
    background: 会议背景（中心主题/讨论方向/梳理要求），仅作理解辅助。
    """
    raw_hash = text_hash(raw_text)
    meeting_dt = parse_held_at(held_at)
    warning_len = len(raw_text) > config.MAX_TEXT_LEN
    held_at_invalid = meeting_dt is None
    if held_at_invalid:
        # 显式降级：基准退回当前时刻，但必须留痕 + 前端警告，绝不静默
        meeting_dt = datetime.now()
    users = _load_users(conn)
    known = [u["name"] for u in users] + [a for u in users for a in u["aliases"]]

    # --- 1) LLM / 规则抽取 ---
    if held_at_invalid:
        audit.log(conn, meeting_id, "time", "warn", reason="held_at_invalid_fallback",
                  model=config.LLM_MODEL, input_hash=raw_hash,
                  detail={"held_at": held_at[:40]})
    try:
        if force_rules:
            # V19：强制走本地规则（不调模型）——「规则拆分」视图专用。
            # 毫秒级、结果确定、无需密钥；输出结构与真模型一致，走同一后处理管线。
            res = {"data": llm_client.mock_extract(
                       raw_text, topic, held_at,
                       participants_str or None, known_names=known),
                   "mode": "mock", "model": "mock-rules"}
        else:
            res = llm_client.extract_json(raw_text, topic, held_at,
                                          participants_str or None, known_names=known,
                                          background=background)
        data, mode, model = res["data"], res["mode"], res["model"]
        # V8.2：LLM 不可用时的降级信息（空 dict = 未降级，走真实模型）
        fallback = res.get("fallback") or {}
        audit.log(conn, meeting_id, "extract",
                  "degraded" if fallback else "ok",
                  reason=(f"local_fallback:{fallback.get('reason')}"
                          if fallback else ""),
                  model=model, input_hash=raw_hash,
                  detail={"mode": mode, "raw_len": len(raw_text),
                          "task_hits": len((data.get("tasks") or [])),
                          "fallback": fallback})
    except llm_client.ExtractionError as e:
        # 失败队列：审计留痕 + 返回错误，绝不静默（C2/C6）
        audit.log(conn, meeting_id, "extract", "failed",
                  reason=e.reason, model=config.LLM_MODEL, input_hash=raw_hash,
                  detail={"error": e.detail[:500]})
        return {"ok": False, "mode": "llm", "model": config.LLM_MODEL,
                "error": f"extraction_failed:{e.reason}",
                "warnings": ["识别失败，请手动录入或稍后重试。"],
                "meeting": {"topic": topic, "date": held_at[:10],
                            "participants": []},
                "tasks": [], "decisions": [], "risks": [], "pendings": []}

    # --- 1b) 规则引擎交叉确认（V18-FUSION）---
    # 规则引擎（纯函数、毫秒级）独立地从原文定位「被明确点名的人」。模型给的人若不在该
    # 集合内 -> 规则引擎没有独立找到这个指派，交人工复核。实测最典型的错是模型把主持人
    # 当成负责人。刻意只做「人名级」比对：两路 source_text 粒度不同（规则=原文子句，
    # 模型=改写摘要），句子级对齐不可行（2026-09-28 实测）。
    rule_owners: set = set()
    if mode != "mock":
        try:
            _rr = llm_client.mock_extract(raw_text, topic, held_at,
                                          participants_str or None,
                                          known_names=known)
            rule_owners = {_norm(t.get("owner")) for t in (_rr.get("tasks") or [])
                           if t.get("owner")}
        except Exception:
            rule_owners = set()          # 交叉确认失败不阻断主流程

    # --- 2) 结构 + 反幻觉校验 ---
    v = validator.validate_extract(data, raw_text, topic, held_at[:10])
    audit.log(conn, meeting_id, "validate", "ok" if v["ok"] else "failed",
              reason=";".join(v["issues"][:10]) if v["issues"] else "",
              prompt_ver=prompts.PROMPT_VER, model=model,
              detail={"n_issues": len(v["issues"]), "stats": v["stats"]})
    if not v["ok"]:
        audit.log(conn, meeting_id, "validate", "failed", reason="not_object",
                  model=model)
        return {"ok": False, "mode": mode, "model": model,
                "error": "validation_failed",
                "warnings": ["识别结果格式不对，请手动录入。"],
                "meeting": {"topic": topic, "date": held_at[:10],
                            "participants": []},
                "tasks": [], "decisions": [], "risks": [], "pendings": []}

    cleaned = v["cleaned"]
    parts = cleaned["meeting"].get("participants") or []
    participants_str_clean = participants_str
    if parts and not participants_str_clean:
        participants_str_clean = ",".join(parts)

    # --- 3) 新负责人自动建档（防"待认领无主"）：参会人被点名当负责人但无档案 -> 占位用户
    #        并在下方匹配中直接命中（exact_name），owner_confirmed=1。
    #        建档失败不影响抽取，仍走确认面板人工指派。
    provisioned = []
    try:
        provisioned = _ensure_owner_users(conn, users, cleaned["tasks"], parts)
        if provisioned:
            conn.commit()
    except sqlite3.Error:
        provisioned = []  # 写库异常 -> 本次不建档，保留 unresolved
    if provisioned:
        audit.log(conn, meeting_id, "person", "provisioned", model=model,
                  detail={"provisioned": provisioned})

    # --- 3) 时间解析 + 人员匹配（本地化，防坑 C4/C5/C13）---
    tasks_out = []
    for t in cleaned["tasks"]:
        expr = t.get("deadline_expr")
        tp_res = time_parser.parse_deadline(expr, meeting_dt) if expr else {
            "deadline": None, "confidence": None, "reason": "no_expr"}
        owner_orig = t.get("owner")
        pm = person_matcher.match_owner(owner_orig, users,
                                        parts or None) if owner_orig else {
            "user_id": None, "name": None, "method": "none",
            "status": "unresolved"}
        owner_confirmed = 1 if (owner_orig and pm["status"] == "matched") else 0
        # V18-FUSION：规则引擎是否独立找到这个人（只判「人」，不判句子）
        _on = _norm(owner_orig) if owner_orig else ""
        if not owner_orig:
            owner_match_status, extraction_source = "待确认", "none"
            owner_candidates = []
        elif _on in rule_owners:
            owner_match_status, extraction_source = "已匹配", "both"
            owner_candidates = ["按规则与模型都找到：%s" % owner_orig]
        elif mode == "mock":
            owner_match_status, extraction_source = "已匹配", "rule"
            owner_candidates = ["按规则找到：%s" % owner_orig]
        else:
            owner_match_status, extraction_source = "待确认", "llm"
            owner_candidates = ["仅模型找到：%s（建议人工确认）" % owner_orig]
        amber = (owner_confirmed == 0) or (tp_res["confidence"] == "low")
        # V3 置信度：模型给了就用（已过闸校验），否则按「负责人点名 + 截止明确」本地派生
        confidence = t.get("confidence")
        if confidence not in ("high", "medium", "low"):
            score = int(bool(owner_confirmed)) + int(bool(tp_res["deadline"]))
            confidence = {2: "high", 1: "medium", 0: "low"}[score]
            if tp_res["confidence"] == "low":
                confidence = "low"
        tasks_out.append({
            "title": t["title"],
            "action_type": t.get("action_type"),
            "owner": owner_orig,
            "owner_original": owner_orig,
            "owner_id": pm["user_id"],
            "owner_name": pm["name"],
            "owner_method": pm["method"],
            "owner_confirmed": owner_confirmed,
            "deadline_expr": expr or None,  # 没说的=null 而非空串（golden 语义）
            "deadline": tp_res["deadline"],
            "deadline_confidence": tp_res["confidence"],
            "deadline_reason": tp_res["reason"],
            "priority": t.get("priority"),
            "confidence": confidence,
            "source_quote": t.get("source_quote") or (t.get("source_text") or "")[:120],
            "source_text": t.get("source_text"),
            # V18-FUSION：负责人来源（机器分支看 extraction_source，展示看 owner_candidates）
            "owner_match_status": owner_match_status,
            "owner_candidates": owner_candidates,
            "extraction_source": extraction_source,
            "amber": amber or confidence == "low",
        })

    audit.log(conn, meeting_id, "time", "ok", model=model,
              detail={"parsed": sum(1 for x in tasks_out if x["deadline"]),
                      "unparsed": sum(1 for x in tasks_out if not x["deadline"]
                                      and x["deadline_expr"])})
    audit.log(conn, meeting_id, "person", "ok", model=model,
              detail={"matched": sum(1 for x in tasks_out if x["owner_confirmed"]),
                      "unresolved": sum(1 for x in tasks_out
                                        if x["owner"] and not x["owner_confirmed"])})

    # V18-FUSION：规则引擎找到、但没有任何一条模型任务指向的人 -> 可能漏抽的指派。
    # 单独成字段（不进 warnings），避免误报时干扰主流程。
    _model_owners = {_norm(t.get("owner")) for t in cleaned["tasks"] if t.get("owner")}
    rule_only_owners = sorted(x for x in (rule_owners - _model_owners) if x)
    payload = {
        "ok": True, "mode": mode, "model": model,
        "warnings": ([f"会议时间格式非法（{held_at!r}），相对时间已按当前时刻为基准解析，"
                      "截止时间可能不准，请在确认面板人工核对。"]
                     if held_at_invalid else [])
                    + (["原文超过 2 万字，识别可能遗漏任务，建议分段。"]
                       if warning_len else [])
                    + ([f"模型服务不可用（{fallback.get('reason')}）"
                        + _fallback_hint(fallback.get("reason"))
                        + "，本次改用本地规则识别，结果仅供参考，"
                        "请逐条核对标题/负责人/截止时间后再确认。"]
                       if fallback else []),
        "meeting": cleaned["meeting"],
        "tasks": tasks_out,
        "decisions": cleaned["decisions"],
        "risks": cleaned["risks"],
        "pendings": cleaned["pending_confirmations"],
        "provisioned": provisioned,
        "rule_only_owners": rule_only_owners,
        # V9：结构化降级信息。前端/自动化此前只能靠解析 warnings 中文串
        # 判断降级原因，脆弱且不可用于分支判断。
        "fallback": ({"reason": fallback.get("reason"),
                      "detail": (fallback.get("detail") or "")[:300],
                      "hint": _fallback_hint(fallback.get("reason")).lstrip("，"),
                      "upstream_model": fallback.get("upstream_model")}
                     if fallback else None),
    }
    if not tasks_out:
        # 防坑 C6：空结果 = 1 条审计 + UI 提示
        audit.log(conn, meeting_id, "extract", "empty", reason="no_task_found",
                  model=model, input_hash=raw_hash,
                  detail={"stats": v["stats"]})
        payload["warnings"].append(
            "未识别到明确任务（已记为 no_task_found）。如确有任务，可在确认面板手动新增。")
    return payload
