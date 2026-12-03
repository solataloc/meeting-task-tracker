# -*- coding: utf-8 -*-
"""MTT 后台服务管理：start / stop / restart / status / install / uninstall / logs。

定位
----
- 真正的「后台常驻」由 mtt_daemon.py 承担：无窗口、独立于任何终端窗口和
  AI 会话，app.py 崩溃自动重启。
- 开机自启用**用户级注册表 Run 键**（HKCU，不需要管理员权限）。
  本机计划任务注册被组策略拒绝（"拒绝访问"），故不采用；若哪天可用，
  install 会顺带尝试，失败不影响 Run 键生效。
- 本脚本只是操作入口。

用法（推荐用 mtt_service.bat，双击或命令行均可）：
    python mtt_service.py start      # 立即启动（脱离式，与此窗口无关）
    python mtt_service.py status     # 查看状态与访问地址
    python mtt_service.py stop       # 停止
    python mtt_service.py install    # 注册登录自启
    python mtt_service.py logs 30    # 看最近 30 行日志
"""
import ctypes
import os
import re
import subprocess
import sys
import time
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = os.path.dirname(os.path.abspath(__file__))
VENV_PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe")
VENV_PYW = os.path.join(ROOT, ".venv", "Scripts", "pythonw.exe")
DAEMON = os.path.join(ROOT, "mtt_daemon.py")
PIDFILE = os.path.join(ROOT, "logs", "mtt_daemon.pid")
DAEMON_LOG = os.path.join(ROOT, "logs", "daemon.log")
APP_LOG = os.path.join(ROOT, "logs", "daemon-app.log")

RUN_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "MTT-Conference-Task-Tracker"
TASK_NAME = "MTT-Conference-Task-Tracker"
PORT = int(os.environ.get("MTT_PORT", "8765"))

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def sh(args):
    """跑一条命令，返回 stdout+stderr 文本（失败返回空串）。

    不显式指定 encoding：中文 Windows 上 reg / schtasks / tasklist 的输出是
    GBK，按 utf-8 解码会变乱码，进而让「输出里含成功字样」这类判断失灵。
    交给 Python 用系统 ANSI 代码页解码即可。
    """
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=30,
                           errors="replace",
                           creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0)
        return (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.SubprocessError):
        return ""


def lan_ip():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def pid_alive(pid):
    """进程是否存活。

    用 OpenProcess + GetExitCodeProcess 判断，而不是解析 `tasklist` 文本输出 ——
    实测 tasklist 在本环境下会偶发返回空（同一 PID 两次调用结果不一致），
    会导致「说在运行、状态页说未运行」这种自相矛盾。
    """
    if not pid:
        return False
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        h = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return bool(ok) and code.value == STILL_ACTIVE
    except Exception:
        return False


def daemon_pid():
    try:
        with open(PIDFILE, encoding="utf-8") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    if pid_alive(pid):
        return pid
    # PID 文件已陈旧（上次异常退出没来得及清理）：删掉，避免后续误判
    try:
        os.remove(PIDFILE)
    except OSError:
        pass
    return None


def port_pid(port=None):
    port = port or PORT
    out = sh(["netstat", "-ano", "-p", "TCP"])
    for line in out.splitlines():
        if (":%d " % port) in line and "LISTENING" in line.upper():
            m = re.search(r"\s(\d+)\s*$", line.strip())
            if m:
                return int(m.group(1))
    return None


def health():
    try:
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/api/health" % PORT, timeout=5) as r:
            return r.read().decode("utf-8", "replace")
    except Exception as e:
        return "无响应 (%s)" % type(e).__name__


def proc_image(pid):
    """进程可执行文件全路径；拿不到返回 None。

    复用 mtt_daemon 里的实现，而不是在这里再写一份 Win32 调用：本项目
    吃过「同一逻辑写两份、得出相反结论」的亏（诊断脚本写 r.status、
    正式脚本写 r.status_code，把成功读成了失败）。
    """
    try:
        if ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        import mtt_daemon
        return mtt_daemon.process_image(pid)
    except Exception:
        return None


# ------------------------------------------------------------ 自启配置

def _run_value():
    out = sh(["reg", "query", RUN_KEY, "/v", RUN_VALUE])
    return out.strip() if RUN_VALUE in out else ""


def autostart_on():
    return bool(_run_value())


def task_exists():
    out = sh(["schtasks", "/query", "/tn", TASK_NAME])
    return TASK_NAME in out and "找不到" not in out and "ERROR" not in out.upper()


def do_install():
    """注册登录自启（用户级，无需管理员）。plan B：计划任务（本机被策略拒绝）。"""
    if os.name != "nt":
        print("非 Windows 系统，跳过自启注册。")
        return 1
    py = VENV_PYW if os.path.exists(VENV_PYW) else VENV_PY
    cmd = '"%s" "%s"' % (py, DAEMON)

    out = sh(["reg", "add", RUN_KEY, "/v", RUN_VALUE, "/t", "REG_SZ",
              "/d", cmd, "/f"])
    # 不信命令的输出文本（中文 Windows 下是 GBK，易与预期字样对不上），
    # 直接回读注册表复核。
    if not autostart_on():
        print("✗ 注册自启失败：写入后回读不到该键值。")
        print("  原始输出：%s" % out.strip()[:180])
        return 1
    print("✓ 已注册登录自启（注册表 Run 键，用户级，不需要管理员）")
    print("  登录 Windows 后会自动在后台拉起，无窗口。")

    # 顺手尝试计划任务（多一层保障）；企业组策略常直接拒绝，不影响上面的 Run 键
    sh(["schtasks", "/create", "/tn", TASK_NAME, "/tr", cmd,
        "/sc", "onlogon", "/rl", "LIMITED", "/f"])
    if task_exists():
        print("✓ 计划任务也已注册（多一层保障）")
    else:
        print("· 计划任务注册被系统拒绝（组策略限制），已由注册表 Run 键兜底，无需处理。")
    return 0


def do_uninstall():
    if autostart_on():
        sh(["reg", "delete", RUN_KEY, "/v", RUN_VALUE, "/f"])
        print("✓ 已取消登录自启（注册表 Run 键）")
    else:
        print("登录自启本来就没配置。")
    if task_exists():
        sh(["schtasks", "/delete", "/tn", TASK_NAME, "/f"])
        print("✓ 已删除计划任务")
    return 0


# ------------------------------------------------------------ 启停

VBS_LAUNCHER = os.path.join(ROOT, "mtt_start_hidden.vbs")


def _spawn_via_explorer():
    """经 explorer 启动无窗口 VBS 启动器 —— 实测唯一能真正脱离调用方的方式。

    直接 CreateProcess（哪怕带 DETACHED_PROCESS | CREATE_BREAKAWAY_FROM_JOB）
    在带 Job 对象的宿主里仍会被连坐杀死，日志里连一行退出记录都留不下。
    explorer.exe 自身不在调用方的 Job 里，由它派生出的整条链都能活下来。
    """
    if os.name != "nt" or not os.path.exists(VBS_LAUNCHER):
        return False
    try:
        subprocess.Popen(["explorer.exe", VBS_LAUNCHER], close_fds=True)
        return True
    except OSError:
        return False


def _spawn_detached(py):
    """兜底：explorer 路径不可用时退回直接创建（可能仍被 Job 连坐）。"""
    base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):
        try:
            return subprocess.Popen(
                [py, DAEMON], cwd=ROOT, creationflags=flags,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True)
        except OSError:
            continue
    return None


def do_start():
    if daemon_pid():
        print("服务已在运行（守护进程 PID %s）。" % daemon_pid())
        return print_status()
    if task_exists():
        sh(["schtasks", "/run", "/tn", TASK_NAME])
        print("已通过计划任务拉起…")
    elif _spawn_via_explorer():
        print("已经 explorer 脱离式启动（无窗口，与当前终端/会话无关）…")
    else:
        py = VENV_PYW if os.path.exists(VENV_PYW) else VENV_PY
        proc = _spawn_detached(py)
        if proc is None:
            print("✗ 启动失败：无法创建脱离式进程。")
            return 1
        print("⚠ 已启动 PID %d，但未能完全脱离当前会话：关闭本终端可能被一并结束。"
              % proc.pid)
    for _ in range(80):
        if health().startswith("{"):
            break
        time.sleep(0.5)
    return print_status()


def do_stop():
    stopped = []
    pid = daemon_pid()
    if pid:
        sh(["taskkill", "/PID", str(pid), "/T", "/F"])
        stopped.append("守护进程 %d" % pid)
        time.sleep(1)
    p = port_pid()
    if p:
        sh(["taskkill", "/PID", str(p), "/T", "/F"])
        stopped.append("占用 %d 端口的进程 %d" % (PORT, p))
    try:
        if os.path.exists(PIDFILE):
            os.remove(PIDFILE)
    except OSError:
        pass
    print("✓ 已停止：" + "、".join(stopped) if stopped else "服务本来就没在运行。")
    return 0


def do_logs(n=25):
    for path, title in ((DAEMON_LOG, "守护进程"), (APP_LOG, "应用")):
        print("=" * 20, title, os.path.basename(path))
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
            for ln in lines[-n:]:
                print(" ", ln[:180])
        except OSError as e:
            print("  (读不到：%s)" % e)
    return 0


# ------------------------------------------------------------ 状态

def print_status():
    dpid = daemon_pid()
    ppid = port_pid()
    h = health()
    ip = lan_ip()
    print("-" * 58)
    print("守护进程 : %s" % ("运行中 PID %d" % dpid if dpid else "未运行"))
    print("端口 %d  : %s" % (PORT, "PID %d 监听中" % ppid if ppid else "无监听"))
    print("登录自启 : %s" % ("已配置" if autostart_on() else "未配置（执行 install）"))
    print("本机访问 : http://127.0.0.1:%d/" % PORT)
    print("同事访问 : http://%s:%d/   （需在同一办公网/WiFi）" % (ip, PORT))
    if h.startswith("{"):
        try:
            import json
            d = json.loads(h)
            llm = d.get("llm") or {}
            asr = d.get("asr") or {}
            print("健康     : ok=%s | 模型降级(24h) 抽取 %s / 纪要 %s | 转写就绪 %s"
                  % (d.get("ok"), llm.get("degraded_extract_24h"),
                     llm.get("degraded_minutes_24h"), asr.get("ready")))
        except (ValueError, KeyError):
            print("健康     : %s" % h[:160])
        print("-" * 58)
        print("→ 服务正常运行")
        return 0
    print("健康     : %s" % h[:160])
    # V13.1：只说「无响应」用户无从下手。2026-09-18 事故里 status 回的正是
    # 「健康：无响应 (HTTPError)」，而真因是另一个 python 进程（遗留的
    # http.server）占着这个端口 —— 不报出占用者是谁，这一行等于没说。
    if ppid:
        print("占用者   : pid=%s  %s" % (ppid, proc_image(ppid) or "<取不到路径>"))
        print("            若确认它不是 MTT：taskkill /PID %s /F" % ppid)
    print("-" * 58)
    print("→ 服务未就绪，可执行 start")
    return 1


def main():
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()
    if cmd in ("start", "up"):
        return do_start()
    if cmd in ("stop", "down"):
        return do_stop()
    if cmd == "restart":
        do_stop()
        time.sleep(1)
        return do_start()
    if cmd == "status":
        return print_status()
    if cmd == "install":
        return do_install()
    if cmd == "uninstall":
        return do_uninstall()
    if cmd == "logs":
        n = int(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].isdigit() else 25
        return do_logs(n)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
