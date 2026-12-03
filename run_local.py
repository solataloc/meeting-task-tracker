# -*- coding: utf-8 -*-
"""MTT 会议任务助手 · 一键本地启动器（不开公网，仅 127.0.0.1）。

用法:
    python run_local.py      # 启动服务并自动打开浏览器；Ctrl+C 停止

特性:
    - 重复执行安全：若服务已在运行，只打开浏览器，不会起第二个进程。
    - 无 .env 时自动进入 MOCK 抽取（开箱可演示）；配置 .env 后自动切真实模型。
"""
import os
import socket
import subprocess
import sys
import time
import webbrowser

ROOT = os.path.dirname(os.path.abspath(__file__))
HOST = "127.0.0.1"
PORT = 8765
URL = f"http://{HOST}:{PORT}/"


def _up() -> bool:
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex((HOST, PORT)) == 0


def main() -> int:
    os.chdir(ROOT)
    try:
        import flask  # noqa: F401
    except ImportError:
        print("[MTT] 缺少依赖。请先执行: .venv\\Scripts\\python.exe -m pip install -r requirements.txt")
        return 1

    if _up():
        print(f"[MTT] 服务已在运行，直接打开 {URL}")
        webbrowser.open(URL)
        return 0

    print(f"[MTT] 启动中（仅本机可访问，不部署公网）: {URL}")
    proc = subprocess.Popen([sys.executable, "app.py"], cwd=ROOT)
    try:
        for _ in range(60):  # 最长 15s 等待就绪
            if proc.poll() is not None:
                print("[MTT] 进程异常退出，请查看上方报错。")
                return 1
            if _up():
                print("[MTT] 就绪。浏览器将自动打开；关闭本窗口或 Ctrl+C 即停止服务。")
                webbrowser.open(URL)
                proc.wait()
                return 0
            time.sleep(0.25)
        print("[MTT] 启动超时，请检查端口 8765 占用或 app.py 报错。")
        return 1
    except KeyboardInterrupt:
        print("\n[MTT] 已停止。")
        return 0
    finally:
        if proc.poll() is None:
            proc.terminate()


if __name__ == "__main__":
    sys.exit(main())
