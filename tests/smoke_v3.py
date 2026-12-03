# -*- coding: utf-8 -*-
"""V3 端到端冒烟：抽取 → 确认入库 → 生命周期 → 提醒幂等 → 设置。

用法（服务需已启动）：
    python tests/smoke_v3.py [base_url]
退出码 0 = 全过。
"""
import json
import sys
import time
from datetime import datetime, timedelta
import urllib.request
import urllib.error

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
RESULTS = []
# 每次跑用独立主题，避免撞上「重复导入拦截」而误判失败
TOPIC = "V3 冒烟会议 " + time.strftime("%H%M%S")


def call(method, path, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": raw}


def check(name, cond, extra=""):
    RESULTS.append((name, bool(cond), extra))
    print(("  PASS  " if cond else "  FAIL  ") + name + (f"  {extra}" if extra else ""))


SAMPLE = "\n".join([
    "张三负责把登录接口改完，下周三前给到测试。",
    "李四跟进压测报告，本周五输出。",
    "王小明补充埋点字段，本月底前上线，这个优先级是 P0。",
    "陈静出新版设计稿，下周一给到前端。",
    "决定：灰度时间定在下周一，全量推迟到再下周一。",
    "风险：第三方短信通道可能延期，需要提前准备备用方案。",
    "待确认：是否需要兼容旧版客户端，下次会前定。",
])

print("== 1) 抽取 ==")
st, res = call("POST", "/api/meetings", {
    "topic": TOPIC, "held_at": "2026-09-04 10:00:00",
    "raw_text": SAMPLE, "participants": "张三,李四,王小明,陈静"})
check("创建会议返回 200", st == 200, f"status={st}")
check("抽取 ok", res.get("ok") is True)
tasks = res.get("tasks") or []
check("抽出任务 >= 3 条", len(tasks) >= 3, f"n={len(tasks)}")
check("任务带 confidence", all(t.get("confidence") in ("high", "medium", "low") for t in tasks))
check("任务带 source_quote", all(t.get("source_quote") for t in tasks))
check("原文依据可在原文中定位",
      all((t.get("source_quote") or "") in SAMPLE or (t.get("source_text") or "") in SAMPLE
          for t in tasks))
check("决策/风险/待确认均有内容",
      bool(res.get("decisions")) and bool(res.get("risks")) and bool(res.get("pendings")),
      f"d={len(res.get('decisions', []))} r={len(res.get('risks', []))} p={len(res.get('pendings', []))}")
mid = res.get("meeting_id")

print("== 2) 重复导入拦截 ==")
st2, res2 = call("POST", "/api/meetings", {
    "topic": TOPIC, "held_at": "2026-09-04 10:00:00", "raw_text": SAMPLE})
check("同内容重复导入 -> 409", st2 == 409, f"status={st2}")

print("== 3) 确认入库 ==")
st3, res3 = call("POST", f"/api/meetings/{mid}/confirm", {
    "tasks": tasks,
    "extras": {"decisions": res.get("decisions"), "risks": res.get("risks"),
               "pendings": res.get("pendings")},
    "changes": {"added": 0, "edited": 0, "deleted": 0}})
check("确认入库返回 201", st3 == 201, f"status={st3}")
check("入库条数 = 抽取条数", res3.get("inserted") == len(tasks), f"{res3.get('inserted')}/{len(tasks)}")

st, task_list = call("GET", "/api/tasks?meeting_id=%s" % mid)
check("可查到入库任务", len(task_list) >= 3, f"n={len(task_list)}")
tid = task_list[0]["id"] if task_list else None

print("== 4) 任务生命周期 ==")
if tid:
    st, _ = call("PUT", f"/api/tasks/{tid}", {"status": "doing", "progress": 40})
    check("状态流转 doing", st == 200)
    st, _ = call("PUT", f"/api/tasks/{tid}", {"delay_reason": "等第三方接口"})
    check("登记延期原因", st == 200)
    st, _ = call("POST", f"/api/tasks/{tid}/comments", {"text": "冒烟评论"})
    check("追加评论 201", st == 201)
    st, evs = call("GET", f"/api/tasks/{tid}/events")
    check("变更历史含 status_change", any(e["event"] == "status_change" for e in evs),
          f"n={len(evs)}")
    check("变更历史含 comment", any(e["event"] == "comment" for e in evs))
    st, _ = call("PUT", f"/api/tasks/{tid}", {"deadline": "bad-date"})
    check("非法截止日期 -> 422", st == 422, f"status={st}")

print("== 5) 提醒引擎幂等 ==")
st, r1 = call("POST", "/api/reminders/run")
check("扫描返回 200", st == 200, f"sent={r1.get('sent')} failed={r1.get('failed')}")
st, r2 = call("POST", "/api/reminders/run")
check("第二次扫描全部幂等跳过（不重推）",
      r2.get("sent") == 0 and r2.get("skipped", 0) >= r1.get("sent", 0),
      f"sent={r2.get('sent')} skipped={r2.get('skipped')}")
st, notif = call("GET", "/api/notifications?limit=10")
check("提醒记录可查", len(notif.get("items", [])) > 0, f"n={len(notif.get('items', []))}")
check("未配置通道时记录 inbox 且结果 ok",
      any(i["channel"] == "inbox" and i["result"] == "ok" for i in notif.get("items", [])))

print("== 5b) 逾期提醒链路 ==")
if tid:
    st, after = call("GET", "/api/tasks?meeting_id=%s" % mid)
    victim = next((t for t in after if not t.get("is_overdue") and t["id"] != tid), None)
    if victim:
        past = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
        call("PUT", f"/api/tasks/{victim['id']}", {"deadline": past, "status": "todo"})
        st, r3 = call("POST", "/api/reminders/run")
        check("逾期任务触发提醒（sent>0）", r3.get("sent", 0) > 0,
              f"sent={r3.get('sent')} overdue={r3.get('overdue')}")
        check("逾期 >=3 天触发升级提醒", r3.get("escalate", 0) >= 1,
              f"escalate={r3.get('escalate')}")
        st, r4 = call("POST", "/api/reminders/run")
        check("逾期提醒同样幂等（不重复推送）", r4.get("sent") == 0, f"sent={r4.get('sent')}")
        st, od = call("GET", "/api/tasks?overdue=1")
        check("逾期筛选可查到该任务", any(t["id"] == victim["id"] for t in od))

print("== 6) 设置读写 ==")
st, cfg = call("GET", "/api/settings")
check("读取设置 200", st == 200)
check("未配置时状态文案明确", "未配置" in (cfg.get("status_text") or ""), cfg.get("status_text"))
st, saved = call("PUT", "/api/settings", {"channels": {"wecom_webhook": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=smoke"}, "remind_hour": 8})
check("保存设置 200", st == 200)
st, cfg2 = call("GET", "/api/settings")
check("通道数变为 1", "已启用" in (cfg2.get("status_text") or ""), cfg2.get("status_text"))
check("提醒时间已保存", cfg2.get("remind_hour") == "8", str(cfg2.get("remind_hour")))
call("PUT", "/api/settings", {"channels": {"wecom_webhook": ""}, "remind_hour": 9})

print("== 7) 删除与统计 ==")
if tid:
    st, _ = call("DELETE", f"/api/tasks/{tid}")
    check("软删除 200", st == 200)
    st, after = call("GET", "/api/tasks?meeting_id=%s" % mid)
    check("删除后不再出现在列表", all(t["id"] != tid for t in after), f"n={len(after)}")
    st, evs = call("GET", f"/api/tasks/{tid}/events")
    check("删除仍保留审计事件", any(e["event"] == "delete" for e in evs))

st, stats = call("GET", "/api/stats")
check("统计接口正常", stats.get("total", 0) > 0, json.dumps(stats, ensure_ascii=False))

print("\n===== 冒烟汇总 =====")
failed = [n for n, ok, _ in RESULTS if not ok]
print(f"用例 {len(RESULTS)} | 失败 {len(failed)}")
for n in failed:
    print("  - " + n)
sys.exit(1 if failed else 0)
