# -*- coding: utf-8 -*-
"""L1（企微链接回执闭环）端到端验收 —— 对应《企微提醒与督促闭环_实施方案.md》§7。

前置：服务已在 127.0.0.1:8765 运行（python app.py）。
覆盖：回执签发/消费/作废、绑定接口、策略接口、提醒引擎手动触发、
      提醒日志、安静时段跳过、幂等、脱敏（webhook key 不出现在任何响应）。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8765"
RESULTS = []
UNIQUE = str(int(time.time() * 1000) % 100000)
CREATED_MEETINGS = []  # 本测试创建的会议（结束清理）


def call(method, path, body=None):
    req = urllib.request.Request(
        BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            try:
                return resp.status, (json.loads(raw) if raw.strip() else {})
            except json.JSONDecodeError:
                return resp.status, {"raw": raw}   # HTML 页面等非 JSON 响应
    except urllib.error.HTTPError as e:
        raw = e.read().decode()
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"raw": raw}


def check(name, ok, detail=""):
    RESULTS.append((name, ok, detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""))


# 1) 健康检查
st, h = call("GET", "/api/health")
check("健康检查可用", st == 200 and h.get("ok"))

# 2) 设置接口含策略与 public_base
st, s = call("GET", "/api/settings")
check("设置含 policy/flags/public_base",
      st == 200 and "policy" in s and "flags" in s and "public_base" in s,
      f"policy={s.get('policy')}")

# 3) 成员列表含绑定字段
st, users = call("GET", "/api/users")
check("成员含绑定字段", st == 200 and users and
      all(k in users[0] for k in ("wecom_userid", "mobile", "leader_id")))

# 4) 绑定更新与回读
uid = users[0]["id"]
st, r = call("PUT", f"/api/users/{uid}",
             {"wecom_userid": f"u{UNIQUE}", "mobile": "13800000000"})
st2, users2 = call("GET", "/api/users")
me = [u for u in users2 if u["id"] == uid][0]
check("成员绑定保存与回读", st == 200 and me["wecom_userid"] == f"u{UNIQUE}")

# 5) 非法手机号 422
st, r = call("PUT", f"/api/users/{uid}", {"mobile": "not-a-number"})
check("非法手机号返回 422", st == 422)

# 6) 上级自引用 422
st, r = call("PUT", f"/api/users/{uid}", {"leader_id": uid})
check("上级自引用返回 422", st == 422)

# 7) 策略保存与越界
st, r = call("PUT", "/api/settings",
             {"policy": {"overdue_interval_days": 2, "max_overdue_pushes": 3}})
st2, s2 = call("GET", "/api/settings")
check("策略保存与回读",
      st == 200 and s2["policy"]["overdue_interval_days"] == 2
      and s2["policy"]["max_overdue_pushes"] == 3)
st, r = call("PUT", "/api/settings", {"policy": {"max_overdue_pushes": 99}})
check("策略越界返回 422", st == 422)

# 8) 测试发送（未配置外部通道 -> 明确原因）
st, r = call("POST", "/api/settings/test")
check("测试发送有明确结果", st in (200, 502) and "reason" in r, f"reason={r.get('reason')}")

# 9) 造一条逾期任务
st, m = call("POST", "/api/meetings", {
    "topic": f"L1验收会-{UNIQUE}",
    "held_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    "raw_text": f"{users[0]['name']}把登录接口修完，上周五给到测试。这个优先级是 P0。",
})
check("创建验收会议", st in (200, 201) and m.get("meeting_id"))
mid = m["meeting_id"]
CREATED_MEETINGS.append(mid)
# 抽取 -> 确认入库（带 owner_id，任务即 confirmed）
owner_map = {u["name"]: u["id"] for u in users}
raw_tasks = m.get("tasks") or []
for t in raw_tasks:
    name = (t.get("owner") or t.get("owner_text") or "").strip()
    if name in owner_map:
        t["owner_id"] = owner_map[name]
st, cf = call("POST", f"/api/meetings/{mid}/confirm", {"tasks": raw_tasks})
check("抽取产出任务", st in (200, 201) and cf.get("inserted", 0) >= 1,
      f"raw={len(raw_tasks)} inserted={cf.get('inserted')}")
st, mt = call("GET", f"/api/meetings/{mid}")
tasks = mt.get("tasks") or []
tid = tasks[0]["id"]
past = (datetime.now() - timedelta(days=4)).strftime("%Y-%m-%d %H:%M:%S")
if not tasks[0].get("is_overdue"):
    st, r = call("PUT", f"/api/tasks/{tid}", {"deadline": past})
check("任务置为逾期", st == 200)

# 10) 手动触发提醒扫描：逾期命中且推送成功（inbox 通道）
st, r = call("POST", "/api/reminders/run")
check("提醒扫描逾期命中", st == 200 and r.get("overdue", 0) >= 1, f"overdue={r.get('overdue')}")
check("提醒推送成功（sent>=1）", r.get("sent", 0) >= 1, f"sent={r.get('sent')}")

# 11) 幂等：立刻复跑不重复推送
st, r2 = call("POST", "/api/reminders/run")
check("提醒幂等（复跑 sent=0）", r2.get("sent") == 0, f"sent={r2.get('sent')}")

# 12) 提醒日志可查
st, logs = call("GET", "/api/notifications?limit=50")
check("提醒日志可查", st == 200 and logs.get("items"), f"n={len(logs.get('items', []))}")
blob = json.dumps(logs, ensure_ascii=False)
check("日志中 webhook key 已脱敏", "key=693a" not in blob and "send?key=" not in blob.replace("key=***", ""))

# 13) 任务回执记录可见
st, rc = call("GET", f"/api/tasks/{tid}/receipts")
check("任务详情回执记录", st == 200 and isinstance(rc, list) and len(rc) >= 1,
      f"n={len(rc) if isinstance(rc, list) else 'err'}")

# 14) 回执页面可打开（HTML）
if isinstance(rc, list) and rc:
    st, _ = call("GET", f"/api/tasks/{tid}/receipts")
    # 取一条未使用 token：通过引擎签发的 URL 需从 DB 查——用 receipts 接口只有摘要，
    # 这里直接验证回执页路由存在性：伪造 token 应返回明确错误页而非 500
    import urllib.request as ur
    try:
        with ur.urlopen(BASE + "/r/badtoken123", timeout=10) as resp:
            body = resp.read().decode()
            code = resp.status
    except urllib.error.HTTPError as e:
        body, code = e.read().decode(), e.code
    check("伪造回执 token 有明确错误页", code in (200, 404) and "失败" in body or code == 404,
          f"http={code}")

# 15) 通过引擎直接消费一次回执（端到端）
sys.path.insert(0, ".")
import db as dbm                    # noqa: E402
from core import receipt as R       # noqa: E402
conn = dbm.get_conn()
tok = R.make_token(conn, tid)
st, page = call("GET", "/r/" + tok["token"])
check("回执页面可访问", st == 200 and "登录接口" in page or st == 200)
st, done = call("POST", f"/api/receipt/{tok['token']}", {"user": users[0]["name"], "action": "done"})
check("回执提交成功", st == 200 and done.get("ok"), f"resp={done}")
st, t2 = call("GET", f"/api/tasks/{tid}")
check("回执后任务完成", t2.get("status") == "done", f"status={t2.get('status')}")
st, again = call("POST", f"/api/receipt/{tok['token']}", {"user": "x", "action": "done"})
check("回执一次性（重复提交被拒）", st in (400, 409, 410) or not again.get("ok"),
      f"http={st}")


# ---- extras 落库闭环（防回归：LLM/规则抽到的决策/风险必须在 confirm 后可见）----
_st, _ex = call('POST', '/api/meetings', {
    'topic': 'L1验收会-extras-' + UNIQUE,
    'held_at': '2026-09-07 10:00:00',
    'raw_text': '张三：决定用新组件库统一UI，下周五前完成切换。'
                '李四：风险是旧页面兼容，需要回归验证。'
                '王五：支付接口联调本周三给结论。'
})
_ex_mid = _ex.get('meeting_id')
if _ex_mid:
    CREATED_MEETINGS.append(_ex_mid)
    check('extras 抽取：会议创建返回决策/风险',
          len(_ex.get('decisions') or []) + len(_ex.get('risks') or []) > 0,
          f"d={len(_ex.get('decisions') or [])} r={len(_ex.get('risks') or [])}")
    _st2, _cf = call('POST', f"/api/meetings/{_ex_mid}/confirm", {
        'tasks': [], 'changes': {},
        'extras': {
            'decisions': _ex.get('decisions') or [],
            'risks': _ex.get('risks') or [],
            'pendings': _ex.get('pendings') or [],
        }})
    check('extras confirm 提交成功', 200 <= _st2 < 300, f'http={_st2}')
    _st3, _det = call('GET', f'/api/meetings/{_ex_mid}')
    check('extras 落库：详情接口返回决策/风险',
          len(_det.get('decisions') or []) > 0 or len(_det.get('risks') or []) > 0,
          f"d={len(_det.get('decisions') or [])} r={len(_det.get('risks') or [])}")
else:
    check('extras 测试会议创建成功', False, f'resp={_ex}')

# ---- 清理本测试创建的会议（避免 L1 验收会污染真实数据）----
if CREATED_MEETINGS:
    cleaned, failed_clean = 0, 0
    for cmid in CREATED_MEETINGS:
        try:
            st_c, _ = call("DELETE", f"/api/meetings/{cmid}?force=1")
            if 200 <= st_c < 300:
                cleaned += 1
            else:
                failed_clean += 1
        except Exception:
            failed_clean += 1
    print(f"清理测试数据：删除 {cleaned}/{len(CREATED_MEETINGS)} 场会议"
          + (f"，失败 {failed_clean}" if failed_clean else ""))

# ---- 汇总 ----
fails = [n for n, ok, _ in RESULTS if not ok]
print()
print(f"===== L1 验收：{len(RESULTS) - len(fails)}/{len(RESULTS)} 通过 =====")
if fails:
    print("失败项：", fails)
sys.exit(1 if fails else 0)
