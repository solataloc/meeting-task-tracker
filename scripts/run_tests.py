#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run_tests.py -- run the test suite one module at a time and report a summary.

Why not `unittest discover`?
---------------------------
Discover loads every module in the directory, including end-to-end tests that
start a real server or touch the filesystem. One slow module then stalls the
whole run and you lose the results from the modules that already passed.

This runner isolates each module with its own timeout so a hang is reported as
a failure of that module rather than taking the suite down with it. The
summary lists every module, so a skipped or crashed module is visible instead
of silently absent.

Usage:
    python scripts/run_tests.py
    python scripts/run_tests.py --timeout 60
    python scripts/run_tests.py test_validator test_pipeline
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TESTS = os.path.join(ROOT, "tests")


def modules(explicit: list[str]) -> list[str]:
    if explicit:
        return explicit
    return sorted(
        f[:-3]
        for f in os.listdir(TESTS)
        if f.startswith("test_") and f.endswith(".py")
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mods", nargs="*", help="module names without the tests. prefix")
    ap.add_argument("--timeout", type=int, default=60)
    args = ap.parse_args()

    py = sys.executable
    mods = modules(args.mods)
    rows: list[tuple[str, str, str]] = []

    for name in mods:
        try:
            p = subprocess.run(
                [py, "-m", "unittest", f"tests.{name}"],
                cwd=ROOT, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=args.timeout,
            )
        except subprocess.TimeoutExpired:
            rows.append((name, "TIMEOUT", f">{args.timeout}s"))
            print(f"  TIMEOUT  {name}  (>{args.timeout}s)")
            continue
        out = (p.stdout or "") + (p.stderr or "")
        ran = next((l for l in out.splitlines() if l.startswith("Ran ")), "?")
        if p.returncode == 0:
            rows.append((name, "PASS", ran))
            print(f"  PASS     {name:<40} {ran}")
        else:
            errs = [l for l in out.splitlines() if l.startswith(("ERROR:", "FAIL:"))]
            rows.append((name, "FAIL", f"{len(errs)} error(s)"))
            print(f"  FAIL     {name:<40} {len(errs)} error(s)")
            for e in errs[:3]:
                print(f"             {e[:100]}")

    npass = sum(1 for _, s, _ in rows if s == "PASS")
    nfail = sum(1 for _, s, _ in rows if s != "PASS")
    print()
    print("=" * 60)
    print(f"modules: {len(rows)} | passed: {npass} | failed/timed out: {nfail}")
    if nfail:
        print("\nfailing modules:")
        for n, s, d in rows:
            if s != "PASS":
                print(f"  {s:<8} {n}  ({d})")
    print("=" * 60)
    return 1 if nfail else 0


if __name__ == "__main__":
    sys.exit(main())