# -*- coding: utf-8 -*-
"""V13.1 守护「端口被外部进程占用」的可观测性回归（2026-09-18 事故）。

事故还原
--------
一个 09-17 08:44 启动的遗留 `python -m http.server` 占了 127.0.0.1:8765，
用来服务「医美数字员工」的 40 个设计稿文件。MTT 应用从 09-17 16:48:49
起再没起来过，守护此后每 20 秒写一行**完全相同**的日志：

    端口 8765 被占用但 /api/health 无响应，20s 后重试

累计 2860 行 / 约 15.9 小时，全部 INFO 级，**且不含占用者是谁**。
用户最终是自己发现「网页坏了」才知道。

守护「不误杀别人进程」的选择是对的 —— 错的只是它**不说清发生了什么**。
本文件锁定两条修复，缺一条都算只修了一半：

  1) 首次告警必须含占用者身份（pid + exe 路径），用户据此能直接处置；
  2) 同一告警不得每轮重复，必须降频，并报出已持续多久。

判据只认行为：第 5 个用例起真实守护进程 + 真实占端口，读它落盘的日志。
纯函数测过不代表主循环调了它 —— 那是「自证算术」的另一种形态。
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mtt_daemon as d


def free_port():
    """借一个当前空闲的端口号（立刻释放，仅用于取号）。"""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Holder:
    """在 127.0.0.1:<port> 上真实监听，模拟「别人占了端口」。

    必须绑 127.0.0.1：守护的 port_open() 探的就是这个地址，绑到别处
    造不出同样的故障场景，测试会假绿。
    """

    def __init__(self, port):
        self.port = port
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(8)

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class IntruderIdentityTests(unittest.TestCase):
    """占用者身份识别：这是用户「看到告警后能动手」的前提。"""

    def test_listening_pid_finds_real_listener(self):
        port = free_port()
        holder = _Holder(port)
        try:
            pid = d.listening_pid(port)
            self.assertEqual(
                pid, os.getpid(),
                "应识别出监听该端口的正是本测试进程；实际 %r" % (pid,))
        finally:
            holder.close()
        self.assertIsNone(
            d.listening_pid(port),
            "端口已释放，不该还报有占用者")

    def test_process_image_resolves_this_interpreter(self):
        """只比可执行文件名，不比全路径。

        Windows 上 venv 的 python.exe 是个 redirector：它拉起 base 解释器
        后就让出了 PID，于是 os.getpid() 拿到的是 base 解释器进程，而
        sys.executable 仍报 venv 路径。第一版断言写成了全路径比较，
        红的是测试不是实现。
        """
        img = d.process_image(os.getpid())
        self.assertIsNotNone(img, "拿不到自身进程路径，Win32 调用有问题")
        self.assertTrue(os.path.isfile(img),
                        "返回的路径必须真实存在：%r" % (img,))
        self.assertEqual(
            Path(img).name.lower(), Path(sys.executable).name.lower(),
            "可执行文件名应与解释器一致；实际 %r" % (img,))

    def test_intruder_desc_contains_pid_and_exe(self):
        port = free_port()
        holder = _Holder(port)
        try:
            desc = d.intruder_desc(port)
            self.assertIn("pid=%d" % os.getpid(), desc,
                          "占用者描述必须含 PID，否则用户无法定位：%r" % desc)
            self.assertIn("exe=", desc,
                          "占用者描述必须含可执行文件路径：%r" % desc)
            self.assertIn(Path(sys.executable).name, desc,
                          "占用者描述必须含可执行文件名：%r" % desc)
        finally:
            holder.close()

    def test_intruder_desc_degrades_without_crashing(self):
        """拿不到占用者时也只能降级成文字，不能抛异常 —— 告警路径本身
        绝不能成为新的故障点。"""
        port = free_port()
        desc = d.intruder_desc(port)  # 该端口没有任何监听
        self.assertIsInstance(desc, str)
        self.assertTrue(desc.strip(), "占用者未知时也要有可读文字")


class PortBusyAlertTests(unittest.TestCase):
    """降频规则：首报要响、中间要静、到点再响。"""

    def test_first_round_alerts_with_identity(self):
        port = free_port()
        holder = _Holder(port)
        try:
            msg = d.port_busy_alert(1, port)
            self.assertIsNotNone(msg, "第 1 轮必须告警，否则又是静默失败")
            self.assertIn("pid=%d" % os.getpid(), msg,
                          "首条告警必须含占用者 PID：%r" % msg)
            self.assertIn("exe=", msg, "首条告警必须含占用者路径：%r" % msg)
            self.assertIn(str(port), msg, "首条告警必须含端口号：%r" % msg)
        finally:
            holder.close()

    def test_middle_rounds_are_silent(self):
        port = free_port()
        holder = _Holder(port)
        try:
            every = d.PORT_BUSY_ALERT_EVERY
            self.assertGreater(every, 1, "降频间隔必须大于 1，否则仍会刷屏")
            for r in range(2, every):
                self.assertIsNone(
                    d.port_busy_alert(r, port),
                    "第 %d 轮不该重复写同一句话（事故正是刷了 2860 行）" % r)
        finally:
            holder.close()

    def test_interval_round_alerts_again_with_elapsed(self):
        port = free_port()
        holder = _Holder(port)
        try:
            msg = d.port_busy_alert(d.PORT_BUSY_ALERT_EVERY, port)
            self.assertIsNotNone(msg, "到达降频点应再次告警，否则会变成另一种静默")
            self.assertIn("分钟", msg, "重复告警要报出已持续多久：%r" % msg)
        finally:
            holder.close()


class DaemonBehaviourTests(unittest.TestCase):
    """行为级验证：真实守护进程 + 真实占端口，读它自己写的日志。

    这里用 MTT_PORT / MTT_LOG_DIR / MTT_PORT_WAIT / MTT_MUTEX_NAME
    四个环境变量把测试实例与生产实例完全隔离 —— 否则会撞上生产守护
    持有的单实例 Mutex，测试根本起不来第二个（那才是真的假绿）。
    """

    def test_daemon_reports_intruder_once_without_spamming(self):
        port = free_port()
        holder = _Holder(port)
        tmp = Path(tempfile.mkdtemp(prefix="mtt_daemon_v131_"))
        env = os.environ.copy()
        env["MTT_PORT"] = str(port)
        env["MTT_LOG_DIR"] = str(tmp)
        env["MTT_PORT_WAIT"] = "2"          # 每轮 2s，9s 约 4 轮
        env["MTT_MUTEX_NAME"] = "Local\\MTT_TEST_%d" % port
        env.pop("MTT_DAEMON_CHILD", None)

        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "mtt_daemon.py")],
            cwd=str(ROOT), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            time.sleep(9)
            logf = tmp / "daemon.log"
            self.assertTrue(logf.exists(),
                            "守护没写日志（可能没起来或日志目录没被 MTT_LOG_DIR 接管）")
            txt = logf.read_text(encoding="utf-8", errors="replace")
            busy = [ln for ln in txt.splitlines()
                    if "被非 MTT 进程占用" in ln or "仍被占用" in ln]
            self.assertTrue(
                busy, "守护没有报出端口冲突，日志全文：\n" + txt)
            self.assertIn("pid=%d" % os.getpid(), busy[0],
                          "首次告警未含占用者 PID：%r" % busy[0])
            self.assertIn("exe=", busy[0],
                          "首次告警未含占用者路径：%r" % busy[0])
            self.assertEqual(
                len(busy), 1,
                "9s / 每轮 2s 约 4 轮，应只告警一次；实际 %d 次：\n%s"
                % (len(busy), "\n".join(busy)))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()
            holder.close()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
