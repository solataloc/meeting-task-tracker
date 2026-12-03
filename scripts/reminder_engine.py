# -*- coding: utf-8 -*-
"""提醒引擎（独立于 Web 请求运行）。

V3 企微闭环改造（方案 §3.4 节奏表 / §3.5 限频）：
  due_1d    截止日前 1 天
  due_today 截止当日
  overdue   已逾期（每 interval 天一次，最多 max 次）
  escalate  逾期 >= escalate_days -> 抄送会议创建者 / 上级（每天一次）

节流与静默（任一命中即不推）：
  1. 安静时段（默认 22:00-08:00）—— 仅调度器自动触发时生效，手动调用 force 跳过
  2. 已回执（reminder_status='acked'）
  3. 已延期静默（reminder_status='snooze:<时间>' 且未到点）
  4. 逾期推送次数达上限 / 距上次不足间隔天数
  5. 升级开关关闭

幂等：任务级 dedup_key（任务+类型+通道+日期），可安全重复执行。
警戒线：
  - 命中 0 而库中仍有未完成任务 -> audit remind_zero_suspicious
  - 有命中但连续 3 天零成功推送 -> audit remind_channel_silent（静默失败即事故）

用法：
    python scripts/reminder_engine.py              # 立即扫描一次并打印报告
    python scripts/reminder_engine.py --weekly     # 立即生成并推送周报
    python scripts/reminder_engine.py --serve      # 常驻，每日 remind_hour 触发
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config                         # noqa: E402
import db as dbm                      # noqa: E402
from core import audit, notify, receipt  # noqa: E402

ACTIVE = ("todo", "doing")
TS_FMT = "%Y-%m-%d %H:%M:%S"


# ---------------------------------------------------------------------------
# 策略读取（全部来自 settings，默认值与 db.DEFAULT_SETTINGS 一致）
# ---------------------------------------------------------------------------
def _int_setting(conn, key: str, default: int) -> int:
    raw = dbm.get_setting(conn, key, str(default))
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _policy(conn) -> dict:
    return {
        "quiet_start": _int_setting(conn, "quiet_start", 22),
        "quiet_end": _int_setting(conn, "quiet_end", 8),
        "overdue_interval_days": _int_setting(conn, "overdue_interval_days", 2),
        "max_overdue_pushes": _int_setting(conn, "max_overdue_pushes", 3),
        "escalate_days": _int_setting(conn, "escalate_days", 3),
        "escalate_enabled": dbm.get_setting(conn, "escalate_enabled", "1") == "1",
        "weekly_report": dbm.get_setting(conn, "weekly_report", "1") == "1",
    }


def _in_quiet(now: datetime, pol: dict) -> bool:
    s, e = pol["quiet_start"], pol["quiet_end"]
    if s == e:
        return False
    if s > e:                       # 跨夜，如 22 -> 8
        return now.hour >= s or now.hour < e
    return s <= now.hour < e


# ---------------------------------------------------------------------------
# 数据读取
# ---------------------------------------------------------------------------
def _fetch_tasks(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT t.*, u.name AS owner_name, u.department AS owner_dept,"
        " u.mobile AS mobile, u.email AS email, u.leader_id AS leader_id,"
        " u.wecom_userid AS wecom_userid,"
        " m.topic AS meeting_topic, m.held_at AS meeting_held_at"
        " FROM tasks t JOIN meetings m ON m.id=t.meeting_id"
        " LEFT JOIN users u ON u.id=t.owner_id"
        " WHERE t.deleted_at IS NULL AND t.owner_confirmed=1"
        " AND t.status IN ('todo','doing') AND t.deadline IS NOT NULL"
    ).fetchall()
    return [dict(r) for r in rows]


def _overdue_days(t: dict, now: datetime) -> int:
    try:
        dl = datetime.strptime(t["deadline"], TS_FMT)
    except (ValueError, TypeError):
        return 0
    return max(0, (now - dl).days)


def classify(task: dict, now: datetime) -> list[str]:
    """返回该任务当前命中的提醒类型（可能多个：逾期且超 N 天 -> overdue + escalate）。"""
    dl_raw = task.get("deadline")
    if not dl_raw:
        return []
    try:
        dl = datetime.strptime(dl_raw, TS_FMT)
    except (ValueError, TypeError):
        return []
    esc_days = task.get("_escalate_days", 3)
    types = []
    if dl < now:
        types.append("overdue")
        if (now - dl).days >= esc_days:
            types.append("escalate")
    else:
        if dl.date() == now.date():
            types.append("due_today")
        elif dl.date() == (now + timedelta(days=1)).date():
            types.append("due_1d")
    return types


def _overdue_stats(conn, task_id: int) -> tuple[int, str]:
    """该任务逾期提醒的 (成功推送天数, 最近推送日期)。"""
    row = conn.execute(
        "SELECT COUNT(DISTINCT substr(dedup_key,-10)) c,"
        " MAX(substr(dedup_key,-10)) last FROM reminder_logs"
        " WHERE task_id=? AND remind_type='overdue' AND result='ok'",
        (task_id,)).fetchone()
    return (row["c"] or 0, row["last"] or "")


def _should_push(conn, t: dict, rtype: str, now: datetime,
                 pol: dict) -> tuple[bool, str]:
    """节流决策；返回 (是否推送, 静默原因)。"""
    rs = (t.get("reminder_status") or "").strip()
    if rs == "acked":
        return False, "acked"
    if rs.startswith("snooze:"):
        until = rs.split(":", 1)[1].strip()
        if now.strftime(TS_FMT) < until:
            return False, "snoozed"
    if rtype == "escalate" and not pol["escalate_enabled"]:
        return False, "escalate_disabled"
    if rtype == "overdue":
        cnt, last = _overdue_stats(conn, t["id"])
        if cnt >= pol["max_overdue_pushes"]:
            return False, "overdue_cap"
        if last:
            try:
                gap = (now.date() - datetime.strptime(last, "%Y-%m-%d").date()).days
            except ValueError:
                gap = 99
            if gap < pol["overdue_interval_days"]:
                return False, "overdue_interval"
    return True, ""


def _escalation_targets(conn, t: dict) -> list[str]:
    """升级对象：会议创建者 -> 成员表 leader_id（排除负责人本人）。"""
    raw = []
    creator = (t.get("creator") or "").strip()
    if creator:
        raw.append(creator)
    lid = t.get("leader_id")
    if lid:
        r = conn.execute("SELECT name FROM users WHERE id=?", (lid,)).fetchone()
        if r and r["name"]:
            raw.append(r["name"])
    owner = t.get("owner_name") or ""
    out, seen = [], set()
    for n in raw:
        if n and n != owner and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _silent_days(conn, now: datetime) -> int:
    """最近连续几天「零成功推送」（用于静默失败警戒）。"""
    days = 0
    for i in range(1, 8):
        d = (now - timedelta(days=i)).strftime("%Y-%m-%d")
        had = conn.execute(
            # 只认外部通道：inbox 永远 ok，算进来会把「静默天数」永远压成 0，
            # 让静默失败告警形同虚设（2026-09-17 实测）。
            "SELECT 1 FROM reminder_logs WHERE date(at)=? AND result='ok'"
            " AND channel<>'inbox' LIMIT 1",
            (d,)).fetchone()
        if had:
            break
        days += 1
    return days


# ---------------------------------------------------------------------------
# 扫描主流程
# ---------------------------------------------------------------------------
def scan(conn, now: datetime | None = None, force: bool = False) -> dict:
    """扫描并推送。

    force=True 表示人工触发（API / CLI），跳过安静时段限制；
    调度器自动触发时不传，安静时段直接跳过并留痕。
    """
    now = now or datetime.now()
    day = now.strftime("%Y-%m-%d")
    pol = _policy(conn)
    tasks = _fetch_tasks(conn)
    for t in tasks:
        t["_escalate_days"] = pol["escalate_days"]

    summary = {"scanned": len(tasks), "due_1d": 0, "due_today": 0,
               "overdue": 0, "escalate": 0, "sent": 0, "skipped": 0,
               "failed": 0, "reasons": [], "suspicious": False, "at": day,
               "quiet": False, "muted": 0, "mute_reasons": {},
               "batches": 0, "escalated": 0,
               # 送达口径拆分：sent 含站内兜底，sent_external 才是真正
               # 发到企微/邮件的条数。只有它为零才算「外部没送到」。
               "sent_external": 0, "sent_inbox": 0, "delivery": ""}

    if not force and _in_quiet(now, pol):
        summary["quiet"] = True
        audit.log(conn, None, "reminder", "skip", reason="remind_quiet_hours",
                  detail={"hour": now.hour,
                          "window": f"{pol['quiet_start']}-{pol['quiet_end']}"})
        return summary

    groups: dict[tuple, list] = {}
    for t in tasks:
        t["days_overdue"] = _overdue_days(t, now)
        t["is_overdue"] = t["days_overdue"] > 0
        for rtype in classify(t, now):
            ok, why = _should_push(conn, t, rtype, now, pol)
            if not ok:
                if why == "overdue_cap":
                    # 逾期推送达上限 -> 不再对负责人刷屏，但也不能无限静默：
                    # 若从未成功升级过，自动补一次升级抄送（幂等键含日期，不会重复）
                    esc_sent = conn.execute(
                        "SELECT 1 FROM reminder_logs WHERE task_id=?"
                        " AND remind_type='escalate' AND result='ok' LIMIT 1",
                        (t["id"],)).fetchone()
                    if not esc_sent:
                        targets = _escalation_targets(conn, t)
                        if targets:
                            r = notify.dispatch_escalation(conn, t, targets, day)
                            summary["sent"] += r["sent"]
                            summary["sent_external"] += r.get("sent_external", 0)
                            summary["sent_inbox"] += r.get("sent_inbox", 0)
                            summary["failed"] += r["failed"]
                            summary["reasons"].extend(r["reasons"])
                            if r["sent"]:
                                summary["escalated"] += 1
                summary["muted"] += 1
                summary["mute_reasons"][why] = summary["mute_reasons"].get(why, 0) + 1
                continue
            summary[rtype] = summary.get(rtype, 0) + 1
            groups.setdefault((t.get("owner_id") or 0, rtype), []).append({"task": t})

    for (_oid, rtype), items in groups.items():
        if rtype == "escalate":
            # 升级消息按任务发（要写清具体负责人），不聚合
            for it in items:
                targets = _escalation_targets(conn, it["task"])
                if not targets:
                    summary["muted"] += 1
                    summary["mute_reasons"]["no_escalation_target"] = (
                        summary["mute_reasons"].get("no_escalation_target", 0) + 1)
                    continue
                r = notify.dispatch_escalation(conn, it["task"], targets, day)
                summary["sent"] += r["sent"]
                summary["sent_external"] += r.get("sent_external", 0)
                summary["sent_inbox"] += r.get("sent_inbox", 0)
                summary["skipped"] += r["skipped"]
                summary["failed"] += r["failed"]
                summary["reasons"].extend(r["reasons"])
                if r["sent"]:
                    summary["escalated"] += 1
            continue

        # 聚合播报：先剔除今日已推过的任务，再为剩余的签发回执链接
        fresh = [it for it in items
                 if not notify.already_ok(
                     conn, f"{it['task']['id']}:{rtype}:{day}")]
        if not fresh:
            summary["skipped"] += len(items)
            continue
        for it in fresh:
            it["receipt_url"] = receipt.issue(conn, it["task"]["id"], rtype)
        r = notify.dispatch_batch(conn, fresh, rtype, day)
        summary["sent"] += r["sent"]
        summary["sent_external"] += r.get("sent_external", 0)
        summary["sent_inbox"] += r.get("sent_inbox", 0)
        summary["skipped"] += r["skipped"]
        summary["failed"] += r["failed"]
        summary["reasons"].extend(r["reasons"])
        summary["batches"] += 1

    hit = summary["due_1d"] + summary["due_today"] + summary["overdue"]

    # --- 警戒线 1：命中 0 且存在被节流拦截或待确认任务 -> 提示，否则属正常（截止日未近）---
    unconfirmed = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE deleted_at IS NULL"
        " AND status='pending'").fetchone()["c"]
    if hit == 0 and tasks and (summary["muted"] > 0 or unconfirmed > 0):
        summary["suspicious"] = True
        audit.log(conn, None, "reminder", "warn", reason="remind_zero_suspicious",
                  detail={"unfinished": len(tasks), "muted": summary["muted"],
                          "unconfirmed": unconfirmed, "at": day})
        summary["hint"] = (
            f"扫描命中 0 条，但库中有 {len(tasks)} 条未完成任务（其中待确认 {unconfirmed} 条）。"
            "排查方向：负责人是否未确认（pending 不参与提醒）、截止时间是否缺失、"
            "任务是否已被回执静默、提醒策略是否过严。")

    # --- 警戒线 2：有命中却连续 3 天零成功推送（静默失败即事故）---
    # 口径必须是「外部通道」：inbox 永远成功，用总数判定会让这道防线
    # 永不触发（2026-09-17 实测 25 条日志全 inbox/ok，警戒线形同虚设）。
    # 另外，「压根没配通道」与「配了却发不出去」是两类问题：前者由
    # log_missing_channel 单独留痕，这里只报后者，避免每天刷同一条告警。
    n_chan = notify.count_configured(conn)
    if hit > 0 and summary["sent_external"] == 0 and n_chan > 0:
        silent = _silent_days(conn, now)
        if silent >= 3:
            summary["silent_days"] = silent
            audit.log(conn, None, "reminder", "warn",
                      reason="remind_channel_silent",
                      detail={"silent_days": silent, "at": day,
                              "configured": n_chan,
                              "reasons": summary["reasons"][:5]})

    if n_chan == 0:
        # 只写站内时必须显式说明「一条外部提醒都没发出」：否则界面上的
        # 「推送 N 条」会让人以为企微已经收到了（这正是此前的实际状况）。
        summary["delivery"] = "inbox_only"
        summary["hint"] = "\n".join(
            [p for p in (summary.get("hint"),
                         "未配置任何外部通道：本次提醒只写进站内提醒中心，"
                         "企微/邮件一条都没发出。请在【设置】里填企微群机器人 "
                         "Webhook 或应用凭据，再点【测试发送】确认能收到。") if p])
        notify.log_missing_channel(conn, f"reminder_scan@{day}")
    else:
        summary["delivery"] = "external"
        if summary["sent_external"] == 0 and summary["sent_inbox"] > 0:
            summary["hint"] = "\n".join(
                [p for p in (summary.get("hint"),
                             f"已配置 {n_chan} 个外部通道，但本次外部推送 0 条成功"
                             f"（站内 {summary['sent_inbox']} 条）。失败原因："
                             + ("、".join(summary["reasons"][:5]) or "见审计日志"))
                 if p])

    audit.log(conn, None, "reminder", "ok",
              detail={"scanned": summary["scanned"], "sent": summary["sent"],
                      "sent_external": summary["sent_external"],
                      "sent_inbox": summary["sent_inbox"],
                      "delivery": summary["delivery"],
                      "skipped": summary["skipped"], "failed": summary["failed"],
                      "muted": summary["muted"], "batches": summary["batches"]})
    conn.commit()
    return summary


# ---------------------------------------------------------------------------
# 周报（透明化才是真正的督促，§3.4）
# ---------------------------------------------------------------------------
def weekly_stats(conn, now: datetime | None = None) -> dict:
    now = now or datetime.now()
    since = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    now_s = now.strftime(TS_FMT)
    one = lambda sql, *a: conn.execute(sql, a).fetchone()["c"]
    created = one("SELECT COUNT(*) c FROM tasks WHERE deleted_at IS NULL"
                  " AND date(created_at)>=?", since)
    done = one("SELECT COUNT(*) c FROM tasks WHERE deleted_at IS NULL"
               " AND status='done' AND date(completed_at)>=?", since)
    ontime = one("SELECT COUNT(*) c FROM tasks WHERE deleted_at IS NULL"
                 " AND status='done' AND date(completed_at)>=?"
                 " AND (deadline IS NULL OR completed_at<=deadline)", since)
    open_overdue = one("SELECT COUNT(*) c FROM tasks WHERE deleted_at IS NULL"
                       " AND status IN ('todo','doing') AND owner_confirmed=1"
                       " AND deadline IS NOT NULL AND deadline < ?", now_s)
    top = conn.execute(
        "SELECT u.name n, COUNT(*) c FROM tasks t LEFT JOIN users u ON u.id=t.owner_id"
        " WHERE t.deleted_at IS NULL AND t.status IN ('todo','doing')"
        " AND t.owner_confirmed=1 AND t.deadline IS NOT NULL AND t.deadline < ?"
        " GROUP BY t.owner_id ORDER BY c DESC LIMIT 3", (now_s,)).fetchall()
    return {"since": since, "created": created, "done": done,
            "on_time_rate": round(ontime * 100.0 / done, 1) if done else None,
            "overdue_open": open_overdue,
            "top": [{"name": r["n"] or "待确认", "count": r["c"]} for r in top]}


def send_weekly(conn, now: datetime | None = None) -> dict:
    st = weekly_stats(conn, now)
    rate = "—" if st["on_time_rate"] is None else f"{st['on_time_rate']}%"
    lines = [f"本周新增 {st['created']} 个任务，完成 {st['done']} 个",
             f"按期完成率：{rate}",
             f"当前逾期未闭环：{st['overdue_open']} 条"]
    if st["top"]:
        lines.append("逾期较多：" + "、".join(
            f"{x['name']} {x['count']} 条" for x in st["top"]))
    msg = {"title": f"[周报] 本周任务完成情况（按期率 {rate}）",
           "body": "\n".join(lines), "url": f"{config.PUBLIC_BASE}/#/tasks"}
    out = {"sent": 0, "failed": 0, "stats": st, "text": "\n".join(lines)}
    for channel in notify.active_channels(conn):
        r = notify.send_raw(conn, channel, msg, {})
        if r["ok"]:
            out["sent"] += 1
        else:
            out["failed"] += 1
    conn.commit()
    audit.log(conn, None, "reminder", "ok", reason="weekly_report",
              detail={"sent": out["sent"], "stats": st})
    return out


# ---------------------------------------------------------------------------
# 报告输出
# ---------------------------------------------------------------------------
def report(s: dict) -> str:
    top = {}
    for r in s.get("reasons", []):
        key = r.split(":")[0]
        top[key] = top.get(key, 0) + 1
    top_txt = "、".join(f"{k}×{v}" for k, v in
                        sorted(top.items(), key=lambda x: -x[1])[:3]) or "无"
    lines = [
        "===== 提醒扫描报告 =====",
        f"扫描时间：{s['at']}",
        f"在册未完成：{s['scanned']} 条",
        f"命中：距截止1天 {s.get('due_1d',0)} · 今日到期 {s.get('due_today',0)} · "
        f"已逾期 {s.get('overdue',0)} · 升级 {s.get('escalate',0)}",
        f"静默跳过：{s.get('muted',0)} 条"
        + (f"（{s['mute_reasons']}）" if s.get("mute_reasons") else ""),
        f"推送：成功 {s['sent']} · 幂等跳过 {s['skipped']} · 失败 {s['failed']}",
        f"聚合：{s.get('batches',0)} 条消息 · 升级抄送 {s.get('escalated',0)} 条",
        f"失败原因 TOP3：{top_txt}",
    ]
    if s.get("quiet"):
        lines += ["[安静时段] 本轮未推送，将在非安静时段自动补发"]
    if s.get("suspicious"):
        lines += ["[警戒] " + s.get("hint", "")]
    if s.get("silent_days"):
        lines += [f"[警戒] 已连续 {s['silent_days']} 天零成功推送，请检查通知通道配置"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 常驻调度（无外部依赖：后台线程每分钟检查一次）
# ---------------------------------------------------------------------------
def start_background_scheduler(hour_getter) -> threading.Thread:
    def loop():
        last_day = ""
        last_weekly = ""
        while True:
            try:
                now = datetime.now()
                hour = int(hour_getter() or 9)
                key = now.strftime("%Y-%m-%d")
                # 补偿语义：当天已过提醒时刻且尚未执行 -> 立即补跑，
                # 机器在提醒时刻关机/重启也不丢当天提醒（幂等由 dedup_key 保证）
                if now.hour >= hour and key != last_day:
                    last_day = key
                    conn = dbm.get_conn()
                    try:
                        print(report(scan(conn, now)), flush=True)
                        if (dbm.get_setting(conn, "weekly_report", "1") == "1"
                                and now.weekday() == 0
                                and last_weekly != key):
                            last_weekly = key
                            w = send_weekly(conn, now)
                            print(f"[周报] 已推送 {w['sent']} 个通道\n{w['text']}",
                                  flush=True)
                    finally:
                        conn.close()
            except Exception as e:                      # noqa: BLE001
                print(f"[scheduler] 扫描异常：{e}", flush=True)
            time.sleep(60)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true", help="常驻调度，不退出")
    ap.add_argument("--weekly", action="store_true", help="立即生成并推送周报")
    args = ap.parse_args()

    conn = dbm.init_db()
    if args.serve:
        def get_hour():
            return dbm.get_setting(conn, "remind_hour", "9")
        print(f"提醒调度已启动（每日 {get_hour()} 点扫描，Ctrl+C 退出）", flush=True)
        start_background_scheduler(get_hour)
        while True:
            time.sleep(3600)
    if args.weekly:
        w = send_weekly(conn)
        print(w["text"])
        print(f"已推送 {w['sent']} 个通道，失败 {w['failed']} 个")
        conn.close()
        return 0
    print(report(scan(conn)))
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
