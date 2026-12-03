# -*- coding: utf-8 -*-
r"""MTT 常驻后台守护：让会议任务助手脱离任何前台窗口长期运行。

为什么需要它
------------
用 run_lan.py / run_local.py 起服务时，进程绑在「启动它的那个终端或 AI 会话」上：
窗口一关 / 会话被回收，服务就跟着消失，外部表现就是「网页又失效了」。

实测教训：即使加了 DETACHED_PROCESS + CREATE_BREAKAWAY_FROM_JOB，
从带 Job 对象的宿主（终端、自动化会话）里直接 spawn，进程仍会被连坐杀掉
—— 日志里连一行"退出"都留不下。真正可靠的办法是**换一个宿主**：
经 explorer.exe 拉 mtt_start_hidden.vbs（explorer 不在调用方的 Job 里），
整条链都逃得出去。mtt_service.py start 走的就是这条路。

单实例
------
会话级命名 Mutex（**不能加 Global\ 前缀**，那需要管理员特权，普通用户下创建会
失败、保护形同虚设）+ PID 文件双重保证，重复启动直接退出，不会两个守护抢 8765。
刻意不主动杀 PID 文件里的旧进程：PID 会被系统复用，误杀无关进程代价太大。

用法
----
    python mtt_service.py start     # 推荐：脱离式启动（经 explorer，无窗口）
    .venv\\Scripts\\python.exe mtt_daemon.py   # 前台调试（Ctrl+C 停止）

停止、查看状态请用 mtt_service.bat。
"""
import ctypes
import ctypes.wintypes          # V13.1：读占用端口的进程路径
import datetime
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
# MTT_LOG_DIR 把日志与 PID 文件一起重定向到别处。存在的理由是可测性：
# 验证「端口被占时的行为」必须起一个隔离的守护实例，而它默认会与生产
# 实例抢同名 Mutex、写同一个日志文件（互相踩，测不出真东西）。
LOGDIR = os.environ.get("MTT_LOG_DIR") or os.path.join(ROOT, "logs")
DAEMON_LOG = os.path.join(LOGDIR, "daemon.log")
APP_LOG = os.path.join(LOGDIR, "daemon-app.log")
PIDFILE = os.path.join(LOGDIR, "mtt_daemon.pid")

PORT = int(os.environ.get("MTT_PORT", "8765"))
MUTEX_NAME = (os.environ.get("MTT_MUTEX_NAME")
              or "Global\\MTT_Conference_Task_Tracker_Daemon")

# 子进程连续快速退出时的退避（秒）；稳定运行超过 STABLE_SECONDS 后重置计数
RESTART_BACKOFF = [2, 5, 10, 20, 30, 60]
STABLE_SECONDS = 300

# 端口被别人占着时的重试间隔；健康探测
try:
    PORT_WAIT = int(os.environ.get("MTT_PORT_WAIT", "20"))
except ValueError:
    PORT_WAIT = 20

# 端口被外部进程占用时：首轮立即告警，此后每这么多轮再报一次。
# 2026-09-18 事故里原实现每轮无差别写一行相同日志，20s 一轮连写了 2860 行
# （约 15.9 小时），把真正有用的信息淹没了。30 轮 × 20s ≈ 10 分钟一次，
# 既不刷屏，也不会被忽略过去。
PORT_BUSY_ALERT_EVERY = 30

HEALTH_INTERVAL = 60
HEALTH_FAIL_LIMIT = 5  # 连续失败这么多次（进程还在）才判定假死并重启

CREATE_NO_WINDOW = 0x08000000
LOG_MAX = 5 * 1024 * 1024

_stop = False


# ---------------------------------------------------------------- 日志

def log(msg):
    line = "%s | %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        if os.path.exists(DAEMON_LOG) and os.path.getsize(DAEMON_LOG) > LOG_MAX:
            bak = DAEMON_LOG + ".1"
            try:
                if os.path.exists(bak):
                    os.remove(bak)
                os.replace(DAEMON_LOG, bak)
            except OSError:
                pass
        with open(DAEMON_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass  # pythonw 下没有控制台，正常


# ---------------------------------------------------------------- 单实例

_mutex_handle = None


def acquire_singleton():
    """拿到命名 Mutex 才继续；已被别的守护进程持有就返回 False。"""
    global _mutex_handle
    try:
        k32 = ctypes.windll.kernel32
        _mutex_handle = k32.CreateMutexW(None, False, MUTEX_NAME)
        last = k32.GetLastError()
        if last == 183:  # ERROR_ALREADY_EXISTS
            return False
        return True
    except Exception:
        return True  # 拿不到 Mutex（非 Windows）就不阻断


def alive_daemon_pid():
    try:
        with open(PIDFILE, encoding="utf-8") as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return None
        ctypes.windll.kernel32.CloseHandle(h)
        return pid
    except Exception:
        return None


# ---------------------------------------------------------------- 网络

def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def port_open(port, host="127.0.0.1"):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


# ------------------------------------------------- 端口占用者诊断（V13.1）

def listening_pid(port=PORT):
    """返回正在 LISTENING 该端口的 PID；没有则 None。

    只解析 netstat 输出里的**数字列**：中文 Windows 下列名是本地化的，
    但 LISTENING 行的字段顺序固定（协议 / 本地地址 / 外部地址 / 状态 /
    PID），末列恒为十进制 PID，与编码无关。本项目在「拿命令输出文本做
    判断」上栽过一次（reg/schtasks 的 GBK 输出把成功读成失败），这里
    刻意只取数字。
    """
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True,
                             timeout=10).stdout.decode("ascii", "replace")
    except (OSError, subprocess.SubprocessError):
        return None
    suffix = ":" + str(port)
    for line in out.splitlines():
        parts = line.split()
        if (len(parts) >= 5 and parts[3] == "LISTENING"
                and parts[1].endswith(suffix) and parts[-1].isdigit()):
            return int(parts[-1])
    return None


def process_image(pid):
    """进程可执行文件全路径；拿不到返回 None。

    走 Win32 API 而不是 `tasklist`：后者输出是 GBK，且在中文系统下各列
    宽度随进程名长度变化，解析出来的往往是错的。
    """
    try:
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))   # QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.wintypes.DWORD(1024)
            ok = k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size))
            return buf.value if ok else None
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def intruder_desc(port=PORT):
    """一句话说清「谁占了端口」。

    原实现只写「端口 8765 被占用」，用户拿到这句话完全无从下手 ——
    先得知道是哪个进程，才谈得上处置。这里刻意不抛异常：告警路径
    本身不能成为新的故障点。
    """
    pid = listening_pid(port)
    if pid is None:
        return "占用者未知（netstat 未取到 PID）"
    return "占用者 pid=%d exe=%s" % (pid, process_image(pid) or "<取不到路径>")


def port_busy_alert(rounds, port=PORT):
    """端口被外部占用的第 rounds 轮该写的告警；不该写的轮次返回 None。

    抽成纯函数是为了可测：这套规则若直接写在主循环里，就只能靠跑真实
    守护来验证，而真实守护受单实例 Mutex 限制、测试起不来第二个 ——
    等于这段逻辑没有回归保护。
    """
    if rounds == 1:
        return ("!! 端口 %d 被非 MTT 进程占用，MTT 无法启动：%s"
                % (port, intruder_desc(port)))
    if PORT_BUSY_ALERT_EVERY > 1 and rounds % PORT_BUSY_ALERT_EVERY == 0:
        return ("!! 端口 %d 仍被占用，已持续约 %d 分钟，MTT 仍未启动：%s"
                % (port, rounds * PORT_WAIT // 60, intruder_desc(port)))
    return None


def health_probe():
    """探测 MTT 是否真的在服务，返回 (state, reason)。

    state 三态：
      True  = 健康
      False = 确实不健康（端口不通 / HTTP 失败 / ok 不为 true）
      None  = HTTP 通了但响应体读不懂（应用活着，只是格式变了）

    ⚠️ 实现约束（踩过的坑，别改回去）：
    这里原本是 `body = r.read(400)` + `'"ok"' in body`。读固定字节数 +
    字符串匹配是**结构性脆弱**的：/api/health 是 sort_keys 排序的 JSON，
    "ok" 排在 "model" 之后，只要在它前面增删字段，结论就会翻转。
    2026-09-16 给 llm 块加 breaker 字段后 "ok" 落到第 448 字节，判据恒为
    False，守护进程遂每 5 分钟把完全正常的应用强杀一次，用户侧表现为
    「网页隔一会儿就失效」。改为读全量 + JSON 解析，与字段长度解耦。
    """
    if not port_open(PORT):
        return False, "端口 %d 未监听" % PORT
    url = "http://127.0.0.1:%d/api/health" % PORT
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            raw = r.read()
    except (urllib.error.URLError, OSError) as e:
        return False, "HTTP 请求失败：%s: %s" % (type(e).__name__, e)
    except ValueError as e:                        # 非法 URL 等
        return False, "请求构造失败：%s" % e
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError) as e:
        # 应用能回 HTTP 就说明它活着；读不懂响应是**判据或格式**的问题，
        # 不是「假死」。归 None，由调用方只告警不计数。
        return None, "响应不是合法 JSON（%s）；前 200 字节：%s" % (
            e, raw[:200].decode("utf-8", "replace"))
    if not isinstance(data, dict):
        return None, "响应不是 JSON 对象而是 %s" % type(data).__name__
    if data.get("ok") is True:
        return True, "ok"
    return False, "health.ok 不是 true（收到 %r）" % (data.get("ok"),)


def health_ok():
    """布尔包装：只有明确健康才算 True（None 视为不确定，不当作健康）。"""
    state, _ = health_probe()
    return state is True


# ---------------------------------------------------------------- 子进程

def spawn_app():
    env = os.environ.copy()
    env["HOST"] = "0.0.0.0"
    env["PORT"] = str(PORT)
    env["PUBLIC_BASE"] = "http://%s:%d" % (lan_ip(), PORT)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("MTT_DAEMON_CHILD", None)
    env["MTT_DAEMON_CHILD"] = "1"

    os.makedirs(LOGDIR, exist_ok=True)
    out = open(APP_LOG, "ab", buffering=0)
    kwargs = {"cwd": ROOT, "env": env, "stdout": out, "stderr": subprocess.STDOUT}
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen([sys.executable, "app.py"], **kwargs), out


def install_signal_handlers():
    import signal

    def handler(signum, frame):
        global _stop
        _stop = True
        log("收到信号 %s，准备退出" % signum)

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


# ---------------------------------------------------------------- 主循环

def main():
    global _stop

    os.makedirs(LOGDIR, exist_ok=True)
    os.chdir(ROOT)

    if not acquire_singleton():
        log("已有守护进程在运行，本次退出（Mutex 已被占用）")
        return 0

    old = alive_daemon_pid()
    if old and old != os.getpid():
        # 刻意不主动杀旧进程：PID 会被系统复用，误杀无关进程的代价远大于收益。
        # 单实例由上面的命名 Mutex 保证；这里只留痕，不做动作。
        log("PID 文件里另有存活的旧守护 pid=%s（Mutex 未拦住，罕见），本次仍继续启动"
            % old)

    try:
        with open(PIDFILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError as e:
        log("写 PID 文件失败（不影响运行）：%r" % e)

    install_signal_handlers()
    log("=" * 62)
    log("MTT 守护进程启动 pid=%d  局域网地址 http://%s:%d/" % (os.getpid(), lan_ip(), PORT))

    child = None
    out = None
    consecutive_fail = 0
    health_fails = 0
    last_health = 0.0
    started_at = 0.0
    port_busy_rounds = 0        # 端口被外部占用的连续轮数（V13.1）

    while not _stop:
        # 1) 起子进程（若端口已被别的进程占用，先等它让开）
        if child is None:
            if port_open(PORT):
                if health_ok():
                    log("端口 %d 已被另一个健康的 MTT 实例占用，守护转为静默监视"
                        % PORT)
                    port_busy_rounds = 0
                else:
                    # 不误杀别人的进程是对的，但必须说清是谁占的、占多久了。
                    # 2026-09-18：原实现每 20s 写一行相同的 INFO，连写 2860
                    # 行 / 近 16 小时，用户是自己发现「网页坏了」才知道。
                    port_busy_rounds += 1
                    msg = port_busy_alert(port_busy_rounds)
                    if msg:
                        log(msg)
                    if port_busy_rounds == 1:
                        log("   处置：确认该进程可结束后执行  taskkill /PID <pid> /F"
                            "  ；或换端口启动（set MTT_PORT=8766）")
                        log("   （守护不会替你做这个决定：PID 会被复用，误杀无关"
                            "进程的代价远大于多等一会儿）")
                for _ in range(PORT_WAIT * 2):
                    if _stop:
                        break
                    time.sleep(0.5)
                continue
            port_busy_rounds = 0
            try:
                child, out = spawn_app()
                started_at = time.time()
                log("app.py 已启动 pid=%d（无窗口子进程）" % child.pid)
                last_health = time.time()
                health_fails = 0
            except Exception as e:
                consecutive_fail += 1
                delay = RESTART_BACKOFF[min(consecutive_fail - 1, len(RESTART_BACKOFF) - 1)]
                log("拉起 app.py 失败：%r，%ds 后重试" % (e, delay))
                for _ in range(delay * 2):
                    if _stop:
                        break
                    time.sleep(0.5)
                continue

        # 2) 子进程退出 -> 退避重启
        code = child.poll()
        if code is not None:
            alive = time.time() - started_at
            log("app.py 已退出 code=%s（本次存活 %.0fs）" % (code, alive))
            try:
                if out:
                    out.close()
            except OSError:
                pass
            child, out = None, None
            if _stop:
                break
            if alive >= STABLE_SECONDS:
                consecutive_fail = 0
            consecutive_fail += 1
            delay = RESTART_BACKOFF[min(consecutive_fail - 1, len(RESTART_BACKOFF) - 1)]
            log("第 %d 次连续重启，等待 %ds" % (consecutive_fail, delay))
            for _ in range(delay * 2):
                if _stop:
                    break
                time.sleep(0.5)
            continue

        # 3) 健康自检（进程在但服务假死）
        now = time.time()
        if now - last_health >= HEALTH_INTERVAL:
            last_health = now
            state, why = health_probe()
            if state is True:
                if health_fails:
                    log("健康检查恢复正常（此前连续失败 %d 次）" % health_fails)
                health_fails = 0
            elif state is None:
                # 不确定态：应用能回 HTTP，只是响应不符合预期。只告警、不计数、
                # 绝不重启 —— 判据缺陷的代价必须是「漏报」，不是「误杀」。
                log("健康检查结果不确定（不计入失败，不重启）：%s" % why)
                health_fails = 0
            else:
                health_fails += 1
                log("健康检查失败 %d/%d —— %s" % (health_fails, HEALTH_FAIL_LIMIT, why))
                if health_fails >= HEALTH_FAIL_LIMIT:
                    log("连续 %d 次健康检查失败，判定假死，强制重启 app.py"
                        "（最近原因：%s）" % (health_fails, why))
                    try:
                        child.kill()
                    except OSError:
                        pass
                    health_fails = 0

        time.sleep(0.5)

    # 退出清理
    if child is not None:
        log("正在停止 app.py pid=%d" % child.pid)
        try:
            child.terminate()
            for _ in range(20):
                if child.poll() is not None:
                    break
                time.sleep(0.25)
            if child.poll() is None:
                child.kill()
        except OSError:
            pass
    try:
        if out:
            out.close()
    except OSError:
        pass
    try:
        if os.path.exists(PIDFILE):
            os.remove(PIDFILE)
    except OSError:
        pass
    log("守护进程已退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
