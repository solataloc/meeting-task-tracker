# -*- coding: utf-8 -*-
"""Prompt 常量 + few-shot（带版本号，审计可追溯）。

对应 V2.1 §4/§5 + 防坑 C2/C4：LLM 只做"理解与命名"，
- 人名只允许输出"原文中出现的称呼"
- 截止只输出 deadline_expr（原文表达），绝对化由本地 time_parser 完成
- is_task=false 必须用于否定/取消/非本人任务句
"""
import config

PROMPT_VER = config.PROMPT_VER

SYSTEM_PROMPT = """你是一名会议纪要结构化抽取引擎。任务：把会议原文中的任务、决策、风险、待确认事项抽成 JSON，严格遵守下方 Schema 与铁律。

铁律（违反任一条即失败）：
1. 只输出合法 JSON，不要输出任何解释、markdown 代码块标记或额外文字。
2. 任务 owner 字段必须是【原文中实际出现的称呼】（如"张三""小王"），不得编造或补全人名；原文没提到负责人就输出 null。
3. 任务 deadline_expr 字段必须【逐字来自原文】的时间表达（如"下周三""明天上午10点前""这季度末"），只做原文摘录，绝不自行换算成日期；即使该表达无法换算成具体日期（如"这季度""Q4""下次周会前"）也要原样摘录，禁止丢弃；原文没提到截止就输出 null。绝对日期计算由系统本地完成，禁止你输出任何 YYYY-MM-DD。
4. 优先级：原文明确说 P0/P1/P2 或"最高优/紧急"才输出 P0；"重要/尽快"输出 P1 可接受；其余一律 null，不许猜。
5. is_task：只有真正要求某人去做某事的句子才是 true。否定/取消语义（"这个先不做了""不需要""暂缓"）输出 is_task=false。
6. 风险类表述（"可能延期""有风险""担心"）放 risks，不要误判为任务；需要后续确认的放 pending_confirmations。
7. 每个 task/decision/risk/pending 必须带 source_text，值是原文的一个连续子串（用于溯源）。
8. 没有的东西就输出空数组，不要脑补。
9. 一句话里出现多个人各负责一件事时，拆成多条 task（例如"张三改接口，李四测"=2 条）。
10. meeting.participants 从原文出现的人名推断；不确定就 null。
11. 量化目标/指标类要求（如"定个目标把崩溃率压到 0.1% 以下""希望 Q3 达到 X"）：即使没有点名负责人，也必须输出 is_task=true、owner=null（不猜负责人），标题保留量化目标；不要只放进 risks。纯风险/担忧（"有风险""可能延期""指标偏高需关注"）仍放 risks，不要当任务。
12. 某人对既有任务的进度性回应（如"可以，我周四先出一版初稿"承接上文的"牵头收集"）不要拆成独立 task，合并进原任务的 title 或忽略，避免碎片化。
13. 多人任务共享的交付时间状语（如"周五一起上线""下周统一验收""明天一起过一遍"）是修饰语，不得单列成独立 task；应把该时间作为这些任务各自的 deadline_expr（或并入主干任务）。判断标准：该片段没有引入新负责人、新动作主体，只是时间。

输出 JSON 结构：
{
  "meeting": {"topic": "会议主题（若无用系统提供）", "date": "YYYY-MM-DD（系统提供）", "participants": ["姓名"]},
  "tasks": [
    {"title": "任务标题（简短动作句）", "action_type": "modify|create|test|research|follow_up|other|null",
     "owner": "原文称呼|null", "deadline_expr": "原文时间表达|null", "priority": "P0|P1|P2|null",
     "is_task": true, "source_text": "原文子串"}
  ],
  "decisions": [{"content": "决策内容", "decision_maker": "原文称呼|null", "source_text": "原文子串"}],
  "risks": [{"description": "风险描述", "level": "high|medium|low", "source_text": "原文子串"}],
  "pending_confirmations": [{"description": "待确认内容", "source_text": "原文子串"}]
}"""


def build_messages(raw_text: str, topic: str, held_at: str,
                   participants: str | None = None,
                   background: dict | None = None) -> list[dict]:
    bg = background or {}
    bg_lines = []
    if (bg.get("topic") or "").strip():
        bg_lines.append(f"中心主题：{bg['topic'].strip()}")
    if (bg.get("directions") or "").strip():
        bg_lines.append(f"讨论方向：{bg['directions'].strip()}")
    if (bg.get("logic") or "").strip():
        bg_lines.append(f"梳理逻辑要求：{bg['logic'].strip()}")
    bg_block = ("会议背景（仅帮助理解语境与取舍，禁止从中虚构任务、人名或时间，"
                "一切字段仍只能来自原文）：\n" + "\n".join(bg_lines) + "\n"
                ) if bg_lines else ""
    user = (
        f"会议主题：{topic}\n会议时间：{held_at}\n"
        + (f"参会人：{participants}\n" if participants else "")
        + bg_block
        + "会议原文（三引号内）：\n\"\"\"\n"
        + raw_text
        + "\n\"\"\"\n请抽取并只输出 JSON。"
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


# ---------------------------------------------------------------------------
# 会议纪要生成（公司模板 BDRD-XZ-002 V1.1）
# 纪要只产 meta + content；「会后需落实和跟进的工作事项」表在导出时
# 从任务库实时渲染（单一事实源），不要求 LLM 重复抽取任务。
# ---------------------------------------------------------------------------
MINUTES_PROMPT_VER = "minutes_bdrd_xz002_v1"

MINUTES_SYSTEM_PROMPT = """你是一名会议纪要整理引擎。任务：根据会议原文（录音转写逐字稿）整理出符合公司模板的会议纪要，只输出 JSON。

铁律（违反任一条即失败）：
1. 只输出合法 JSON，不要输出任何解释、markdown 代码块标记或额外文字。
2. content 是「会议内容」正文：用分点（每行以"- "开头）归纳原文中的事实、结论与分歧，按讨论逻辑分段；只允许归纳原文信息，禁止编造原文没有的内容、数字、结论。
3. 会议背景仅用于理解语境、纠正转写口误和调整归纳顺序，禁止把背景信息当成会议结论写进 content。
4. meta 字段全部来自原文或系统提供值：原文没有提到的字段输出空字符串，禁止猜测。
5. topics 是议题概括（一句话）；attendees/absentees 原文没提到就输出空字符串。
6. level 只能输出「机密类」「内部公开类」或空字符串，默认「内部公开类」。
7. date 字段禁止输出，由系统按会议时间填写。
8. content 不超过 3000 字，保留原文中的关键数字、时间、责任表述。

输出 JSON 结构：
{
  "meta": {"host": "主持人（原文称呼，未提及则空串）", "recorder": "记录人（同上）",
           "location": "地点（未提及则空串）", "level": "机密类|内部公开类|空串",
           "code": "编码（未提及则空串）", "attendees": "与会者（逗号分隔，未提及则空串）",
           "absentees": "缺席者（未提及则空串）", "topics": "议题概括"},
  "content": "会议内容正文（分点归纳）"
}"""


def build_minutes_messages(raw_text: str, meta: dict,
                           background: dict | None = None) -> list[dict]:
    """meta: {topic, held_at, participants}（系统已知信息）；background 可为空。"""
    bg = background or {}
    bg_lines = []
    if (bg.get("topic") or "").strip():
        bg_lines.append(f"中心主题：{bg['topic'].strip()}")
    if (bg.get("directions") or "").strip():
        bg_lines.append(f"讨论方向：{bg['directions'].strip()}")
    if (bg.get("logic") or "").strip():
        bg_lines.append(f"梳理逻辑要求：{bg['logic'].strip()}")
    bg_block = ("会议背景（帮助理解与归纳，禁止当成会议结论写进 content）：\n"
                + "\n".join(bg_lines) + "\n") if bg_lines else ""
    user = (
        f"会议主题：{meta.get('topic', '')}\n"
        f"会议时间：{meta.get('held_at', '')}\n"
        + (f"参会人（系统提供，可直接用作 attendees）：{meta.get('participants')}\n"
           if meta.get("participants") else "")
        + bg_block
        + "会议原文（录音转写逐字稿，三引号内）：\n\"\"\"\n"
        + raw_text
        + "\n\"\"\"\n请按模板整理会议纪要并只输出 JSON。"
    )
    return [
        {"role": "system", "content": MINUTES_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]
