# -*- coding: utf-8 -*-
"""统一跑分入口（跨平台，替代 run_all.sh）。

用法（工程根目录下）：
    python tests/run_all.py
退出码 0=全绿；1=有失败。

V9 新增：**用例级全局状态隔离**。
LLM 熔断器是模块级可变状态（进程内共享），而部分用例（超时降级、5xx 重试）
本就需要「故意让上游失败」才能验证。这类用例一旦跑过，熔断就留在打开状态，
把后面依赖真实模型的用例（期望 mode=llm）全部带崩 —— 表现为「通过与否取决于
执行顺序」，正是本项目明令杜绝的假绿形态。
这里在每个用例前后强制复位，让测试结果与顺序无关。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _reset_global_state():
    """复位所有跨用例共享的可变状态。失败不能影响用例本身。"""
    try:
        from core import llm_client
        llm_client.breaker_reset("test_isolation")
    except Exception:
        pass                      # 测试环境缺依赖时不该因此报错


def _isolate(suite):
    """递归给每个用例包一层前后复位。"""
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            _isolate(item)
            continue
        if not isinstance(item, unittest.TestCase):
            continue
        orig_setup = item.setUp
        orig_teardown = item.tearDown

        def setup(_s=orig_setup):
            _reset_global_state()
            _s()

        def teardown(_t=orig_teardown):
            try:
                _t()
            finally:
                _reset_global_state()

        item.setUp = setup
        item.tearDown = teardown


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.discover(
        os.path.join(ROOT, "tests"), pattern="test_*.py")
    _isolate(suite)
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    total = result.testsRun
    failed = len(result.failures) + len(result.errors)
    print("\n===== MTT 自检汇总 =====")
    print(f"用例总数: {total} | 失败: {failed}")
    print("结果: " + ("ALL PASS ✓" if failed == 0 else "HAS FAILURES ✗"))
    sys.exit(1 if failed else 0)
