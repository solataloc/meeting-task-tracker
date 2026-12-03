# -*- coding: utf-8 -*-
"""任务划分 QA：10 个反例场景 x 真实 LLM。

覆盖用户反馈三类问题：漏抽/误分类、拆分颗粒度、负责人归属；外加时间边界。
只走 llm_client.extract_json（不进库），输出 markdown 对比到 output/。
期望列为产品视角判断，供人工比对 LLM 行为；不改库。
"""
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import llm_client  # noqa: E402

HELD = "2026-09-07 09:30:00"  # 周一
OUT_DIR = os.path.join(BASE, "output", "20260907-qa-division")
os.makedirs(OUT_DIR, exist_ok=True)

SCENES = [
    {
        "id": "D01", "topic": "无主目标句",
        "expected": "1 任务：owner=null 的量产目标任务（铁律11：目标句即使无负责人也进 tasks）",
        "text": "这季度末要把 App 崩溃率从 0.3% 压到 0.1% 以下，大家各自领任务。",
    },
    {
        "id": "D02", "topic": "承接回应不拆碎",
        "expected": "1 任务（李娜牵头收集汇总，周五）；'周四出初稿'为承接回应不单列（铁律12）",
        "text": "张伟：李娜你来牵头用户反馈收集，周五前给到汇总。\n李娜：可以，我周四先出一版初稿。",
    },
    {
        "id": "D03", "topic": "多人并列句拆分",
        "expected": "2 任务：张三改接口 / 李四测试（铁律9：一人一责拆开），deadline 各周五",
        "text": "张三改支付接口，李四负责测试，周五一起上线。",
    },
    {
        "id": "D04", "topic": "否定/取消不生成",
        "expected": "0 任务（is_task=false）；'等数据再说'可进 pending 不进 tasks",
        "text": "这个新功能这版先不做了，灰度也暂缓，等 Q4 数据出来再定。",
    },
    {
        "id": "D05", "topic": "风险 vs 任务",
        "expected": "1 任务（王强盯渠道）+ 1 risk（可能延期）：两者并存不互相吞",
        "text": "第三方支付渠道可能要延期，王强你盯一下，有变化随时同步。",
    },
    {
        "id": "D06", "topic": "跨句归属(话题延续)",
        "expected": "best=2 任务且'同步结论'owner=王强(承接灰度结论)；acceptable=owner=null；不应是张伟",
        "text": "张伟：灰度方案让王强评估一下，下周三前给结论。\n王强：收到。\n张伟：好，下次周会前把评估结论同步到项目文档。",
    },
    {
        "id": "D07", "topic": "决策+任务并存",
        "expected": "1 decision（埋点替换自研）+ 1 task（李娜对接），两栏都出",
        "text": "决定用埋点平台替换自研方案，李娜来对接。",
    },
    {
        "id": "D08", "topic": "编号列表纪要",
        "expected": "3 任务：陈静出 UI 稿(周五) / 张三联调(下周一) / 王强跟竞品，归属各对",
        "text": "会议结论：1. 陈静周五前完成新版 UI 稿；2. 张三下周一跟后端联调；3. 王强持续跟进竞品动态。",
    },
    {
        "id": "D09", "topic": "模糊时间表达",
        "expected": "任务应保留 deadline_expr 原文；'这季度'无法绝对化应 deadline=null 不瞎给",
        "text": "张伟：这季度把崩溃率压到 0.1% 以下。李四：好的，我会前同步进展。",
    },
    {
        "id": "D10", "topic": "说话人'我来'归属",
        "expected": "1 任务 owner=李四（'我来整理'=说话人李四自己，非他人）",
        "text": "李四：压测报告我来整理，周五发出。",
    },
]


def main():
    lines = ["# 任务划分 QA（10 场景 x DeepSeek）", "",
             f"基准会议时间: {HELD}（周一）", ""]
    for sc in SCENES:
        lines.append(f"### {sc['id']} · {sc['topic']}")
        lines.append(f"**期望**: {sc['expected']}")
        lines.append(f"**原文**:\n```\n{sc['text']}\n```")
        try:
            res = llm_client.extract_json(sc["text"], sc["topic"], HELD, None,
                                          known_names=[])
            data = res["data"]
            lines.append("**LLM 输出**:")
            lines.append(f"- tasks({len(data.get('tasks') or [])}):")
            for t in data.get("tasks") or []:
                lines.append(f"  · title={t.get('title','')} | owner={t.get('owner')!r} "
                             f"| expr={t.get('deadline_expr')!r} | is_task={t.get('is_task')} "
                             f"| prio={t.get('priority')}")
            lines.append(f"- decisions({len(data.get('decisions') or [])}):")
            for d in data.get("decisions") or []:
                lines.append(f"  · {d.get('content','')[:80]} | maker={d.get('decision_maker')}")
            lines.append(f"- risks({len(data.get('risks') or [])}):")
            for r in data.get("risks") or []:
                lines.append(f"  · {r.get('description','')[:80]} | lv={r.get('level')}")
            lines.append(f"- pendings({len(data.get('pending_confirmations') or [])}):")
            for p in data.get("pending_confirmations") or []:
                lines.append(f"  · {p.get('description','')[:80]}")
            print(f"[done] {sc['id']}", flush=True)
        except Exception as e:
            lines.append(f"**ERROR**: {e}")
            print(f"[fail] {sc['id']}: {e}", flush=True)
        lines.append("")
    path = os.path.join(OUT_DIR, "division_report.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print("WROTE", path)


if __name__ == "__main__":
    main()
