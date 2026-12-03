# -*- coding: utf-8 -*-
"""MTT Desktop · 会议任务助手（Meetily 式桌面窗口）

形态：本地 WebView2 窗口加载 Flask 提供的 /desktop 页面。
原则：
  - 全部数据留在本机（SQLite），不部署公网；
  - 若 127.0.0.1:8765 已有服务（start.bat 起的），直接复用不重复启动；
  - 窗口关闭后，若 Flask 是本进程启动的则一并停止；复用的则不动。

用法：
    python desktop.py          # 开桌面窗口
    desktop.bat                # 双击（pythonw 无控制台黑窗）
"""
import os
import socket
import subprocess
import sys
import time
import urllib.request

# pythonw（无控制台）运行时 stdout/stderr 为 None，重定向避免 print 崩溃
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

ROOT = os.path.dirname(os.path.abspath(__file__))
HOST = "127.0.0.1"
PORT = 8765
URL = f"http://{HOST}:{PORT}/desktop"
WINDOW_TITLE = "MTT 会议任务助手"
_BG = "#FBFBFC"
LOG_FILE = os.path.join(ROOT, "logs", "desktop_flask.log")


def _log(msg: str) -> None:
    """写日志文件（pythonw 无控制台时也可追溯）。"""
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
    except Exception:
        pass
    print(msg, flush=True)


def _up() -> bool:
    """HTTP 健康检查（不仅端口通，还要求 /api/health 返回 200）。"""
    try:
        with urllib.request.urlopen(
                f"http://{HOST}:{PORT}/api/health", timeout=1.5) as r:
            return r.status == 200
    except Exception:
        return False


def _start_flask() -> subprocess.Popen | None:
    """启动本地 API 服务；已运行返回 None，启动失败返回 False。

    拉起的是 app.py 本体 —— 其 main() 内置提醒调度线程
    （reminder_engine.start_background_scheduler），因此本进程退出即调度停止。
    """
    if _up():
        _log("[MTT] 检测到已有可用服务，直接复用")
        return None
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
    logf = open(LOG_FILE, "a", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "app.py"], cwd=ROOT,
        stdout=logf, stderr=subprocess.STDOUT,
        creationflags=flags)
    for _ in range(120):  # 最长 30s 等待 HTTP 就绪
        if _up():
            _log(f"[MTT] 本地服务已就绪 pid={proc.pid}（提醒调度随 app 常驻）")
            return proc
        if proc.poll() is not None:
            _log("[MTT] app.py 启动即退出，详情见 logs/desktop_flask.log")
            logf.close()
            return False
        time.sleep(0.25)
    _log("[MTT] 服务 30s 未就绪，详情见 logs/desktop_flask.log")
    logf.close()
    return False


def main() -> int:
    try:
        import webview  # noqa: F401
    except ImportError:
        _log("[MTT] 缺少 pywebview。请先执行：")
        _log("       .venv\\Scripts\\python.exe -m pip install pywebview")
        return 1

    flask_proc = _start_flask()
    if flask_proc is False:
        _log(f"[MTT] 本地服务启动失败（端口 {PORT} 被占或 app.py 报错）。")
        _log(f"[MTT] 可手动运行 start.bat 后，在浏览器打开 {URL}")
        return 1

    _log(f"[MTT] 正在打开桌面窗口: {URL}")
    window = webview.create_window(
        WINDOW_TITLE, URL,
        width=1280, height=860, min_size=(1024, 700),
        background_color=_BG,
    )
    try:
        webview.start()
    except Exception as e:  # 无 GUI / WebView2 缺失等
        _log(f"[MTT] 窗口启动失败: {e}")
        import webbrowser
        _log(f"[MTT] 改为在默认浏览器打开: {URL}")
        webbrowser.open(URL)
    finally:
        # 仅停掉本进程拉起的服务；复用外部服务时不动
        if flask_proc and flask_proc.poll() is None:
            _log(f"[MTT] 窗口已关闭，停止本地服务 pid={flask_proc.pid}")
            flask_proc.terminate()
            try:
                flask_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                flask_proc.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
