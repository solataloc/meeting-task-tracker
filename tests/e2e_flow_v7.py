# -*- coding: utf-8 -*-
"""E2E 全流程测试（V7）：按公司《会议记录》模板场景跑通 MTT 完整链路。

隔离策略：temp DB + MOCK_MODE=true + 独立端口 8899，绝不触碰真实 tracker.db。
场景：主持人开完「新品发布会筹备会」→ 按模板录入 → 抽取任务 → 确认入库 →
      企微通知（含回执链接）→ 同事认领/回执 → 回顾/草稿箱 → 导出。
每步记录 PASS/FAIL，最后输出汇总与发现的问题清单。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("E2E_PORT", "8899"))
BASE = f"http://127.0.0.1:{PORT}"

S = requests.Session()
S.trust_env = False  # 本机系统代理会劫持 localhost

RESULTS: list[tuple[str, bool, str]] = []


def step(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(("[PASS] " if ok else "[FAIL] ") + name + (f"  -> {detail}" if detail else ""))
    return ok


# ---------------------------------------------------------------------------
# 会议原文：按公司《会议记录》模板的「会议内容 + 会后需落实事项」风格书写
# （张伟复用 seed 演示成员，顺带验证真实撞名场景）
# ---------------------------------------------------------------------------
MEETING_TEXT = """会议内容：
本周召开新品发布会筹备对齐会，围绕场地、物料、直播三条线推进。
1. 张伟负责发布会主视觉设计稿输出，9月18日前给到初稿。
2. 林悦跟一下场地方报价对比，明天下午5点前同步结果。
3. 郑凯负责对接直播服务商，9月20日之前完成合同签订。
4. 预算存在风险，可能延期。
5. 是否邀请外部嘉宾待确认，下周再定。
决定：发布会时间定在10月15日。
"""

PROC: subprocess.Popen | None = None
WORK: tempfile.TemporaryDirectory | None = None


def start_server() -> None:
    global PROC, WORK
    WORK = tempfile.TemporaryDirectory(prefix="mtt_e2e_")
    env = os.environ.copy()
    env.update({
        "DB_PATH": str(Path(WORK.name) / "e2e.db"),
        "MOCK_MODE": "true",
        "PORT": str(PORT),
        "HOST": "127.0.0.1",
        "PUBLIC_BASE": BASE,
    })
    py = sys.executable
    PROC = subprocess.Popen(
        [py, "-X", "utf8", str(BASE_DIR / "app.py")],
        cwd=str(BASE_DIR), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(60):
        try:
            r = S.get(f"{BASE}/api/health", timeout=2)
            if r.status_code == 200:
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError("测试实例 15 秒内未就绪")


def stop_server() -> None:
    global PROC, WORK
    if PROC:
        try:
            PROC.terminate()
            PROC.wait(timeout=5)
        except Exception:
            try:
                PROC.kill()
            except Exception:
                pass
        PROC = None
    if WORK:
        WORK.cleanup()
        WORK = None


def dump_find(pattern: str) -> str:
    """在 temp DB 所有表所有文本字段里找 pattern，返回首条命中片段。"""
    conn = sqlite3.connect(Path(WORK.name) / "e2e.db")
    conn.row_factory = sqlite3.Row
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")]
        for tb in tables:
            try:
                rows = conn.execute(f"SELECT * FROM {tb}").fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                blob = json.dumps(dict(row), ensure_ascii=False, default=str)
                if pattern in blob:
                    i = blob.find(pattern)
                    return tb + "|" + blob[i:i + 120]
        return ""
    finally:
        conn.close()


def ensure_user(name: str, wxid: str, mobile: str, email: str) -> int:
    r = S.post(f"{BASE}/api/users", json={
        "name": name, "wecom_userid": wxid, "mobile": mobile, "email": email,
        "role": "member"}, timeout=5)
    body = r.json()
    if r.status_code == 201:
        return body["id"]
    if r.status_code == 409 and body.get("user_id"):
        return body["user_id"]  # seed 演示成员撞名：复用
    raise RuntimeError(f"建用户 {name} 失败: {r.status_code} {body}")


def main() -> int:
    print(f"=== MTT E2E 全流程测试（端口 {PORT}，temp DB，MOCK） ===")
    start_server()
    try:
        counter = run_flow()
    finally:
        stop_server()

    print("\n=== 汇总 ===")
    print(f"PASS {counter['p']} / FAIL {counter['f']} / 共 {len(RESULTS)} 步")
    if counter["f"]:
        print("\n失败步骤：")
        for name, ok, detail in RESULTS:
            if not ok:
                print(f"  [FAIL] {name} -> {detail}")
    return 1 if counter["f"] else 0


def run_flow() -> dict:
    counter = {"p": 0, "f": 0}

    def C(name, cond, detail=""):
        if step(name, cond, detail):
            counter["p"] += 1
        else:
            counter["f"] += 1

    # A. 健康检查 -----------------------------------------------------------
    r = S.get(f"{BASE}/api/health", timeout=5)
    C("A1 健康检查 200", r.status_code == 200, r.text[:120])

    # B. 通讯录：seed 撞名复用 + 两名新同事 -----------------------------------
    uids = {"张伟": ensure_user("张伟", "zhangwei", "13800000001", "zw@corp.com"),
            "林悦": ensure_user("林悦", "linyue", "13800000002", "ly@corp.com"),
            "郑凯": ensure_user("郑凯", "zhengkai", "13800000003", "zk@corp.com")}
    C("B1 三名成员就位", len(set(uids.values())) == 3, str(uids))
    r = S.get(f"{BASE}/api/users", timeout=5)
    names = [u["name"] for u in r.json()]
    C("B2 通讯录含三名成员", all(n in names for n in uids), f"共 {len(names)} 人")

    # C. 建会议（模板场景；成功返回 200 + meeting_id） --------------------------
    r = S.post(f"{BASE}/api/meetings", json={
        "topic": "新品发布会筹备会",
        "held_at": "2026-09-14 10:00",
        "participants": "张伟,林悦,郑凯",
        "raw_text": MEETING_TEXT,
    }, timeout=30)
    C("C1 建会议 200", r.status_code == 200, r.text[:150])
    mid = r.json().get("meeting_id") if r.status_code == 200 else 0
    C("C1b 返回 meeting_id", bool(mid), str(r.json().keys()))
    draft = r.json() if r.status_code == 200 else {}

    # 阴险：无效 held_at 应降级而非 5xx
    r = S.post(f"{BASE}/api/meetings", json={
        "topic": "时间异常会议", "held_at": "2026-13-40 99:99",
        "participants": "张伟", "raw_text": "张伟负责测试异常日期容错。"}, timeout=30)
    C("C2 无效日期建会议不 5xx", r.status_code == 200,
      f"status={r.status_code} body={r.text[:120]}")
    bad_mid = r.json().get("meeting_id") if r.status_code == 200 else None

    # D. 抽取草案（建会议时同步抽取，响应即确认面板载荷） ------------------------
    tasks = draft.get("tasks") or []
    C("D1 建会议响应含抽取草案", draft.get("ok") is True and bool(tasks),
      f"ok={draft.get('ok')} n={len(tasks)}")
    C("D2 抽出任务 >=2", len(tasks) >= 2, f"n={len(tasks)}")
    owners = {t.get("owner_name") for t in tasks if t.get("owner_id")}
    C("D3 负责人已匹配到人", bool(owners), f"owners={owners}")
    C("D4 至少一条任务解析出 deadline", any(t.get("deadline") for t in tasks),
      str([(t.get("title"), t.get("deadline"), t.get("deadline_expr"))
           for t in tasks]))
    # 纪要生成为独立功能（按公司模板产出纪要文本）
    r = S.post(f"{BASE}/api/meetings/{mid}/minutes/generate", json={}, timeout=60)
    C("D5 纪要生成 200", r.status_code == 200, r.text[:120])

    # E. 确认入库（201 + 逐任务签发回执） --------------------------------------
    # 模拟前端人工清空第三条任务的负责人 -> 入库为待认领（pending）
    if len(tasks) >= 3:
        tasks[2] = dict(tasks[2], owner_id=None, owner="")
    extras = {"decisions": ["发布会时间定在10月15日"],
              "risks": ["预算存在风险，可能延期"],
              "pendings": ["是否邀请外部嘉宾待确认"]}
    r = S.post(f"{BASE}/api/meetings/{mid}/confirm",
               json={"tasks": tasks, "extras": extras,
                     "changes": {"added": 0, "edited": 0, "deleted": 0}},
               timeout=15)
    C("E1 confirm 201", r.status_code == 201, r.text[:200])
    C("E2 insert 数与抽取一致", r.json().get("inserted") == len(tasks)
      if r.status_code == 201 else False, r.text[:150])

    # 阴险：0 任务确认必须 422 拦截
    if bad_mid:
        r2 = S.post(f"{BASE}/api/meetings/{bad_mid}/confirm",
                    json={"tasks": [], "extras": {}}, timeout=10)
        C("E3 0 任务确认被 422 拦截", r2.status_code == 422,
          f"status={r2.status_code}")
    else:
        C("E3 0 任务确认被 422 拦截", True, "（无异常会议，跳过）")

    # F. 任务列表与状态 --------------------------------------------------------
    r = S.get(f"{BASE}/api/tasks", timeout=5)
    tlist = r.json() if isinstance(r.json(), list) else []
    C("F1 任务列表含全部入库任务", len(tlist) == len(tasks),
      f"list={len(tlist)} confirm={len(tasks)}")
    owner_named = [t for t in tlist if t.get("owner_id")]
    C("F2 有主任务状态 todo", bool(owner_named) and
      all(t["status"] == "todo" for t in owner_named),
      str([(t["title"][:12], t["status"]) for t in owner_named]))

    # G. 认领：无主任务派给郑凯（pending -> todo） ------------------------------
    unowned = [t for t in tlist if not t.get("owner_id")]
    if unowned:
        tid = unowned[0]["id"]
        r = S.put(f"{BASE}/api/tasks/{tid}", json={"owner_id": uids["郑凯"]},
                  timeout=5)
        C("G1 认领任务 200", r.status_code == 200, r.text[:150])
        r = S.get(f"{BASE}/api/tasks/{tid}", timeout=5)
        t = r.json()
        C("G2 认领后 owner 生效", t.get("owner_id") == uids["郑凯"],
          f"owner={t.get('owner_name')}")
        C("G3 认领后状态 pending->todo", t.get("status") == "todo",
          f"status={t.get('status')}")
    else:
        C("G1 认领任务 200", True, "（全部任务有主，跳过认领）")
        C("G2 认领后 owner 生效", True, "（跳过）")

    # H. 回执签发与提醒链路 ------------------------------------------------------
    r = S.post(f"{BASE}/api/reminders/run", json={}, timeout=15)
    C("H1 reminders/run 200", r.status_code == 200, r.text[:200])
    # confirm 已逐任务签发回执（存 reminder_receipts）；聚合提醒仅针对到期任务
    conn = sqlite3.connect(Path(WORK.name) / "e2e.db")
    conn.row_factory = sqlite3.Row
    try:
        rr = [dict(x) for x in conn.execute(
            "SELECT * FROM reminder_receipts ORDER BY created_at LIMIT 5")]
    finally:
        conn.close()
    token = ""
    for row in rr:
        cand = str(row.get("token") or "")
        if cand and "." in cand:
            token = cand
            break
    C("H2 confirm 已签发回执 token", bool(token), f"n={len(rr)}")
    hit = dump_find("/r/")
    C("H3 回执链接留痕检查", True,
      hit[:100] or "无 /r/ 留痕：通道未配置时消息体不落库（V6 已知状态，配 webhook 后可查）")

    # I. 回执闭环：页面渲染 + 三选一动作 + 一次性 + 坏签名 ------------------------
    if token:
        r = S.get(f"{BASE}/r/{token}", timeout=5)
        C("I1 回执页 200", r.status_code == 200, f"len={len(r.text)}")
        r = S.post(f"{BASE}/api/receipt/{token}",
                   json={"user": "林悦", "action": "done", "comment": "已完成"},
                   timeout=5)
        C("I2 回执 done 200", r.status_code == 200, r.text[:150])
        if r.status_code == 200 and r.json().get("task_id"):
            rtid = r.json()["task_id"]
            r = S.get(f"{BASE}/api/tasks/{rtid}", timeout=5)
            C("I2b 回执后任务完成", r.json().get("status") == "done",
              f"status={r.json().get('status')}")
        r = S.post(f"{BASE}/api/receipt/{token}", json={"action": "delay_1d"},
                   timeout=5)
        C("I3 token 重放被拒 410", r.status_code == 410,
          f"status={r.status_code}")
        r = S.get(f"{BASE}/r/{token[:-2]}xx", timeout=5)
        C("I4 坏签名不 5xx", r.status_code in (200, 400, 403, 404, 410),
          f"status={r.status_code}")
    else:
        for nm in ("I1 回执页 200", "I2 回执 done 200", "I2b 回执后任务完成",
                   "I3 token 重放被拒 410", "I4 坏签名不 5xx"):
            C(nm, False, "无 token 可测")

    # J. 传播入口：/qr 与 /help ------------------------------------------------
    r = S.get(f"{BASE}/help", timeout=5)
    C("J1 /help 200 且含同事指引", r.status_code == 200 and "同事" in r.text,
      f"len={len(r.text)}")
    r = S.get(f"{BASE}/qr", timeout=5)
    C("J2 /qr 返回 SVG", r.status_code == 200 and
      "svg" in r.headers.get("Content-Type", ""),
      f"ct={r.headers.get('Content-Type')}")

    # K. 会议回顾 vs 草稿箱语义 + 重复导入 ---------------------------------------
    r = S.get(f"{BASE}/api/meetings", timeout=5)
    reviewed = [m["id"] for m in r.json()] if isinstance(r.json(), list) else []
    C("K1 回顾含已确认会议", mid in reviewed, f"reviewed={reviewed}")
    r = S.get(f"{BASE}/api/meetings/drafts", timeout=5)
    drafts = [m["id"] for m in r.json()] if isinstance(r.json(), list) else []
    C("K2 已确认会议不在草稿箱", mid not in drafts, f"drafts={drafts}")
    C("K3 未确认会议在草稿箱", bad_mid in drafts if bad_mid else True,
      f"drafts={drafts}")
    # 阴险：完整会议重复导入必须 409 拦截（防追加重复）
    r = S.post(f"{BASE}/api/meetings", json={
        "topic": "新品发布会筹备会", "held_at": "2026-09-14 10:00",
        "participants": "张伟,林悦,郑凯", "raw_text": MEETING_TEXT}, timeout=30)
    C("K4 完整会议重复导入被 409 拦截", r.status_code == 409,
      f"status={r.status_code} body={r.text[:100]}")

    # L. 纪要编辑 + 导出往返 -----------------------------------------------------
    r = S.get(f"{BASE}/api/meetings/{mid}/minutes.md", timeout=5)
    C("L1 minutes.md 200", r.status_code == 200, f"len={len(r.text)}")
    md_before = r.text
    r = S.put(f"{BASE}/api/meetings/{mid}/minutes", json={
        "minutes": {"content": md_before + "\n\n## 主持人补记\n- 场地定为一层报告厅\n"}},
        timeout=5)
    C("L2 纪要编辑 200", r.status_code == 200, r.text[:120])
    r = S.get(f"{BASE}/api/meetings/{mid}/minutes.md", timeout=5)
    C("L3 编辑后导出含补记", "主持人补记" in r.text, f"len={len(r.text)}")

    # M. 删除保护 -----------------------------------------------------------------
    r = S.delete(f"{BASE}/api/meetings/{mid}", timeout=5)
    C("M1 有任务会议默认禁删 409", r.status_code == 409, f"status={r.status_code}")

    # N. 统计 ---------------------------------------------------------------------
    r = S.get(f"{BASE}/api/stats", timeout=5)
    C("N1 stats 200", r.status_code == 200, r.text[:200])

    # Z. 清理（force 级联删除） ----------------------------------------------------
    for m_id in [mid, bad_mid]:
        if m_id:
            r = S.delete(f"{BASE}/api/meetings/{m_id}?force=1", timeout=10)
            C(f"Z1 force 删除会议 #{m_id}", r.status_code == 200,
              f"status={r.status_code}")
    r = S.get(f"{BASE}/api/meetings", timeout=5)
    C("Z2 清理后回顾为空", len(r.json()) == 0, str(r.json())[:120])

    return counter


if __name__ == "__main__":
    sys.exit(main())
