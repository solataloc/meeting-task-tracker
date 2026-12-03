# -*- coding: utf-8 -*-
"""MTT 会议任务助手 · 局域网共享启动器（同事可用，不开公网）。

用法:
    python run_lan.py        # 以 0.0.0.0 启动，自动探测局域网 IP 并打印分享地址

与 run_local.py 的区别:
    - HOST=0.0.0.0：同一办公网/WiFi 的同事都能访问
    - 自动把 PUBLIC_BASE 指向 http://<局域网IP>:8765，企微推送里的链接
      同事才点得开（回执链接 /r/<token> 也以它为基址）
    - /help 页内置二维码，手机企微扫码直达

特性:
    - 重复执行安全：若旧服务只绑定了 127.0.0.1，会提示先关闭再以共享模式重启
"""
import os
import socket
import subprocess
import sys
import time
import webbrowser

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = 8765


def _lan_ip() -> str:
    """探测本机局域网 IP（UDP connect 只选路不发包，零流量）。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def _up(host: str) -> bool:
    with socket.socket() as s:
        s.settimeout(0.4)
        return s.connect_ex((host, PORT)) == 0


def main() -> int:
    os.chdir(ROOT)
    try:
        import flask  # noqa: F401
    except ImportError:
        print("[MTT] 缺少依赖。请先执行: .venv\\Scripts\\python.exe -m pip install -r requirements.txt qrcode", flush=True)
        return 1

    ip = _lan_ip()
    share = f"http://{ip}:{PORT}"

    if _up("127.0.0.1"):
        print("[MTT] 服务已在运行，直接打开页面。", flush=True)
        print(f"[MTT] 本机 http://127.0.0.1:{PORT}/   同事可试 http://{ip}:{PORT}/", flush=True)
        print("[MTT] 提示：日常推荐用后台常驻方式 —— 执行 mtt_service.bat start", flush=True)
        print("[MTT]       它不挂在窗口上，关窗口/关会话都不会停，崩溃会自动重启。", flush=True)
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
        return 0

    # 环境变量注入：config 用 os.getenv 读取，python-dotenv 默认不覆盖
    # 已存在的环境变量，所以这里的值优先于 .env 里的 HOST/PUBLIC_BASE。
    os.environ["HOST"] = "0.0.0.0"
    os.environ["PORT"] = str(PORT)
    os.environ["PUBLIC_BASE"] = share

    print("[MTT] 局域网共享模式启动中…", flush=True)
    print(f"[MTT] 本机访问: http://127.0.0.1:{PORT}/", flush=True)
    print(f"[MTT] 同事访问: {share}/   （同一办公网/WiFi 下有效）", flush=True)
    print(f"[MTT] 使用指南: {share}/help   （内含手机扫码直达）", flush=True)
    print('[MTT] 首次使用若同事打不开: Windows 防火墙弹窗请点「允许访问」，', flush=True)
    print("      并确认同事与你连接的是同一个网络。", flush=True)

    proc = subprocess.Popen([sys.executable, "app.py"], cwd=ROOT)
    try:
        for _ in range(60):  # 最长 15s 等待就绪
            if proc.poll() is not None:
                print("[MTT] 进程异常退出，请查看上方报错。", flush=True)
                return 1
            if _up("127.0.0.1"):
                print("[MTT] 就绪。把上面的「同事访问」地址发到企微群即可；关闭本窗口即停止服务。", flush=True)
                webbrowser.open(f"http://127.0.0.1:{PORT}/help")
                proc.wait()
                return 0
            time.sleep(0.25)
        print("[MTT] 启动超时，请检查端口 8765 占用或 app.py 报错。", flush=True)
        return 1
    except KeyboardInterrupt:
        print("\n[MTT] 已停止。", flush=True)
        return 0
    finally:
        if proc.poll() is None:
            proc.terminate()


if __name__ == "__main__":
    sys.exit(main())
