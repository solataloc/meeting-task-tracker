# [V16B-TITLE-NOUN-ORDER] 「这个/那个 + 名词」交替改长优先（原「事」在「事情」前，残留「情」）
# [V16-OWNER-RECALL] owner 召回修复（谈/找/催/查 + 贪婪回退 + 首人称短状语），
# 见 scripts/patch_v16_owner_recall.py 与评测集 _eval_owner.py
# -*- coding: utf-8 -*-
# V17B-PLAIN-WORDING: 面向用户的文案改为通俗书面语（2026-09-28）
"""LLM 网关：OpenAI 兼容 chat/completions -> 结构化 JSON。

对应 V2.1 §2/§5 + 防坑 C1/C2/C17：
- response_format={"type":"json_object"} + temperature=0
- 解析失败重试 1 次 -> 仍失败抛 ExtractionError（上层入失败队列 + 审计，不静默）
- 无 API key / MOCK_MODE=true 时走本地确定性规则抽取（mock），开箱可跑、回归可复现
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Optional

import requests

import config

from core.prompts import PROMPT_VER

ALLOWED_ACTION = {"modify", "create", "test", "research", "follow_up", "other"}


class ExtractionError(Exception):
    """抽取失败（含原因分类，审计用）。"""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


# ---------------------------------------------------------------------------
# 真实 LLM 通道
# ---------------------------------------------------------------------------
_LOG = logging.getLogger("mtt.llm")

# 重试无意义的失败原因：重试不会变好，只会白等一个超时周期并误导排查方向。
# （4xx / 结构错误 / 输出截断 / 空输出 都属于确定性失败）
_NON_RETRYABLE = {"parse_failed", "not_object", "output_truncated",
                  "empty_output", "bad_structure"}


# ---------------------------------------------------------------------------
# V9 熔断器：上游持续挂死时不再让用户干等
# ---------------------------------------------------------------------------
# 设计取舍（记录理由，避免后人"顺手优化"掉）：
# 1. 熔断的是「上游不可用」而非「任何失败」。4xx 是配置问题、parse_failed 是
#    模型输出格式问题 —— 上游都活着，熔断它们只会让用户改完配置还得等冷却。
# 2. 冷却期不是简单丢弃请求，而是**即时降级**：extract_json 捕获
#    llm_breaker_open 后照常走本地规则引擎，链路始终有产出。
# 3. 冷却结束用「极小探针」而不是直接放行全量请求：挂死的上游对
#    max_tokens=3 也不响应，探针能在 15s 内给出判断，而全量请求要等满 180s。
# 4. 状态是进程内的：waitress 单进程多线程共享，重启后归零（多等一次而已，
#    不值得为此引入持久化文件的一致性负担）。
_BREAKER_LOCK = threading.RLock()
_BREAKER = {
    "consecutive": 0,      # 连续「上游不可用」次数
    "open_until": 0.0,     # 熔断解除时刻（time.monotonic）
    "cooldown": 0.0,       # 当前冷却时长（秒），指数退避
    "reason": "",          # 最近一次失败原因
    "trips": 0,            # 累计熔断次数
    "last_fail_at": 0.0,
    "last_ok_at": 0.0,
}

# 判定为「上游不可用」的原因（可重试且与上游健康相关）
_UPSTREAM_DOWN_REASONS = {"llm_timeout", "llm_connect_timeout", "llm_network"}


def _is_upstream_down(reason: str) -> bool:
    """该失败是否说明「上游不可用」（而非我们自己的配置/解析问题）。"""
    if reason in _UPSTREAM_DOWN_REASONS:
        return True
    if reason.startswith("llm_http_"):
        try:
            code = int(reason.rsplit("_", 1)[1])
        except (ValueError, IndexError):
            return False
        return 500 <= code < 600
    return False


def breaker_state() -> dict:
    """熔断器快照（供 /api/health 直接吐给前端）。"""
    with _BREAKER_LOCK:
        remaining = max(0.0, _BREAKER["open_until"] - time.monotonic())
        return {
            "enabled": bool(getattr(config, "LLM_BREAKER", True)),
            "open": remaining > 0,
            "consecutive": _BREAKER["consecutive"],
            "cooldown": round(_BREAKER["cooldown"], 1),
            "remaining": round(remaining, 1),
            "reason": _BREAKER["reason"],
            "trips": _BREAKER["trips"],
        }


def breaker_reset(reason: str = "manual") -> None:
    """手动复位（改配置后立即生效 / 测试隔离用）。"""
    with _BREAKER_LOCK:
        _BREAKER.update({"consecutive": 0, "open_until": 0.0, "cooldown": 0.0,
                         "reason": f"reset:{reason}" if reason else ""})


def _breaker_note_failure(reason: str) -> None:
    # 开关关闭时必须完全不记账：否则「关掉熔断」只是不短路，
    # 状态里仍会显示 open=True，用户按状态判断会得出错误结论。
    if not getattr(config, "LLM_BREAKER", True):
        return
    with _BREAKER_LOCK:
        _BREAKER["consecutive"] += 1
        _BREAKER["reason"] = reason
        _BREAKER["last_fail_at"] = time.time()
        threshold = int(getattr(config, "LLM_BREAKER_THRESHOLD", 2) or 1)
        if _BREAKER["consecutive"] < threshold:
            return
        base = float(getattr(config, "LLM_BREAKER_COOLDOWN", 60) or 60)
        cap = float(getattr(config, "LLM_BREAKER_COOLDOWN_MAX", 600) or 600)
        prev = _BREAKER["cooldown"]
        cd = base if prev <= 0 else min(cap, prev * 2)
        _BREAKER["cooldown"] = cd
        _BREAKER["open_until"] = time.monotonic() + cd
        _BREAKER["trips"] += 1
        _LOG.warning(
            "LLM 熔断打开：连续 %d 次上游不可用（最近 reason=%s），"
            "冷却 %.0fs 内抽取直接走本地降级，不再发起请求",
            _BREAKER["consecutive"], reason, cd)


def _breaker_note_success() -> None:
    with _BREAKER_LOCK:
        if _BREAKER["consecutive"] or _BREAKER["cooldown"]:
            _LOG.info("LLM 熔断关闭：上游恢复，连续失败计数归零")
        _BREAKER.update({"consecutive": 0, "open_until": 0.0, "cooldown": 0.0,
                         "reason": "", "last_ok_at": time.time()})


def _classify_http_failure(status: int, body: str) -> str:
    """把非 200 响应体翻成**可据此行动**的 reason。

    同一个 403 可能是「模型没授权」也可能是「Key 被停」，处理方式完全不同：
    前者要改模型名，后者要换 Key。不拆开的话用户只看到 llm_http_403，
    不知道该改什么（2026-09-17 实测：网关明确回了
    `This token has no access to model glm-5.3-flash`，界面却报「补全接口已
    挂死」，把配置问题误导成网络问题）。

    注意：返回值只用于**告知**，不参与熔断记账 ——
    这些都是确定性失败，重试和熔断都救不了。
    """
    low = (body or "").lower()
    if "no access to model" in low or "model not found" in low \
            or "does not exist" in low:
        return "llm_model_no_access"
    if status == 401 or "invalid api key" in low or "token is invalid" in low:
        return "llm_bad_key"
    if status == 429 or "rate limit" in low or "insufficient" in low \
            or "quota" in low:
        return "llm_quota"
    return f"llm_http_{status}"


def _probe_upstream() -> dict:
    """半开探针：极小请求 + 短超时，判断上游是否恢复，并**说明**为什么没恢复。

    返回诊断字典而不是 bool：调用方（设置页「测试连接」）必须把
    「模型没授权」「Key 无效」「接口挂死」区分开，bool 会逼它猜，实测就猜错了。
    字典字段：ok / status / reason / detail / model / elapsed_ms。

    刻意不带 response_format —— 部分网关对 max_tokens=1 叠加 json_object
    会直接报参数错误，把「上游活着」误判成「上游挂了」。
    """
    url = f"{config.LLM_BASE_URL}/chat/completions"
    payload = {"model": config.LLM_MODEL,
               "messages": [{"role": "user", "content": "ping"}],
               "max_tokens": 1}
    connect = min(3, int(getattr(config, "LLM_CONNECT_TIMEOUT", 10) or 3))
    read = int(getattr(config, "LLM_BREAKER_PROBE_TIMEOUT", 15) or 15)
    t0 = time.time()
    diag = {"ok": False, "status": None, "reason": "", "detail": "",
            "model": config.LLM_MODEL, "elapsed_ms": 0}
    try:
        resp = requests.post(url, headers={
            "Authorization": f"Bearer {config.API_KEY}",
            "Content-Type": "application/json",
        }, json=payload, timeout=(connect, read))
        diag["status"] = resp.status_code
        diag["ok"] = resp.status_code == 200
        if not diag["ok"]:
            diag["reason"] = _classify_http_failure(resp.status_code, resp.text)
            diag["detail"] = (resp.text or "")[:300]
        _LOG.info("LLM 半开探针 %s 耗时%.1fs status=%s reason=%s",
                  "通过" if diag["ok"] else "未通过", time.time() - t0,
                  resp.status_code, diag["reason"])
    except requests.exceptions.ConnectTimeout as e:
        diag["reason"] = "llm_connect_timeout"
        diag["detail"] = f"connect_timeout={connect}s {type(e).__name__}"
        _LOG.warning("LLM 半开探针连接超时 %ss", connect)
    except requests.exceptions.ReadTimeout as e:
        diag["reason"] = "llm_timeout"
        diag["detail"] = f"read_timeout={read}s {type(e).__name__}"
        _LOG.warning("LLM 半开探针读取超时 %ss（上游接受了连接但不返回）", read)
    except requests.exceptions.RequestException as e:
        diag["reason"] = "llm_network"
        diag["detail"] = f"{type(e).__name__}: {e}"[:200]
        _LOG.warning("LLM 半开探针网络异常 %s: %s", type(e).__name__, str(e)[:150])
    diag["elapsed_ms"] = int((time.time() - t0) * 1000)
    return diag


def probe_upstream_public() -> dict:
    """供「测试连接」端点使用：外部想主动探一次上游时调用，返回诊断字典。"""
    return _probe_upstream()


def _breaker_gate() -> None:
    """调用前闸门：熔断打开 -> 立即抛错（不发起 HTTP）；冷却到期 -> 先探针。"""
    if not getattr(config, "LLM_BREAKER", True):
        return
    with _BREAKER_LOCK:
        remaining = _BREAKER["open_until"] - time.monotonic()
        reason = _BREAKER["reason"]
        armed = _BREAKER["cooldown"] > 0
    if remaining > 0:
        raise ExtractionError(
            "llm_breaker_open",
            f"模型服务连续失败，已暂停使用，约 {remaining:.0f} 秒后自动重试；"
            f"最近原因 {reason}")
    if not armed:
        return
    # 冷却刚到期：半开探测
    _diag = _probe_upstream()
    if _diag["ok"]:
        # 探针只证明「上游响应了」，不重置连续计数 —— 等真实请求成功再归零
        with _BREAKER_LOCK:
            _BREAKER["open_until"] = 0.0
        return
    # 记真实 reason。原来恒记 llm_probe_timeout：探针遇到 403 也会被记成
    # "超时"，事后看熔断原因根本对不上上游实际报的错。
    _breaker_note_failure(_diag["reason"] or "llm_probe_timeout")
    st = breaker_state()
    raise ExtractionError(
        "llm_breaker_open",
        f"模型服务仍未恢复，暂停时间延长至 {st['cooldown']:.0f} 秒；"
        f"最近原因 {st['reason']}")



def _strip_code_fence(text: str) -> str:
    """剥离 markdown 代码围栏。

    即便请求里带了 response_format=json_object，仍有大量模型（尤其第三方代理
    后面的国产模型）返回 ```json ... ```。此前直接 json.loads 必然失败，
    表现为「LLM 抽取失败」，实际只是包装了一层。
    支持 ```json\n{...}\n```、```\n{...}\n```、```json{...}``` 三种写法。
    """
    t = (text or "").strip()
    if "```" not in t:
        return t
    first = t.find("```")
    rest = t[first + 3:]
    nl = rest.find("\n")
    if nl == -1:
        # ```json{...}``` 同行写法
        rest = rest.split("```")[0]
        m = re.match(r"[a-zA-Z0-9_-]*", rest)
        rest = rest[m.end():] if m else rest
        return rest.strip()
    head = rest[:nl].strip()
    if re.fullmatch(r"[a-zA-Z0-9_-]*", head):
        rest = rest[nl + 1:]
    close = rest.rfind("```")
    if close >= 0:
        rest = rest[:close]
    return rest.strip()


def _json_candidates(text: str):
    """按可能性从高到低产出候选 JSON 文本（去重、保序）。"""
    t = (text or "").strip()
    if not t:
        return
    seen = set()

    def emit(v):
        v = (v or "").strip()
        if v and v not in seen:
            seen.add(v)
            return v
        return None

    c = emit(t)
    if c:
        yield c
    unfenced = _strip_code_fence(t)
    c = emit(unfenced)
    if c:
        yield c
    # 前后有解释文字：取首个 { 到末个 }
    for base in (t, unfenced):
        if not base:
            continue
        a, b = base.find("{"), base.rfind("}")
        if 0 <= a < b:
            c = emit(base[a:b + 1])
            if c:
                yield c


def _parse_content(content, finish_reason: Optional[str]) -> dict:
    """把模型输出解析成 dict；失败时给出**精确**的失败原因。"""
    if content is None or not str(content).strip():
        raise ExtractionError("empty_output",
                              f"finish_reason={finish_reason} content 为空")
    text = str(content)
    last_exc: Optional[Exception] = None
    for cand in _json_candidates(text):
        try:
            data = json.loads(cand)
        except Exception as e:  # noqa: BLE001 - 逐个候选尝试
            last_exc = e
            continue
        if isinstance(data, list):
            # 少数模型把结果包成单元素数组，等价于对象，直接解包
            if len(data) == 1 and isinstance(data[0], dict):
                return data[0]
            raise ExtractionError("not_object",
                                  f"顶层是数组 len={len(data)}")
        if not isinstance(data, dict):
            raise ExtractionError("not_object",
                                  f"顶层是 {type(data).__name__}")
        return data
    # 全候选都解析不出来：先分辨「被截断」还是「真的不是 JSON」
    if finish_reason == "length":
        raise ExtractionError(
            "output_truncated",
            "finish_reason=length，输出被输出上限截断（非格式问题）；"
            "可调大 LLM_MAX_TOKENS 或将长会议分段导入")
    raise ExtractionError(
        "parse_failed",
        f"{type(last_exc).__name__}: {last_exc}"[:300] if last_exc else "无候选")


def _response_content(resp):
    """取 (content, finish_reason)；响应结构异常 -> bad_structure。"""
    try:
        j = resp.json()
    except Exception as e:  # noqa: BLE001
        raise ExtractionError("bad_structure", f"响应体非 JSON：{str(e)[:200]}")
    if not isinstance(j, dict):
        raise ExtractionError("bad_structure", "响应顶层不是对象")
    choices = j.get("choices")
    if not isinstance(choices, list) or not choices:
        err = j.get("error") or j.get("message")
        raise ExtractionError(
            "bad_structure",
            f"无 choices；网关返回：{str(err)[:200]}" if err else "无 choices 字段")
    ch0 = choices[0] if isinstance(choices[0], dict) else {}
    msg = ch0.get("message") if isinstance(ch0.get("message"), dict) else {}
    content = msg.get("content")
    if content is None:
        content = msg.get("text")           # 少数实现放在 text
    return content, ch0.get("finish_reason")


def chat_json(messages: list[dict], temperature: float = 0.0,
              max_retries: Optional[int] = None) -> dict:
    """调用 OpenAI 兼容接口并返回解析后的 dict；失败抛 ExtractionError。

    行为契约：
    - 超时 = (LLM_CONNECT_TIMEOUT, LLM_TIMEOUT)，连接阶段不再白等读取周期
    - 显式 max_tokens，避免输出被服务端默认上限截断
    - 5xx / 超时 / 网络错误 重试（含退避）；4xx 与确定性解析失败不重试
    - 每次调用都写日志（成功记耗时，失败记原因分类），保证线上可追溯
    """
    _breaker_gate()          # V9：熔断打开时即时失败，不再白等一个超时周期
    url = f"{config.LLM_BASE_URL}/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": config.LLM_MODEL,
        "messages": messages,
        "temperature": temperature,
        "response_format": {"type": "json_object"},
        "max_tokens": getattr(config, "LLM_MAX_TOKENS", 4096),
    }
    if max_retries is None:
        max_retries = getattr(config, "LLM_MAX_RETRIES", 1)
    timeout = (getattr(config, "LLM_CONNECT_TIMEOUT", 10),
               getattr(config, "LLM_TIMEOUT", 180))
    backoff = getattr(config, "LLM_RETRY_BACKOFF", 1.5)
    attempts = 1 + max(0, int(max_retries))
    last_err: Optional[ExtractionError] = None

    for attempt in range(1, attempts + 1):
        t0 = time.time()
        try:
            resp = requests.post(url, headers=headers, json=payload,
                                 timeout=timeout)
            dt = time.time() - t0
            if resp.status_code != 200:
                last_err = ExtractionError(
                    _classify_http_failure(resp.status_code, resp.text),
                    resp.text[:300])
                if _is_upstream_down(last_err.reason):
                    _breaker_note_failure(last_err.reason)
                _LOG.warning("LLM HTTP %s 第%d/%d次 耗时%.1fs body=%s",
                             resp.status_code, attempt, attempts, dt,
                             resp.text[:200])
                # 4xx 是客户端错误（key 失效 / 额度不足 / 参数不合法），重试无意义
                if 400 <= resp.status_code < 500:
                    break
            else:
                content, finish_reason = _response_content(resp)
                data = _parse_content(content, finish_reason)
                _LOG.info("LLM 调用成功 model=%s 第%d/%d次 耗时%.1fs 输出%d字",
                          config.LLM_MODEL, attempt, attempts, dt,
                          len(content or ""))
                _breaker_note_success()
                return data
        except ExtractionError as e:
            last_err = e
            _LOG.warning("LLM 输出不可用 reason=%s 第%d/%d次 耗时%.1fs %s",
                         e.reason, attempt, attempts, time.time() - t0,
                         e.detail[:200])
            if e.reason in _NON_RETRYABLE:
                break
        except requests.exceptions.ConnectTimeout as e:
            last_err = ExtractionError(
                "llm_connect_timeout",
                f"connect_timeout={timeout[0]}s {type(e).__name__}")
            _LOG.warning("LLM 连接超时 第%d/%d次 %ss", attempt, attempts, timeout[0])
            if _is_upstream_down(last_err.reason):
                _breaker_note_failure(last_err.reason)
        except requests.exceptions.ReadTimeout as e:
            last_err = ExtractionError(
                "llm_timeout",
                f"read_timeout={timeout[1]}s {type(e).__name__}")
            # 读超时 = 已把整个 read 周期等满。启用降级时再重试只会让用户
            # 多等一个完整周期（实测 180s -> 360s）而结果多半相同，直接交给
            # 降级；严格模式（无兜底）下重试才是唯一翻盘机会，保留。
            _will_fallback = getattr(config, "LLM_FALLBACK", True)
            # 文案要写明「主动放弃剩余重试」，否则日志停在「第1/2次」
            # 会让人以为进程在重试途中崩了，事故排查白走弯路。
            _LOG.warning("LLM 读取超时 第%d/%d次 %ss（上游未在期限内响应）%s",
                         attempt, attempts, timeout[1],
                         (f"，已启用降级 -> 主动放弃剩余 {attempts - attempt} 次重试，"
                          "转本地规则兜底" if _will_fallback else ""))
            if _is_upstream_down(last_err.reason):
                _breaker_note_failure(last_err.reason)
            if _will_fallback:
                break
        except requests.exceptions.RequestException as e:
            last_err = ExtractionError("llm_network",
                                       f"{type(e).__name__}: {e}"[:300])
            _LOG.warning("LLM 网络异常 第%d/%d次 %s: %s",
                         attempt, attempts, type(e).__name__, str(e)[:200])
            if _is_upstream_down(last_err.reason):
                _breaker_note_failure(last_err.reason)

        if attempt < attempts:
            time.sleep(backoff * attempt)      # 线性退避，别连续冲击不稳定上游

    raise last_err or ExtractionError("unknown", "未发起任何请求")


# ---------------------------------------------------------------------------
# MOCK 通道：确定性规则抽取（无 key 演示 / 回归测试 / CI）
# 说明：mock 是"最土规则版"，用于把整条链路跑通；准确率上限远低于真实 LLM。
# ---------------------------------------------------------------------------
_NEG_KW = ("不做了", "先不做", "不需要", "不用做", "取消", "暂缓", "别做了",
           "停掉", "先放一放", "不搞了", "不做")
_TASK_VERBS = ("负责", "来负责", "跟进", "跟一下", "来做", "处理", "搞定", "盯一下",
               "完成", "改", "写", "测", "对接", "整理", "输出", "准备", "确认",
               "提交", "联系", "优化", "修复", "排查", "补", "开发", "实现",
               "上线", "发布", "评估", "调研", "制定", "落实", "交付", "评审",
               "接入", "配置", "部署", "解决", "推动", "约", "收集", "拉通",
               # V3 补充：覆盖"人名 + 动作"型指派（补充埋点 / 出设计稿 / 梳理流程…）
               "补充", "搭建", "梳理", "推进", "验证", "核对", "同步", "迁移",
               "汇总", "复盘", "确认一下", "出", "做", "给到", "提供", "完善",
               # V16 补充：口语指派高频动词（实测「王强谈华南渠道」「你去找第二供应商」
               # 因缺这些词而第 4 级判定失败，整条漏抽）
               "谈", "谈下", "找", "去找", "催", "去催", "查", "摸", "过一下",
               # V19 补充：单字「修」。「修一下 / 修 bug」在口语指派里高频，
               # 旧表只有「修复」不含「修」，这类句子整条漏抽（2026-09-28 实测）。
               "修")
_RISK_KW = ("风险", "可能延期", "可能延迟", "担心", "隐患", "有风险", "存在风险", "告警")
_PENDING_KW = ("待确认", "需要确认", "再确认", "确认一下", "商量", "再定", "回头定", "待定")
_DECISION_KW = ("决定", "拍板", "定了", "通过", "同意", "确认采用", "就这么办")
_ACTION_MAP = {
    "改": "modify", "修复": "modify", "优化": "modify", "更新": "modify",
    "写": "create", "开发": "create", "实现": "create", "创建": "create",
    "新建": "create", "制定": "create", "输出": "create", "整理": "create",
    "提交": "create", "上线": "create", "发布": "create", "接入": "create",
    "配置": "create", "部署": "create", "制作": "create", "设计": "create",
    "测": "test", "测试": "test", "评审": "test",
    "调研": "research", "评估": "research", "排查": "research", "研究": "research",
    "跟进": "follow_up", "跟一下": "follow_up", "推动": "follow_up",
    "联系": "follow_up", "约": "follow_up", "对接": "follow_up",
    "收集": "follow_up", "拉通": "follow_up", "落实": "follow_up",
}
_NAME_PAT = re.compile(
    # 贪婪 {2,4} + 前瞻：命中后**必须校验候选真在通讯录里**才采用，
    # 否则「这个事我来负责」会被当成 owner="这个事我"（2026-09-17 实测）。
    r"([\u4e00-\u9fa5]{2,4})(?=负责|来负责|跟一下|跟进|来做|处理一下|搞定|盯一下)")
# 显式第三人指派：「张三你跟进一下」「请李四处理」「王小明来做」。这是会议
# 纪要里最常见的指派形态，旧实现没利用，于是「张三你跟进一下吧」被
# _NAME_PAT 抽成 owner="张三你"（多带一个「你」）。
_ASSIGN_PAT = re.compile(
    r"([\u4e00-\u9fa5]{2,4})[你您](?=[来跟做处搞盯看推落补出给去找谈催查摸]|$)"
    r"|请([\u4e00-\u9fa5]{2,4})")
# 第一人称认领：「我来负责」「我接」「我会同步」-> 归属该行说话人
_FIRST_PERSON_PAT = re.compile(
    # V16：放行「我 + 短状语 + 动词」。旧式要求动词紧贴「我」，于是
    # 「这个我本周三之前给答复」整句丢 owner —— 而「我+时间状语+动词」在真实
    # 口语里极高频。限 6 字且不含标点，避免"我说的是对的"这类描述被误认成认领。
    r"我(?:[^，。！？；、\s]{0,6}?)(?:来|会|要|负责|接|盯|跟|做|处理|推|落|补|写|改|测|出|给|修)")
# 说话人行：「张三：内容」「主持人：内容」。只认通讯录成员与会议角色词，
# 避免把「备注：…」「结论：…」这类小标题误当说话人。
_ROLE_WORDS = ("主持人", "主持", "记录人", "记录", "大家", "全体", "所有人")
_SPEAKER_PAT = re.compile(
    r"^\s*([\u4e00-\u9fa5A-Za-z][\u4e00-\u9fa5A-Za-z0-9]{0,11})\s*[：:]\s*(.*)$")
# 疑问残留：整句被切到「…，谁来做」时，这几个词不构成任务内容
_NOISE_PHRASES = ("谁来做一下", "谁来做", "谁负责", "谁跟进", "谁来", "谁去")
# 标题词尾清理：长的必须排在短的前面，否则「处理一下」会先被「一下」啃掉
_TITLE_DROPWORDS = (
    "处理一下", "跟一下", "盯一下", "来负责", "负责把", "给结果",
    "一下", "负责", "跟进", "来做", "搞定", "需要", "麻烦",
    "尽快", "抓紧", "完成", "交付", "请", "把", "要",
)
# 泛化/非人称词：不作为负责人（防 mock 把"需要跟进"当任务）
_OWNER_STOPWORDS = {
    "需要", "没有", "特别", "相关", "大家", "我们", "这个", "那个", "本次",
    "后续", "整体", "目前", "下周", "本周", "这次", "今天", "项目", "工作",
    "会议", "整体", "专人", "明天", "月底", "尽快", "后续", "下月", "还要",
    "重点", "最近", "公司", "团队", "研发", "产品", "测试", "需求", "功能",
    "系统", "线上", "正式", "具体",
}
_NEG_PREFIX = re.compile(r"^(没有|没|无|不用|不必|别|暂缓|取消|不再|不需要|先不)")
_DEADLINE_PAT = re.compile(
    # 带时刻的相对日（"明天晚上8点半之前"）必须放最前，否则 search 命中最左的
    # "明天" 就返回，时刻信息会被截断丢失（此前"8点半"进不了 expr 即此因）
    r"(?:今天|明天|后天|大后天)(?:上午|早上|中午|下午|晚上)?\s*\d{1,2}\s*点(?:半|\d{1,2})?(?:分)?(?:前|之前)?|"
    # 「本周五前」必须排在「本周末」之前：`末` 可选，排前面会先匹配成功，
    # 于是「本周五前」被截成「本周」——解析成周日，日期错 2 天，置信度
    # 由 high 掉到 medium（2026-09-17 实测）。
    r"(?:本|这|下|下下)周[一二三四五六日天]|"
    r"(?:本|这|下|下下)个?周(?:前|之前|之内|内)?|"
    r"(?:今天|明天|后天|大后天)|"
    r"(?:本周末|这周内|本周内|下周内|下下周内)|"
    r"(?:本月底|月底|下月初|下月底|下月?底|尽快|抓紧|越快越好)|"
    r"\d{1,2}月\d{1,2}(?:日|号)?(?:前|之前)?|"
    r"\d{1,2}月(?:完成|交付|前|之前)|"
    r"\d{1,3}\s*天(?:后|内|之内)|[一二三四五六日天]\s*天(?:后|内)")


def _clean_title(clause: str, speaker: str | None = None,
                 expr: str | None = None, owner: str | None = None) -> str:
    """把一句转写还原成「要做什么」。

    2026-09-17 重写。旧实现只做无脑 replace，于是说话人前缀留在标题里
    （"张三：登录接口改造这个事我来…"）、时间状语与 deadline 字段重复、
    指代词与语气词不清理，读起来是半句话。

    处理顺序：剥说话人前缀 -> 去时间块 -> 去问句噪音 -> 去指派后缀 ->
    去指代 -> 去动词词尾 -> 去残留人称 -> 取逗号前主体。
    每一步都是尽力而为；即使全不命中，最后还有一次「去掉标点直接用原文」
    的兜底，保证不会返回空串。
    """
    t = (clause or "").strip()
    if speaker:
        t = re.sub(r"^\s*" + re.escape(speaker) + r"\s*[：:]\s*", "", t)
    if expr:
        # 连同时间词前的「要/在」与后面的「之前/前/内」一起删，
        # 否则会留下「…要在提交」这种半截话
        t = re.sub(r"(?:要在|要|在)?\s*" + re.escape(expr)
                   + r"\s*(?:之前|前|之内|以内|内)?", "", t, count=1)
    for kw in _NOISE_PHRASES:
        t = t.replace(kw, "")
    # 段首连接词不是任务内容（「另外安全扫描的报告提交」-> 「安全扫描的报告提交」）
    t = re.sub(r"^(?:另外|还有|然后|接下来|其次|最后|同时|以及|此外|顺便|对了)"
               r"[，,、]?\s*", "", t)
    # 指派后缀「张三你」：它是称呼，不是任务内容
    t = re.sub(r"[\u4e00-\u9fa5]{2,4}[你您](?=[来跟做处搞盯看推落补出给]|$)", "", t)
    # 交替必须长优先：「事」排在「事情」前会让「这个事情」只删掉「这个事」、
    # 残留「情」——「这个事情王强你去处理一下」于是产出 title=「情王强」（V16 实测）。
    t = re.sub(r"(?:这个|那个)(?:事情|事|问题|需求|方案)?", "", t)
    for kw in _TITLE_DROPWORDS:
        t = t.replace(kw, "")
    # V19：句首的负责人姓名不是任务内容（「赵敏整理需求文档」->「整理需求文档」）。
    # 只在**句首**剥 —— 句中的人名往往是任务对象（「跟李四对接」），不能动。
    if owner:
        t = re.sub(r"^\s*" + re.escape(owner) + r"\s*", "", t)
    # 人称必须连同其后的助动词一起删：「我会同步」->「同步」。单删「我」
    # 会留下「会」，单删「会」又会误伤「会议」（2026-09-17 实测）。
    t = re.sub(r"[我你他她]们?(?:会|要|来|能|想|去|接)?", "", t)
    t = re.sub(r"[吧呢啊呀哦嘛]+$", "", t)
    t = re.sub(r"^[，,、\s。！？:：；]+|[，,、\s。！？:：；]+$", "", t)
    # 任务主体通常在第一个逗号之前，后面多是补充说明
    head = re.split(r"[，,、]", t)[0].strip()
    if len(head) >= 4:
        t = head
    t = re.sub(r"[，,、]{2,}", "，", t).strip("，,、 ")
    if not t:
        t = re.sub(r"[。！？\s]", "", clause)
    return t.strip()[:80]


def mock_extract(raw_text: str, topic: str, held_at: str,
                 participants: str | None = None,
                 known_names: list[str] | None = None) -> dict:
    """规则版抽取。输出结构与真实模型一致（随后走同一 validator/time/person 管线）。

    2026-09-17 重写。上游挂死时本函数是**唯一产出**，所以不能只满足于
    「能跑」，得尽量做对。会议纪要最强的结构信号是「说话人：内容」，
    旧实现完全没用上，导致「张三：…我来负责」的负责人被抽成「这个事我」。

    归属优先级（四级，都不中就不产出该条）：
      1) 显式第三人指派：「张三你跟进一下」「请李四处理」
      2) 第一人称认领：「我来负责」-> 该行说话人
      3) 「人名 + 任务动词」，且人名真在通讯录里
      4) 句首（≤2 字偏移）通讯录成员名 + 后续任务动词

    第 3 级要求「真在通讯录里」是刻意的：宁可回到「待确认」交人工，
    也不给出一个错的人名 —— 错指派会被直接照单入库，比漏抽更危险。

    known_names：通讯录里的成员名/别名。
    """
    tasks, decisions, risks, pendings = [], [], [], []
    known = {n for n in (known_names or []) if n and len(n) >= 2}
    known_sorted = sorted(known, key=len, reverse=True)

    def _speaker_of(line: str):
        """把「张三：…」拆成 (说话人, 内容)；不是说话人行则原样返回。"""
        m = _SPEAKER_PAT.match(line)
        if not m:
            return None, line
        cand = m.group(1).strip()
        if cand in known or cand in _ROLE_WORDS:
            return cand, m.group(2)
        return None, line

    def _resolve_owner(clause: str, speaker: str | None):
        """返回 (owner, verb_region)；owner=None 表示没能确定到人。"""
        def _pick(cand: str, direction: str):
            """贪婪候选不在通讯录时，按句式方向回退到更短的候选（V16）。

            {2,4} 是贪婪的：「这个事情王强你去处理」会先捕获「事情王强」，
            直接判失败就漏抽。真名位置由句式唯一确定——
              suffix：真名贴「你/您」或在动词前（「名字+你」「名字+动词」）
              prefix：真名贴「请」（「请+名字」），噪音在真名之后
            只回退到首/尾的真名，不做模糊匹配 —— 保持「宁可漏不可错」。
            候选本身仍必须真在通讯录里，故不会引入新的错指派。
            """
            if cand in known and cand not in _OWNER_STOPWORDS:
                return cand
            for cut in range(len(cand) - 1, 1, -1):
                sub = cand[-cut:] if direction == "suffix" else cand[:cut]
                if sub in known and sub not in _OWNER_STOPWORDS:
                    return sub
            return None

        # 1) 显式第三人指派
        for m in _ASSIGN_PAT.finditer(clause):
            raw1 = (m.group(1) or "").strip()
            raw2 = (m.group(2) or "").strip()
            hit = _pick(raw1, "suffix") if raw1 else _pick(raw2, "prefix")
            if hit:
                return hit, clause[m.end():]
        # 2) 第一人称认领 -> 说话人。说话人必须是通讯录成员：「主持人」只是
        #    会议角色、不是可指派的人，让它当 owner 只会多一条待人工处理的噪音。
        if speaker and speaker in known and _FIRST_PERSON_PAT.search(clause):
            return speaker, clause
        # 3) 「人名 + 任务动词」，候选必须真在通讯录里
        for m in _NAME_PAT.finditer(clause):
            hit = _pick(m.group(1), "suffix")
            if hit:
                return hit, clause[m.end():]
        # 4) 句首（≤2 字偏移）通讯录成员名 + 后续任务动词
        for cand in known_sorted:
            pos = clause.find(cand)
            if pos < 0 or pos > 2:
                continue
            rest = clause[pos + len(cand):]
            if any(v in rest for v in _TASK_VERBS):
                return cand, rest
        return None, ""

    def _emit(clause: str, owner: str, speaker: str | None) -> None:
        """把一条「已知负责人」的句子落成任务。"""
        deadline_m = _DEADLINE_PAT.search(clause)
        expr = deadline_m.group(0) if deadline_m else None
        action_type = "follow_up"
        for k, v in _ACTION_MAP.items():
            if k in clause:
                action_type = v
                break
        tasks.append({
            "title": _clean_title(clause, speaker, expr, owner),
            "action_type": action_type,
            "owner": owner,
            "deadline_expr": expr,
            "priority": None,
            "is_task": True,
            "source_text": clause,
        })

    for line in re.split(r"[\n\r]+", raw_text):
        speaker, content = _speaker_of(line)
        # 整句（。！？；）优先，不按逗号切碎 —— 显式指派常横跨逗号，
        # 切碎会把「安全扫描的报告要在这周内提交，谁来做？张三你跟进一下吧」
        # 剁成 owner="张三你" + 标题"张三你一下吧"（2026-09-17 实测）。
        pending_head = None          # 同行的「像任务但没主语」整句，等下一句认领
        unclaimed = []               # V19：本行始终无人认领的「像任务」句，行末按待确认产出
        for unit in [x.strip() for x in re.split(r"[。！？；]", content)]:
            if len(unit) < 4:
                continue
            if _NEG_PREFIX.match(unit) or any(k in unit for k in _NEG_KW):
                if pending_head:
                    unclaimed.append(pending_head)
                pending_head = None
                continue
            # 风险 / 待确认 / 决议 / 任务四类**都按子句判**：一条整句里完全
            # 可能前半句是风险、后半句是任务。golden S10 就是这类 ——
            # 「第三方支付接口可能延期，这是当前最大风险。张三负责评估影响范围。」
            # 期望 2 条风险 + 1 条任务，按整句判会把两条风险并成一条。
            #
            # 归属同样按子句算：会议里「A 负责 X，B 负责 Y」是常见写法，整句
            # 只认一个 owner 会把后半条连人带事一起丢；但「…要提交，谁来做？
            # 张三你跟进一下」又必须合并成一条。折中：
            #   >=2 子句有主 -> 一话多任务，分别成条
            #   ==1 子句有主 -> 整句归该人（保留「，本周五前给结果」这类补充）
            #   ==0          -> 暂存，等同一行下一句认领
            task_subs = []
            for sub in [x.strip() for x in re.split(r"[，,、]", unit)]:
                if len(sub) < 4:
                    continue
                if any(k in sub for k in _RISK_KW) and not any(
                        k in sub for k in ("负责", "跟一下", "跟进", "完成")):
                    risks.append({"description": sub[:80],
                                  "level": "high" if "延期" in sub else "medium",
                                  "source_text": sub})
                    continue
                if any(k in sub for k in _PENDING_KW):
                    pendings.append({"description": _clean_title(sub, speaker)[:80],
                                     "source_text": sub})
                    continue
                if any(k in sub for k in _DECISION_KW):
                    decisions.append({"content": sub[:80], "decision_maker": None,
                                      "source_text": sub})
                    continue
                task_subs.append(sub)

            if not task_subs:
                if pending_head:
                    unclaimed.append(pending_head)
                pending_head = None
                continue

            owned = []
            for sub in task_subs:
                sub_owner, _ = _resolve_owner(sub, speaker)
                if sub_owner:
                    owned.append((sub, sub_owner))

            if len(owned) >= 2:
                for sub, sub_owner in owned:
                    _emit(sub, sub_owner, speaker)
                if pending_head:
                    unclaimed.append(pending_head)
                pending_head = None
                continue

            if len(owned) == 1:
                clause = f"{pending_head}，{unit}" if pending_head else unit
                pending_head = None
                _emit(clause, owned[0][1], speaker)
                continue

            # 无主语的「像任务」句先暂存，等同一行内紧随的指派句认领。
            # 只在行内合并，跨行不并 —— 避免把不相干的两行粘成一条。
            if pending_head:
                unclaimed.append(pending_head)
            pending_head = (unit if any(v in unit for v in _TASK_VERBS)
                            else None)

        # V19：本行始终无人认领的「像任务」句不再静默丢弃 —— 抽出、负责人留空，
        # 由确认面板交人工指派。会议纪要最高频形态「张三：下周五前把 X 修一下」
        # 正是这一类：说话人未必是负责人，但整条任务不该消失。
        # V19：**仅当本行有说话人**时才产出无主任务；没有说话人的行保持原行为（不产出）。
        # 否则纯寒暄/叙述句会被当成任务 —— 实测打挂 golden S01/S02 与 test_04
        # （「这次会议主要是同步整体进展」因含「推进」被误抽）。
        if speaker:
            for head in unclaimed + ([pending_head] if pending_head else []):
                # 疑问残留（「谁来做」类）本身不构成任务。只在行末产出时过滤；
                # 暂存阶段不能过滤，否则会拆散「…要提交，谁来做？张三你跟进一下」
                # 的同行认领合并（V19 曾因此打挂 test_v11_extract_quality 3 个用例）。
                # V19-c：不能因为整句**含**疑问尾巴就整条丢弃 —— 实测最高频的
                # 形态正是「另外安全扫描的报告要在这周内提交，谁来做？」，实质
                # 任务在前半句，疑问只是尾巴。按子句裁掉疑问尾巴，留下实质部分；
                # 裁完为空（纯「谁来做一下」）或已无任务动词，才跳过。
                kept = [s for s in (x.strip() for x in re.split(r"[，,、]", head))
                        if s and not any(k in s for k in _NOISE_PHRASES)]
                head = "，".join(kept)
                if len(head) < 4 or not any(v in head for v in _TASK_VERBS):
                    continue
                _emit(head, None, speaker)

    return {
        "meeting": {"topic": topic, "date": held_at[:10],
                    "participants": [p.strip() for p in (participants or "").split(",")
                                     if p.strip()] if participants else None},
        "tasks": tasks,
        "decisions": decisions,
        "risks": risks,
        "pending_confirmations": pendings,
    }


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------
def extract_json(raw_text: str, topic: str, held_at: str,
                 participants: str | None = None,
                 known_names: list[str] | None = None,
                 background: dict | None = None,
                 allow_fallback: bool | None = None) -> dict:
    """返回 {data, mode, model}；mode 为 mock | llm | local_fallback。

    降级策略（V8.2）：真实 LLM 失败时，若 config.LLM_FALLBACK 为真，
    自动退到内置确定性规则引擎，保证链路**始终有产出**。降级绝不静默——
    返回体带 fallback.reason，并由上层写入审计与前端警告。
    严格模式（LLM_FALLBACK=false）下照旧抛 ExtractionError。
    """
    if config.MOCK_MODE:
        return {"data": mock_extract(raw_text, topic, held_at, participants, known_names),
                "mode": "mock", "model": "mock-rules"}
    messages = _prebuild(raw_text, topic, held_at, participants, background)
    try:
        data = chat_json(messages)
        return {"data": data, "mode": "llm", "model": f"{config.LLM_MODEL}"}
    except ExtractionError as e:
        use_fb = config.LLM_FALLBACK if allow_fallback is None else allow_fallback
        if not use_fb:
            raise
        _LOG.error("LLM 抽取失败，降级为本地规则抽取 reason=%s detail=%s",
                   e.reason, e.detail[:200])
        return {
            "data": mock_extract(raw_text, topic, held_at, participants, known_names),
            "mode": "local_fallback",
            "model": "local-rules",
            "fallback": {"reason": e.reason,
                         "detail": e.detail[:300],
                         "upstream_model": config.LLM_MODEL},
        }


def _prebuild(raw_text: str, topic: str, held_at: str,
              participants: str | None,
              background: dict | None = None) -> list[dict]:
    from core.prompts import build_messages
    return build_messages(raw_text, topic, held_at, participants, background)


# ---------------------------------------------------------------------------
# 会议纪要生成（公司模板 BDRD-XZ-002）
# ---------------------------------------------------------------------------
def mock_minutes(raw_text: str, meta: dict) -> dict:
    """规则版纪要（无 key 演示 / 回归确定性）：逐字稿要点按行摘录，不做改写。

    与 mock_extract 同一纪律：确定性、可回归；产出质量如实标注 mode=mock。
    """
    lines = [ln.strip(" \t　") for ln in re.split(r"[\n\r]+", raw_text)]
    keep = [ln for ln in lines if len(ln) >= 2][:30]
    if not keep:                                   # 无换行的长文本按句切
        keep = [s.strip() for s in re.split(r"[。！？]", raw_text)
                if len(s.strip()) >= 4][:30]
    bullets = "\n".join(f"- {ln[:120]}" for ln in keep) or "- （原文为空）"
    content = f"议题：{meta.get('topic', '')}\n\n要点摘录（逐字稿原文，未改写）：\n{bullets}"
    return {
        "meta": {
            "host": "", "recorder": "",
            "location": "", "level": "内部公开类", "code": "",
            "attendees": meta.get("participants") or "",
            "absentees": "", "topics": meta.get("topic", ""),
        },
        "content": content[:6000],
    }


def generate_minutes(raw_text: str, meta: dict,
                     background: dict | None = None,
                     allow_fallback: bool | None = None) -> dict:
    """返回 {data, mode, model}；mode 为 mock | llm | local_fallback。

    与 extract_json 同一降级纪律：纪要生成失败时退到本地摘录版，
    保证「会议回顾」不因上游抖动而完全不可用；降级必带原因，不静默。
    """
    if config.MOCK_MODE:
        return {"data": mock_minutes(raw_text, meta),
                "mode": "mock", "model": "mock-rules"}
    from core.prompts import build_minutes_messages
    try:
        data = chat_json(build_minutes_messages(raw_text, meta, background))
        return {"data": data, "mode": "llm", "model": f"{config.LLM_MODEL}"}
    except ExtractionError as e:
        use_fb = config.LLM_FALLBACK if allow_fallback is None else allow_fallback
        if not use_fb:
            raise
        _LOG.error("LLM 纪要生成失败，降级为本地摘录 reason=%s detail=%s",
                   e.reason, e.detail[:200])
        return {
            "data": mock_minutes(raw_text, meta),
            "mode": "local_fallback",
            "model": "local-rules",
            "fallback": {"reason": e.reason,
                         "detail": e.detail[:300],
                         "upstream_model": config.LLM_MODEL},
        }
