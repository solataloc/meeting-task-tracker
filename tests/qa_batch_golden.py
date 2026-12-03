# -*- coding: utf-8 -*-
"""批量 QA：golden 语料 S01-S10 x 真实 LLM 抽取，对比期望划分，找漏抽/误分类/颗粒度问题。

只调 llm_client.extract_json（不进 DB、不落库），输出对比报告到 output/。
用法：python tests/qa_batch_golden.py
"""
import json
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from core import llm_client  # noqa: E402

GOLDEN = os.path.join(BASE, "tests", "samples", "golden")
EXPECTED = os.path.join(BASE, "tests", "samples", "golden_expected")
OUT_DIR = os.path.join(BASE, "output", "20260907-qa-golden")
os.makedirs(OUT_DIR, exist_ok=True)


def load(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def main():
    report = []
    stats = {"samples": 0, "tasks_expected": 0, "tasks_got": 0,
             "decision_got": 0, "risk_got": 0}
    for i in range(1, 11):
        name = f"S{i:02d}"
        try:
            raw = load(os.path.join(GOLDEN, name + ".txt"))
            exp = json.loads(load(os.path.join(EXPECTED, name + ".json")))
        except FileNotFoundError:
            continue
        topic = (exp.get("meeting") or {}).get("topic") or name
        held = "2026-09-07 09:30:00"
        try:
            res = llm_client.extract_json(raw, topic, held, None, known_names=[])
            data, mode, model = res["data"], res["mode"], res["model"]
            tasks = data.get("tasks") or []
            decisions = data.get("decisions") or []
            risks = data.get("risks") or []
            pendings = data.get("pending_confirmations") or []
            stats["samples"] += 1
            stats["tasks_expected"] += len(exp.get("tasks") or [])
            stats["tasks_got"] += len(tasks)
            stats["decision_got"] += len(decisions)
            stats["risk_got"] += len(risks)
            block = [f"### {name} | exp_tasks={len(exp.get('tasks') or [])} "
                     f"got_tasks={len(tasks)} decisions={len(decisions)} risks={len(risks)} "
                     f"pendings={len(pendings)} | mode={mode} model={model}"]
            block.append("")
            block.append("- 期望任务:")
            for t in exp.get("tasks") or []:
                block.append(f"  · {t.get('title','')} | owner={t.get('owner')} | expr={t.get('deadline_expr')}")
            block.append("- LLM 任务:")
            for t in tasks:
                block.append(f"  · {t.get('title','')} | owner={t.get('owner')} | expr={t.get('deadline_expr')} | is_task={t.get('is_task')}")
            block.append("- LLM 决策:")
            for d in decisions:
                block.append(f"  · {d.get('content','')[:60]}")
            block.append("- LLM 风险:")
            for r in risks:
                block.append(f"  · {r.get('description','')[:60]}")
            if pendings:
                block.append("- LLM 待确认:")
                for p in pendings:
                    block.append(f"  · {p.get('description','')[:60]}")
            report.append("\n".join(block))
            print(f"[done] {name}: exp={len(exp.get('tasks') or [])} got={len(tasks)}", flush=True)
        except Exception as e:
            report.append(f"### {name} | ERROR: {e}")
            print(f"[fail] {name}: {e}", flush=True)

    header = [
        "# Golden S01-S10 x DeepSeek 批量 QA",
        "",
        f"样本 {stats['samples']} · 期望任务合计 {stats['tasks_expected']} · LLM 任务合计 {stats['tasks_got']} · "
        f"决策 {stats['decision_got']} · 风险 {stats['risk_got']}",
        "",
    ]
    with open(os.path.join(OUT_DIR, "qa_report.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(header + report))
    print("WROTE", os.path.join(OUT_DIR, "qa_report.md"))


if __name__ == "__main__":
    main()
