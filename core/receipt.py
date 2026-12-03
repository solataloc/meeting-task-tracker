# -*- coding: utf-8 -*-
"""一次性签名回执（L1 群机器人回执闭环，方案 §3.2）。

群机器人只推不收、不支持回调，所以让消息里带一个"能免登录操作单个任务"的链接：

    token = base64url(payload) + "." + HMAC-SHA256(payload, secret)[:32]
    payload = {"t": task_id, "a": action, "e": expires_at}

安全边界（每条都是硬约束）：
- payload 不含任何个人信息，只有任务 id / 动作 / 过期时间
- 一次性：reminder_receipts.used_at 非空即拒绝
- 权限最小化：只能改该任务的 status / deadline / delay_reason / comments
- 签名用 compare_digest 比对，防时序侧信道
- 失效原因一律分类写 audit：bad_sign / expired / used / not_found /
  task_closed —— 静默失败即事故，任何拒绝都必须留痕可查
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
from datetime import datetime, timedelta

import config
import db as dbm

ACTIONS = ("done", "delay_1d", "renegotiate")

# token 默认绑定"任务"而非"单个动作"：一条链接即可在回执页三选一。
# 安全边界不变——token 仍只授权这一个任务的 status/deadline/comments。
ANY = "any"

ACTION_LABELS = {
    "done": "标记完成",
    "delay_1d": "延后 1 天",
    "renegotiate": "申请改期",
    "any": "选择操作",
}

TS_FMT = "%Y-%m-%d %H:%M:%S"


# ---------------------------------------------------------------------------
# 编解码与签名
# ---------------------------------------------------------------------------
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _secret(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key='receipt_secret'").fetchone()
    return (row["value"] if row else "") or ""


def _sign(payload_b64: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload_b64.encode("utf-8"),
                    hashlib.sha256).hexdigest()[:32]


def ttl_hours(conn: sqlite3.Connection) -> int:
    try:
        return max(1, int(dbm.get_setting(conn, "receipt_ttl_hours", "72")))
    except (TypeError, ValueError):
        return 72


# ---------------------------------------------------------------------------
# 签发
# ---------------------------------------------------------------------------
def make_token(conn: sqlite3.Connection, task_id: int, action: str = ANY,
               remind_type: str | None = None, channel: str | None = None,
               now: datetime | None = None) -> dict:
    """签发一枚回执 token；返回 {token, url, expires_at}。"""
    if action not in ACTIONS and action != ANY:
        raise ValueError(f"未知回执动作: {action}")
    secret = _secret(conn)
    if len(secret) < 16:
        raise RuntimeError("receipt_secret 未初始化，请先执行 init_db()")
    now = now or datetime.now()
    exp = (now + timedelta(hours=ttl_hours(conn))).strftime(TS_FMT)
    # nonce：保证每枚 token 唯一。否则同一任务在同一秒内签发的 token 完全相同，
    # 而 INSERT OR REPLACE 会用新记录覆盖 used_at，把已作废的链接"复活"。
    payload = {"t": int(task_id), "a": action, "e": exp,
               "n": secrets.token_hex(6)}
    p_b64 = _b64e(json.dumps(payload, separators=(",", ":"),
                             sort_keys=True).encode("utf-8"))
    token = f"{p_b64}.{_sign(p_b64, secret)}"
    conn.execute(
        "INSERT OR REPLACE INTO reminder_receipts"
        "(token, task_id, action, remind_type, channel, expires_at)"
        " VALUES(?,?,?,?,?,?)",
        (token, task_id, action, remind_type, channel, exp))
    result = {"token": token, "expires_at": exp,
              "url": f"{config.PUBLIC_BASE}/r/{token}"}
    conn.commit()   # 立即落库，避免外部调用方忘记提交而长期持锁
    return result


def issue(conn: sqlite3.Connection, task_id: int, remind_type: str | None = None,
          channel: str | None = None, now: datetime | None = None) -> str | None:
    """签发一枚回执链接；失败返回 None 并留痕（不抛异常，避免拖垮整批推送）。"""
    try:
        return make_token(conn, task_id, ANY, remind_type, channel, now)["url"]
    except Exception as e:                                  # noqa: BLE001
        _deny(conn, task_id, f"issue_failed:{type(e).__name__}", "")
        return None


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------
def _deny(conn: sqlite3.Connection, task_id, reason: str, token: str) -> dict:
    from core import audit
    audit.log(conn, None, "receipt", "failed", reason=reason,
              detail={"task_id": task_id, "token_prefix": (token or "")[:12]})
    conn.commit()
    return {"ok": False, "task_id": task_id, "action": None, "reason": reason}


def verify(conn: sqlite3.Connection, token: str) -> dict:
    """校验 token（不改数据）；返回 {ok, task_id, action, reason, expires_at}。"""
    token = (token or "").strip()
    secret = _secret(conn)
    if not token or "." not in token or not secret:
        return _deny(conn, None, "bad_sign", token)
    p_b64, _, sig = token.rpartition(".")
    if not hmac.compare_digest(_sign(p_b64, secret), sig):
        return _deny(conn, None, "bad_sign", token)
    try:
        payload = json.loads(_b64d(p_b64))
        tid, action, exp = int(payload["t"]), payload["a"], payload["e"]
    except Exception:                                       # noqa: BLE001
        return _deny(conn, None, "bad_sign", token)
    if action not in ACTIONS and action != ANY:
        return _deny(conn, tid, "bad_sign", token)
    row = conn.execute(
        "SELECT task_id, action, expires_at, used_at FROM reminder_receipts"
        " WHERE token=?", (token,)).fetchone()
    if not row:
        return _deny(conn, tid, "not_found", token)
    if row["used_at"]:
        return _deny(conn, tid, "used", token)
    now_s = datetime.now().strftime(TS_FMT)
    # 双重校验：payload 里的 exp 与库里的 expires_at 任一过期即失效
    if now_s > exp or (row["expires_at"] and now_s > row["expires_at"]):
        return _deny(conn, tid, "expired", token)
    return {"ok": True, "task_id": tid, "action": action,
            "reason": "", "expires_at": exp}


# ---------------------------------------------------------------------------
# 消费（执行动作 + 作废 token）
# ---------------------------------------------------------------------------
def consume(conn: sqlite3.Connection, token: str, used_by: str = "",
            action: str | None = None) -> dict:
    """执行一次回执：写回任务状态 → 作废该任务全部未用 token。

    action 仅在 token 本身为 any 时可指定；固定动作 token 不接受覆盖。
    """
    from core import audit

    v = verify(conn, token)
    if not v["ok"]:
        return v
    tid = v["task_id"]
    want = action or v["action"]
    if v["action"] != ANY:
        want = v["action"]
    if want not in ACTIONS:
        return _deny(conn, tid, "unknown_action", token)
    action = want
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row or row["deleted_at"]:
        return _deny(conn, tid, "task_closed", token)
    if row["status"] in ("done", "cancelled"):
        return _deny(conn, tid, "task_closed", token)

    now = datetime.now()
    now_s = now.strftime(TS_FMT)
    actor = (used_by or "").strip() or "企微回执"
    value = ""

    if action == "done":
        conn.execute("UPDATE tasks SET status='done', completed_at=?, progress=100,"
                     " reminder_status='acked' WHERE id=?", (now_s, tid))
        dbm.log_task_event(conn, tid, "status_change", "企微回执：标记完成",
                           from_value=row["status"], to_value="done", user=actor)
        value = "done"

    elif action == "delay_1d":
        base = None
        if row["deadline"]:
            try:
                base = datetime.strptime(row["deadline"], TS_FMT)
            except ValueError:
                base = None
        base = base or datetime.now()
        new_dl = (base + timedelta(days=1)).strftime(TS_FMT)
        # snooze：静默 24h，编码进既有 reminder_status 列，避免再加表列
        snooze = (now + timedelta(days=1)).strftime(TS_FMT)
        conn.execute("UPDATE tasks SET deadline=?, delay_reason=?, reminder_status=?"
                     " WHERE id=?",
                     (new_dl, "自助延期1天（企微回执）", f"snooze:{snooze}", tid))
        dbm.log_task_event(conn, tid, "edit", f"企微回执：顺延至 {new_dl[:16]}",
                           from_value=row["deadline"], to_value=new_dl, user=actor)
        value = new_dl

    else:                                                   # renegotiate
        try:
            items = json.loads(row["comments"] or "[]")
        except (TypeError, ValueError):
            items = []
        items.append({"user": actor, "text": "申请改期：希望通过企微回执调整截止日期",
                      "at": now_s})
        conn.execute("UPDATE tasks SET status='doing', comments=?,"
                     " reminder_status='renegotiate' WHERE id=?",
                     (json.dumps(items, ensure_ascii=False), tid))
        dbm.log_task_event(conn, tid, "status_change",
                           "企微回执：申请改期，转为进行中",
                           from_value=row["status"], to_value="doing", user=actor)
        value = "doing"

    # 同任务其余未用 token 一并作废：避免"完成"后再点"延期"把状态改回去
    conn.execute("UPDATE reminder_receipts SET used_at=?, used_by='auto_invalidated'"
                 " WHERE task_id=? AND used_at IS NULL AND token<>?",
                 (now_s, tid, token))
    conn.execute("UPDATE reminder_receipts SET used_at=?, used_by=? WHERE token=?",
                 (now_s, actor, token))
    conn.commit()

    audit.log(conn, row["meeting_id"], "receipt", "ok", reason=action,
              detail={"task_id": tid, "action": action, "by": actor, "value": value})
    fresh = conn.execute("SELECT title, status, deadline FROM tasks WHERE id=?",
                         (tid,)).fetchone()
    return {"ok": True, "task_id": tid, "action": action, "action_label":
            ACTION_LABELS.get(action, action), "value": value, "reason": "",
            "title": fresh["title"] if fresh else "",
            "status": fresh["status"] if fresh else ""}


def pending_for_task(conn: sqlite3.Connection, task_id: int) -> list[dict]:
    """该任务尚未使用的回执（供详情/日志展示）。"""
    rows = conn.execute(
        "SELECT action, expires_at, created_at FROM reminder_receipts"
        " WHERE task_id=? AND used_at IS NULL ORDER BY created_at DESC",
        (task_id,)).fetchall()
    return [dict(r) for r in rows]
