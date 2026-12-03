# -*- coding: utf-8 -*-
"""审计日志写入（防坑 C6/C12：每阶段必写、带原因分类、不回存全文）。"""
from __future__ import annotations

import json
import sqlite3

import config

MAX_DETAIL = config.AUDIT_DETAIL_MAX


def log(conn: sqlite3.Connection, meeting_id, stage: str, status: str,
        reason: str = "", detail: dict | None = None,
        prompt_ver: str = config.PROMPT_VER, model: str = "",
        input_hash: str = "") -> None:
    detail_s = json.dumps(detail, ensure_ascii=False) if detail else ""
    if len(detail_s) > MAX_DETAIL:
        detail_s = detail_s[:MAX_DETAIL] + "...(truncated)"
    conn.execute(
        "INSERT INTO audit_log(meeting_id, stage, prompt_ver, model, input_hash,"
        " status, reason, detail) VALUES(?,?,?,?,?,?,?,?)",
        (meeting_id, stage, prompt_ver, model, input_hash, status, reason, detail_s),
    )
    conn.commit()
