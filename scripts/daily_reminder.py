# -*- coding: utf-8 -*-
"""每日提醒入口：可被 Windows 任务计划 / 手动触发调用（M8）。

对应 V2.1 §8.3 + 防坑 C10（reminder_status 幂等）：
- 输出今天到期 & 已逾期的"已确认负责人"任务（C14 排除 pending）
- --commit 参数才写 reminder_status（none->due_sent/overdue_sent），避免重复骚扰
- 退出码：0=正常（含无提醒）；1=异常
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime

sys.path.insert(0, __file__.rsplit("/", 1)[0] if "/" in __file__
                else __file__.rsplit("\\", 1)[0])
sys.path.insert(0, ".")
sys.path.insert(0, "..")

import db as dbm  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="MTT 每日提醒扫描")
    ap.add_argument("--commit", action="store_true",
                    help="写 reminder_status（幂等），不加则仅预览")
    args = ap.parse_args()
    try:
        conn = dbm.init_db()
    except Exception as e:  # noqa: BLE001
        print(f"[daily_reminder] DB 打开失败: {e}")
        return 1
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    due = conn.execute(
        "SELECT t.id, t.title, t.deadline, t.reminder_status, u.name AS owner,"
        " m.topic FROM tasks t JOIN meetings m ON m.id=t.meeting_id"
        " LEFT JOIN users u ON u.id=t.owner_id"
        " WHERE t.deadline IS NOT NULL AND date(t.deadline)=date('now','localtime')"
        " AND t.status IN ('todo','doing') AND t.owner_confirmed=1").fetchall()
    overdue = conn.execute(
        "SELECT t.id, t.title, t.deadline, t.reminder_status, u.name AS owner,"
        " m.topic FROM tasks t JOIN meetings m ON m.id=t.meeting_id"
        " LEFT JOIN users u ON u.id=t.owner_id"
        " WHERE t.deadline IS NOT NULL AND t.deadline < ?"
        " AND t.status IN ('todo','doing') AND t.owner_confirmed=1", (now,)).fetchall()

    print(f"=== MTT 每日提醒 {now} ===")
    print(f"今日到期 {len(due)} 条 | 已逾期 {len(overdue)} 条")
    for t in due:
        mark = "" if (t["reminder_status"] == "due_sent" or args.commit is False) \
            else " [待发送]"
        print(f"[到期] #{t['id']} {t['title']} 截止 {t['deadline'][:16]}"
              f" 负责人 {t['owner'] or '-'}（{t['topic']}）{mark}")
    for t in overdue:
        mark = "" if (t["reminder_status"] == "overdue_sent" or args.commit is False) \
            else " [待发送]"
        print(f"[逾期] #{t['id']} {t['title']} 截止 {t['deadline'][:16]}"
              f" 负责人 {t['owner'] or '-'}（{t['topic']}）{mark}")

    if args.commit:
        for t in due:
            conn.execute("UPDATE tasks SET reminder_status='due_sent' WHERE id=?",
                         (t["id"],))
        for t in overdue:
            conn.execute("UPDATE tasks SET reminder_status='overdue_sent' WHERE id=?",
                         (t["id"],))
        conn.commit()
        print("reminder_status 已更新（幂等）。")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
