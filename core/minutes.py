# -*- coding: utf-8 -*-
# V17B-PLAIN-WORDING: 面向用户的文案改为通俗书面语（2026-09-28）
"""公司会议纪要模板（BDRD-XZ-002 V1.1）的校验与渲染。

模板结构（从 会议纪要模板.doc 提取）：
  头部：主持人 / 记录人 / 日期 / 地点 / 会议密级 / 编码 / 与会者 / 缺席者 / 议题
  正文：会议内容
  任务表：会后需落实和跟进的工作事项（序号 / 主要内容 / 责任人 / 完成时间 / 完成情况检查）
  尾部：确认签名 / 日期 / 会议记录审核

纪律：
- 任务表不由 LLM 生成，渲染时从任务库实时取数（单一事实源，状态流转自动同步）；
- validate_minutes 对 LLM 输出做结构收敛，非法值一律置空，绝不抛异常进详情页。
"""
from __future__ import annotations

import json
import sqlite3

META_FIELDS = ("host", "recorder", "location", "level", "code",
               "attendees", "absentees", "topics")
LEVELS = ("机密类", "内部公开类")
CONTENT_MAX = 20000
META_MAX = 300

STATUS_TEXT = {
    "pending": "待确认", "todo": "未开始", "doing": "进行中",
    "done": "已完成", "blocked": "已阻塞", "cancelled": "已取消",
}


def validate_minutes(data) -> tuple[dict, list[str]]:
    """LLM 输出 -> {meta, content}；非法收敛 + 问题列表（审计用）。"""
    issues = []
    if not isinstance(data, dict):
        return {"meta": {}, "content": ""}, ["not_object"]
    raw_meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
    meta = {}
    for k in META_FIELDS:
        v = raw_meta.get(k)
        v = "" if v is None else str(v).strip()
        if len(v) > META_MAX:
            v = v[:META_MAX]
            issues.append(f"meta_{k}_clipped")
        meta[k] = v
    if meta["level"] not in LEVELS:
        if meta["level"]:
            issues.append("level_invalid")
        meta["level"] = "内部公开类"          # 模板默认档
    content = data.get("content")
    content = "" if content is None else str(content).strip()
    if len(content) > CONTENT_MAX:
        content = content[:CONTENT_MAX]
        issues.append("content_clipped")
    if not content:
        issues.append("content_empty")
    return {"meta": meta, "content": content}, issues


def load_minutes(m) -> dict:
    """meetings 行 -> {meta, content}；无纪要返回空结构。"""
    try:
        meta = json.loads(m["minutes_meta"] or "{}")
    except (TypeError, ValueError):
        meta = {}
    cleaned, _ = validate_minutes({"meta": meta, "content": m["minutes_content"] or ""})
    if not m["minutes_content"]:
        cleaned = {"meta": {}, "content": ""}
    return cleaned


def save_minutes(conn: sqlite3.Connection, mid: int, minutes: dict) -> None:
    conn.execute(
        "UPDATE meetings SET minutes_meta=?, minutes_content=?,"
        " minutes_updated_at=datetime('now','localtime') WHERE id=?",
        (json.dumps(minutes.get("meta") or {}, ensure_ascii=False),
         minutes.get("content") or "", mid))


def _md_escape(s: str) -> str:
    return (s or "").replace("|", "｜").replace("\n", " ")


def fetch_meeting_tasks(conn: sqlite3.Connection, mid: int) -> list[dict]:
    rows = conn.execute(
        "SELECT t.*, u.name AS owner_name FROM tasks t"
        " LEFT JOIN users u ON u.id=t.owner_id"
        " WHERE t.meeting_id=? AND t.deleted_at IS NULL ORDER BY t.id", (mid,)).fetchall()
    return [dict(r) for r in rows]


def render_minutes_md(minutes: dict, tasks: list[dict],
                      topic: str = "", held_at: str = "") -> str:
    """按 BDRD-XZ-002 版式渲染 Markdown；任务表从任务库实时取数。"""
    meta = minutes.get("meta") or {}
    date = (held_at or "")[:10]
    lines = [
        "# 会 议 记 录",
        "",
        f"| 主持人 | {_md_escape(meta.get('host'))} | 记录人 | {_md_escape(meta.get('recorder'))}"
        f" | 日 期 | {date} | 地 点 | {_md_escape(meta.get('location'))} |",
        "",
        f"| 会议密级 | {_md_escape(meta.get('level') or '内部公开类')} | 编 码 | {_md_escape(meta.get('code'))}"
        f" | 议 题 | {_md_escape(meta.get('topics') or topic)} |",
        "",
        f"| 与会者 | {_md_escape(meta.get('attendees'))} | 缺席者 | {_md_escape(meta.get('absentees')) or '/'} |",
        "",
        "## 会议内容",
        "",
        (minutes.get("content") or "").strip() or "（待补充）",
        "",
        "## 会后需落实和跟进的工作事项",
        "",
        "| 序号 | 主要内容 | 责任人 | 完成时间 | 完成情况检查 |",
        "|---|---|---|---|---|",
    ]
    if tasks:
        for i, t in enumerate(tasks, 1):
            dl = (t.get("deadline") or "未定")[:16]
            lines.append(
                f"| {i} | {_md_escape(t.get('title'))} "
                f"| {_md_escape(t.get('owner_name')) or '待确认'} | {_md_escape(dl)} "
                f"| {STATUS_TEXT.get(t.get('status'), t.get('status'))} |")
    else:
        lines.append("| - | （暂无已保存任务） | - | - | - |")
    lines += [
        "",
        "确认签名：＿＿＿＿＿＿　　日　期：＿＿＿＿＿＿",
        "",
        "会议记录审核：＿＿＿＿＿＿",
        "",
        "文件编号：BDRD-XZ-002 V1.1",
        "",
    ]
    return "\n".join(lines)
