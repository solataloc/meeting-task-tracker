# -*- coding: utf-8 -*-
# V17B-PLAIN-WORDING: 面向用户的文案改为通俗书面语（2026-09-28）
"""通知通道抽象 + 提醒分发（对应 V3 §6）。

纪律：
- send() 永不抛异常，一律返回 {ok, reason}；
- 未启用的通道 -> {ok: False, reason: 'channel_disabled'}，由上层写 reminder_logs 留痕；
- 任何一条推送结果都写库（ok/fail/reason），页面可查，杜绝"悄悄不发"；
- 站内通道 inbox 始终可用，作为兜底。
"""
from __future__ import annotations

import json
import logging
import smtplib
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime
from email.header import Header
from email.mime.text import MIMEText

import requests

import config
from core import receipt

log = logging.getLogger("mtt.notify")

# 群机器人硬限制 20 条/分钟（errcode 45009）。取 75% 作为安全水位。
RATE_PER_MIN = 15
RATE_WINDOW = 60.0

CHANNEL_LABELS = {
    "inbox": "站内提醒",
    "wecom_webhook": "企微群机器人",
    "wecom_app": "企微应用消息",
    "email": "邮件",
}

REMIND_LABELS = {
    "created": "新任务已分配",
    "due_1d": "距截止 1 天",
    "due_today": "今日到期",
    "overdue": "已逾期",
    "escalate": "逾期升级",
}

# 投递结果。库里只有 ok / fail 两种取值（dispatch 系列写入时三元的产物），
# 这里补中文是为了让界面不必再自己判断「fail 该叫什么」。
RESULT_LABELS = {
    "ok": "已送达",
    "fail": "发送失败",
}


def describe(channel: str, result: str = "", remind_type: str = "") -> dict:
    """把库里的原始枚举翻成人话，供界面直接展示。

    只做映射，不认识的值原样返回 —— 宁可显示一个陌生的英文串，
    也不要猜一个可能出错的中文（猜错比不认识更糟）。
    """
    return {
        "channel": CHANNEL_LABELS.get(channel, channel or ""),
        "result": RESULT_LABELS.get(result, result or ""),
        "remind": REMIND_LABELS.get(remind_type, remind_type or ""),
    }


# ---------------------------------------------------------------------------
# 限频（令牌桶）+ 日志脱敏
# ---------------------------------------------------------------------------
class TokenBucket:
    """进程内滑动窗口限流：默认 15 条/60 秒，超窗自动等待。

    群机器人硬上限 20 条/分钟（errcode 45009），取 75% 作安全水位。
    """

    def __init__(self, per_min: int = RATE_PER_MIN, window: float = RATE_WINDOW):
        self.limit = per_min
        self.window = window
        self.hits: deque = deque()
        self._lock = threading.Lock()

    def acquire(self, max_wait: float | None = None) -> float | None:
        """max_wait=None（后台线程）无限等待；否则超时返回 None 由调用方留痕，
        避免把 Web 请求线程挂住几十秒。"""
        waited = 0.0
        while True:
            with self._lock:
                now = time.monotonic()
                while self.hits and now - self.hits[0] > self.window:
                    self.hits.popleft()
                if len(self.hits) < self.limit:
                    self.hits.append(now)
                    return waited
                sleep_for = self.window - (now - self.hits[0])
            sleep_for = max(0.05, min(sleep_for, self.window))
            if max_wait is not None and waited + sleep_for > max_wait:
                return None
            time.sleep(sleep_for)
            waited += sleep_for


_BUCKET = TokenBucket()


def mask_url(url: str) -> str:
    """webhook 地址等同群写入权限，日志与错误原因里必须打码。"""
    if not url:
        return ""
    head, sep, tail = url.partition("key=")
    if not sep:
        return url[:24] + "..."
    return head + "key=" + (tail[:6] + "***" if len(tail) > 6 else "***")


def _post_with_backoff(url: str, payload: dict, timeout: int = 10,
                       attempts: int = 3) -> tuple:
    """POST 并对 45009（限频）做指数退避重试；返回 (data, reason)。"""
    last = "rate_limited"
    for i in range(attempts):
        waited = _BUCKET.acquire(max_wait=8)
        if waited is None:
            # 本地限流水位已满且 8 秒内等不到令牌：放弃并留痕，不挂住调用线程
            return None, "rate_limited_local"
        try:
            resp = requests.post(url, json=payload, timeout=timeout)
        except Exception as e:                              # noqa: BLE001
            last = f"network:{type(e).__name__}"
            time.sleep(2 ** i)
            continue
        if resp.status_code != 200:
            return None, f"http_{resp.status_code}"
        try:
            data = resp.json() if resp.text else {}
        except ValueError:
            return None, "bad_json"
        if data.get("errcode") in (0, None):
            return data, ""
        if data.get("errcode") == 45009 and i < attempts - 1:
            last = "rate_limited"
            time.sleep(2 ** i)
            continue
        return None, f"wecom_errcode_{data.get('errcode')}"
    return None, last


# ---------------------------------------------------------------------------
# 通道配置读写
# ---------------------------------------------------------------------------
def get_channels(conn: sqlite3.Connection) -> dict:
    rows = conn.execute("SELECT type, config_json, enabled FROM notify_channels").fetchall()
    out = {}
    for r in rows:
        try:
            cfg = json.loads(r["config_json"] or "{}")
        except ValueError:
            cfg = {}
        out[r["type"]] = {"config": cfg, "enabled": bool(r["enabled"])}
    return out


def save_channel(conn: sqlite3.Connection, ctype: str, cfg: dict, enabled: bool) -> None:
    conn.execute(
        "INSERT INTO notify_channels(type, config_json, enabled) VALUES(?,?,?)"
        " ON CONFLICT(type) DO UPDATE SET config_json=excluded.config_json,"
        " enabled=excluded.enabled",
        (ctype, json.dumps(cfg or {}, ensure_ascii=False), 1 if enabled else 0))


def active_channels(conn: sqlite3.Connection) -> list[str]:
    """返回已启用且配置完整的通道；无任何外部通道时至少包含 inbox。"""
    chans = get_channels(conn)
    active = []
    for ctype in ("wecom_webhook", "wecom_app", "email"):
        c = chans.get(ctype)
        if not c or not c.get("enabled"):
            continue
        if _is_ready(ctype, c.get("config") or {}):
            active.append(ctype)
    active.append("inbox")            # 站内始终可用
    return active


def _is_ready(ctype: str, cfg: dict) -> bool:
    if ctype == "wecom_webhook":
        return bool((cfg.get("url") or "").startswith("http"))
    if ctype == "wecom_app":
        return bool(cfg.get("corp_id") and cfg.get("secret") and cfg.get("agent_id"))
    if ctype == "email":
        raw = (cfg.get("smtp") or "").strip()
        return raw.count("|") == 2 and bool(raw.split("|")[1])
    return False


def count_configured(conn: sqlite3.Connection) -> int:
    """外部通道（不含 inbox）已启用且配置完整的数量。"""
    return len([c for c in active_channels(conn) if c != "inbox"])


def status_text(conn: sqlite3.Connection) -> str:
    n = count_configured(conn)
    if n == 0:
        return "没有配置外部提醒方式，提醒只发到站内提醒中心。"
    names = [CHANNEL_LABELS.get(c, c) for c in active_channels(conn) if c != "inbox"]
    return "已启用：" + "、".join(names)


# ---------------------------------------------------------------------------
# 消息渲染
# ---------------------------------------------------------------------------
def render_message(task: dict, remind_type: str) -> dict:
    label = REMIND_LABELS.get(remind_type, "提醒")
    owner = task.get("owner_name") or "待确认"
    deadline = (task.get("deadline") or "未定")[:16]
    overdue = f"，已逾期 {task['days_overdue']} 天" if task.get("is_overdue") else ""
    title = f"[{label}] {task.get('title', '')}"
    body = (f"任务：{task.get('title', '')}\n"
            f"负责人：{owner}\n"
            f"截止：{deadline}{overdue}\n"
            f"状态：{task.get('status', '')}\n"
            f"来源：{task.get('meeting_topic', '')}")
    # 单任务消息同样带一次性回执链接（confirm 建单时签发）。
    # 用裸 URL 而非 [text](url)：text 类型消息（@人场景）不渲染 markdown，
    # 裸链接在企微 text/markdown 两种消息里都可点击。
    if task.get("receipt_url"):
        body += f"\n回执入口（免登录，72小时内有效）: {task['receipt_url']}"
    return {"title": title[:120], "body": body, "url": f"{config.PUBLIC_BASE}/#/tasks"}


def render_digest(owner: str, items: list, remind_type: str) -> dict:
    """把同一人的多条任务合并成一条消息。

    这是方案 §3.5 里最有效的限频手段——既绕开 20 条/分钟，也避免刷屏。
    items: [{task, receipt_url}]，task 需含 title / deadline / is_overdue / days_overdue
    """
    label = REMIND_LABELS.get(remind_type, "提醒")
    lines = [f"**{owner}** 有 {len(items)} 个任务需要处理（{label}）：", ""]
    for it in items:
        t = it.get("task") or {}
        dl = (t.get("deadline") or "未定")[:16]
        tail = f"，已逾期 {t['days_overdue']} 天" if t.get("is_overdue") else ""
        lines.append(f"- {t.get('title', '')}｜截止 {dl}{tail}")
        if it.get("receipt_url"):
            lines.append(f"　[完成 / 延后1天 / 申请改期]({it['receipt_url']})")
    lines += ["", f"按钮打不开时：[打开任务列表]({config.PUBLIC_BASE}/#/tasks)"]
    title = f"[{label}] {owner}：{len(items)} 个任务待处理"
    return {"title": title[:120], "body": "\n".join(lines),
            "url": f"{config.PUBLIC_BASE}/#/tasks"}


# ---------------------------------------------------------------------------
# 单通道发送
# ---------------------------------------------------------------------------
def send(conn: sqlite3.Connection, channel: str, task: dict,
         remind_type: str) -> dict:
    """发送一条提醒；返回 {ok, reason}。绝不抛异常。"""
    return _send_msg(conn, channel, render_message(task, remind_type), task)


def _send_msg(conn: sqlite3.Connection, channel: str, msg: dict,
              task: dict | None = None) -> dict:
    """按通道发送任意已渲染消息（单条提醒与聚合播报共用）。绝不抛异常。"""
    task = task or {}
    try:
        if channel == "inbox":
            return {"ok": True, "reason": ""}
        if channel == "wecom_webhook":
            return _send_wecom_webhook(conn, msg,
                                       task.get("mobile") or "",
                                       task.get("wecom_userid") or "")
        if channel == "wecom_app":
            return _send_wecom_app(conn, msg, task)
        if channel == "email":
            return _send_email(conn, msg, task)
        return {"ok": False, "reason": "unknown_channel"}
    except Exception as e:                      # noqa: BLE001 - 吞异常但必须留痕
        return {"ok": False, "reason": f"exception:{type(e).__name__}:{e}"[:200]}


def _payload_for(msg: dict, mobile: str = "",
                 userid: str = "") -> tuple:
    """按能否 @ 人选择消息类型；返回 (payload, 是否真的 @ 到了人)。

    已核实：markdown 不支持 @，只有 text 支持。

    有手机号或 userid -> text（mentioned_mobile_list / mentioned_list @ 到人，
    上限 2048 字节）；两者都没有 -> markdown（排版更好，上限 4096 字节）。

    第二个返回值的意义：群机器人只能 @ 到群内成员，而负责人没绑手机号/
    userid 时消息**照样会送达群里**（errcode=0），只是不 @ 任何人。此前
    调用方无法区分「已 @ 到人」和「发到群里但没人被点名」，两边都算成功，
    用户以为提醒送到了本人。现在把这个区别暴露出来。
    """
    mobile = (mobile or "").strip()
    userid = (userid or "").strip()
    if mobile or userid:
        text_body = {"content": _clip(f"{msg['title']}\n\n{msg['body']}", 2000)}
        if userid:
            text_body["mentioned_list"] = [userid]
        if mobile:
            text_body["mentioned_mobile_list"] = [mobile]
        return {"msgtype": "text", "text": text_body}, True
    return {"msgtype": "markdown",
            "markdown": {"content": _clip(f"### {msg['title']}\n{msg['body']}",
                                          4000)}}, False


_CLIP_SUFFIX = "…（内容太长，只显示一部分）"


def _clip(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    keep = max_bytes - len(_CLIP_SUFFIX.encode("utf-8"))
    return raw[:keep].decode("utf-8", "ignore") + _CLIP_SUFFIX


def _send_wecom_webhook(conn: sqlite3.Connection, msg: dict,
                        mobile: str = "", userid: str = "") -> dict:
    cfg = (get_channels(conn).get("wecom_webhook") or {}).get("config") or {}
    url = (cfg.get("url") or "").strip()
    if not url.startswith("http"):
        return {"ok": False, "reason": "webhook_not_configured"}
    payload, mentioned = _payload_for(msg, mobile, userid)
    _, reason = _post_with_backoff(url, payload)
    if reason:
        log.warning("企微群机器人推送失败 url=%s reason=%s", mask_url(url), reason)
        return {"ok": False, "reason": reason}
    # 成功但没 @ 到人：消息进了群，没人被点名。记为 mention_none 而非空 reason，
    # 让「提醒到底有没有点到具体人」在日志和界面上都看得见。
    return {"ok": True, "reason": "" if mentioned else "mention_none",
            "mention": mentioned}


def wecom_app_touser(task: dict, cfg: dict) -> str:
    """企微应用消息收件人决策（纯函数，便于单测）：
    负责人 userid > 通道配置 to_user > @all。"""
    return ((task.get("wecom_userid") or "").strip()
            or (cfg.get("to_user") or "").strip()
            or "@all")


def _send_wecom_app(conn: sqlite3.Connection, msg: dict, task: dict) -> dict:
    cfg = (get_channels(conn).get("wecom_app") or {}).get("config") or {}
    corp_id, secret, agent_id = (cfg.get("corp_id") or ""), (cfg.get("secret") or ""), (cfg.get("agent_id") or "")
    if not (corp_id and secret and agent_id):
        return {"ok": False, "reason": "wecom_app_not_configured"}
    token_resp = requests.get(
        "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
        params={"corpid": corp_id, "corpsecret": secret}, timeout=10).json()
    if token_resp.get("errcode") not in (0, None):
        return {"ok": False, "reason": f"gettoken_err_{token_resp.get('errcode')}"}
    token = token_resp.get("access_token")
    payload = {
        # 到人优先：负责人绑定了企微 userid 就直发本人；未绑定才走全局收件人
        "touser": wecom_app_touser(task, cfg),
        "msgtype": "textcard",
        "agentid": agent_id,
        "textcard": {
            "title": msg["title"][:128],
            "description": msg["body"][:512],
            "url": msg["url"],
            "btntxt": "查看任务",
        },
    }
    resp = requests.post("https://qyapi.weixin.qq.com/cgi-bin/message/send",
                         params={"access_token": token}, json=payload, timeout=10).json()
    if resp.get("errcode") not in (0, None):
        return {"ok": False, "reason": f"send_err_{resp.get('errcode')}"}
    return {"ok": True, "reason": ""}


def _send_email(conn: sqlite3.Connection, msg: dict, task: dict) -> dict:
    cfg = (get_channels(conn).get("email") or {}).get("config") or {}
    raw = (cfg.get("smtp") or "").strip()
    if raw.count("|") != 2:
        return {"ok": False, "reason": "smtp_not_configured"}
    hostport, user, pwd = [x.strip() for x in raw.split("|")]
    to_addr = (task.get("email") or cfg.get("default_to") or user).strip()
    if not to_addr:
        return {"ok": False, "reason": "no_recipient"}
    host, _, port = hostport.partition(":")
    port = int(port or 465)
    mime = MIMEText(msg["body"], "plain", "utf-8")
    mime["Subject"] = Header(msg["title"], "utf-8")
    mime["From"], mime["To"] = user, to_addr
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
            server.starttls()
        with server:
            server.login(user, pwd)
            server.sendmail(user, [to_addr], mime.as_string())
    except Exception as e:                      # noqa: BLE001
        return {"ok": False, "reason": f"smtp_failed:{type(e).__name__}"}
    return {"ok": True, "reason": ""}


# ---------------------------------------------------------------------------
# 分发 + 幂等落库
# ---------------------------------------------------------------------------
def dispatch(conn: sqlite3.Connection, task: dict, remind_type: str,
             day: str | None = None) -> dict:
    """向所有启用通道推送一次提醒；幂等键 = 任务+类型+日期，重复执行不重推。

    返回 {sent, skipped, failed, reasons}
    """
    day = day or datetime.now().strftime("%Y-%m-%d")
    msg = render_message(task, remind_type)
    result = {"sent": 0, "skipped": 0, "failed": 0, "reasons": [],
    "sent_external": 0, "sent_inbox": 0}
    for channel in active_channels(conn):
        dedup = f"{task['id']}:{remind_type}:{channel}:{day}"
        res = send(conn, channel, task, remind_type)
        try:
            conn.execute(
                "INSERT INTO reminder_logs(task_id, channel, remind_type, to_user,"
                " title, payload, result, reason, dedup_key)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (task["id"], channel, remind_type, task.get("owner_name") or "",
                 msg["title"], msg["body"],
                 "ok" if res["ok"] else "fail", res.get("reason", ""), dedup))
            if res["ok"]:
                result["sent"] += 1
                if channel == "inbox":
                    result["sent_inbox"] += 1
                else:
                    result["sent_external"] += 1
            else:
                result["failed"] += 1
                result["reasons"].append(f"{channel}:{res.get('reason')}")
        except sqlite3.IntegrityError:
            result["skipped"] += 1              # 幂等：同任务同类型同日同通道只推一次
    conn.commit()
    return result


# ---------------------------------------------------------------------------
# 聚合播报（一人一条）+ 任务级幂等
# ---------------------------------------------------------------------------
def already_ok(conn: sqlite3.Connection, task_day_key: str) -> bool:
    """任务级幂等：该任务该类型当天是否已成功推送过。

    历史 dedup_key 形如 tid:type:channel:day，新键不含通道，故用前缀匹配兼容。
    """
    row = conn.execute(
        "SELECT 1 FROM reminder_logs WHERE (dedup_key=? OR dedup_key LIKE ?)"
        " AND result='ok' LIMIT 1",
        (task_day_key, task_day_key + ":%")).fetchone()
    return row is not None


def dispatch_batch(conn: sqlite3.Connection, items: list, remind_type: str,
                   day: str | None = None) -> dict:
    """把同一人的多条任务聚合成一条消息推送（§3.5 限频的核心手段）。

    items: [{task, receipt_url}]，同一批 remind_type 相同。
    任务级幂等仍生效：已成功推送过的任务会被剔除，全部剔除则整批不发。
    """
    day = day or datetime.now().strftime("%Y-%m-%d")
    result = {"sent": 0, "skipped": 0, "failed": 0, "reasons": [],
              "pushed": 0, "batch_id": "",
    "sent_external": 0, "sent_inbox": 0}
    if not items:
        return result

    fresh = []
    for it in items:
        t = it.get("task") or {}
        if already_ok(conn, f"{t.get('id')}:{remind_type}:{day}"):
            result["skipped"] += 1
            continue
        fresh.append(it)
    if not fresh:
        return result

    head = fresh[0]["task"]
    owner = head.get("owner_name") or "待确认"
    msg = render_digest(owner, fresh, remind_type)
    batch_id = f"batch:{head.get('owner_id') or 0}:{remind_type}:{day}"
    result["batch_id"] = batch_id
    result["pushed"] = len(fresh)

    for channel in active_channels(conn):
        res = ({"ok": True, "reason": ""} if channel == "inbox"
               else _send_msg(conn, channel, msg, head))
        for it in fresh:
            t = it["task"]
            dk = f"{t['id']}:{remind_type}:{channel}:{day}"
            try:
                conn.execute(
                    "INSERT INTO reminder_logs(task_id, channel, remind_type,"
                    " to_user, title, payload, result, reason, dedup_key,"
                    " batch_id, owner_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (t["id"], channel, remind_type, owner, msg["title"],
                     msg["body"], "ok" if res["ok"] else "fail",
                     res.get("reason", ""), dk, batch_id, t.get("owner_id")))
                if res["ok"]:
                    result["sent"] += 1
                    if channel == "inbox":
                        result["sent_inbox"] += 1
                    else:
                        result["sent_external"] += 1
                else:
                    result["failed"] += 1
                    result["reasons"].append(f"{channel}:{res.get('reason')}")
            except sqlite3.IntegrityError:
                result["skipped"] += 1
    conn.commit()
    return result


def dispatch_escalation(conn: sqlite3.Connection, task: dict, targets: list,
                        day: str | None = None) -> dict:
    """逾期升级：把同一条任务抄送给上级 / 会议主持人（每天每任务一次）。

    措辞只陈述事实并给出口，不评判人。
    """
    day = day or datetime.now().strftime("%Y-%m-%d")
    out = {"sent": 0, "skipped": 0, "failed": 0, "reasons": [],
    "sent_external": 0, "sent_inbox": 0}
    if not targets:
        return out
    base = f"{task['id']}:escalate:{day}"
    if already_ok(conn, base):
        out["skipped"] += 1
        return out
    dl = (task.get("deadline") or "未定")[:16]
    msg = {
        "title": f"[逾期升级] {task.get('title', '')}"[:120],
        "body": (f"任务：{task.get('title', '')}\n"
                 f"负责人：{task.get('owner_name') or '待确认'}\n"
                 f"原定截止：{dl}，已逾期 {task.get('days_overdue', 0)} 天\n"
                 f"来源：{task.get('meeting_topic', '')}\n\n"
                 f"请确认是否需要协助或调整截止日期。"),
        "url": f"{config.PUBLIC_BASE}/#/tasks",
    }
    for channel in active_channels(conn):
        res = _send_msg(conn, channel, msg, task)
        dk = f"{base}:{channel}"
        try:
            conn.execute(
                "INSERT INTO reminder_logs(task_id, channel, remind_type, to_user,"
                " title, payload, result, reason, dedup_key, batch_id, owner_id)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (task["id"], channel, "escalate", "、".join(targets),
                 msg["title"], msg["body"], "ok" if res["ok"] else "fail",
                 res.get("reason", ""), dk, f"esc:{task['id']}:{day}",
                 task.get("owner_id")))
            if res["ok"]:
                out["sent"] += 1
                if channel == "inbox":
                    out["sent_inbox"] += 1
                else:
                    out["sent_external"] += 1
            else:
                out["failed"] += 1
                out["reasons"].append(f"{channel}:{res.get('reason')}")
        except sqlite3.IntegrityError:
            out["skipped"] += 1
    conn.commit()
    return out


def send_raw(conn: sqlite3.Connection, channel: str, msg: dict,
             task: dict | None = None) -> dict:
    """发送任意已渲染消息（周报 / 连通性测试用）。"""
    return _send_msg(conn, channel, msg, task)


def test_send(conn: sqlite3.Connection) -> dict:
    """设置页「测试发送」：只打第一个外部通道，返回连通性结果。"""
    msg = {"title": "[连通性测试] MTT 会议任务助手",
           "body": "这是一条测试消息。收到就说明配置正确，可以开始推送提醒了。",
           "url": config.PUBLIC_BASE}
    for ch in active_channels(conn):
        if ch == "inbox":
            continue
        r = _send_msg(conn, ch, msg, {})
        return {"ok": r["ok"], "channel": ch,
                "label": CHANNEL_LABELS.get(ch, ch), "reason": r.get("reason", "")}
    return {"ok": False, "channel": "", "label": "", "reason": "no_external_channel"}


def log_missing_channel(conn: sqlite3.Connection, context: str) -> None:
    """未配置外部通道时留痕（静默失败即事故）。"""
    from core import audit
    audit.log(conn, None, "notify", "failed", reason="notify_channel_missing",
              detail={"context": context})
