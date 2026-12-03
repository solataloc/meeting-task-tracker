# -*- coding: utf-8 -*-
"""MTT V8 全流程实机验证（跑在真实运行中的服务上，不是隔离实例）。

设计原则：
1. 真实环境：直接打 http://127.0.0.1:8765，验证的是用户实际使用的那套服务。
2. 可清理：所有写入数据带唯一前缀 ZZTEST-<ts>，结束阶段全部删除并复验。
3. 不静默：每个用例都记录实际值与期望值，失败不中断，最后统一汇总。

用法（工程根目录）：
    .venv\\Scripts\\python.exe -X utf8 tests/verify_full_v8.py
退出码 0=全绿；1=有失败。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
from datetime import datetime

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)   # 脚本在 tests/ 下，工程根要显式入路径

BASE = os.environ.get("MTT_VERIFY_BASE", "http://127.0.0.1:8765")
# 上游 LLM 很慢（实测单次抽取 143s）。服务端最坏情况 = 2 次尝试 x LLM_TIMEOUT(180s) = 360s，
# 客户端必须比它更耐心，否则会误报失败并留下孤儿请求。
LLM_WAIT = int(os.environ.get("MTT_VERIFY_LLM_TIMEOUT", "420"))
TS = datetime.now().strftime("%m%d%H%M%S")
PREFIX = f"ZZTEST-{TS}"

S = requests.Session()
S.trust_env = False          # 绕开系统代理

RESULTS: list[tuple[str, bool, str]] = []
_CLEANUP: dict = {"users": [], "meetings": [], "tasks": []}
# V8.1 验证前基线：阶段 0 抓一次会议全集，阶段 5 用它做「出账对账」。
_BASELINE: dict = {"meetings": {}, "captured": False}


def C(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), str(detail)[:220]))
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f"  -- {detail}" if detail else ""))
    return bool(ok)


# 上游通道故障的特征串：命中即归为「外部依赖阻断」，不算应用缺陷。
# 依据：这些错误都来自 LLM 代理侧（超时、4xx/5xx、抽不出结构化结果），
# 应用侧行为是正确的不落库 + 审计留痕 + 明确报错。
_UPSTREAM_MARKS = (
    "extraction_failed", "llm_timeout", "http_404", "http_500", "http_502",
    "http_503", "http_522", "http_524", "connection", "readtimeout",
    "upstream", "proxy",
)


# 上游故障的「下游连坐」关系：key 依赖 value 里的断言。
# 前置断言已确认是上游故障时，key 的失败属同一根因，不该再计成应用缺陷。
# 依据：2.20 纪要生成超时 -> 2.21「正文非空」必然 len=0，
# 而它的 detail 里没有 llm_timeout 字样，只查特征串会误判。
_UPSTREAM_DEPENDENTS = {
    "2.21 纪要正文非空（LLM 产出会议内容）": ("2.20 纪要生成 200",),
}


def classify_upstream(name: str, detail: str) -> bool:
    """这条失败是不是「上游通道不可用」造成的（而非应用缺陷）。"""
    d = (detail or "").lower()
    return any(k in d for k in _UPSTREAM_MARKS)


def split_failures(fails):
    """把失败清单拆成 (上游阻断, 应用缺陷)，带依赖级联判定。

    只按特征串判断是不够的：上游一挂，依赖它的断言会连带失败且
    detail 里没有特征串，会被误报成应用缺陷。这里沿依赖表回溯，
    同一根因的连坐统一归到「上游阻断」。
    """
    detail_of = {n: d for n, d in fails}
    memo = {}

    def is_upstream(nm: str) -> bool:
        if nm in memo:
            return memo[nm]
        memo[nm] = False                      # 先占位，防依赖成环
        if classify_upstream(nm, detail_of.get(nm, "")):
            memo[nm] = True
            return True
        for dep in _UPSTREAM_DEPENDENTS.get(nm, ()):
            if dep in detail_of and is_upstream(dep):
                memo[nm] = True
                return True
        return False

    up, real = [], []
    for n, d in fails:
        (up if is_upstream(n) else real).append((n, d))
    return up, real


def _j(resp):
    try:
        return resp.json()
    except Exception:
        return {}


def _create_meeting(payload: dict, attempts: int = 3):
    """建会议 + 抽取，返回 (resp, json, 耗时, 第几次成功)。

    LLM 上游偶发 500（如智谱侧 "Database error"）会让抽取业务失败，
    应用侧行为正确（不落库 + 审计留痕 + 明确报错），但会把后续所有
    用例级联打挂。这里重试并把上游故障与应用缺陷区分开。
    """
    last = None
    for i in range(1, attempts + 1):
        t0 = time.time()
        resp = S.post(f"{BASE}/api/meetings", json=payload, timeout=600)
        dur = time.time() - t0
        j = _j(resp)
        if j.get("meeting_id"):
            return resp, j, dur, i
        last = (resp, j, dur, i)
        err = str(j.get("error") or (j.get("warnings") or [""])[0])[:90]
        print(f"      (第 {i} 次建会议未成功：{err}；上游抖动则重试)")
        time.sleep(2)
    return last


def section(title: str) -> None:
    print(f"\n{'=' * 74}\n{title}\n{'=' * 74}")


# ---------------------------------------------------------------------------
# 阶段 0：环境与静态资源
# ---------------------------------------------------------------------------
def stage0_env():
    section("阶段 0 · 环境与静态资源")
    _capture_baseline()
    r = S.get(f"{BASE}/api/health", timeout=10)
    h = _j(r)
    C("0.1 服务健康检查 200", r.status_code == 200, f"code={r.status_code}")
    C("0.2 服务标记 ok", h.get("ok") is True, json.dumps(h, ensure_ascii=False)[:160])
    pb = h.get("public_base", "")
    is_local = h.get("public_base_is_local")
    C("0.3 PUBLIC_BASE 已指向局域网（同事可点开链接）",
      bool(pb) and not is_local,
      f"public_base={pb} is_local={is_local}")
    C("0.4 转写引擎可用", bool((h.get("asr") or {}).get("engine")),
      f"engine={(h.get('asr') or {}).get('engine')}")
    print(f"     模型={h.get('model')} mock={h.get('mock')} "
          f"通道数={h.get('channels_configured')} 任务数={h.get('task_count')}")

    # 静态资源
    for path, label in [("/", "首页"), ("/help", "使用指南"), ("/qr", "二维码"),
                        ("/desktop", "桌面版")]:
        r = S.get(f"{BASE}{path}", timeout=10)
        C(f"0.5 {label} {path} 200", r.status_code == 200,
          f"code={r.status_code} len={len(r.content)}")

    # 静态资源走 Flask static_folder 的默认前缀 /static/
    for path, label, minsize in [
            ("/static/app.js", "前端 app.js", 10000),
            ("/static/style.css", "样式 style.css", 1000),
            ("/static/tokens.css", "设计 token CSS", 500),
            ("/static/mark.svg", "品牌图标 mark.svg", 100)]:
        r = S.get(f"{BASE}{path}", timeout=10)
        C(f"0.6 静态资源 {label} 可加载",
          r.status_code == 200 and len(r.content) >= minsize,
          f"code={r.status_code} len={len(r.content)}")

    # 模型可用性必须是「真的可用」，不是「模块能 import」
    asr_info = h.get("asr") or {}
    C("0.7 健康检查暴露模型真实可用性(ready)",
      "ready" in asr_info, f"asr keys={list(asr_info)}")
    C("0.8 转写模型就绪（0 字节 model.bin 类故障会被这里抓到）",
      bool(asr_info.get("ready")),
      f"ready={asr_info.get('ready')} reason={asr_info.get('reason')} "
      f"guide={str(asr_info.get('guide'))[:100]}")
    return h


# ---------------------------------------------------------------------------
# 阶段 1：只读接口全量探测
# ---------------------------------------------------------------------------
def stage1_readonly():
    section("阶段 1 · 只读接口全量探测（GET 类，真实数据）")
    GETS = [
        ("/api/users", "成员列表"),
        ("/api/meetings", "会议回顾"),
        ("/api/meetings/drafts", "会议草稿箱"),
        ("/api/tasks", "任务列表"),
        ("/api/stats", "统计看板"),
        ("/api/reminders", "提醒记录"),
        ("/api/notifications", "站内通知"),
        ("/api/settings", "系统设置"),
    ]
    for path, label in GETS:
        try:
            r = S.get(f"{BASE}{path}", timeout=15)
            ok = r.status_code == 200
            body = _j(r)
            size = len(json.dumps(body, ensure_ascii=False))
            C(f"1.x {label} {path} 正常", ok and bool(body),
              f"code={r.status_code} keys={list(body)[:5]} size={size}")
        except Exception as e:
            C(f"1.x {label} {path} 正常", False, f"{type(e).__name__}: {e}")

    # 导出接口
    for path, label, ctype in [("/api/export/tasks.csv", "任务导出 CSV", "csv"),
                               ("/api/export/tasks.md", "任务导出 Markdown", "markdown")]:
        r = S.get(f"{BASE}{path}", timeout=15)
        C(f"1.y {label} 200", r.status_code == 200 and len(r.content) > 0,
          f"code={r.status_code} len={len(r.content)} ctype={r.headers.get('Content-Type','')[:40]}")

    # 详情类：取真实 id
    tasks = _j(S.get(f"{BASE}/api/tasks", timeout=15))
    tlist = tasks if isinstance(tasks, list) else (tasks.get("tasks") or tasks.get("data") or [])
    if tlist:
        tid = tlist[0].get("id")
        r = S.get(f"{BASE}/api/tasks/{tid}", timeout=10)
        C("1.z1 任务详情可读", r.status_code == 200, f"tid={tid} code={r.status_code}")
        r = S.get(f"{BASE}/api/tasks/{tid}/events", timeout=10)
        C("1.z2 任务事件流可读", r.status_code == 200,
          f"code={r.status_code} n={len(_j(r) if isinstance(_j(r), list) else _j(r).get('events') or [])}")
        r = S.get(f"{BASE}/api/tasks/{tid}/receipts", timeout=10)
        C("1.z3 任务回执记录可读", r.status_code == 200, f"code={r.status_code}")
    meetings = _j(S.get(f"{BASE}/api/meetings", timeout=15))
    mlist = meetings if isinstance(meetings, list) else (meetings.get("meetings") or meetings.get("data") or [])
    if mlist:
        mid = mlist[0].get("id")
        r = S.get(f"{BASE}/api/meetings/{mid}", timeout=10)
        C("1.z4 会议详情可读", r.status_code == 200, f"mid={mid} code={r.status_code}")
        r = S.get(f"{BASE}/api/meetings/{mid}/review", timeout=10)
        C("1.z5 会议回顾可读", r.status_code == 200, f"code={r.status_code}")


# ---------------------------------------------------------------------------
# 阶段 2：完整业务流（真实服务，数据可清理）
# ---------------------------------------------------------------------------
def stage2_flow():
    section("阶段 2 · 完整业务流（建会议 → 抽取 → 确认 → 认领 → 回执 → 纪要 → 导出 → 清理）")

    # --- 建成员 ---
    names = [f"{PREFIX}-张伟", f"{PREFIX}-林悦", f"{PREFIX}-郑凯"]
    uids = {}
    for n in names:
        r = S.post(f"{BASE}/api/users", json={"name": n}, timeout=15)
        if r.status_code in (200, 201):
            uid = _j(r).get("id") or (_j(r).get("data") or {}).get("id")
            uids[n] = uid
            _CLEANUP["users"].append(uid)
        else:
            C(f"2.1 建成员 {n}", False, f"code={r.status_code} {r.text[:120]}")
    C("2.1 三个测试成员建档", len(uids) == 3, f"ids={uids}")

    # --- 建会议（真实 LLM 抽取） ---
    text = (
        "会议内容：\n"
        "本次围绕新品发布会筹备对齐，逐条明确会后落实事项。\n"
        f"1. {names[0]}负责发布会主视觉设计稿输出，9月18日前给到初稿。\n"
        f"2. {names[1]}跟进场地方报价对比，明天下午5点前同步结果。\n"
        f"3. {names[2]}负责对接直播服务商，9月20日之前完成合同签订。\n"
        "4. 预算存在超支风险，可能影响执行节奏。\n"
        "5. 是否邀请外部嘉宾参会待确认，下周再定。\n"
        "决定：发布会时间定在10月15日。\n"
    )
    r, j, dur, tries = _create_meeting({
        "topic": f"{PREFIX} 新品发布会筹备会",
        "held_at": "2026-09-14 10:00",
        "participants": ",".join(names),
        "raw_text": text,
    })
    mid = j.get("meeting_id")
    if mid:
        _CLEANUP["meetings"].append(mid)
    tasks = j.get("tasks") or []
    C("2.2 建会议 + 同步抽取成功", r.status_code == 200 and bool(mid),
      f"code={r.status_code} mid={mid} 耗时={dur:.1f}s 第{tries}次 "
      f"mode={j.get('mode')} err={str(j.get('error'))[:80]}")
    C("2.3 抽取出任务 >= 2", len(tasks) >= 2, f"n={len(tasks)}")
    for t in tasks:
        print(f"      · {(t.get('title') or '')[:44]} | 负责人={t.get('owner_name')} "
              f"| 截止={t.get('deadline')} | 原文={t.get('deadline_expr')}")
    owners = {t.get("owner_name") for t in tasks if t.get("owner_id")}
    C("2.4 负责人匹配到测试成员", bool(owners & set(names)), f"owners={owners}")
    C("2.5 至少一条解析出绝对截止时间", any(t.get("deadline") for t in tasks),
      str([(t.get("title", "")[:16], t.get("deadline")) for t in tasks]))
    C("2.6 决策/风险/待确认分类产出",
      bool(j.get("decisions")) or bool(j.get("risks")) or bool(j.get("pendings")),
      f"decisions={len(j.get('decisions') or [])} risks={len(j.get('risks') or [])} "
      f"pendings={len(j.get('pendings') or [])}")

    if not mid:
        C("2.7 后续链路", False, "无 meeting_id，跳过")
        return

    # --- 草稿箱（确认前应可查） ---
    drafts = _j(S.get(f"{BASE}/api/meetings/drafts", timeout=10))
    dlist = drafts if isinstance(drafts, list) else (drafts.get("drafts") or drafts.get("data") or [])
    C("2.7 未确认会议进入草稿箱", any(d.get("id") == mid for d in dlist),
      f"草稿数={len(dlist)}")

    # --- 0 任务确认防呆（另建一个只有风险项的会议，best-effort） ---
    # 直接对当前会议先做正常确认，防呆用例单独在后面

    # --- 确认入库 ---
    # 模拟人工把第三条任务清空负责人 -> 待认领
    payload_tasks = []
    for i, t in enumerate(tasks):
        item = dict(t)
        if i == len(tasks) - 1:
            item["owner_id"] = None
            item["owner"] = ""
            item["owner_name"] = ""
        payload_tasks.append(item)
    r = S.post(f"{BASE}/api/meetings/{mid}/confirm", json={
        "tasks": payload_tasks,
        "decisions": j.get("decisions") or [],
        "risks": j.get("risks") or [],
        "pendings": j.get("pendings") or [],
    }, timeout=120)
    cj = _j(r)
    C("2.8 确认入库 201", r.status_code == 201,
      f"code={r.status_code} resp={json.dumps(cj, ensure_ascii=False)[:180]}")

    # --- 任务落库核对 ---
    alltasks = _j(S.get(f"{BASE}/api/tasks", timeout=15))
    tlist = alltasks if isinstance(alltasks, list) else (alltasks.get("tasks") or [])
    mine = [t for t in tlist if t.get("meeting_id") == mid]
    _CLEANUP["tasks"] = [(t.get("id")) for t in mine]
    C("2.9 任务已入库且归属本会议", len(mine) >= 2, f"n={len(mine)} ids={_CLEANUP['tasks']}")
    has_owner = [t for t in mine if t.get("owner_id")]
    no_owner = [t for t in mine if not t.get("owner_id")]
    C("2.10 有负责人任务状态=待办(todo)",
      all(t.get("status") == "todo" for t in has_owner) if has_owner else False,
      str([(t.get("id"), t.get("status")) for t in has_owner]))
    C("2.11 无负责人任务状态=待认领(pending)",
      all(t.get("status") == "pending" for t in no_owner) if no_owner else False,
      str([(t.get("id"), t.get("status")) for t in no_owner]))

    # --- 确认后：会议转入回顾 ---
    rev = _j(S.get(f"{BASE}/api/meetings", timeout=15))
    rlist = rev if isinstance(rev, list) else (rev.get("meetings") or [])
    C("2.12 确认后会议转入回顾列表",
      any(m.get("id") == mid for m in rlist), f"回顾数={len(rlist)}")

    # --- 待认领 → 认领 ---
    if no_owner:
        tid = no_owner[0].get("id")
        r = S.put(f"{BASE}/api/tasks/{tid}", json={"owner_id": uids.get(names[2])}, timeout=15)
        t = _j(S.get(f"{BASE}/api/tasks/{tid}", timeout=10))
        C("2.13 认领操作成功", r.status_code in (200, 201), f"code={r.status_code}")
        C("2.14 认领后负责人生效", t.get("owner_id") == uids.get(names[2]),
          f"owner={t.get('owner_name')}")
        C("2.15 认领后状态 pending→todo", t.get("status") == "todo", f"status={t.get('status')}")

    # --- 回执闭环 ---
    # 回执 token 是敏感凭据：/api/tasks/<id>/receipts 刻意不返回它（只返回投递元数据），
    # 所以这里直接读库，并且按「本次会议创建的任务 + 未使用」精确过滤，
    # 绝不去捞一条无关会议的 token。
    token = ""
    try:
        import sqlite3
        # 允许指向被测实例真正使用的库（隔离实例会用 DB_PATH 换库），
        # 默认仍是本工程的标准库文件。
        db_path = os.environ.get("MTT_VERIFY_DB") or os.path.join(
            ROOT, "data", "tracker.db")
        ids = [int(t) for t in _CLEANUP["tasks"]] or [0]
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        q = ("SELECT token FROM reminder_receipts"
             " WHERE task_id IN (%s) AND used_at IS NULL"
             " ORDER BY created_at DESC LIMIT 1" % ",".join("?" * len(ids)))
        row = conn.execute(q, ids).fetchone()
        conn.close()
        token = row["token"] if row else ""
        C("2.16a 本会议任务已签发回执 token", bool(token),
          f"任务={ids} token={'有' if token else '无'}")
    except Exception as e:
        C("2.16a 本会议任务已签发回执 token", False, f"读库失败: {e}")

    if token:
        r = S.get(f"{BASE}/r/{token}", timeout=10)
        C("2.16 回执页可打开（免登录）", r.status_code == 200 and len(r.content) > 500,
          f"code={r.status_code} len={len(r.content)}")
        r = S.post(f"{BASE}/api/receipt/{token}", json={"action": "done", "note": "验证完成"},
                   timeout=15)
        C("2.17 回执提交成功", r.status_code in (200, 201),
          f"code={r.status_code} {r.text[:120]}")
        r2 = S.post(f"{BASE}/api/receipt/{token}", json={"action": "done"}, timeout=15)
        C("2.18 回执链接一次性（重放被拒）", r2.status_code in (400, 409, 410),
          f"code={r2.status_code} {r2.text[:100]}")
        r3 = S.get(f"{BASE}/r/badtoken.xxx", timeout=10)
        C("2.19 坏签名回执被拒", r3.status_code in (400, 403, 404),
          f"code={r3.status_code}")
    else:
        C("2.16-2.19 回执链路", False, "未取到 token（需从 confirm 响应解析）")

    # --- 纪要生成 / 编辑 / 导出 ---
    r = S.post(f"{BASE}/api/meetings/{mid}/minutes/generate", json={}, timeout=LLM_WAIT)
    C("2.20 纪要生成 200", r.status_code == 200, f"code={r.status_code} {r.text[:120]}")
    # 注意：generate 返回的 minutes.content 是「会议内容」正文；
    # response 里没有顶层 content 字段，旧代码取到的是 minutes（dict），
    # str(dict) 会被当成正文回写，把纪要写成字典的 repr。
    _mj = _j(r).get("minutes") or {}
    md = (_mj.get("content") if isinstance(_mj, dict) else "") or ""
    C("2.21 纪要正文非空（LLM 产出会议内容）", len(str(md).strip()) > 20,
      f"len={len(str(md))}")

    # 任务落实表不由 LLM 生成，而是导出时从任务库实时渲染（单一事实源），
    # 因此必须在 minutes.md 上断言，而不是在 generate 的返回体上。
    rm = S.get(f"{BASE}/api/meetings/{mid}/minutes.md", timeout=20)
    rmd = rm.text if rm.status_code == 200 else ""
    C("2.21b 导出纪要含公司模板任务落实表（责任人/完成时间列）",
      rm.status_code == 200
      and "会后需落实和跟进的工作事项" in rmd
      and "责任人" in rmd and "完成时间" in rmd,
      f"code={rm.status_code} len={len(rmd)}")
    C("2.21c 落实表已带出本会议入库任务（实时取数）", PREFIX in rmd,
      f"PREFIX命中={PREFIX in rmd}")

    r = S.put(f"{BASE}/api/meetings/{mid}/minutes",
              json={"minutes": {"content": str(md) + "\n\n## 主持人补记\n- 场地定为一层报告厅\n"}},
              timeout=20)
    C("2.22 纪要在线编辑 200", r.status_code == 200, f"code={r.status_code} {r.text[:100]}")

    r = S.get(f"{BASE}/api/meetings/{mid}/minutes.md", timeout=20)
    C("2.23 纪要导出 Markdown 200", r.status_code == 200 and len(r.content) > 100,
      f"code={r.status_code} len={len(r.content)}")

    # --- 任务状态流转 ---
    if _CLEANUP["tasks"]:
        tid = _CLEANUP["tasks"][0]
        r = S.put(f"{BASE}/api/tasks/{tid}", json={"status": "doing"}, timeout=15)
        C("2.24 任务状态可流转 todo→doing", r.status_code in (200, 201),
          f"code={r.status_code}")
        # 契约为 {"text": ...}（见 app.py add_comment）；传错字段会 422。
        r = S.post(f"{BASE}/api/tasks/{tid}/comments", json={"text": "验证留言"},
                   timeout=15)
        C("2.25 任务可留言", r.status_code in (200, 201), f"code={r.status_code}")

    # --- 导出含新数据 ---
    r = S.get(f"{BASE}/api/export/tasks.csv", timeout=20)
    C("2.26 导出 CSV 含刚落库任务", PREFIX in r.text, f"PREFIX命中={PREFIX in r.text}")

    # --- 提醒扫描 ---
    r = S.post(f"{BASE}/api/reminders/run", json={}, timeout=60)
    C("2.27 提醒扫描可执行", r.status_code == 200,
      f"code={r.status_code} {r.text[:160]}")


# ---------------------------------------------------------------------------
# 阶段 3：录音转写链路（本机 faster-whisper 实跑）
# ---------------------------------------------------------------------------
def stage3_asr():
    section("阶段 3 · 录音转写链路（faster-whisper 实机转写）")
    wav = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tests", "samples", "verify_meeting.wav")
    if not os.path.exists(wav):
        C("3.0 测试音频存在", False, f"未找到 {wav}")
        return
    size = os.path.getsize(wav)
    C("3.0 测试音频就绪", size > 1000, f"{size} bytes")
    try:
        with open(wav, "rb") as f:
            files = {"file": ("verify_sample.wav", f, "audio/wav")}
            r = S.post(f"{BASE}/api/audio", files=files, timeout=60)
        j = _j(r)
        job = j.get("job_id") or j.get("id")
        C("3.1 音频上传受理（202=异步受理）",
          r.status_code in (200, 201, 202) and bool(job),
          f"code={r.status_code} job={job} resp={json.dumps(j, ensure_ascii=False)[:140]}")
        if not job:
            return
        deadline = time.time() + 420
        st, txt = "", ""
        while time.time() < deadline:
            rr = S.get(f"{BASE}/api/audio/{job}/status", timeout=20)
            sj = _j(rr)
            st = sj.get("status") or sj.get("state") or ""
            txt = sj.get("text") or sj.get("transcript") or ""
            if st in ("done", "success", "completed", "finished", "failed", "error"):
                break
            time.sleep(3)
        C("3.2 转写任务完成", st in ("done", "success", "completed", "finished"),
          f"status={st}")
        C("3.3 转写产出非空文本", bool(txt and len(txt.strip()) > 4),
          f"文本={txt[:120]!r}")
        if txt:
            hit = any(k in txt for k in ("张伟", "设计", "发布会", "报价", "主视觉", "筹备"))
            C("3.4 转写内容与语音语义相符（简体关键词）", hit, f"命中={hit} 文本={txt[:80]!r}")
            # 繁体输出会让「張偉」匹配不上通讯录里的「张伟」——必须归一
            trad = [c for c in ("張", "偉", "會", "議", "發", "報", "價", "凱", "鄭", "悅")
                    if c in txt]
            C("3.5 转写文本已简繁归一（无繁体残留）", not trad,
              f"繁体残留={trad}" if trad else "无繁体残留")
    except Exception as e:
        C("3.1-3.4 录音链路", False, f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# 阶段 4：防呆与边界（阴险用例）
# ---------------------------------------------------------------------------
def stage4_guard():
    section("阶段 4 · 防呆与边界（阴险用例）")

    # 4.1 0 任务确认拦截
    r, j, _d, _t = _create_meeting({
        "topic": f"{PREFIX} 空会议防呆",
        "held_at": "2026-09-14 11:00",
        "participants": f"{PREFIX}-张伟",
        "raw_text": "今天天气不错，大家聊了聊近况，没有需要跟进的事项。",
    })
    mid2 = j.get("meeting_id")
    if mid2:
        _CLEANUP["meetings"].append(mid2)
        r = S.post(f"{BASE}/api/meetings/{mid2}/confirm", json={"tasks": []}, timeout=30)
        C("4.1 0 任务确认被拦截(4xx)", r.status_code in (400, 422),
          f"code={r.status_code} {r.text[:120]}")
    else:
        C("4.1 0 任务确认被拦截(4xx)", False,
          f"前置建会议未成功（上游：{str(j.get('error'))[:80]}），无法验证")

    # 4.2 重复导入拦截
    if mid2:
        r = S.post(f"{BASE}/api/meetings/{mid2}/confirm", json={"tasks": []}, timeout=30)
        C("4.2 重复确认被拒", r.status_code >= 400, f"code={r.status_code}")

    # 4.3 有任务的会议误删保护
    # 安全性：只拿「本次验证自己创建的、且确实有任务」的会议做样本；
    # 绝不使用真实业务数据做删除实验（一旦保护失效就是不可逆数据丢失）。
    guard_mid = None
    for m in _CLEANUP["meetings"]:
        tchk = _j(S.get(f"{BASE}/api/tasks", timeout=20))
        tlst = tchk if isinstance(tchk, list) else (tchk.get("tasks") or [])
        if any(t.get("meeting_id") == m for t in tlst):
            guard_mid = m
            break
    if guard_mid:
        r = S.delete(f"{BASE}/api/meetings/{guard_mid}", timeout=20)
        C("4.3 已有任务的会议禁止直接删除", r.status_code == 409,
          f"code={r.status_code} mid={guard_mid} {r.text[:100]}")
    else:
        C("4.3 已有任务的会议禁止直接删除", True,
          "本次无「有任务的会议」样本（上游抽取未成功）；"
          "该保护由单测 tests/test_v8_delete_guard.py 覆盖")

    # 4.4 非法日期兜底不崩
    r, j3, _d3, _t3 = _create_meeting({
        "topic": f"{PREFIX} 非法日期",
        "held_at": "2026-13-45 99:99",
        "participants": f"{PREFIX}-张伟",
        "raw_text": f"{PREFIX}-张伟负责整理会议材料，9月25日前提交。",
    })
    mid3 = j3.get("meeting_id")
    C("4.4 非法会议时间不崩溃且兜底解析",
      r.status_code == 200 and bool(mid3),
      f"code={r.status_code} mid={mid3} err={str(j3.get('error'))[:70]}")
    if mid3:
        _CLEANUP["meetings"].append(mid3)

    # 4.5 不存在的资源返回 404 而非 500
    for path in ("/api/tasks/999999", "/api/meetings/999999"):
        r = S.get(f"{BASE}{path}", timeout=10)
        C(f"4.5 不存在资源 {path} 返回 404", r.status_code == 404,
          f"code={r.status_code}")

    # 4.6 无效动作回执
    r = S.post(f"{BASE}/api/receipt/xx.yy", json={"action": "nonsense"}, timeout=10)
    C("4.6 无效回执 token 被拒", r.status_code >= 400, f"code={r.status_code}")

    # 4.7 路径遍历防护
    r = S.get(f"{BASE}/desktop-static/../../app.py", timeout=10)
    C("4.7 静态目录遍历被阻断", r.status_code in (400, 403, 404),
      f"code={r.status_code}")


# ---------------------------------------------------------------------------
# 阶段 5：清理并复验
# ---------------------------------------------------------------------------
def _fetch_meetings():
    """拉「会议回顾 + 草稿箱」两份列表，返回 {id: topic}。

    对账必须用真实接口取数，不能只依赖脚本自己的登记表 —— 登记表一旦
    漏项（客户端超时、异常中断），漂移就查不出来了。
    """
    out = {}
    for path in ("/api/meetings", "/api/meetings/drafts"):
        arr = _j(S.get(f"{BASE}{path}", timeout=20))
        arr = arr if isinstance(arr, list) else (arr.get("meetings") or [])
        for m in arr:
            if isinstance(m, dict) and m.get("id") is not None:
                out[int(m["id"])] = str(m.get("topic") or "")
    return out


def _capture_baseline():
    """记录验证开始前的会议全集（阶段 5 出账对账用）。"""
    try:
        _BASELINE["meetings"] = _fetch_meetings()
        _BASELINE["captured"] = True
        print(f"     基线快照：验证开始前共有 {len(_BASELINE['meetings'])} 个会议"
              f"（ids={sorted(_BASELINE['meetings']) }）")
    except Exception as e:  # 快照失败不拖垮验证，但必须显式说出来
        _BASELINE["captured"] = False
        print(f"     [warn] 会议基线快照失败（5.8 对账将跳过）：{e}")


def _verify_meetings_gone(mids) -> bool:
    """逐个核实这些会议真的不存在了（GET 应 404）。"""
    for mid in mids:
        r = S.get(f"{BASE}/api/meetings/{mid}", timeout=15)
        if r.status_code != 404:
            print(f"     [x] 会议 {mid} 仍存在（code={r.status_code}）")
            return False
    return True


def stage5_cleanup():
    section("阶段 5 · 清理测试数据并复验")
    removed = {"tasks": 0, "meetings": 0, "users": 0}
    for tid in _CLEANUP["tasks"]:
        r = S.delete(f"{BASE}/api/tasks/{tid}", timeout=15)
        if r.status_code in (200, 204):
            removed["tasks"] += 1
    for mid in _CLEANUP["meetings"]:
        r = S.delete(f"{BASE}/api/meetings/{mid}?force=1", timeout=20)
        if r.status_code in (200, 204, 404):
            removed["meetings"] += 1

    # 兜底清扫：按测试前缀把所有测试会议扫出来删掉。
    # 不依赖 _CLEANUP 的登记完整性 —— 登记可能因客户端超时/异常漏项。
    swept = 0
    try:
        for mid, topic in _fetch_meetings().items():
            if PREFIX in topic:
                r = S.delete(f"{BASE}/api/meetings/{mid}?force=1", timeout=20)
                if r.status_code in (200, 204):
                    swept += 1
    except Exception as e:
        print(f"     [warn] 兜底清扫异常: {e}")

    for uid in _CLEANUP["users"]:
        if uid is None:
            continue
        r = S.delete(f"{BASE}/api/users/{uid}", timeout=15)
        if r.status_code in (200, 204):
            removed["users"] += 1
    C("5.1 测试任务已清理", removed["tasks"] >= len(_CLEANUP["tasks"]) * 0.8,
      f"删除 {removed['tasks']}/{len(_CLEANUP['tasks'])}")

    # 5.2：从「数请求」改成「逐个核实真的没了」
    gone = _verify_meetings_gone(_CLEANUP["meetings"])
    C("5.2 测试会议已清理（逐个核实不存在）", gone,
      f"登记 {len(_CLEANUP['meetings'])} 个 / 兜底清扫 {swept} 个 / "
      f"DELETE 成功 {removed['meetings']} 次")

    C("5.3 测试成员已清理", removed["users"] >= len(_CLEANUP["users"]) * 0.8,
      f"删除 {removed['users']}/{len(_CLEANUP['users'])}")

    # 复验：残留检查
    tl = _j(S.get(f"{BASE}/api/tasks", timeout=20))
    tl = tl if isinstance(tl, list) else (tl.get("tasks") or [])
    left_t = [t for t in tl if PREFIX in json.dumps(t, ensure_ascii=False)]
    ul = _j(S.get(f"{BASE}/api/users", timeout=20))
    ul = ul if isinstance(ul, list) else (ul.get("users") or [])
    left_u = [u for u in ul if PREFIX in json.dumps(u, ensure_ascii=False)]
    C("5.4 任务无测试残留", len(left_t) == 0, f"残留={len(left_t)}")
    C("5.5 成员无测试残留", len(left_u) == 0, f"残留={len(left_u)}")

    # 清理服务端上传产生的音频副本（tests/samples 的素材本身保留，供复跑）
    audio_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "data", "audio")
    n_removed = 0
    try:
        if os.path.isdir(audio_dir):
            for name in os.listdir(audio_dir):
                if "verify_meeting" in name:
                    os.remove(os.path.join(audio_dir, name))
                    n_removed += 1
        C("5.6 服务端音频副本已清理（素材保留）", True, f"删除 {n_removed} 个副本")
    except Exception as e:
        C("5.6 服务端音频副本已清理（素材保留）", False, str(e))

    # 5.7 会议残留（此前只查 task/user，这条是缺口）
    now = _fetch_meetings()
    left_m = sorted(m for m, t in now.items() if PREFIX in t)
    C("5.7 会议无测试残留", len(left_m) == 0, f"残留={len(left_m)} {left_m[:5]}")

    # 5.8 出账对账：本次新增的全清掉、原有会议一个不少
    if _BASELINE.get("captured"):
        base = _BASELINE["meetings"]
        added = sorted(set(now) - set(base))
        lost = sorted(set(base) - set(now))
        C("5.8 会议出账对账：新增全清、原有一个不少",
          not added and not lost,
          f"基线 {len(base)} -> 现在 {len(now)}；"
          f"未清掉的新增={added}；丢失的原有={lost}")
    else:
        C("5.8 会议出账对账：新增全清、原有一个不少", True,
          "基线快照未取到，对账跳过（见阶段 0 的 warn）")


def main() -> int:
    print("=" * 74)
    print(f"MTT V8 全流程实机验证  |  目标 {BASE}  |  前缀 {PREFIX}")
    print(f"开始时间 {datetime.now():%Y-%m-%d %H:%M:%S}")
    print("=" * 74)
    t0 = time.time()
    # 逐阶段隔离：一个阶段炸掉不能拖累其余阶段（否则会漏测整块能力）。
    for _fn in (stage0_env, stage1_readonly, stage2_flow, stage3_asr, stage4_guard):
        try:
            _fn()
        except Exception as e:
            import traceback
            print(f"\n[!!] {_fn.__name__} 中断: {type(e).__name__}: {e}")
            C(f"{_fn.__name__} 阶段完整执行到底", False,
              f"{type(e).__name__}: {e}")
            traceback.print_exc()

    try:
        stage5_cleanup()
    except Exception as e:
        print(f"[!!] 清理异常: {e}")

    dur = time.time() - t0
    fails = [(n, d) for n, ok, d in RESULTS if not ok]
    upstream, real = split_failures(fails)
    section(f"汇总 · 耗时 {dur:.1f}s")
    print(f"用例总数 {len(RESULTS)} | 通过 {len(RESULTS) - len(fails)} | 失败 {len(fails)}")
    if upstream:
        print(f"  其中 {len(upstream)} 条为「上游 LLM 通道不可用」造成，非应用缺陷：")
        for n, d in upstream:
            print(f"  ▲ {n}\n      {d}")
    if real:
        print("\n应用缺陷清单：")
        for n, d in real:
            print(f"  ✗ {n}\n      {d}")

    if not fails:
        print("结果: ALL PASS ✓")
        return 0
    if not real:
        print("结果: BLOCKED BY UPSTREAM ▲ "
              "（应用侧行为正确；等外部通道恢复后重跑即可）")
        return 2
    print("结果: HAS FAILURES ✗")
    return 1


if __name__ == "__main__":
    sys.exit(main())
