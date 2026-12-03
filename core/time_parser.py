# -*- coding: utf-8 -*-
"""相对时间 -> 绝对时间（本地规则解析，基准 = 会议时间）。

对应 V2.1 §7.2 规则表与防坑 C4/C5：
- LLM 只输出 deadline_expr（原文表达），绝对化算术 100% 在此完成，不交给模型。
- 解析失败或日期早于会议日 -> 输出 deadline=None 并保留 reason，绝不出绝对日期。
- "尽快/抓紧" 类 -> D+1 且 confidence=low（确认面板以 🟡 呈现，供主持人改/清空）。

返回结构：{"deadline": "YYYY-MM-DD HH:MM:SS" | None, "confidence": high|medium|low|None,
          "reason": 规则名或失败分类}
"""
from __future__ import annotations

import re
from datetime import datetime, date, timedelta

from core.textnorm import norm_text as _norm_text

CN_WEEK = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
EOD = "23:59:59"

_RE_YMD = re.compile(r"(\d{4})\s*[年/\-.]\s*(\d{1,2})\s*[月/\-.]\s*(\d{1,2})\s*(?:日|号)?")
_RE_MD = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*(?:日|号)?")
_RE_MONTH_END = re.compile(r"(?:本?月底|本月?末|月底前)")
_RE_NEXT_MONTH_BEGIN = re.compile(r"(?:下月初|下个月初)")
_RE_REL_MONTH = re.compile(r"下个?月\s*(\d{1,2})\s*(?:日|号)?")
_RE_N_DAY = re.compile(r"(\d{1,3})\s*天(?:后|之内|内|以内)")
_RE_N_WEEK = re.compile(r"(\d{1,2})\s*周(?:后|之内|内|以内)")
_RE_TIME = re.compile(r"(上午|早上|中午|下午|晚上)?\s*(\d{1,2})\s*(?:点|:|时)\s*(半|\d{1,2})?(?:分)?")
_RE_NEXT_NEXT_WEEK = re.compile(r"下下[周个]?\s*([一二三四五六日天])?")
_RE_NEXT_WEEK = re.compile(r"(?:下个?周|下周)[一二三四五六日天]?")
_RE_THIS_WEEK = re.compile(r"(?:本?周|这周)[一二三四五六日天]?")
_RE_WEEKDAY = re.compile(r"[一二三四五六日天]")


def _weekday_index(ch: str) -> int:
    return CN_WEEK.get(ch, -1)


def _to_next_monday(cur_wd: int) -> int:
    """会议当天到『下周一』的天数（1..7）。

    周一(cur_wd=0)开会时，(7-0)%7=0 会错误地指向『本周一』，
    必须归一为 7（即下周一起算）；其余星期 (7-wd)%7 即为下周一距离。
    """
    n = (7 - cur_wd) % 7
    return n or 7


def _date_str(d: date) -> str:
    return d.strftime("%Y-%m-%d")


def _norm(s: str) -> str:
    """全半角统一 + 去空白（统一走 core/textnorm，修复链式比较失效问题）。"""
    return _norm_text(s)


def _resolve_time(base_dt: datetime, time_hint: str | None) -> str:
    """带时刻解析：返回 HH:MM:SS；无时刻返回当日 23:59:59。"""
    if not time_hint:
        return EOD
    m = _RE_TIME.search(time_hint)
    if not m:
        return EOD
    period, hour_s, minute_s = m.group(1), m.group(2), m.group(3)
    try:
        hour = int(hour_s)
    except (TypeError, ValueError):
        return EOD
    if period in ("下午", "晚上") and hour < 12:
        hour += 12
    elif period == "中午" and hour < 11:
        hour += 12
    if hour > 23:
        return EOD
    # "点半" = 30 分（此前"半"被正则吞掉导致 8点半 -> 8:00，已修复）
    if minute_s == "半":
        minute = 30
    elif minute_s:
        minute = int(minute_s)
    else:
        minute = 0
    return f"{hour:02d}:{minute:02d}:00"


def _mk(base_dt: datetime, d: date, time_hint: str | None = None,
        confidence: str = "high", reason: str = "rule") -> dict:
    return {
        "deadline": f"{_date_str(d)} {_resolve_time(base_dt, time_hint)}",
        "confidence": confidence,
        "reason": reason,
    }


def parse_deadline(expr: str | None, meeting_dt: datetime) -> dict:
    """解析 deadline_expr -> 绝对时间。meeting_dt 为会议时间（解析基准）。"""
    if not expr or not str(expr).strip():
        return {"deadline": None, "confidence": None, "reason": "empty_expr"}
    text = _norm(str(expr))
    if not text:
        return {"deadline": None, "confidence": None, "reason": "empty_expr"}

    base_d = meeting_dt.date()
    cur_wd = meeting_dt.weekday()  # Mon=0

    def after(days: int) -> date:
        return base_d + timedelta(days=days)

    # 1) 尽快/抓紧/越快越好（无明确日期：给 D+1、low，供确认面板 🟡 人工判定）
    if any(k in text for k in ("尽快", "抓紧", "越快越好", "越快越", "asap", "ASAP")):
        return _mk(meeting_dt, after(1), confidence="low", reason="asap")

    # 2) 今天/明天/后天/大后天（带时刻则解析到时刻，如"明天上午10点前"）
    if "大后天" in text:
        return _mk(meeting_dt, after(3), time_hint=text, reason="n_day")
    if "后天" in text:
        return _mk(meeting_dt, after(2), time_hint=text, reason="n_day")
    if "明天" in text:
        return _mk(meeting_dt, after(1), time_hint=text, reason="n_day")
    if "今天" in text:
        return _mk(meeting_dt, after(0), time_hint=text, reason="same_day")

    # 3) 具体绝对日期（含年份）
    m = _RE_YMD.search(text)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            d = None
        if d and d < base_d:
            return {"deadline": None, "confidence": None, "reason": "date_before_meeting"}
        if d:
            return _mk(meeting_dt, d, time_hint=text, reason="explicit_date")

    # 4) X月X日（无年份）
    m = _RE_MD.search(text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        try:
            d = date(base_d.year, month, day)
        except ValueError:
            d = None
        if d is None:
            return {"deadline": None, "confidence": None, "reason": "invalid_date"}
        if d < base_d:
            # 会议在 9 月却出现"1 月"：日期闸拦截 -> 未定（V2.1 反幻觉闸 3 / T5）
            return {"deadline": None, "confidence": None, "reason": "date_before_meeting"}
        return _mk(meeting_dt, d, time_hint=text, reason="explicit_date")

    # 4b) 裸月份"X月(底)(前/完成/交付)"（无日号）
    m = re.search(r"(\d{1,2})\s*月(?:底)?(?:\s*前|\s*之前|\s*完成|\s*交付)?$", text)
    if m:
        month = int(m.group(1))
        if month < base_d.month:
            # 会议在 9 月却出现"1 月"：日期闸拦截 -> 未定（V2.1 反幻觉闸 3 / T5）
            return {"deadline": None, "confidence": None, "reason": "date_before_meeting"}
        # 当月或之后 -> 该月最后一天（置信度中，供确认面板复核）
        y = base_d.year
        last = date(y, 12, 31) if month == 12 else date(y, month + 1, 1) - timedelta(days=1)
        return _mk(meeting_dt, last, confidence="medium", reason="month_only")

    # 5) 下下周四（+14 天）
    m = _RE_NEXT_NEXT_WEEK.search(text)
    if m:
        wd_char = m.group(1)
        if wd_char:
            wd = _weekday_index(wd_char)
            days = _to_next_monday(cur_wd) + 7 + wd  # 到下下周一再加偏移
            return _mk(meeting_dt, after(days), reason="week_nn")
        return _mk(meeting_dt, after(_to_next_monday(cur_wd) + 13), confidence="medium",
                   reason="next_next_week")  # 下下周周末兜底

    # 6) 下周X
    m = _RE_NEXT_WEEK.search(text)
    if m:
        wd_m = _RE_WEEKDAY.search(text)
        if wd_m:
            wd = _weekday_index(wd_m.group(0))
            days = _to_next_monday(cur_wd) + wd  # 到下周该星期
            return _mk(meeting_dt, after(days), reason="next_week_x")
        return _mk(meeting_dt, after(_to_next_monday(cur_wd) + 6), confidence="medium",
                   reason="next_week")

    # 7) 本周/这周 X（含"周五""周五前"）
    m = _RE_THIS_WEEK.search(text)
    if m:
        wd_m = _RE_WEEKDAY.search(text)
        if wd_m:
            wd = _weekday_index(wd_m.group(0))
            delta = (wd - cur_wd) % 7
            confidence = "medium" if (wd - cur_wd) < 0 else "high"
            return _mk(meeting_dt, after(delta), time_hint=text, confidence=confidence,
                       reason="this_week_x")
        # 这周内/本周内 -> 本周日
        return _mk(meeting_dt, after((6 - cur_wd) % 7), confidence="medium", reason="this_week_end")
    if "周末" in text or re.search(r"本?周末前", text):
        return _mk(meeting_dt, after((6 - cur_wd) % 7), confidence="medium", reason="weekend")

    # 8) 下个月底（必须先于"本月底"判断：_RE_MONTH_END 会命中"下个月底"里的"月底"子串）
    if re.search(r"下个?月\s*底", text):
        y, mo = (base_d.year + 1, 1) if base_d.month == 12 else (base_d.year, base_d.month + 1)
        last = date(y, 12, 31) if mo == 12 else date(y, mo + 1, 1) - timedelta(days=1)
        return _mk(meeting_dt, last, confidence="medium", reason="next_month_end")
    # 本月底 / 月底
    if _RE_MONTH_END.search(text):
        if base_d.month == 12:
            last = date(base_d.year, 12, 31)
        else:
            last = date(base_d.year, base_d.month + 1, 1) - timedelta(days=1)
        return _mk(meeting_dt, last, confidence="medium", reason="month_end")
    # 下月初
    if _RE_NEXT_MONTH_BEGIN.search(text):
        y, mo = (base_d.year + 1, 1) if base_d.month == 12 else (base_d.year, base_d.month + 1)
        return _mk(meeting_dt, date(y, mo, 1), confidence="medium", reason="next_month_begin")
    # 下个月 X 号
    m = _RE_REL_MONTH.search(text)
    if m:
        y, mo = (base_d.year + 1, 1) if base_d.month == 12 else (base_d.year, base_d.month + 1)
        try:
            d = date(y, mo, int(m.group(1)))
        except ValueError:
            d = None
        if d:
            return _mk(meeting_dt, d, reason="next_month_x")

    # 9) N 天后 / N 天内
    m = _RE_N_DAY.search(text)
    if m:
        n = int(m.group(1))
        conf = "high" if "后" in text else "medium"
        return _mk(meeting_dt, after(n), confidence=conf, reason="n_day")
    m = _RE_N_WEEK.search(text)
    if m:
        return _mk(meeting_dt, after(int(m.group(1)) * 7), confidence="medium", reason="n_week")

    # 10) 兜底：解析失败 -> 不产出绝对日期（保留 expr 由上层展示）
    return {"deadline": None, "confidence": None, "reason": "parse_failed"}
