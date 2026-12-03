# -*- coding: utf-8 -*-
"""手动回归：桌面『填入一段示例纪要』的抽取结果检查（真实 LLM + 自动建档）。

用法：先启动服务（python app.py），再 python tests/manual_repro_desktop_sample.py
检查项（2026-09-07 划分修复验收）：
  1) 李娜/王强 自动建档 -> owner_name 匹配、owner_confirmed=1（不再全员待认领）
  2) '下周三之前' 解析为 2026-09-16（周一开会，非本周三 9/9）
  3) '压到 0.1% 以下' 目标句进 tasks（owner=null 待认领），且 deadline_expr 保留原文
跑完自动 force 删除临时会议；不删用户（建档用户保留可继续使用）。
"""
import json, urllib.request

RAW = """参会人：张伟、李娜、王强

张伟：上周说好的用户反馈收集，李娜你来牵头，周五前给到汇总。
李娜：可以，我周四先出一版初稿。
张伟：新功能灰度方案，风险在于老用户兼容。王强你评估一下，下周三之前给结论。
王强：收到，最迟周三。
张伟：App 崩溃率还有 0.3%，这个指标偏高，定个目标这季度压到 0.1% 以下。
李娜：决定用埋点平台替换自研方案，我来对接。
张伟：好，那就定了。下次周会前把灰度方案结论同步到文档。"""

body = {
    "topic": "示例 · 产品迭代周会",
    "held_at": "2026-09-07 09:30:00",
    "raw_text": RAW,
    "participants": "张伟, 李娜",
    "source_type": "paste",
}
req = urllib.request.Request(
    "http://127.0.0.1:8765/api/meetings",
    data=json.dumps(body).encode("utf-8"),
    headers={"Content-Type": "application/json"},
)
try:
    resp = urllib.request.urlopen(req, timeout=360)
    res = json.loads(resp.read().decode("utf-8"))
except urllib.error.HTTPError as e:
    print("HTTP", e.code, e.read().decode("utf-8")[:800])
    raise SystemExit(1)

mid = res.get("meeting_id")
print("meeting_id =", mid, "| mode =", res.get("mode"), "| model =", res.get("model"))
print("warnings:", res.get("warnings"))
print("meeting:", json.dumps(res.get("meeting"), ensure_ascii=False))
print("\n=== TASKS ===")
for i, t in enumerate(res.get("tasks") or [], 1):
    print(f"[{i}] {t.get('title')}")
    print(f"    owner_orig={t.get('owner')!r} -> owner_name={t.get('owner_name')!r} (confirmed={t.get('owner_confirmed')}, method={t.get('owner_method')})")
    print(f"    deadline_expr={t.get('deadline_expr')!r} -> deadline={t.get('deadline')} conf={t.get('deadline_confidence')} reason={t.get('deadline_reason')}")
    print(f"    priority={t.get('priority')} confidence={t.get('confidence')} amber={t.get('amber')}")
    print(f"    action_type={t.get('action_type')}")
    print(f"    source={t.get('source_text')!r}")
print("\n=== DECISIONS ===")
for d in res.get("decisions") or []:
    print("-", d)
print("\n=== RISKS ===")
for r in res.get("risks") or []:
    print("-", r)
print("\n=== PENDINGS ===")
for p in res.get("pendings") or []:
    print("-", p)

# 清理：force delete
if mid:
    req2 = urllib.request.Request(f"http://127.0.0.1:8765/api/meetings/{mid}?force=1", method="DELETE")
    try:
        urllib.request.urlopen(req2, timeout=30)
        print("\n[cleanup] meeting", mid, "deleted")
    except Exception as e:
        print("\n[cleanup] fail:", e)
