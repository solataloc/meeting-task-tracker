# -*- coding: utf-8 -*-
# V17B-PLAIN-WORDING: 面向用户的文案改为通俗书面语（2026-09-28）
# V17D-PLAIN-WORDING: 面向用户的文案改为通俗书面语（2026-09-28）
"""MTT V3 - 会议任务助手：Flask 入口（页面 + API）。

保留 V2.1 全部已验证行为（三重反幻觉闸门 / 两段式确认 / 逾期实时派生不落库 /
重复导入拦截 / audit 留痕），在其之上增量补齐：
  录音转写（core/asr.py）· 提醒引擎（scripts/reminder_engine.py）·
  通知通道（core/notify.py）· 任务生命周期（评论/变更历史/延期原因/删除）·
  会议闭环回顾。
启动：python app.py -> http://127.0.0.1:8765
"""
from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import urllib.parse
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from flask import Flask, g, jsonify, render_template, request, Response, send_from_directory

import config
import db as dbm
from core import audit, asr, extractor, llm_client, minutes as minutes_mod, notify, receipt
from scripts import reminder_engine

app = Flask(__name__,
            template_folder="web/templates",
            static_folder="web/static")

STATUS_ORDER = ["pending", "todo", "doing", "done", "blocked", "cancelled"]
ALLOWED_STATUS = set(STATUS_ORDER)
ACTIVE_STATUS = ("todo", "doing")          # 参与逾期/提醒计算
OVERDUE_EXCLUDE = ("pending",)             # 未确认任务不判逾期
NOT_DELETED = "t.deleted_at IS NULL"


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------
# 日志 / 备份
# --------------------------------------------------------------------------
def setup_logging() -> None:
    try:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = TimedRotatingFileHandler(
            config.LOG_DIR / "app.log", when="midnight", backupCount=14, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(message)s"))
        root = logging.getLogger()
        if not any(isinstance(h, TimedRotatingFileHandler) for h in root.handlers):
            root.addHandler(handler)
            root.setLevel(logging.INFO)
    except OSError as e:
        # 此前是 except OSError: pass —— 日志目录不可写时整个系统静默无日志，
        # 排查线上问题时「什么都查不到」（本轮 LLM 失败排查即遇到）。
        # 降级到控制台并明确告警，绝不静默。
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
            root.addHandler(logging.StreamHandler())
        logging.warning("日志文件不可用（%s）：%s；已降级为控制台输出",
                        config.LOG_DIR, e)


def daily_backup() -> None:
    """每日首次启动自动备份数据库，保留最近 14 份。"""
    try:
        src = Path(config.DB_PATH)
        if not src.exists():
            return
        config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        dst = config.BACKUP_DIR / f"tracker-{datetime.now():%Y%m%d}.db"
        if dst.exists():
            return
        shutil.copy2(src, dst)
        files = sorted(config.BACKUP_DIR.glob("tracker-*.db"))
        for old in files[:-14]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


@app.teardown_appcontext
def _close_db(_exc):
    conn = g.pop("_db", None)
    if conn is not None:
        conn.close()


_DB_READY = False

_RUNTIME_SETTING_KEYS = (
    "llm_api_key", "llm_base_url", "llm_model", "llm_mode",
    "llm_timeout", "llm_fallback", "llm_max_tokens",
    "asr_api_url", "asr_api_key", "asr_model",
)


def _load_runtime_settings(conn) -> None:
    """启动/首请求时把 DB settings 里的模型/API 配置应用进 config（V4.1）。

    空值/缺省 = 不覆盖（沿用 .env 与 config 默认）；'' 在 apply 语义里
    表示恢复部署默认，与 PUT /api/settings 的空串语义一致。
    """
    # 占位符按白名单长度生成：原先是硬编码的 9 个 ?，加键时漏改就会
    # 静默少读一个设置（V13 加 llm_max_tokens 时正撞上这个坑）。
    _ph = ",".join("?" * len(_RUNTIME_SETTING_KEYS))
    row = {r["key"]: (r["value"] or "") for r in conn.execute(
        "SELECT key, value FROM settings WHERE key IN (%s)" % _ph,
        _RUNTIME_SETTING_KEYS).fetchall()}
    if not any(row.values()):
        # 从未在设置页保存过模型/API 配置：不覆盖 .env 默认，
        # 也不重算 MOCK_MODE（否则会把测试显式设置的 MOCK 翻回真实模式打真实 API）
        return
    config.apply_llm_settings(
        api_key=row.get("llm_api_key") or None,
        base_url=row.get("llm_base_url") or None,
        model=row.get("llm_model") or None,
        mode=row.get("llm_mode") or None,
    )
    config.apply_llm_resilience(
        timeout=(row.get("llm_timeout") or None),
        fallback=(None if not row.get("llm_fallback")
                  else row.get("llm_fallback") == "1"),
        max_tokens=(row.get("llm_max_tokens") or None),
    )
    config.apply_asr_settings(
        api_url=row.get("asr_api_url") or None,
        api_key=row.get("asr_api_key") or None,
        model=row.get("asr_model") or None,
    )


def get_db():
    """每个请求一条连接；init_db（建表/迁移/种子含写锁）进程内只跑一次。

    之前每个请求都跑 init_db，多连接并发时种子写锁会互相阻塞
    （sqlite "database is locked" -> 500），这里改为启动/首请求各一次。
    """
    global _DB_READY
    if "_db" not in g:
        g._db = dbm.get_conn()
        if not _DB_READY:
            dbm.init_db()
            _load_runtime_settings(g._db)
            _DB_READY = True
    return g._db


def _json_ok(data, code=200):
    return jsonify(data), code


def _err(msg: str, code: int = 400, **extra):
    body = {"error": msg}
    body.update(extra)
    return jsonify(body), code


# --------------------------------------------------------------------------
# 页面 / 健康检查
# --------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


# --- 桌面版（Meetily 式文档工作台）---
# 页面渲染 web/templates/desktop.html，资源托管 web/desktop/（与 web 版互不干扰）。
_DESKTOP_DIR = Path(__file__).resolve().parent / "web" / "desktop"


@app.route("/desktop")
def desktop_index():
    return render_template("desktop.html")


@app.route("/desktop-static/<path:filename>")
def desktop_static(filename: str):
    return send_from_directory(str(_DESKTOP_DIR), filename)


@app.route("/favicon.ico")
def favicon():
    # 不提供图标文件，直接 204，避免控制台 404 噪音
    return Response(status=204)


@app.route("/qr")
def qr_share():
    """PUBLIC_BASE 的二维码（SVG，免 PIL）。同事手机企微扫码直达系统。

    依赖 qrcode 库（requirements.txt 已含）；未安装时降级为 503 文本提示，
    不影响主服务。
    """
    try:
        import io
        import qrcode
        import qrcode.image.svg
    except ImportError:
        return Response("qrcode 未安装: .venv/Scripts/python.exe -m pip install qrcode",
                        mimetype="text/plain; charset=utf-8"), 503
    img = qrcode.make(config.PUBLIC_BASE,
                      image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return Response(buf.getvalue(), mimetype="image/svg+xml")


@app.route("/help")
def help_page():
    """同事视角使用指南（传播入口页，含分享地址与二维码）。"""
    return render_template("help.html")


def _llm_health(conn) -> dict:
    """LLM 通道健康摘要（含近 24h 降级次数）。

    降级 = 模型调用失败后自动退到本地规则。它保证了链路不中断，但必须可见：
    「今天降级了 N 次」是判断上游是否劣化的唯一可观测信号。全为 0 说明
    模型通道一直健康；持续 >0 说明该找上游或调大超时了。
    """
    cutoff = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")

    def _cnt(sql):
        return conn.execute(sql, (cutoff,)).fetchone()["c"]

    try:
        # 两条通道分开统计：extract（抽取）与 minutes（纪要）是独立调用，
        # 上游可以只坏其中一条。糊成一个数字会掩盖「只有纪要通道在坏」。
        deg_ex = _cnt("SELECT COUNT(*) c FROM audit_log WHERE stage='extract'"
                      " AND status='degraded' AND created_at>=?")
        deg_mi = _cnt("SELECT COUNT(*) c FROM audit_log WHERE stage='minutes'"
                      " AND status='degraded' AND created_at>=?")
        failed = _cnt("SELECT COUNT(*) c FROM audit_log WHERE stage='extract'"
                      " AND status='failed' AND created_at>=?")
    except sqlite3.Error:
        degraded = deg_ex = deg_mi = failed = None   # 查不到时如实给 None，不假装 0
    else:
        degraded = deg_ex + deg_mi
    return {
        "model": "mock-rules" if config.MOCK_MODE else config.LLM_MODEL,
        "mock": config.MOCK_MODE,
        "timeout": config.LLM_TIMEOUT,
        "connect_timeout": config.LLM_CONNECT_TIMEOUT,
        # 输出上限必须暴露：它是「长会议抽取 100% 失败」的沉默元凶
        # （4096 时 2/2 失败，而其它指标全部正常，光看健康页查不出来）。
        "max_tokens": config.LLM_MAX_TOKENS,
        "max_tokens_safe": getattr(config, "LLM_MAX_TOKENS_SAFE",
                                   config.LLM_MAX_TOKENS),
        "fallback": config.LLM_FALLBACK,
        # degraded_24h = 两条通道降级次数之和（保持这个名字不变，
        # 语义与文档承诺的「近 24 小时降级次数」对齐）
        "degraded_24h": degraded,
        "degraded_extract_24h": deg_ex,
        "degraded_minutes_24h": deg_mi,
        "failed_24h": failed,
        # V9：熔断状态。上游持续挂死时，这是「为什么抽取秒回本地结果」的
        # 唯一解释来源 —— 不暴露它，用户会以为模型通道正常但结果质量莫名变差。
        "breaker": llm_client.breaker_state(),
    }


def _llm_risk_note(latency_ms: int) -> str:
    """按实测阈值给出「探针通过、但真实抽取仍可能失败」的风险提示。

    V12 新增。存在理由：/api/settings/test_llm 只跑约 10 token 的极小往返，
    2026-09-17 实测该探针 2.5s 通过、界面显示「连接正常」，而同一时刻真实
    抽取因 LLM_MAX_TOKENS=4096 被截断而 100% 失败。「绿探针 + 红业务」这种
    静默失配必须由探针自己说破，否则用户根本不知道该动哪个参数。
    抽成纯函数是为了可单测（有回归测试钉住，见 tests/test_v12_extract_limits.py）。

    无风险时返回空串。阈值来自实测，不是拍脑袋：
      max_tokens 4096 -> 2/2 失败；8192 -> 1/2；16384 -> 2/2（2930 字中文纪要）
    """
    note = ""
    safe = getattr(config, "LLM_MAX_TOKENS_SAFE", config.LLM_MAX_TOKENS)
    if config.LLM_MAX_TOKENS < safe:
        note += (f"；风险：当前最大输出只有 {config.LLM_MAX_TOKENS} token，"
                 f"低于实测安全值 {safe}，长会议识别会因输出被截断"
                 f"（模型输出达到上限）而失败，请调大 LLM_MAX_TOKENS")
    # 极小探针已耗时读完一半以上，真实抽取（长输入 + 长输出）必然超时
    if latency_ms * 2 >= config.LLM_TIMEOUT * 1000:
        note += (f"；风险：本次极小测试已耗时 {latency_ms}ms，已达读取等待上限"
                 f" {config.LLM_TIMEOUT}s 的一半，真实识别更慢，极易超时")
    return note


@app.route("/api/health")
def health():
    conn = get_db()
    engines = asr.detect_engines()
    return _json_ok({
        "ok": True,
        "mock": config.MOCK_MODE,
        # MOCK 模式如实标注，避免前端把"规则抽取"误认为真实模型
        "model": "mock-rules" if config.MOCK_MODE else config.LLM_MODEL,
        "public_base": config.PUBLIC_BASE,
        "public_base_is_local": config.PUBLIC_BASE_IS_LOCAL,
        # 「模块可 import」不等于「模型可用」：Windows 下 HF 缓存建软链接失败
        # 会留下 0 字节 model.bin，import 照样成功。这里如实暴露 ready/reason，
        # 避免把损坏状态报成健康（静默失败可观测）。
        "asr": dict(asr.model_status(),
                    engines=[e["engine"] for e in engines]),
        "channels_configured": notify.count_configured(conn),
        "llm": _llm_health(conn),
        "task_count": conn.execute(
            f"SELECT COUNT(*) c FROM tasks t WHERE {NOT_DELETED}").fetchone()["c"],
    })


@app.route("/admin/restart", methods=["POST"])
def admin_restart():
    """部署辅助（V4.1）：清空待处理 payload 后原地重启回看门人引导态。

    使用前提：进程由 sites startCmd 以 WATCHER_B64 环境内嵌启动。
    - 无 WATCHER_B64（本地直跑）-> 404，不留攻击面；
    - token 不符 -> 403；
    - 通过校验 -> 删除 /workspace/incoming.b64（防重启后自愈旧代码），
      审计留痕后 os.execv 回看门人（bootstrap 态，等待 upload_launch 上传新代码）。
    """
    watcher_b64 = os.environ.get("WATCHER_B64")
    if not watcher_b64:
        return _err("not available", 404)
    if request.headers.get("X-MTT-Token", "") != os.environ.get("MTT_ADMIN_TOKEN", ""):
        return _err("forbidden", 403)
    inc = "/workspace/incoming.b64"
    try:
        if os.path.exists(inc):
            os.remove(inc)
    except Exception as e:                             # noqa: BLE001
        # 删不掉不影响重启，但要留痕，避免事后无从排查
        logging.warning("清理待处理 payload 失败（不影响重启）：%s", e)
    audit.log(get_db(), None, "deploy", "restart", reason="admin_restart")
    import base64 as _b64
    import sys as _sys
    import zlib as _zlib
    code = _zlib.decompress(_b64.b64decode(watcher_b64)).decode("utf-8")
    os.execv(_sys.executable, [_sys.executable, "-c", code])


# --------------------------------------------------------------------------
# 成员
# --------------------------------------------------------------------------
@app.route("/api/users")
def list_users():
    conn = get_db()
    rows = conn.execute(
        "SELECT u.id, u.name, u.department, u.position, u.wecom_userid, u.mobile,"
        " u.email, u.leader_id, l.name AS leader_name,"
        " (SELECT GROUP_CONCAT(alias, ',') FROM user_aliases a WHERE a.user_id=u.id) AS aliases "
        "FROM users u LEFT JOIN users l ON l.id=u.leader_id"
        " ORDER BY u.department, u.id").fetchall()
    return _json_ok([dict(r) for r in rows])


@app.route("/api/users/bindings")
def user_bindings():
    """绑定覆盖度体检：三条提醒通道各缺谁、谁重复绑定。

    为什么需要这个端点：外部通道没配时，提醒会静默落进站内提醒中心，
    看上去「系统在跑」；绑定缺失同理 —— 7 个人没有 wecom_userid，
    程序不会报错，只是永远 @ 不到他们。这两件事都必须能被看见。

    只读，不修改任何数据；脏数据一律「报告 + 交人工」，不自动清理。
    """
    conn = get_db()
    rows = conn.execute(
        "SELECT id, name, department, wecom_userid, mobile, email "
        "FROM users ORDER BY department, id").fetchall()
    users = [dict(r) for r in rows]
    total = len(users)

    def missing_of(field):
        return [{"id": u["id"], "name": u["name"], "department": u["department"]}
                for u in users if not (u.get(field) or "").strip()]

    # 同一手机号绑多人：只有外部通道配好后才会暴露，且表现为「点错人」而不是报错
    by_mobile = {}
    for u in users:
        m = (u.get("mobile") or "").strip()
        if m:
            by_mobile.setdefault(m, []).append(u["name"])
    duplicate_mobiles = [{"mobile": m, "names": names}
                         for m, names in sorted(by_mobile.items()) if len(names) > 1]

    channels = {}
    for field, label in (("wecom_userid", "企微"), ("mobile", "手机号"), ("email", "邮箱")):
        miss = missing_of(field)
        channels[field] = {
            "label": label,
            "bound": total - len(miss),
            "total": total,
            "missing": miss,
        }

    reachable = sum(1 for u in users
                    if any((u.get(f) or "").strip()
                           for f in ("wecom_userid", "mobile", "email")))
    return _json_ok({
        "total": total,
        "reachable": reachable,
        "unreachable": total - reachable,
        "channels": channels,
        "duplicate_mobiles": duplicate_mobiles,
    })


@app.route("/api/users/<int:uid>", methods=["PUT"])
def update_user(uid):
    """成员编辑：基本资料（改名/部门/岗位/邮箱）+ 绑定（企微 userid / 手机号 / 上级）。

    纪律（方案 §3.3）：禁止按姓名自动推断 userid；所有修改写审计。
    """
    body = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        return _err("成员不存在", 404)
    fields, vals = [], []
    changed = {}

    # --- 基本资料 ---
    if "name" in body:
        name = (body.get("name") or "").strip()
        if not name:
            return _err("姓名不能为空", 422)
        if name != row["name"]:
            dup = conn.execute("SELECT id FROM users WHERE name=? AND id<>?",
                               (name, uid)).fetchone()
            if dup:
                return _err("已存在同名成员", 409)
            fields.append("name=?"); vals.append(name)
            changed["name"] = {"from": row["name"], "to": name}
    for col in ("department", "position", "email"):
        if col in body:
            v = (body.get(col) or "").strip()
            if col == "email" and v and ("@" not in v or " " in v):
                return _err("邮箱格式不正确", 422)
            if v != (row[col] or ""):
                fields.append(f"{col}=?"); vals.append(v or None)
                changed[col] = {"from": row[col] or "", "to": v}
    # --- 绑定字段 ---
    # 绑定的唯一性是「@ 到人」的前置条件：重复的 userid / 手机号不会报错，
    # 只会把提醒静默打到另一个人身上。所以唯一性必须在写入这一层拦，不能留给运行时。
    if "wecom_userid" in body:
        wu = (body.get("wecom_userid") or "").strip()
        if wu:
            # 注意：str.isalnum() 对汉字返回 True（"张三".isalnum() is True），
            # 用它做白名单会把中文名当合法 UserId 存进去 —— 存进去不报错，
            # 只是这个人永远 @ 不到。必须限定 ASCII。
            if not re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", wu):
                return _err("企微 UserId 只能由 ASCII 字母、数字、下划线、点、连字符组成（1-64 位）", 422)
            clash = conn.execute(
                "SELECT id, name FROM users WHERE wecom_userid=? AND id<>?",
                (wu, uid)).fetchone()
            if clash:
                return _err(f"企微 UserId「{wu}」已绑定给 {clash['name']}，"
                            "重复绑定会让提醒 @ 到错的人", 409)
        fields.append("wecom_userid=?"); vals.append(wu or None)
        changed["wecom_userid"] = {"from": row["wecom_userid"] or "", "to": wu}
    if "mobile" in body:
        mob = (body.get("mobile") or "").strip()
        if mob:
            if not mob.isdigit():
                return _err("手机号必须是纯数字", 422)
            if len(mob) != 11 or not mob.startswith("1"):
                return _err("手机号必须是 11 位、以 1 开头的数字", 422)
            if len(set(mob)) == 1:
                return _err("手机号不能是全部相同的数字（疑似占位数据）", 422)
            clash = conn.execute(
                "SELECT id, name FROM users WHERE mobile=? AND id<>?",
                (mob, uid)).fetchone()
            if clash:
                return _err(f"手机号「{mob}」已绑定给 {clash['name']}，"
                            "重复绑定会让提醒点到同一个人", 409)
        fields.append("mobile=?"); vals.append(mob or None)
        changed["mobile"] = {"from": row["mobile"] or "", "to": mob}
    if "leader_id" in body:
        lid = body.get("leader_id")
        if lid in ("", None, 0, "0"):
            lid = None
        else:
            try:
                lid = int(lid)
            except (TypeError, ValueError):
                return _err("上级必须是成员 ID", 422)
            if lid == uid:
                return _err("上级不能是自己", 422)
            if not conn.execute("SELECT 1 FROM users WHERE id=?", (lid,)).fetchone():
                return _err("上级成员不存在", 404)
        fields.append("leader_id=?"); vals.append(lid)
        changed["leader_id"] = {"from": row["leader_id"], "to": lid}

    # --- 别名（传入则全量替换）---
    if "aliases" in body and isinstance(body["aliases"], list):
        new_aliases = [str(a).strip() for a in body["aliases"] if str(a).strip()]
        for a in new_aliases:
            clash = conn.execute(
                "SELECT user_id FROM user_aliases WHERE alias=? AND user_id<>?",
                (a, uid)).fetchone()
            if clash:
                return _err(f"别名「{a}」已被其他成员占用", 409)
        conn.execute("DELETE FROM user_aliases WHERE user_id=?", (uid,))
        for a in new_aliases:
            conn.execute("INSERT OR IGNORE INTO user_aliases(user_id, alias) VALUES(?,?)",
                         (uid, a))
        changed["aliases"] = new_aliases

    if fields:
        conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id=?", (*vals, uid))
    if changed:
        audit.log(conn, None, "user_update", "ok", detail={"user_id": uid} | changed)
    conn.commit()
    return _json_ok({"ok": True})


@app.route("/api/users/<int:uid>", methods=["DELETE"])
def delete_user(uid):
    """删除成员：存在任务引用或下属引用时拒绝（防静默丢负责人），否则物理删除。"""
    conn = get_db()
    row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not row:
        return _err("成员不存在", 404)
    n_tasks = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE owner_id=?", (uid,)).fetchone()["c"]
    if n_tasks:
        return _err(f"该成员名下还有 {n_tasks} 个任务，请先在任务中更换负责人后再删除", 409)
    n_subs = conn.execute(
        "SELECT COUNT(*) c FROM users WHERE leader_id=?", (uid,)).fetchone()["c"]
    if n_subs:
        return _err(f"该成员仍是 {n_subs} 位成员的上级，请先调整其下属的上级设置", 409)
    conn.execute("DELETE FROM user_aliases WHERE user_id=?", (uid,))
    conn.execute("DELETE FROM users WHERE id=?", (uid,))
    conn.commit()
    audit.log(conn, None, "user_delete", "ok",
              detail={"user_id": uid, "name": row["name"]})
    return _json_ok({"ok": True})


@app.route("/api/users", methods=["POST"])
def add_user():
    body = request.get_json(force=True, silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return _err("成员姓名必填")
    conn = get_db()
    dup = conn.execute("SELECT id FROM users WHERE name=?", (name,)).fetchone()
    if dup:
        return _err("成员已存在", 409, user_id=dup["id"])
    cur = conn.execute(
        "INSERT INTO users(name, department, position) VALUES(?,?,?)",
        (name, (body.get("department") or "").strip(),
         (body.get("position") or "").strip()))
    uid = cur.lastrowid
    for a in (body.get("aliases") or []):
        a = str(a).strip()
        if a:
            conn.execute("INSERT OR IGNORE INTO user_aliases(user_id, alias) VALUES(?,?)", (uid, a))
    conn.commit()
    return _json_ok({"id": uid}, 201)


# --------------------------------------------------------------------------
# 会议：创建（含抽取）/ 列表 / 详情 / 回顾
# --------------------------------------------------------------------------
def _purge_meeting_audit(conn, mid: int) -> int:
    """清理某会议名下的历史审计行，但**降级留痕不删、只解绑**。

    返回被保留（解绑）的降级行数。

    为什么降级行要留（2026-09-16 实测教训）
    ------------------------------------
    ``audit_log`` 里 ``status='degraded'`` 的行是 ``/api/health`` 统计
    ``degraded_24h`` / ``degraded_extract_24h`` / ``degraded_minutes_24h``
    的唯一数据源，也是判断「上游 LLM 是否在劣化」的唯一可观测信号。
    它们原本挂在 meeting_id 上，会随会议删除被一并物理删除 —— 等于用一次
    数据清理动作把「通道在坏」的证据抹平。实测：删一个会议就让降级计数
    从 1 掉到 0，并使实机验证脚本的增量断言失真。

    故这里改为：降级行置 meeting_id=NULL 保留（input_hash / prompt_ver /
    detail 均保留，事后仍可追溯），其余行照旧物理删除。
    这与「留痕不能挂在会被级联删除的键上」是同一条铁律。
    """
    kept = conn.execute(
        "SELECT COUNT(*) c FROM audit_log"
        " WHERE meeting_id=? AND status='degraded'", (mid,)).fetchone()["c"]
    conn.execute(
        "DELETE FROM audit_log WHERE meeting_id=? AND status<>'degraded'",
        (mid,))
    if kept:
        conn.execute(
            "UPDATE audit_log SET meeting_id=NULL WHERE meeting_id=?", (mid,))
    return kept


@app.route("/api/meetings", methods=["POST"])
def create_meeting():
    body = request.get_json(force=True, silent=True) or {}
    topic = (body.get("topic") or "").strip()
    held_at = (body.get("held_at") or "").strip().replace("T", " ")
    raw_text = (body.get("raw_text") or "").strip()
    participants = (body.get("participants") or "").strip()
    if not topic:
        return _err("会议主题必填", code=422)
    if not held_at:
        return _err("会议时间必填（作为相对时间解析基准）", code=422)
    if not raw_text:
        return _err("会议纪要文本为空", code=422)
    if len(raw_text) > config.MAX_TEXT_LEN:
        return _err(f"文本超过 {config.MAX_TEXT_LEN} 字，请分段导入", code=413)

    conn = get_db()
    content_hash = dbm.text_hash(raw_text)
    # 重复导入拦截（先查后插 + 唯一索引兜底 F11）
    # 重复导入拦截（先查后插 + 唯一索引兜底 F11）。
    # 「完整会议」= 已有任务入库（确认面板完成过）；只拦完整会议。
    # 未完成导入（抽取失败 / 确认中途放弃 -> 0 任务）此前被 409 卡死无法重导
    # （V4.1 修复）：旧未完成记录自动删除替换，audit 留痕。
    for row in conn.execute(
            "SELECT id, raw_text FROM meetings WHERE topic=? AND held_at=?",
            (topic, held_at)).fetchall():
        if dbm.text_hash(row["raw_text"]) != content_hash:
            continue
        n_task = conn.execute(
            "SELECT COUNT(*) c FROM tasks WHERE meeting_id=? AND deleted_at IS NULL",
            (row["id"],)).fetchone()["c"]
        if n_task:
            return _err("检测到重复导入（同一个主题、同一时间、同样的内容，并且任务已经确认保存）",
                        code=409, duplicate_of=row["id"], duplicate_complete=True)
        replaced_meeting_id = row["id"]
        # V8.2：替换旧会议前**先留痕**。此前这里直接 DELETE FROM audit_log，
        # 把「哪个会议在什么时候被替换掉」的唯一证据一并抹除，事后无法追溯
        # （与 delete_meeting 同源遗漏）。留痕挂 meeting_id=NULL，
        # 否则会被紧随其后的 DELETE 连带清掉。
        with conn:
            try:
                n_audit = conn.execute(
                    "SELECT COUNT(*) c FROM audit_log WHERE meeting_id=?",
                    (row["id"],)).fetchone()["c"]
                prev = conn.execute(
                    "SELECT status FROM meetings WHERE id=?",
                    (row["id"],)).fetchone()
                audit.log(conn, None, "meeting", "replaced_removed",
                          reason="incomplete_meeting_reimported",
                          detail={"removed_meeting_id": row["id"],
                                  "topic": topic[:100],
                                  "prev_status": (dict(prev).get("status")
                                                  if prev else None),
                                  "purged_audit_rows": n_audit})
            except Exception as e:                    # noqa: BLE001
                logging.warning("重导替换留痕失败（不影响主流程）：%s", e)
            _kept = _purge_meeting_audit(conn, row["id"])
            if _kept:
                logging.info("重导替换旧会议 %s：保留 %d 条降级留痕（已解绑）",
                             row["id"], _kept)
            conn.execute("DELETE FROM meeting_extras WHERE meeting_id=?", (row["id"],))
            conn.execute("DELETE FROM meetings WHERE id=?", (row["id"],))
        break
    else:
        replaced_meeting_id = None
    force_rules = bool(body.get("force_rules"))  # V19：规则拆分视图传入，跳过模型
    source_type = body.get("source_type") or "paste"
    bg = body.get("background") or {}
    bg_topic = (str(bg.get("topic") or "")).strip()[:300] if isinstance(bg, dict) else ""
    bg_dir = (str(bg.get("directions") or "")).strip()[:2000] if isinstance(bg, dict) else ""
    bg_logic = (str(bg.get("logic") or "")).strip()[:2000] if isinstance(bg, dict) else ""
    try:
        cur = conn.execute(
            "INSERT INTO meetings(topic, held_at, raw_text, source_type, content_hash,"
            " bg_topic, bg_directions, bg_logic, status)"
            " VALUES(?,?,?,?,?,?,?,?,'draft')",
            (topic, held_at, raw_text,
             source_type if source_type in ("paste", "file", "audio") else "paste",
             content_hash, bg_topic or None, bg_dir or None, bg_logic or None))
        meeting_id = cur.lastrowid
        conn.commit()
    except sqlite3.IntegrityError:
        row = conn.execute(
            "SELECT id FROM meetings WHERE topic=? AND held_at=? AND content_hash=?",
            (topic, held_at, content_hash)).fetchone()
        return _err("检测到重复导入（同主题同时刻同内容）", code=409,
                    duplicate_of=row["id"] if row else None)

    # V4.2 根修：服务失败不落任何记录。会议行只是「等待抽取成功」的临时占位，
    # 抽取失败/异常 -> 立即删除该行（audit 挂 meeting_id=NULL 留痕，FK 安全），
    # 回顾列表永远不会出现空壳记录；仅服务成功响应后才保留记录。
    try:
        payload = extractor.run_extraction(conn, meeting_id, topic, held_at,
                                           raw_text, participants,
                                           background={"topic": bg_topic,
                                                       "directions": bg_dir,
                                                       "logic": bg_logic},
                                                       force_rules=force_rules)
    except Exception as e:  # 兜底：抽取器未捕获的异常同样不留任何记录
        try:
            audit.log(conn, None, "extract", "failed",
                      reason="unhandled_exception", model=config.LLM_MODEL,
                      detail={"error": repr(e)[:400], "topic": topic[:60]})
            # 与 payload 失败分支保持一致：丢弃事件单独留痕，不叠进失败计数
            audit.log(conn, None, "ingest", "discarded",
                      reason="unhandled_exception", model=config.LLM_MODEL,
                      detail={"topic": topic[:60], "kept_record": False})
            conn.commit()
        except Exception as e:                         # noqa: BLE001
            # 审计写不进去不该阻塞主流程，但必须留痕（静默失败即事故）
            logging.warning("抽取失败审计写入失败：%s", e)
        with conn:
            # 抽取过程内部可能已写入带 meeting_id 的审计行：先挂到 NULL
            # （保留留痕、满足外键），再清 extras 与会议行
            conn.execute("UPDATE audit_log SET meeting_id=NULL WHERE meeting_id=?", (meeting_id,))
            conn.execute("DELETE FROM meeting_extras WHERE meeting_id=?", (meeting_id,))
            conn.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))
        return _err("识别服务异常，请稍后重试（本次没有保存任何记录）", code=502,
                    extraction_failed=True)

    if not payload.get("ok"):
        # V8.2：抽取失败本身**已由 extractor 写过**一条 extract/failed。
        # 此前这里又写一条同 stage/status 的记录，使失败数系统性翻倍
        # （实测 46 条 vs 真实 23 次），直接污染「产出数量警戒线」的判断依据。
        # 现在只记录「本次导入被丢弃、未保存任何记录」这一独立事实。
        try:
            audit.log(conn, None, "ingest", "discarded",
                      reason=str(payload.get("error") or "extraction_failed")[:80],
                      model=config.LLM_MODEL,
                      detail={"topic": topic[:60],
                              "warnings": payload.get("warnings") or [],
                              "kept_record": False})
            conn.commit()
        except Exception as e:                         # noqa: BLE001
            # 审计写不进去不该阻塞主流程，但必须留痕（静默失败即事故）
            logging.warning("丢弃留痕写入失败：%s", e)
        with conn:
            # 抽取过程内部可能已写入带 meeting_id 的审计行：先挂到 NULL
            # （保留留痕、满足外键），再清 extras 与会议行
            conn.execute("UPDATE audit_log SET meeting_id=NULL WHERE meeting_id=?", (meeting_id,))
            conn.execute("DELETE FROM meeting_extras WHERE meeting_id=?", (meeting_id,))
            conn.execute("DELETE FROM meetings WHERE id=?", (meeting_id,))
        payload.pop("meeting_id", None)
        payload["discarded"] = True
        return _json_ok(payload, 200)

    if replaced_meeting_id is not None:
        audit.log(conn, meeting_id, "meeting", "reimport_replaced",
                  reason="incomplete_meeting_reimported",
                  detail={"replaced_meeting_id": replaced_meeting_id,
                          "topic": topic[:100]})
        conn.commit()
    payload["meeting_id"] = meeting_id
    payload["replaced_meeting_id"] = replaced_meeting_id
    return _json_ok(payload, 200)


@app.route("/api/meetings")
def list_meetings():
    conn = get_db()
    rows = conn.execute(
        "SELECT m.id, m.topic, m.held_at, m.source_type, m.llm_status, m.created_at,"
        " (SELECT COUNT(*) FROM tasks t WHERE t.meeting_id=m.id AND t.deleted_at IS NULL) AS task_cnt,"
        " (SELECT COUNT(*) FROM tasks t WHERE t.meeting_id=m.id AND t.deleted_at IS NULL"
        "  AND t.status='done') AS done_cnt,"
        " (SELECT COUNT(*) FROM tasks t WHERE t.meeting_id=m.id AND t.deleted_at IS NULL"
        "  AND t.owner_confirmed=0 AND t.status='pending') AS pending_cnt"
        " FROM meetings m WHERE COALESCE(m.status,'reviewed')='reviewed'"
        " ORDER BY m.held_at DESC, m.id DESC").fetchall()
    return _json_ok([dict(r) for r in rows])


@app.route("/api/meetings/drafts", methods=["GET"])
def list_meeting_drafts():
    """草稿箱：抽取成功但尚未确认入库的会议（status='draft'）。

    这些会议「分析不了 / 没确认完」，不进会议回顾，但可见可续办可删除。
    """
    conn = get_db()
    rows = conn.execute(
        "SELECT m.id, m.topic, m.held_at, m.source_type, m.llm_status, m.created_at,"
        " (SELECT COUNT(*) FROM audit_log a WHERE a.meeting_id=m.id"
        "  AND a.stage='extract' AND a.status='failed') AS fail_cnt,"
        " (SELECT a.reason FROM audit_log a WHERE a.meeting_id=m.id"
        "  AND a.stage='extract' AND a.status='failed' ORDER BY a.id DESC LIMIT 1) AS fail_reason"
        " FROM meetings m WHERE COALESCE(m.status,'reviewed')='draft'"
        " ORDER BY m.created_at DESC, m.id DESC").fetchall()
    return _json_ok([dict(r) for r in rows])


def _task_row_extra(t) -> dict:
    """给任务行附加派生字段：逾期（实时计算，永不落库）。"""
    d = dict(t)
    d["is_overdue"] = False
    d["days_overdue"] = 0
    if (d.get("deadline") and d["status"] in ACTIVE_STATUS
            and d.get("owner_confirmed") and not d.get("deleted_at")):
        try:
            dl = datetime.strptime(d["deadline"], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            dl = None
        if dl and dl < datetime.now():
            d["is_overdue"] = True
            d["days_overdue"] = max(1, (datetime.now() - dl).days)
    try:
        d["comments"] = json.loads(d.get("comments") or "[]")
    except (TypeError, ValueError):
        d["comments"] = []
    return d


@app.route("/api/meetings/<int:mid>")
def meeting_detail(mid: int):
    conn = get_db()
    m = conn.execute("SELECT * FROM meetings WHERE id=?", (mid,)).fetchone()
    if not m:
        return _err("会议不存在", 404)
    tasks = conn.execute(
        "SELECT t.*, u.name AS owner_name, u.department AS owner_dept "
        "FROM tasks t LEFT JOIN users u ON u.id=t.owner_id "
        "WHERE t.meeting_id=? AND t.deleted_at IS NULL ORDER BY t.id", (mid,)).fetchall()
    extras = conn.execute(
        "SELECT decisions, risks, pendings FROM meeting_extras WHERE meeting_id=?",
        (mid,)).fetchone()
    def _lds(s, default):
        try:
            return json.loads(s) if s else default
        except (TypeError, ValueError):
            return default
    data = dict(m)
    data["tasks"] = [_task_row_extra(t) for t in tasks]
    data["decisions"] = _lds(extras["decisions"], []) if extras else []
    data["risks"] = _lds(extras["risks"], []) if extras else []
    data["pendings"] = _lds(extras["pendings"], []) if extras else []
    data["prev_meeting_id"] = _prev_meeting(conn, mid)
    return _json_ok(data)


def _prev_meeting(conn, mid: int):
    row = conn.execute("SELECT held_at, topic FROM meetings WHERE id=?", (mid,)).fetchone()
    if not row:
        return None
    r = conn.execute(
        "SELECT id FROM meetings WHERE topic=? AND held_at<? "
        "ORDER BY held_at DESC, id DESC LIMIT 1",
        (row["topic"], row["held_at"])).fetchone()
    return r["id"] if r else None


@app.route("/api/meetings/<int:mid>/review")
def meeting_review(mid: int):
    """同主题上次会议回顾卡：统计 + 逾期明细 + 可直接粘贴的 Markdown。"""
    conn = get_db()
    cur = conn.execute("SELECT held_at, topic FROM meetings WHERE id=?", (mid,)).fetchone()
    if not cur:
        return _err("会议不存在", 404)
    prev = _prev_meeting(conn, mid)
    if not prev:
        return _json_ok({"prev_meeting_id": None, "stats": None, "overdue": [],
                         "markdown": "（暂无同主题历史会议）"})
    pm = conn.execute("SELECT * FROM meetings WHERE id=?", (prev,)).fetchone()
    tasks = conn.execute(
        "SELECT t.*, u.name AS owner_name FROM tasks t "
        "LEFT JOIN users u ON u.id=t.owner_id "
        "WHERE t.meeting_id=? AND t.deleted_at IS NULL ORDER BY t.id", (prev,)).fetchall()
    done = sum(1 for t in tasks if t["status"] == "done")
    doing = sum(1 for t in tasks if t["status"] == "doing")
    todo = sum(1 for t in tasks if t["status"] == "todo")
    pending = sum(1 for t in tasks if t["status"] == "pending")
    blocked = sum(1 for t in tasks if t["status"] == "blocked")
    cancelled = sum(1 for t in tasks if t["status"] == "cancelled")
    overdue = [x for x in (_task_row_extra(t) for t in tasks) if x["is_overdue"]]
    stats = {"total": len(tasks), "done": done, "todo": todo, "doing": doing,
             "pending": pending, "blocked": blocked, "cancelled": cancelled,
             "overdue": len(overdue), "held_at": pm["held_at"], "topic": pm["topic"]}
    lines = [
        f"# 上次会议回顾（{pm['topic']} · {pm['held_at'][:10]}）",
        "",
        f"- 已完成 {done}",
        f"- 进行中 {doing}（待开始 {todo}）",
        f"- 已逾期 {len(overdue)}",
        f"- 阻塞 {blocked}",
        f"- 待确认 {pending}",
        "",
    ]
    if overdue:
        lines.append("逾期明细：")
        for t in overdue:
            lines.append(
                f"- {t['title']}｜负责人：{t['owner_name'] or '待确认'}｜"
                f"截止：{t['deadline'][:10]}｜当前：{t['status']}｜逾期 {t['days_overdue']} 天")
    lines.append("")
    return _json_ok({"prev_meeting_id": prev, "stats": stats,
                     "overdue": overdue, "markdown": "\n".join(lines)})


# --------------------------------------------------------------------------
# 会议纪要（公司模板 BDRD-XZ-002）：生成 / 人工编辑保存 / 模板 Markdown 导出
# --------------------------------------------------------------------------
def _bg_of(m) -> dict:
    return {"topic": m["bg_topic"] or "", "directions": m["bg_directions"] or "",
            "logic": m["bg_logic"] or ""}


@app.route("/api/meetings/<int:mid>/minutes/generate", methods=["POST"])
def generate_minutes(mid: int):
    """按公司模板生成纪要（LLM/规则），覆盖保存并审计；失败显式报错不静默。"""
    conn = get_db()
    m = conn.execute("SELECT * FROM meetings WHERE id=?", (mid,)).fetchone()
    if not m:
        return _err("会议不存在", 404)
    raw_hash = dbm.text_hash((m["raw_text"] or "") + "|minutes")
    try:
        res = extractor.llm_client.generate_minutes(
            m["raw_text"], {"topic": m["topic"], "held_at": m["held_at"],
                            "participants": ""},
            background=_bg_of(m))
    except extractor.llm_client.ExtractionError as e:
        audit.log(conn, mid, "minutes", "failed", reason=e.reason,
                  model=config.LLM_MODEL, input_hash=raw_hash,
                  detail={"error": e.detail[:500]})
        conn.commit()
        return _err(f"纪要生成失败：{e.reason}", 502, reason=e.reason)
    cleaned, issues = minutes_mod.validate_minutes(res["data"])
    fb = res.get("fallback") or {}
    if fb:
        # V8.2：降级绝不静默——用户必须知道这份纪要来自本地摘录而非模型
        issues = list(issues) + [
            f"模型服务不可用（{fb.get('reason')}），本次纪要是本地摘录版，"
            "仅供参考，请人工复核后使用。"]
    # 系统提供值兜底：与会者/议题为空时回填
    if not cleaned["meta"].get("topics"):
        cleaned["meta"]["topics"] = m["topic"]
    minutes_mod.save_minutes(conn, mid, cleaned)
    # V8.2：降级不能只藏在 detail 里。此前这里恒写 status='ok'，导致
    # 「上游只坏纪要通道」的日子在 /api/health 上完全看不出来（degraded_24h
    # 只统计 extract/degraded）。status 与 extractor 对齐写 degraded，
    # 使「按 status 检索」和「健康计数」两条排查路径都能看见。
    audit.log(conn, mid, "minutes", "degraded" if fb else "ok",
              reason=(f"local_fallback:{fb.get('reason')}" if fb else ""),
              model=res["model"],
              prompt_ver=extractor.prompts.MINUTES_PROMPT_VER,
              input_hash=raw_hash,
              detail={"mode": res["mode"], "issues": issues[:8],
                      "content_len": len(cleaned["content"]),
                      "fallback": fb})
    conn.commit()
    return _json_ok({"ok": True, "mode": res["mode"], "model": res["model"],
                     "warnings": issues, "minutes": cleaned,
                     "minutes_updated_at": now_str()})


@app.route("/api/meetings/<int:mid>/minutes", methods=["PUT"])
def save_minutes(mid: int):
    """人工编辑保存（可编辑交付）；全部修改写审计 minutes_edited。"""
    body = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    m = conn.execute("SELECT id FROM meetings WHERE id=?", (mid,)).fetchone()
    if not m:
        return _err("会议不存在", 404)
    cleaned, issues = minutes_mod.validate_minutes(body.get("minutes") or {})
    if not cleaned["content"]:
        return _err("纪要正文不能为空", 422)
    minutes_mod.save_minutes(conn, mid, cleaned)
    audit.log(conn, mid, "minutes", "ok", reason="minutes_edited",
              detail={"content_len": len(cleaned["content"]),
                      "issues": issues[:8]})
    conn.commit()
    return _json_ok({"ok": True, "minutes": cleaned, "warnings": issues})


@app.route("/api/meetings/<int:mid>/minutes.md")
def export_minutes_md(mid: int):
    """按 BDRD-XZ-002 版式导出 Markdown；任务表从任务库实时渲染。"""
    conn = get_db()
    m = conn.execute("SELECT * FROM meetings WHERE id=?", (mid,)).fetchone()
    if not m:
        return _err("会议不存在", 404)
    minutes = minutes_mod.load_minutes(m)
    tasks = minutes_mod.fetch_meeting_tasks(conn, mid)
    content = minutes_mod.render_minutes_md(minutes, tasks,
                                            topic=m["topic"], held_at=m["held_at"])
    fname = f"会议纪要-{m['topic'][:20]}.md"
    return Response(content, mimetype="text/markdown; charset=utf-8",
                    headers={"Content-Disposition":
                             "attachment; filename*=UTF-8''" +
                             urllib.parse.quote(fname)})


# --------------------------------------------------------------------------
# 确认面板 -> 批量入库
# --------------------------------------------------------------------------
@app.route("/api/meetings/<int:mid>/confirm", methods=["POST"])
def confirm_meeting(mid: int):
    """body: {tasks: [...], extras: {decisions,risks,pendings},
              changes: {added, edited, deleted}}  -> 批量写库 + 审计 human_edited"""
    body = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    m = conn.execute("SELECT id FROM meetings WHERE id=?", (mid,)).fetchone()
    if not m:
        return _err("会议不存在", 404)

    # V4.2：任务全删光时不允许确认——否则会产生「0 任务空会议」污染会议回顾。
    # 前端已过滤空标题行，这里对最终入库条数做二次兜底校验。
    _will_insert = sum(1 for t in (body.get("tasks") or [])
                       if (t.get("title") or "").strip())
    if _will_insert == 0:
        return _err("没有可保存的任务：请至少保留一条任务，或放弃本次识别",
                    code=422, empty_confirm=True)

    inserted = 0
    notify_results = []
    for t in body.get("tasks") or []:
        title = (t.get("title") or "").strip()
        if not title:
            continue
        owner_id = t.get("owner_id")
        owner_id = int(owner_id) if owner_id not in (None, "", 0) else None
        owner_confirmed = 1 if owner_id is not None else 0
        status = "todo" if owner_confirmed else "pending"
        deadline = _norm_deadline(t.get("deadline"))
        expr = (t.get("deadline_expr") or "").strip() or None
        priority = t.get("priority")
        priority = priority if priority in ("P0", "P1", "P2") else None
        action = t.get("action_type") or None
        src = (t.get("source_text") or "").strip()
        cur = conn.execute(
            "INSERT INTO tasks(meeting_id, title, action_type, owner_id, owner_original,"
            " owner_confirmed, priority, status, deadline, deadline_expr, source_text)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (mid, title, action, owner_id,
             (t.get("owner_text") or t.get("owner") or "").strip(),
             owner_confirmed, priority, status, deadline, expr, src or title))
        tid = cur.lastrowid
        inserted += 1
        dbm.log_task_event(conn, tid, "create", f"从会议 #{mid} 识别并确认保存",
                           to_value=status, user="主持人")
        # 新任务建单即通知负责人（remind_type=created）；带齐身份字段，
        # 群机器人才能 @ 到人、应用消息才能直达负责人 userid、邮件才能发本人
        row = conn.execute(
            "SELECT t.*, u.name AS owner_name, m.topic AS meeting_topic,"
            " u.mobile AS mobile, u.email AS email, u.wecom_userid AS wecom_userid"
            " FROM tasks t JOIN meetings m ON m.id=t.meeting_id"
            " LEFT JOIN users u ON u.id=t.owner_id WHERE t.id=?", (tid,)).fetchone()
        if row:
            task = _task_row_extra(row)
            # 单任务分配消息也带一次性回执链接：同事收到企微通知即可
            # 免登录标记完成/延后/申请改期（与聚合提醒同源，失败留痕不阻断）
            task["receipt_url"] = receipt.issue(conn, tid, "created")
            notify_results.append(notify.dispatch(conn, task, "created"))

    extras = body.get("extras") or {}
    conn.execute(
        "INSERT INTO meeting_extras(meeting_id, decisions, risks, pendings) VALUES(?,?,?,?)"
        " ON CONFLICT(meeting_id) DO UPDATE SET decisions=excluded.decisions,"
        " risks=excluded.risks, pendings=excluded.pendings,"
        " updated_at=datetime('now','localtime')",
        (mid,
         json.dumps(extras.get("decisions") or [], ensure_ascii=False),
         json.dumps(extras.get("risks") or [], ensure_ascii=False),
         json.dumps(extras.get("pendings") or [], ensure_ascii=False)))
    conn.commit()

    changes = body.get("changes") or {}
    audit.log(conn, mid, "confirm", "ok",
              detail={"inserted": inserted,
                      "added": int(changes.get("added") or 0),
                      "edited": int(changes.get("edited") or 0),
                      "deleted": int(changes.get("deleted") or 0),
                      "notify_sent": sum(r["sent"] for r in notify_results)},
              reason="human_edited" if (changes.get("added") or changes.get("edited")
                                        or changes.get("deleted")) else "")
    if notify.count_configured(conn) == 0 and inserted:
        notify.log_missing_channel(conn, f"confirm_meeting:{mid}")
    # V4.2：确认入库成功 -> 会议转为「已分析完成」，正式进入会议回顾
    conn.execute("UPDATE meetings SET status='reviewed',"
                 " llm_status='ok' WHERE id=?", (mid,))
    conn.commit()
    return _json_ok({"ok": True, "inserted": inserted,
                     "notify_sent": sum(r["sent"] for r in notify_results)}, 201)


def _norm_deadline(value):
    """归一化为 'YYYY-MM-DD HH:MM:SS'；非法返回 None（防坑 C4）。"""
    dl = (value or "").strip()
    if not dl:
        return None
    for fmt, fix in (("%Y-%m-%d %H:%M:%S", None), ("%Y-%m-%d %H:%M", ":00"),
                     ("%Y-%m-%d", " 23:59:59")):
        try:
            datetime.strptime(dl, fmt)
            return dl + (fix or "")
        except ValueError:
            continue
    return None


@app.route("/api/meetings/<int:mid>", methods=["DELETE"])
def delete_meeting(mid: int):
    """删除会议。默认仅允许删除「未入库任何任务」的会议，防止误删数据。

    显式传 ?force=1 时允许级联删除（连带该会议的任务及任务事件/提醒日志/
    回执/审计等关联数据），供自动化测试自清理与人工清理测试数据使用；
    普通 UI 调用不带 force，防误删保护不变。
    """
    conn = get_db()
    m = conn.execute("SELECT id FROM meetings WHERE id=?", (mid,)).fetchone()
    if not m:
        return _err("会议不存在", 404)
    force = request.args.get("force") == "1"
    n_task = conn.execute(
        "SELECT COUNT(*) c FROM tasks WHERE meeting_id=? AND deleted_at IS NULL",
        (mid,)).fetchone()["c"]
    if n_task and not force:
        return _err("该会议已经保存了任务，不允许删除（如需清理请逐条操作）", 409,
                    task_count=n_task)
    with conn:
        tids = []
        if force:
            tids = [r["id"] for r in conn.execute(
                "SELECT id FROM tasks WHERE meeting_id=?", (mid,))]
            for t in tids:
                conn.execute("DELETE FROM reminder_receipts WHERE task_id=?", (t,))
                conn.execute("DELETE FROM reminder_logs WHERE task_id=?", (t,))
                conn.execute("DELETE FROM task_events WHERE task_id=?", (t,))
            conn.execute("DELETE FROM tasks WHERE meeting_id=?", (mid,))
        # V8.1 删除留痕：数据删除必须是可追溯事件，绝不能静默。
        # 注意 meeting_id 刻意写 NULL —— 下面那句 DELETE 按 meeting_id 匹配，
        # 留痕若挂在该会议名下会被一起清掉，那就等于没写。
        n_audit = conn.execute(
            "SELECT COUNT(*) c FROM audit_log WHERE meeting_id=?",
            (mid,)).fetchone()["c"]
        meta = {"topic": "", "held_at": "", "source_type": ""}
        try:
            _m = conn.execute(
                "SELECT topic, held_at, source_type FROM meetings WHERE id=?",
                (mid,)).fetchone()
            if _m:
                meta = {"topic": _m["topic"] or "",
                        "held_at": _m["held_at"] or "",
                        "source_type": _m["source_type"] or ""}
        except (sqlite3.Error, IndexError, KeyError) as e:
            # 读取会议元信息只为丰富留痕；失败不阻断删除，但必须留日志，
            # 否则留痕里主题为空时无法分辨「会议本就没主题」还是「查询失败了」。
            logging.warning("删除留痕读取会议元信息失败 meeting_id=%s：%s", mid, e)
        # 先清理（降级行解绑保留）再写留痕 —— 顺序不能反：
        # 先解绑就统计不到 kept_degraded，留痕会丢失「保留了几条」这个事实。
        kept_deg = _purge_meeting_audit(conn, mid)
        audit.log(conn, None, "meeting_delete", status="ok",
                  reason="force" if force else "empty",
                  detail={"meeting_id": mid, "topic": meta["topic"],
                          "held_at": meta["held_at"],
                          "source_type": meta["source_type"],
                          "task_rows": len(tids), "audit_rows": n_audit,
                          "kept_degraded": kept_deg,
                          "forced": bool(force)})
        conn.execute("DELETE FROM meeting_extras WHERE meeting_id=?", (mid,))
        conn.execute("DELETE FROM meetings WHERE id=?", (mid,))
    return _json_ok({"ok": True, "deleted": mid, "forced": force})


# --------------------------------------------------------------------------
# 录音转写
# --------------------------------------------------------------------------
@app.route("/api/audio", methods=["POST"])
def upload_audio():
    if "file" not in request.files:
        return _err("未收到音频文件", 400)
    f = request.files["file"]
    if not f or not f.filename:
        return _err("文件名为空", 400)
    data = f.read()
    try:
        asr.validate_file(f.filename, len(data))
    except asr.AsrError as e:
        return _err(e.reason, 415, guide=e.guide)
    try:
        job = asr.create_job(data, f.filename)
    except asr.AsrError as e:
        return _err(e.reason, 503, guide=e.guide)
    if job["state"] == "error":
        # 无可用引擎：明确报错 + 指引，绝不假装转写成功
        audit.log(get_db(), None, "asr", "failed", reason=job["error"],
                  detail={"guide": (job.get("guide") or "")[:500]})
        get_db().commit()
        return _json_ok(job, 503)
    return _json_ok({"job_id": job["job_id"], "state": job["state"],
                     "engine": job["engine"], "progress": job["progress"]}, 202)


@app.route("/api/audio/<job_id>/status")
def audio_status(job_id: str):
    job = asr.get_job(job_id)
    if not job:
        return _err("转写任务不存在或已过期", 404)
    return _json_ok({k: job.get(k) for k in
                     ("job_id", "state", "progress", "message", "engine",
                      "text", "error", "guide")})


# --------------------------------------------------------------------------
# 任务：查询 / 详情 / 更新 / 删除 / 事件 / 评论
# --------------------------------------------------------------------------
@app.route("/api/tasks")
def list_tasks():
    conn = get_db()
    sql = ("SELECT t.*, u.name AS owner_name, u.department AS owner_dept,"
           " m.topic AS meeting_topic, m.held_at AS meeting_held_at"
           " FROM tasks t JOIN meetings m ON m.id=t.meeting_id"
           f" LEFT JOIN users u ON u.id=t.owner_id WHERE {NOT_DELETED}")
    args = []
    if request.args.get("meeting_id"):
        sql += " AND t.meeting_id=?"
        args.append(int(request.args["meeting_id"]))
    if request.args.get("status"):
        sql += " AND t.status=?"
        args.append(request.args["status"])
    if request.args.get("owner_id"):
        sql += " AND t.owner_id=?"
        args.append(int(request.args["owner_id"]))
    if request.args.get("unconfirmed") == "1":
        sql += " AND t.owner_confirmed=0"
    if request.args.get("overdue") == "1":
        sql += (" AND t.deadline IS NOT NULL AND t.deadline < ?"
                " AND t.status IN ('todo','doing') AND t.owner_confirmed=1")
        args.append(now_str())
    if request.args.get("due_today") == "1":
        sql += (" AND t.deadline IS NOT NULL AND date(t.deadline)=date('now','localtime')"
                " AND t.status IN ('todo','doing') AND t.owner_confirmed=1")
    q = (request.args.get("q") or "").strip()
    if q:
        sql += " AND (t.title LIKE ? OR u.name LIKE ? OR m.topic LIKE ?)"
        args.extend([f"%{q}%"] * 3)
    sql += " ORDER BY t.status, t.deadline IS NULL, t.deadline, t.id"
    rows = conn.execute(sql, args).fetchall()
    return _json_ok([_task_row_extra(t) for t in rows])


@app.route("/api/tasks/<int:tid>")
def task_detail(tid: int):
    conn = get_db()
    row = conn.execute(
        "SELECT t.*, u.name AS owner_name, u.department AS owner_dept,"
        " m.topic AS meeting_topic, m.held_at AS meeting_held_at"
        " FROM tasks t JOIN meetings m ON m.id=t.meeting_id"
        " LEFT JOIN users u ON u.id=t.owner_id WHERE t.id=?", (tid,)).fetchone()
    if not row:
        return _err("任务不存在", 404)
    return _json_ok(_task_row_extra(row))


@app.route("/api/tasks/<int:tid>", methods=["PUT"])
def update_task(tid: int):
    body = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        return _err("任务不存在", 404)
    sets, args = [], []
    events = []

    if "status" in body:
        st = body["status"]
        if st not in ALLOWED_STATUS:
            return _err(f"非法状态:{st}", 422)
        if st != row["status"]:
            events.append(("status_change", row["status"], st,
                           f"状态 {row['status']} → {st}"))
        sets.append("status=?")
        args.append(st)
        if st == "done":
            sets.append("completed_at=?")
            args.append(now_str())
        elif row["status"] == "done":
            sets.append("completed_at=NULL")

    for field in ("title", "priority", "action_type", "deadline_expr", "creator"):
        if field in body:
            val = body[field]
            val = (val or "").strip() if isinstance(val, str) else val
            if field == "priority" and val not in ("P0", "P1", "P2", None, ""):
                continue
            if field == "title" and not val:
                return _err("任务标题不能为空", 422)
            if str(row[field] or "") != str(val or ""):
                events.append(("edit", row[field], val, f"修改{field}"))
            sets.append(f"{field}=?")
            args.append(val)

    if "progress" in body:
        try:
            prog = max(0, min(100, int(body["progress"])))
        except (TypeError, ValueError):
            return _err("进度必须是 0-100 的整数", 422)
        if prog != (row["progress"] or 0):
            events.append(("edit", row["progress"], prog, "更新进度"))
        sets.append("progress=?")
        args.append(prog)

    if "delay_reason" in body:
        reason = (body["delay_reason"] or "").strip()
        if reason != (row["delay_reason"] or ""):
            events.append(("delay", row["delay_reason"], reason,
                           "登记延期原因" if reason else "清除延期原因"))
        sets.append("delay_reason=?")
        args.append(reason or None)

    if "deadline" in body:
        raw = (body["deadline"] or "").strip()
        if raw:
            dl = _norm_deadline(raw)
            if dl is None:
                return _err("非法截止时间", 422)
            if dl != (row["deadline"] or ""):
                events.append(("edit", row["deadline"], dl, "修改截止时间"))
            sets.append("deadline=?")
            args.append(dl)
        else:
            if row["deadline"]:
                events.append(("edit", row["deadline"], None, "清除截止时间"))
            sets.append("deadline=NULL")

    if "owner_id" in body:
        oid = body["owner_id"]
        if oid in (None, "", 0, "0"):
            oid = None
        else:
            try:
                oid = int(oid)
            except (TypeError, ValueError):
                return _err("负责人必须是成员 ID", 422)
            if not conn.execute("SELECT 1 FROM users WHERE id=?", (oid,)).fetchone():
                return _err("负责人成员不存在", 422)
        if oid != row["owner_id"]:
            name = conn.execute("SELECT name FROM users WHERE id=?", (oid,)).fetchone()
            events.append(("edit", row["owner_id"], oid,
                           f"负责人改为 {name['name'] if name else '待确认'}"))
        sets.append("owner_id=?")
        args.append(oid)
        sets.append("owner_confirmed=?")
        args.append(1 if oid is not None else 0)
        if oid is None and row["status"] not in ("done", "cancelled"):
            sets.append("status='pending'")
        elif oid is not None and row["owner_confirmed"] == 0 and row["status"] == "pending":
            sets.append("status='todo'")

    if not sets:
        return _err("没有可更新的内容", 422)
    args.append(tid)
    conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", args)
    for ev, frm, to, summary in events:
        dbm.log_task_event(conn, tid, ev, summary, from_value=frm, to_value=to)
    conn.commit()
    audit.log(conn, row["meeting_id"], "task_update", "ok",
              reason=f"status={body.get('status')}" if "status" in body else "",
              detail={"task_id": tid, "events": len(events)})
    return _json_ok({"ok": True, "events": len(events)})


@app.route("/api/tasks/<int:tid>", methods=["DELETE"])
def delete_task(tid: int):
    """软删除：保留审计与事件记录，列表/统计/提醒全部排除。"""
    conn = get_db()
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        return _err("任务不存在", 404)
    conn.execute("UPDATE tasks SET deleted_at=? WHERE id=?", (now_str(), tid))
    dbm.log_task_event(conn, tid, "delete", f"删除任务：{row['title']}",
                       from_value=row["status"], to_value="deleted")
    conn.commit()
    audit.log(conn, row["meeting_id"], "task_update", "ok", reason="human_deleted",
              detail={"task_id": tid})
    return _json_ok({"ok": True})


@app.route("/api/tasks/<int:tid>/events")
def task_events(tid: int):
    conn = get_db()
    rows = conn.execute(
        "SELECT event, from_value, to_value, summary, user, at FROM task_events"
        " WHERE task_id=? ORDER BY id DESC LIMIT 100", (tid,)).fetchall()
    return _json_ok([dict(r) for r in rows])


@app.route("/api/tasks/<int:tid>/comments", methods=["POST"])
def add_comment(tid: int):
    body = request.get_json(force=True, silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return _err("评论内容为空", 422)
    conn = get_db()
    row = conn.execute("SELECT id, comments, meeting_id FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        return _err("任务不存在", 404)
    try:
        items = json.loads(row["comments"] or "[]")
    except (TypeError, ValueError):
        items = []
    items.append({"user": body.get("user") or "我", "text": text[:500], "at": now_str()})
    conn.execute("UPDATE tasks SET comments=? WHERE id=?",
                 (json.dumps(items, ensure_ascii=False), tid))
    dbm.log_task_event(conn, tid, "comment", text[:200], user=body.get("user") or "我")
    conn.commit()
    return _json_ok({"ok": True, "count": len(items)}, 201)


# --------------------------------------------------------------------------
# 回执闭环（L1 企微）：/r/<token> 免登录回执页 + /api/receipt/<token>
# 群机器人只推不收，回执靠这条一次性签名链接，验证失败一律分类留痕
# --------------------------------------------------------------------------
STATUS_LABELS = {
    "pending": "待确认", "todo": "待开始", "doing": "进行中",
    "done": "已完成", "blocked": "已阻塞", "cancelled": "已取消",
}

RECEIPT_ERRORS = {
    "expired": ("链接已过期", "这条回执链接已超过有效期，请打开任务列表直接处理。"),
    "used": ("链接已使用过", "同一条回执链接只能使用一次，请打开任务列表直接处理。"),
    "bad_sign": ("链接无效", "链接校验没通过，可能不完整或被改过。"),
    "not_found": ("链接无效", "找不到这条回执记录，请打开任务列表直接处理。"),
    "unknown_action": ("未知操作", "回执动作不在允许范围内。"),
    "task_closed": ("任务已结束", "该任务已完成或已取消，无需再处理。"),
}

_RECEIPT_GONE = ("expired", "used", "task_closed")


def _render_receipt_error(reason: str, conn):
    title, desc = RECEIPT_ERRORS.get(reason, RECEIPT_ERRORS["bad_sign"])
    code = 410 if reason in _RECEIPT_GONE else 404
    audit.log(conn, None, "receipt", "failed", reason=f"page_{reason}",
              detail={"title": title})
    return render_template("receipt.html", page_title=title, error=reason,
                           error_title=title, error_desc=desc,
                           base_url=config.PUBLIC_BASE), code


@app.route("/r/<token>")
def receipt_page(token: str):
    """免登录回执页：只展示该任务，只允许三个动作，不含任何列表数据。"""
    conn = get_db()
    v = receipt.verify(conn, token)
    if not v["ok"]:
        return _render_receipt_error(v["reason"], conn)
    row = conn.execute(
        "SELECT t.*, u.name AS owner_name, m.topic AS meeting_topic"
        " FROM tasks t JOIN meetings m ON m.id=t.meeting_id"
        " LEFT JOIN users u ON u.id=t.owner_id WHERE t.id=?", (v["task_id"],)).fetchone()
    if not row or row["deleted_at"]:
        return _render_receipt_error("task_closed", conn)
    t = _task_row_extra(row)
    return render_template(
        "receipt.html",
        page_title="任务回执 · " + t["title"][:24],
        error=None, token=token,
        task={"title": t["title"],
              "owner_name": t.get("owner_name") or "待确认",
              "deadline_fmt": (t.get("deadline") or "未定")[:16],
              "status_label": STATUS_LABELS.get(t["status"], t["status"]),
              "meeting_topic": t.get("meeting_topic") or "",
              "is_overdue": t["is_overdue"],
              "days_overdue": t["days_overdue"]},
        expires_at=(v.get("expires_at") or "")[:16],
        base_url=config.PUBLIC_BASE)


@app.route("/api/receipt/<token>", methods=["POST"])
def do_receipt(token: str):
    body = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    res = receipt.consume(conn, token, (body.get("user") or "").strip(),
                          body.get("action"))
    if not res["ok"]:
        title, desc = RECEIPT_ERRORS.get(res["reason"], RECEIPT_ERRORS["bad_sign"])
        return _err(f"{title}：{desc}",
                    410 if res["reason"] in _RECEIPT_GONE else 400,
                    reason=res["reason"])
    return _json_ok(res)


@app.route("/api/tasks/<int:tid>/receipts")
def task_receipts(tid: int):
    """任务详情用：该任务尚未使用的回执与最近回执结果。"""
    conn = get_db()
    rows = conn.execute(
        "SELECT action, remind_type, channel, expires_at, created_at, used_at, used_by"
        " FROM reminder_receipts WHERE task_id=?"
        " ORDER BY created_at DESC LIMIT 20",
        (tid,)).fetchall()
    return _json_ok([dict(r) for r in rows])


# --------------------------------------------------------------------------
# 统计 / 提醒 / 通知 / 设置
# --------------------------------------------------------------------------
@app.route("/api/stats")
def stats():
    conn = get_db()
    now = now_str()
    cnt = {r["status"]: r["c"] for r in conn.execute(
        f"SELECT status, COUNT(*) c FROM tasks t WHERE {NOT_DELETED} GROUP BY status")}
    confirmed = conn.execute(
        f"SELECT COUNT(*) c FROM tasks t WHERE {NOT_DELETED}"
        " AND owner_confirmed=0 AND status='pending'").fetchone()["c"]
    overdue = conn.execute(
        f"SELECT COUNT(*) c FROM tasks t WHERE {NOT_DELETED} AND deadline IS NOT NULL"
        " AND deadline<? AND status IN ('todo','doing') AND owner_confirmed=1",
        (now,)).fetchone()["c"]
    due_today = conn.execute(
        f"SELECT COUNT(*) c FROM tasks t WHERE {NOT_DELETED} AND deadline IS NOT NULL"
        " AND date(deadline)=date('now','localtime')"
        " AND status IN ('todo','doing') AND owner_confirmed=1").fetchone()["c"]
    return _json_ok({
        "total": sum(cnt.values()),
        "pending": cnt.get("pending", 0),
        "todo": cnt.get("todo", 0),
        "doing": cnt.get("doing", 0),
        "done": cnt.get("done", 0),
        "blocked": cnt.get("blocked", 0),
        "cancelled": cnt.get("cancelled", 0),
        "unconfirmed": confirmed,
        "overdue": overdue,
        "due_today": due_today,
        "meetings": conn.execute("SELECT COUNT(*) c FROM meetings").fetchone()["c"],
    })


@app.route("/api/reminders")
def reminders():
    """页面级提醒：今日到期 + 已逾期（仅已确认负责人任务）。"""
    conn = get_db()
    base = ("SELECT t.*, u.name AS owner_name, m.topic AS meeting_topic FROM tasks t"
            " JOIN meetings m ON m.id=t.meeting_id LEFT JOIN users u ON u.id=t.owner_id"
            f" WHERE {NOT_DELETED} AND t.deadline IS NOT NULL"
            " AND t.status IN ('todo','doing') AND t.owner_confirmed=1")
    due_today = conn.execute(
        base + " AND date(t.deadline)=date('now','localtime') ORDER BY t.deadline").fetchall()
    overdue = conn.execute(
        base + " AND t.deadline < ? ORDER BY t.deadline", (now_str(),)).fetchall()
    return _json_ok({"due_today": [_task_row_extra(r) for r in due_today],
                     "overdue": [_task_row_extra(r) for r in overdue]})


@app.route("/api/reminders/run", methods=["POST"])
def run_reminders():
    """手动触发一次提醒扫描（幂等，可安全重复执行）。"""
    conn = get_db()
    s = reminder_engine.scan(conn)
    return _json_ok({"ok": True, "sent": s["sent"], "failed": s["failed"],
                     "skipped": s["skipped"], "overdue": s["overdue"],
                     "due_today": s["due_today"], "due_1d": s["due_1d"],
                     "escalate": s.get("escalate", 0),
                     # 口径拆分：sent 含站内兜底，sent_external 才是真正发到
                     # 企微/邮件的条数。前端必须按后者表述「已推送」。
                     "sent_external": s.get("sent_external", 0),
                     "sent_inbox": s.get("sent_inbox", 0),
                     "delivery": s.get("delivery", ""),
                     "suspicious": s["suspicious"], "hint": s.get("hint", "")})


@app.route("/api/notifications")
def list_notifications():
    conn = get_db()
    try:
        limit = max(1, min(200, int(request.args.get("limit") or 20)))
    except ValueError:
        limit = 20
    rows = conn.execute(
        "SELECT r.id, r.task_id, r.channel, r.remind_type, r.to_user, r.title,"
        " r.result, r.reason, r.at, t.title AS task_title"
        " FROM reminder_logs r LEFT JOIN tasks t ON t.id=r.task_id"
        " ORDER BY r.id DESC LIMIT ?", (limit,)).fetchall()
    unread = conn.execute(
        "SELECT COUNT(*) c FROM reminder_logs WHERE id > ?",
        (int(dbm.get_setting(conn, "notif_read_cursor", "0")),)).fetchone()["c"]
    # V15：随响应下发人话标签。库里的 channel/result/remind_type 是枚举，
    # 直接吐到界面上等于让用户读日志（实测 41 条记录全是 inbox+ok，
    # 界面上就重复了 41 遍「inbox · ok」）。
    # 标签由 core.notify 单一持有；原始枚举字段一律保留，不破坏既有下游。
    items = []
    for r in rows:
        item = {"id": r["id"], "at": r["at"], "channel": r["channel"],
                "remind_type": r["remind_type"], "result": r["result"],
                "reason": r["reason"], "to_user": r["to_user"],
                "title": r["title"] or r["task_title"] or ""}
        lab = notify.describe(item["channel"], item["result"], item["remind_type"])
        item["channel_label"] = lab["channel"]
        item["result_label"] = lab["result"]
        item["remind_label"] = lab["remind"]
        items.append(item)
    return _json_ok({"unread": unread, "items": items})


@app.route("/api/notifications/read", methods=["POST"])
def read_notifications():
    conn = get_db()
    row = conn.execute("SELECT MAX(id) m FROM reminder_logs").fetchone()
    dbm.set_setting(conn, "notif_read_cursor", str(row["m"] or 0))
    conn.commit()
    return _json_ok({"ok": True})


_POLICY_KEYS = ("quiet_start", "quiet_end", "overdue_interval_days",
                "max_overdue_pushes", "escalate_days")
_POLICY_RANGE = {"quiet_start": (0, 23), "quiet_end": (0, 23),
                 "overdue_interval_days": (1, 14),
                 "max_overdue_pushes": (1, 10), "escalate_days": (1, 30)}


@app.route("/api/settings")
def get_settings():
    conn = get_db()
    chans = notify.get_channels(conn)
    def cfg(t, k):
        return ((chans.get(t) or {}).get("config") or {}).get(k, "") or ""
    pol = {k: int(dbm.get_setting(conn, k, str(v)))
           for k, v in dbm.DEFAULT_POLICY.items()}
    secret = cfg("wecom_app", "secret")
    return _json_ok({
        "channels": {
            "wecom_webhook": cfg("wecom_webhook", "url"),
            "wecom_corp_id": cfg("wecom_app", "corp_id"),
            # secret 不回明文：只给尾 4 位掩码 + 是否已设置标记
            "wecom_secret": ("••••" + secret[-4:]) if secret else "",
            "wecom_secret_set": bool(secret),
            "wecom_agent_id": cfg("wecom_app", "agent_id"),
            # 企微应用消息收件人（企微 userid，| 分隔，留空=@all）
            "wecom_to_user": cfg("wecom_app", "to_user"),
            "email": cfg("email", "smtp"),
            # 邮件默认收件人（成员未配邮箱时兜底；留空=发给 smtp 账号自身）
            "email_default_to": cfg("email", "default_to"),
        },
        "remind_hour": dbm.get_setting(conn, "remind_hour", "9"),
        "policy": pol,
        "flags": {
            "escalate_enabled": dbm.get_setting(conn, "escalate_enabled", "1") == "1",
            "weekly_report": dbm.get_setting(conn, "weekly_report", "1") == "1",
        },
        "public_base": config.PUBLIC_BASE,
        "public_base_is_local": config.PUBLIC_BASE_IS_LOCAL,
        "llm": {
            "base_url": config.LLM_BASE_URL,
            "model": config.LLM_MODEL,
            # key 不回明文：只给尾 4 位掩码 + 是否已设置标记（同 wecom secret 协议）
            "api_key": ("••••" + config.API_KEY[-4:]) if config.API_KEY else "",
            "api_key_set": bool(config.API_KEY),
            "mode": config.llm_mode(),
            "mock": config.MOCK_MODE,
            # V8.2 韧性参数（只读展示，便于判断「是不是超时设小了」）
            "timeout": config.LLM_TIMEOUT,
            "connect_timeout": config.LLM_CONNECT_TIMEOUT,
            "max_tokens": config.LLM_MAX_TOKENS,
            # 实测安全下限：前端据此对「填得太小」给出可执行告警
            "max_tokens_safe": getattr(config, "LLM_MAX_TOKENS_SAFE",
                                       config.LLM_MAX_TOKENS),
            "max_tokens_min": getattr(config, "_LLM_MAX_TOKENS_MIN", 256),
            "max_tokens_max": getattr(config, "_LLM_MAX_TOKENS_MAX", 128000),
            "max_retries": config.LLM_MAX_RETRIES,
            "fallback": config.LLM_FALLBACK,
        },
        "asr": {
            "api_url": config.ASR_API_URL,
            "api_key": ("••••" + config.ASR_API_KEY[-4:]) if config.ASR_API_KEY else "",
            "api_key_set": bool(config.ASR_API_KEY),
            "model": config.ASR_MODEL,
            "engine": asr.default_engine(),
        },
        "status_text": notify.status_text(conn),
    })


@app.route("/api/settings", methods=["PUT"])
def put_settings():
    body = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    ch = body.get("channels") or {}
    webhook = (ch.get("wecom_webhook") or "").strip()
    notify.save_channel(conn, "wecom_webhook", {"url": webhook}, bool(webhook))
    corp = (ch.get("wecom_corp_id") or "").strip()
    agent = (ch.get("wecom_agent_id") or "").strip()
    # secret 掩码协议：含 •（前端把 GET 的掩码原样回传）-> 保留旧值；
    # 非空新值 -> 更新；空串 -> 清空。
    secret_new = (ch.get("wecom_secret") or "").strip()
    old_secret = ((notify.get_channels(conn).get("wecom_app") or {})
                  .get("config") or {}).get("secret", "") or ""
    if "•" in secret_new:
        secret = old_secret
    else:
        secret = secret_new
    to_user = (ch.get("wecom_to_user") or "").strip()
    notify.save_channel(conn, "wecom_app",
                        {"corp_id": corp, "secret": secret, "agent_id": agent,
                         "to_user": to_user},
                        bool(corp and secret and agent))
    smtp = (ch.get("email") or "").strip()
    old_email_cfg = (notify.get_channels(conn).get("email") or {}).get("config") or {}
    dft_to = (ch.get("email_default_to") or "").strip()
    if not dft_to and "email_default_to" not in ch:
        dft_to = (old_email_cfg.get("default_to") or "").strip()
    notify.save_channel(conn, "email",
                        {"smtp": smtp, "default_to": dft_to},
                        smtp.count("|") == 2)
    if body.get("remind_hour") is not None:
        try:
            hour = max(0, min(23, int(body["remind_hour"])))
            dbm.set_setting(conn, "remind_hour", str(hour))
        except (TypeError, ValueError):
            return _err("提醒时间必须是 0-23 的整数", 422)
    pol = body.get("policy") or {}
    for k, (lo, hi) in _POLICY_RANGE.items():
        if k in pol:
            try:
                v = int(pol[k])
            except (TypeError, ValueError):
                return _err(f"{k} 必须是整数", 422)
            if not lo <= v <= hi:
                return _err(f"{k} 必须在 {lo}-{hi} 之间", 422)
            dbm.set_setting(conn, k, str(v))
    flags = body.get("flags") or {}
    for k in ("escalate_enabled", "weekly_report"):
        if k in flags:
            dbm.set_setting(conn, k, "1" if flags[k] else "0")
    # --- 模型 / API（V4.1）：运行时热更新 + 落库 ---
    llm_in = body.get("llm") or {}
    if llm_in:
        # V12c：三种语义必须分开，不许压进同一个 None。
        #   字段缺失   -> 不动（不 apply、不写库）
        #   字段空串   -> 恢复部署默认
        #   api_key 掩码 -> 保留 DB 现值（**绝不删**，V12c 前就是这里删的）
        has = llm_in.__contains__
        key_raw = (llm_in.get("api_key") or "").strip()
        if has("api_key"):
            key_keep = "•" in key_raw      # 掩码回传 = 保留旧值
            key_new = None if key_keep else key_raw
        else:
            key_keep = False
            key_new = None            # 缺失：运行时也不许被重置成 .env 默认
        base_new = ((llm_in.get("base_url") or "").strip()
                    if has("base_url") else None)
        model_new = ((llm_in.get("model") or "").strip()
                     if has("model") else None)
        mode_new = ((llm_in.get("mode") or "").strip()
                    if has("mode") else None)
        if mode_new and mode_new not in ("auto", "real", "mock"):
            return _err("识别方式必须是 auto / real / mock", 422)
        config.apply_llm_settings(api_key=key_new, base_url=base_new,
                                  model=model_new, mode=mode_new)
        # V9：配置变了，旧的熔断结论不再适用。不复位会出现「用户改对了
        # base_url，却还要等冷却结束才生效」，非常反直觉。
        llm_client.breaker_reset("settings_changed")
        # ★ 掩码回传必须原样保留 DB 现值。V12c 前这里写
        #   `if key_new: ... else: DELETE`，而掩码路径把 key_new 置成了 None，
        #   于是走 else **把已保存的 Key 从库里删掉**。症状：在设置页保存任何
        #   其它改动后重启，Key 消失、抽取全量降级为规则抽取
        #   （2026-09-17 实际发生，靠 SQLite 空闲页取证才把 Key 捞回来）。
        if key_keep:
            pass                                  # 保留 DB 现值，绝不删
        elif has("api_key"):
            if key_new:
                dbm.set_setting(conn, "llm_api_key", key_new)
            else:
                conn.execute("DELETE FROM settings WHERE key='llm_api_key'")
        if base_new is not None:
            dbm.set_setting(conn, "llm_base_url", base_new)
        if model_new is not None:
            dbm.set_setting(conn, "llm_model", model_new)
        if mode_new is not None:
            dbm.set_setting(conn, "llm_mode", mode_new or "auto")
        # V8.2：韧性参数热更新 + 落库（网关慢时临时调大超时，不必改代码重启）
        timeout_new = llm_in.get("timeout")
        if timeout_new not in (None, ""):
            try:
                timeout_new = int(timeout_new)
            except (TypeError, ValueError):
                return _err("llm.timeout 必须是整数秒", 422)
            if not 5 <= timeout_new <= 1800:
                return _err("llm.timeout 必须在 5-1800 秒之间", 422)
            config.apply_llm_resilience(timeout=timeout_new)
            dbm.set_setting(conn, "llm_timeout", str(timeout_new))
        # V13：输出上限可在设置页调整。长会议抽取 100% 失败的元凶就是它，
        # 而它原先只能通过改 config.py / .env 再重启来调，用户无从下手。
        if "max_tokens" in llm_in:
            mt_raw = llm_in.get("max_tokens")
            if mt_raw in (None, ""):
                pass                       # 空 = 不动（与 timeout 语义一致）
            else:
                try:
                    mt_new = int(mt_raw)
                except (TypeError, ValueError):
                    return _err("llm.max_tokens 必须是整数", 422)
                mt_lo = getattr(config, "_LLM_MAX_TOKENS_MIN", 256)
                mt_hi = getattr(config, "_LLM_MAX_TOKENS_MAX", 128000)
                if not mt_lo <= mt_new <= mt_hi:
                    return _err(
                        "llm.max_tokens 必须在 %d-%d 之间" % (mt_lo, mt_hi), 422)
                config.apply_llm_resilience(max_tokens=mt_new)
                dbm.set_setting(conn, "llm_max_tokens", str(mt_new))
        if "fallback" in llm_in:
            fb_new = bool(llm_in["fallback"])
            config.apply_llm_resilience(fallback=fb_new)
            dbm.set_setting(conn, "llm_fallback", "1" if fb_new else "0")
    asr_in = body.get("asr") or {}
    if asr_in:
        # V12c：与 llm 分支同型缺陷（掩码回传会把 asr_api_key 删掉），一并修。
        has_a = asr_in.__contains__
        akey_raw = (asr_in.get("api_key") or "").strip()
        if has_a("api_key"):
            akey_keep = "•" in akey_raw
            akey_new = None if akey_keep else akey_raw
        else:
            akey_keep = False
            akey_new = None
        aurl_new = ((asr_in.get("api_url") or "").strip()
                    if has_a("api_url") else None)
        amodel_new = ((asr_in.get("model") or "").strip()
                      if has_a("model") else None)
        config.apply_asr_settings(api_url=aurl_new, api_key=akey_new,
                                  model=amodel_new)
        if aurl_new is not None:
            dbm.set_setting(conn, "asr_api_url", aurl_new)
        if akey_keep:
            pass
        elif has_a("api_key"):
            if akey_new:
                dbm.set_setting(conn, "asr_api_key", akey_new)
            else:
                conn.execute("DELETE FROM settings WHERE key='asr_api_key'")
        if amodel_new is not None:
            dbm.set_setting(conn, "asr_model", amodel_new)
    conn.commit()
    audit.log(conn, None, "settings", "ok",
              detail={"llm_model": config.LLM_MODEL, "llm_mode": config.llm_mode(),
                      "llm_key_set": bool(config.API_KEY),
                      "asr_engine": asr.default_engine() or "none"})
    audit.log(conn, None, "settings", "ok",
              detail={"channels": notify.count_configured(conn),
                      "policy": {k: dbm.get_setting(conn, k, "?")
                                 for k in _POLICY_KEYS}})
    return _json_ok({"ok": True, "status_text": notify.status_text(conn)})


@app.route("/api/settings/test", methods=["POST"])
def test_channel():
    """连通性测试：向第一个外部通道发一条测试消息。"""
    conn = get_db()
    r = notify.test_send(conn)
    conn.commit()
    return _json_ok(r, 200 if r["ok"] else 502)


@app.route("/api/settings/test_llm", methods=["POST"])
def test_llm():
    """模型连通性测试：MOCK 模式如实说明；真实模式发最小 JSON 请求测往返。"""
    t0 = datetime.now()
    if config.MOCK_MODE:
        return _json_ok({"ok": True, "mock": True, "model": "mock-rules",
                         "latency_ms": 0,
                         "timeout": config.LLM_TIMEOUT,
                         "max_tokens": config.LLM_MAX_TOKENS,
                         "message": "当前是本地规则模式（没有调用外部服务），"
                                    "如需真实识别请在下方填入密钥并选真实模式"})
    try:
        # 用户主动点「测试连接」的语义 = 「现在就要一个真实答案」：
        # 不能被熔断短路掉（否则上游恢复了也永远测不出来），但也不该让用户
        # 白等一整个 read_timeout。折中：先用短探针判存活，探针过了再
        # 复位熔断走正式请求。
        _diag = llm_client.probe_upstream_public()
        if not _diag.get("ok"):
            ms = int((datetime.now() - t0).total_seconds() * 1000)
            _bk = llm_client.breaker_state()
            # 原来这里把一切探针失败都说成「补全接口已挂死」。2026-09-17 实测：
            # 上游 0.14s 就回了 403「token 无权访问该模型」，真相是模型名失效，
            # 文案却把人引向「等上游恢复」——方向反了。按诊断结果分别给结论。
            _why = {
                "llm_model_no_access":
                    f"模型不可用：模型服务明确拒绝了 {config.LLM_MODEL}"
                    f"（当前密钥没有这个模型的权限）。这不是网络问题，等不会自愈，"
                    f"请到「设置」改用允许的模型名。",
                "llm_bad_key": "密钥无效或已过期，请到「设置」更新密钥。",
                "llm_quota": "额度不足或被限流，请检查账户余额。",
                "llm_timeout":
                    f"测试请求 {ms / 1000:.0f} 秒内没有返回：模型服务能连上，但不响应请求。",
                "llm_connect_timeout": "连不上模型服务地址，请核对「服务地址」是否填对。",
                "llm_network": "访问模型服务时网络异常。",
            }.get(_diag.get("reason") or "")
            if not _why:
                if _diag.get("status"):
                    _why = (f"模型服务返回 HTTP {_diag['status']}，"
                            f"{'这是对方服务器的问题' if _diag['status'] >= 500 else '请求被拒绝'}。")
                else:
                    _why = f"测试请求 {ms / 1000:.0f} 秒内没有返回。"
            return _json_ok({"ok": False, "mock": False,
                             "model": config.LLM_MODEL,
                             "latency_ms": ms, "breaker": _bk,
                             "timeout": config.LLM_TIMEOUT,
                             "max_tokens": config.LLM_MAX_TOKENS,
                             "reason": _diag.get("reason") or "",
                             "upstream_status": _diag.get("status"),
                             "detail": (_diag.get("detail") or "")[:300],
                             "message": f"{_why}模型服务已累计暂停 {_bk['trips']} 次"})
        llm_client.breaker_reset("test_llm_probe_passed")
        data = llm_client.chat_json(
            [{"role": "user",
              "content": '连通性测试。只返回 JSON：{"ok": true}'}])
        ms = int((datetime.now() - t0).total_seconds() * 1000)
        ok = isinstance(data, dict) and data.get("ok") is True
        # V12：这条探针只跑约 10 token 的极小往返，**证明不了长会议抽取可用**。
        # 风险判定抽到 _llm_risk_note（纯函数、可单测）。
        _risk = _llm_risk_note(ms)
        return _json_ok({"ok": ok, "mock": False, "model": config.LLM_MODEL,
                         "breaker": llm_client.breaker_state(),
                         "latency_ms": ms,
                         "timeout": config.LLM_TIMEOUT,
                         "max_tokens": config.LLM_MAX_TOKENS,
                         "message": ((f"连接正常（{config.LLM_MODEL}，{ms}ms）"
                                      f"—— 本次只发了一个极小的测试请求（约 10 token），"
                                      f"不代表长会议识别可用{_risk}") if ok
                                     else "能连上但返回的内容格式不对，请核对模型是否支持 JSON 输出")})
    except Exception as e:  # noqa: BLE001 - 测试端点吞掉细节转人类可读信息
        ms = int((datetime.now() - t0).total_seconds() * 1000)
        detail = getattr(e, "detail", "") or str(e)
        return _json_ok({"ok": False, "mock": False, "model": config.LLM_MODEL,
        "breaker": llm_client.breaker_state(),
                         "latency_ms": ms,
                         "message": f"连接失败：{getattr(e, 'reason', '') or ''} "
                                    f"{str(detail)[:180]}".strip()})


# --------------------------------------------------------------------------
# 导出
# --------------------------------------------------------------------------
def _export_rows():
    conn = get_db()
    return conn.execute(
        "SELECT m.topic AS 会议, m.held_at AS 会议时间, t.title AS 任务,"
        " COALESCE(u.name,'') AS 负责人, t.status AS 状态,"
        " COALESCE(t.deadline,'') AS 截止时间, COALESCE(t.priority,'') AS 优先级"
        " FROM tasks t JOIN meetings m ON m.id=t.meeting_id"
        f" LEFT JOIN users u ON u.id=t.owner_id WHERE {NOT_DELETED}"
        " ORDER BY m.held_at, t.id").fetchall()


_EXPORT_COLS = ["会议", "会议时间", "任务", "负责人", "状态", "截止时间", "优先级"]


@app.route("/api/export/tasks.csv")
def export_csv():
    # csv 模块标准转义：字段内逗号/换行/引号一律加引号包裹，数据零篡改
    # （旧实现把半角逗号替换为全角，破坏数据且遇换行符会撕行）
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(_EXPORT_COLS)
    for r in _export_rows():
        writer.writerow([str(r[c] if r[c] is not None else "") for c in _EXPORT_COLS])
    return Response(buf.getvalue().encode("utf-8-sig"),
                    mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition":
                             "attachment; filename*=UTF-8''" +
                             urllib.parse.quote("任务清单.csv")})


@app.route("/api/export/tasks.md")
def export_md():
    rows = _export_rows()
    cols = _EXPORT_COLS
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in rows:
        lines.append("| " + " | ".join(str(r[c]).replace("|", "｜") for c in cols) + " |")
    content = "\n".join(lines)
    return Response(content, mimetype="text/markdown; charset=utf-8",
                    headers={"Content-Disposition":
                             "attachment; filename*=UTF-8''" +
                             urllib.parse.quote("任务清单.md")})


# --------------------------------------------------------------------------
# 启动
# --------------------------------------------------------------------------
def main() -> None:
    setup_logging()
    dbm.init_db()               # 建表 + 迁移 + 种子（幂等）
    daily_backup()
    removed = asr.cleanup_old_audio()
    if removed:
        logging.info("清理过期音频 %d 个", removed)

    if os.environ.get("MTT_NO_SCHEDULER") != "1":
        # 注意：SQLite 连接不能跨线程复用，小时数在调度线程内临时开连接读取
        def _hour_getter():
            c = dbm.get_conn()
            try:
                return dbm.get_setting(c, "remind_hour", "9")
            finally:
                c.close()

        try:
            from scripts.reminder_engine import start_background_scheduler
            start_background_scheduler(_hour_getter)
        except Exception as e:                              # noqa: BLE001
            logging.warning("提醒调度启动失败：%s", e)

    print(f"MTT V3 会议任务助手启动: http://{config.HOST}:{config.PORT}")
    print(f"识别方式: {'本地规则' if config.MOCK_MODE else config.LLM_MODEL}"
          f" | 转写引擎: {asr.default_engine() or '未安装（录音功能不可用）'}")
    print(f"提醒方式: {notify.status_text(dbm.get_conn())}")
    if config.PUBLIC_BASE_IS_LOCAL:
        conn0 = dbm.get_conn()
        try:
            has_external = notify.count_configured(conn0) > 0
        finally:
            conn0.close()
        if has_external:
            print("=" * 62)
            print("⚠ 回执链接域名仍是本机地址 (127.0.0.1/localhost)！")
            print("  企微群成员 / 邮件收件人将无法打开任务链接。")
            print("  修复：在 .env 配置 PUBLIC_BASE=http://<局域网IP或域名>:8765 后重启。")
            print("=" * 62)

    use_waitress = os.environ.get("MTT_WAITRESS", "1") not in ("0", "false", "no")
    if use_waitress:
        try:
            from waitress import serve
            serve(app, host=config.HOST, port=config.PORT, threads=8)
            return
        except ImportError:
            print("(未安装 waitress，回退 Flask 多线程模式)")
    app.run(host=config.HOST, port=config.PORT, debug=False, threaded=True)  # F3


if __name__ == "__main__":
    main()
