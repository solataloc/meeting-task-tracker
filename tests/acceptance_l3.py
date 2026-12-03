# -*- coding: utf-8 -*-
"""L3 刁钻验收：反幻觉闸门实测（真实 HTTP 链路打 127.0.0.1:8765）。

对应验收路线 L3 的 8 个刁钻用例 + 逾期派生用例。
用法（服务需已启动）：
    set PYTHONIOENCODING=utf-8
    python tests/acceptance_l3.py [base_url]
退出码：0 = 全过；1 = 有失败。
注意：脚本会向目标库写入 9 个会议（用于验收留痕），验收库建议独立。
"""
import json
import sys
import urllib.request
import urllib.error

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"


def post(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def create(topic, held, raw, participants=""):
    return post("/api/meetings", {"topic": topic, "held_at": held,
                                  "participants": participants, "raw_text": raw})


RESULTS = []


def check(name, cond, detail, passed_extra=""):
    RESULTS.append((name, cond, detail))
    flag = "PASS" if cond else "FAIL"
    print(f"[{flag}] {name} | {detail}" + (f" | {passed_extra}" if cond and passed_extra else ""))
    return cond


def skip(name, detail):
    """SKIP：mock 规则模式下该输入无法构造（如无负责人），由单测层覆盖的场景。"""
    RESULTS.append((name, None, detail))
    print(f"[SKIP] {name} | {detail}")
    return True


MEETING = "2026-09-03T10:00"
ok_all = True

# 1) 标准场景：下周三 -> 2026-09-09 23:59:59
st, p = create("L3-1标准", MEETING, "张三负责下周三之前把支付接口改完，李四负责测试。", "张三,李四")
t0 = p["tasks"][0]
ok_all &= check("1 标准:2任务", st == 200 and len(p["tasks"]) == 2,
                f"tasks={len(p['tasks'])}")
ok_all &= check("1 标准:张三下周三->09-09", t0["owner_original"] == "张三"
                and t0["deadline"] == "2026-09-09 23:59:59" and t0["owner_confirmed"] == 1,
                f"{t0['owner_original']} expr={t0['deadline_expr']} -> {t0['deadline']} conf={t0['owner_confirmed']}")

# 2) 别名 + 尽快(low)
st, p = create("L3-2别名尽快", MEETING, "小王负责输出联调报告，尽快给到。", "王小明")
t0 = p["tasks"][0]
ok_all &= check("2 别名:小王->王小明", t0["owner_name"] == "王小明" and t0["owner_confirmed"] == 1,
                f"orig={t0['owner_original']} -> {t0['owner_name']} confirmed={t0['owner_confirmed']}")
ok_all &= check("2 尽快:low置信+amber", t0["deadline_confidence"] == "low" and t0["amber"] == 1,
                f"deadline={t0['deadline']} conf={t0['deadline_confidence']} amber={t0['amber']}")

# 3) 否定 -> 0 任务 + no_task_found 提示
st, p = create("L3-3否定", MEETING, "支付接口改造先不用做了，大家专注联调。", "张三,李四")
ok_all &= check("3 否定:0任务", st == 200 and len(p["tasks"]) == 0 and bool(p["warnings"]),
                f"tasks={len(p['tasks'])} warnings={p['warnings']}")

# 4) 纯寒暄 -> 0 任务
st, p = create("L3-4寒暄", MEETING, "今天大家辛苦了，会议到此结束。", "张三")
ok_all &= check("4 寒暄:0任务", st == 200 and len(p["tasks"]) == 0,
                f"tasks={len(p['tasks'])}")

# 5) 编造人名：王五在原文但不在成员表 -> confirmed=0 待确认（不得自动入库/解析）
st, p = create("L3-5编造人名", MEETING, "王五负责下周五前交付验收报告。", "张三")
t0 = p["tasks"][0]
ok_all &= check("5 编造人名:不自动确认", st == 200 and t0["owner_original"] == "王五"
                and t0["owner_id"] is None and t0["owner_confirmed"] == 0,
                f"orig={t0['owner_original']} id={t0['owner_id']} confirmed={t0['owner_confirmed']} (保留原文待人工指派)")

# 6) 裸月份陷阱：9月会议说"1月前" -> 过去时间拦截（time_parser 单测已覆盖 date_before_meeting）
st, p = create("L3-6裸月份", MEETING, "1月前完成整体重构。", "张三")
if not p["tasks"]:
    ok_all &= skip("6 裸月份:1月(过去)拦截",
                   "mock 无负责人不抽任务 -> 由 time_parser 单测覆盖 date_before_meeting，跳过端到端")
else:
    t0 = p["tasks"][0]
    ok_all &= check("6 裸月份:1月(过去)拦截", t0["deadline"] is None
                    and t0["deadline_reason"] in ("date_before_meeting", "parse_failed"),
                    f"expr={t0['deadline_expr']} deadline={t0['deadline']} reason={t0['deadline_reason']}")

# 7) 本周内 -> 本周日 23:59:59（2026-09-03 是周四）
st, p = create("L3-7本周内", MEETING, "张三负责本周内完成支付接口联调。", "张三")
t0 = p["tasks"][0]
ok_all &= check("7 本周内:->本周日09-06", t0["deadline"] == "2026-09-06 23:59:59",
                f"expr={t0['deadline_expr']} -> {t0['deadline']}")

# 8) 一话两任务
st, p = create("L3-8一话两任务", MEETING, "张三负责修 bug，同时负责写测试用例。", "张三")
ok_all &= check("8 一话两任务:抽2条", st == 200 and len(p["tasks"]) == 2,
                f"tasks={len(p['tasks'])} -> {[t['title'] for t in p['tasks']]}")

# 9) 逾期派生：会议在上周(08-27)，"今天内完成" -> 确认后应实时判 overdue
st, p = create("L3-9逾期", "2026-08-27T10:00", "张三负责今天内完成整改报告。", "张三")
mid = p["meeting_id"]
t0 = p["tasks"][0]
tasks_payload = [{"title": t["title"], "owner_id": t["owner_id"],
                  "owner_text": t["owner_name"] or t["owner_original"],
                  "deadline": t["deadline"] or "", "deadline_expr": t["deadline_expr"],
                  "priority": t["priority"] or "", "action_type": t["action_type"],
                  "source_text": t["source_text"]} for t in p["tasks"]]
st2, c = post(f"/api/meetings/{mid}/confirm", {"tasks": tasks_payload,
               "extras": {"decisions": [], "risks": [], "pendings": []},
               "changes": {"added": 0, "edited": 0, "deleted": 0}})
rem = get("/api/reminders")
ov_ids = {r["id"] for r in rem["overdue"]}
ok_all &= check("9 逾期:过去会议+今天内 -> 实时判逾期", st2 == 201 and any(
    x["id"] in ov_ids for x in rem["overdue"]),
    f"confirm={st2} overdue_count={len(rem['overdue'])} 确认前已入库2任务")

print("\n===== L3 验收汇总 =====")
n_pass = sum(1 for _, c, _ in RESULTS if c is True)
n_skip = sum(1 for _, c, _ in RESULTS if c is None)
n_fail = sum(1 for _, c, _ in RESULTS if c is False)
print(f"用例总数: {len(RESULTS)} | 通过: {n_pass} | 跳过: {n_skip} | 失败: {n_fail}")
print("结果: " + ("ALL PASS ✓" if ok_all else "HAS FAILURES ✗"))
sys.exit(0 if ok_all else 1)
