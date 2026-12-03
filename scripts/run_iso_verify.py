# -*- coding: utf-8 -*-
"""隔离实例全流程验证（离线 MOCK，不受上游 LLM 通道影响）。

为什么需要它
------------
真实 LLM 链路的验证会受第三方代理抖动影响（2026-09-15 上午上游连续
llm_timeout，把 2.20/2.21/4.4 打挂）。为了把「应用侧有没有缺陷」和
「上游通不通」两件事分开，用 MOCK 模式起一个隔离实例：

  · 复制一份数据库 -> data/backups/verify_iso.db（不动真实库、不动线上服务）
  · 独立端口 8899
  · MOCK_MODE=1（抽取走本地规则，确定性、离线）
  · 跑完自动停进程 + 删副本库

用法：.venv\\Scripts\\python.exe -X utf8 scripts/run_iso_verify.py
"""
import os
import shutil
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
SRC_DB = os.path.join(ROOT, "data", "tracker.db")
ISO_DB = os.path.join(ROOT, "data", "backups", "verify_iso.db")
PORT = 8899


def _up(host="127.0.0.1", port=PORT) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def main() -> int:
    if not os.path.exists(SRC_DB):
        print("[FAIL] 找不到真实库:", SRC_DB)
        return 1
    os.makedirs(os.path.dirname(ISO_DB), exist_ok=True)
    shutil.copy2(SRC_DB, ISO_DB)
    print("[OK] 副本库已就绪: %s (%d bytes)" % (ISO_DB, os.path.getsize(ISO_DB)))

    env = dict(os.environ)
    env.update({"MOCK_MODE": "1", "PORT": str(PORT), "HOST": "127.0.0.1",
                "PUBLIC_BASE": "http://10.10.64.186:8765", "DB_PATH": ISO_DB})
    proc = subprocess.Popen([PY, "-X", "utf8", "app.py"], cwd=ROOT, env=env)

    rc = 1
    try:
        for _ in range(60):
            if proc.poll() is not None:
                print("[FAIL] 隔离实例异常退出，请检查上方报错")
                return 1
            if _up():
                break
            time.sleep(0.3)
        else:
            print("[FAIL] 隔离实例启动超时")
            return 1
        print("[OK] 隔离实例已就绪: http://127.0.0.1:%d (MOCK)" % PORT)

        run_env = dict(os.environ)
        run_env.update({"MTT_VERIFY_BASE": "http://127.0.0.1:%d" % PORT,
                        "MTT_VERIFY_DB": ISO_DB})
        r = subprocess.run([PY, "-X", "utf8", "-u", "tests/verify_full_v8.py"],
                           cwd=ROOT, env=run_env, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        out = r.stdout or ""
        # 只打印阶段 2 之后 + 汇总，前面环境探测段太长
        i = out.find("阶段 2 · ")
        print(out[max(0, i - 200):] if i > 0 else out)
        rc = r.returncode
        print("\n[隔离验证退出码] %d  (0=全绿 / 1=应用缺陷 / 2=上游阻断)" % rc)
    finally:
        # 停进程（Windows 需要连带子进程）
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True)
        except Exception:
            proc.terminate()
        time.sleep(0.8)
        if os.path.exists(ISO_DB):
            try:
                os.remove(ISO_DB)
                print("[OK] 临时副本库已删除")
            except OSError as e:
                print("[warn] 副本库删除失败:", e)
    return rc


if __name__ == "__main__":
    sys.exit(main())
