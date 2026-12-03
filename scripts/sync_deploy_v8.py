# -*- coding: utf-8 -*-
"""部署目录同步（V8.2 起改为全树扫描，取代原「人工维护清单」）。

为什么改：原实现用一份手写的 FILES 清单，漏了 db.py（它在守护测试的
CRITICAL 清单里，却不在同步清单里），core/validator.py 与 core/extractor.py
则两份清单都没有。结果是「源码改了、部署目录还是旧代码，且没有任何提示」——
正是本项目最忌讳的静默漂移。

现在按排除法同步：源码树里除测试/脚本/数据/日志/虚拟环境外的全部运行时
文件都同步，之后逐字节复验。新增文件不需要再改这个脚本。

用法：
    python scripts/sync_deploy_v8.py              # 同步 + 复验
    python scripts/sync_deploy_v8.py --dry        # 只看差异，不写盘
    python scripts/sync_deploy_v8.py --prune      # 同步 + 复验，并把部署侧多余
                                                  #   文件移入 _pruned_deploy_backup/
"""
import hashlib
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = ROOT
DST = os.path.join(os.path.dirname(ROOT), "mtt-deploy3")

DRY = "--dry" in sys.argv
PRUNE = "--prune" in sys.argv          # 把部署侧多余文件移入隔离备份
PRUNE_LIMIT = 50                        # 安全阀：超过此数拒绝执行（多半是规则错）

# 不同步的目录：测试/构建脚本/运行时产物/环境
EXCLUDE_DIRS = {
    ".venv", "__pycache__", ".git", ".local", ".pytest_cache",
    "tests", "scripts", "data", "logs", "output", "audio",
    "lib", "node_modules", ".chrome-probe",
    "docs",                      # 1.3MB 截图文档，非运行时所需
}

# scripts/ 整体不参与扫描（多为补丁/自检工具），但下面这些是**运行时依赖**：
# app.py 里有 `from scripts import reminder_engine`，漏同步会导致启动即崩。
RUNTIME_EXTRA = (
    "scripts/reminder_engine.py",
    "scripts/daily_reminder.py",
)
# 不同步的文件：含密钥的 .env（部署侧单独维护）、运行时库、系统杂项，
# 以及部署侧产物 _watcher.b64（沙箱 startCmd 读取的看门人 payload，
# 由 scripts/gen_watcher_b64.py 从 watcher_v8.py 生成；源码树里没有它，
# 不排除就会被报成「多余文件」，--prune 还会把它误删）。
EXCLUDE_FILES = {".env", "tracker.db", ".DS_Store", "Thumbs.db",
                 "_watcher.b64"}

# 注意：.vbs 有意不在此白名单 —— mtt_start_hidden.vbs 是本机「脱离式启动器」，
# 只在 Windows 本机把守护进程从调用方 Job 里拉出去，沙箱里用不到，不需要部署。
INCLUDE_EXT = {
    ".py", ".js", ".css", ".html", ".svg", ".md", ".txt", ".bat",
    ".json", ".ico", ".png", ".jpg", ".wav", ".sh", ".cfg", ".ini",
}
# 无扩展名/特殊扩展但必须同步的文件
EXTRA_FILES = {".env.example", "requirements.txt", "start.bat", "start_lan.bat",
               "desktop.bat"}

MAX_BYTES = 8 * 1024 * 1024


def collect(root):
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
        for fn in filenames:
            if fn in EXCLUDE_FILES:
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext not in INCLUDE_EXT and fn not in EXTRA_FILES:
                continue
            full = os.path.join(dirpath, fn)
            try:
                if os.path.getsize(full) > MAX_BYTES:
                    continue
            except OSError:
                continue
            out.append(os.path.relpath(full, root).replace("\\", "/"))
    # 运行时依赖的 scripts/ 文件（见 RUNTIME_EXTRA）
    for rel in RUNTIME_EXTRA:
        full = os.path.join(root, rel)
        if os.path.exists(full) and os.path.getsize(full) <= MAX_BYTES:
            out.append(rel)
    return sorted(set(out))


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    if not os.path.isdir(DST):
        print("[FAIL] 部署目录不存在: %s" % DST)
        return 1

    files = collect(SRC)
    print("源: %s\n目标: %s\n模式: %s\n" % (
        SRC, DST, "只读预演 (--dry)" if DRY else "写入"))
    print("待同步文件数: %d" % len(files))

    added, updated, same, failed = [], [], [], []
    for rel in files:
        a = os.path.join(SRC, rel)
        b = os.path.join(DST, rel)
        try:
            if not os.path.exists(b):
                added.append(rel)
            elif md5(a) == md5(b):
                same.append(rel)
                continue
            else:
                updated.append(rel)
            if not DRY:
                d = os.path.dirname(b)
                if d:
                    os.makedirs(d, exist_ok=True)
                with open(a, "rb") as fa, open(b, "wb") as fb:
                    fb.write(fa.read())
        except OSError as e:
            failed.append("%s: %s" % (rel, e))

    print("\n=== 同步结果 ===")
    for rel in added:
        print("  [新增] %s" % rel)
    for rel in updated:
        print("  [更新] %s" % rel)
    print("  [一致] %d 个文件未变化" % len(same))

    bad = []
    if not DRY:
        for rel in files:
            a = os.path.join(SRC, rel)
            b = os.path.join(DST, rel)
            if not os.path.exists(b):
                bad.append("%s 缺失" % rel)
                continue
            with open(a, "rb") as fa, open(b, "rb") as fb:
                if fa.read() != fb.read():
                    bad.append("%s 内容不一致" % rel)

    src_set = set(files)
    stale = []
    for dirpath, dirnames, filenames in os.walk(DST):
        dirnames[:] = [d for d in dirnames
                       if d not in ("data", "logs", "__pycache__")]
        for fn in filenames:
            if fn in EXCLUDE_FILES:
                continue
            rel = os.path.relpath(os.path.join(dirpath, fn), DST).replace("\\", "/")
            if rel not in src_set and not rel.startswith(("data/", "logs/")):
                stale.append(rel)
    if stale:
        print("\n=== 部署侧多余文件（源码已无，建议人工确认是否清理）===")
        for rel in sorted(stale):
            print("  [多余] %s" % rel)

    print("\n=== 复验 ===")
    if DRY:
        print("  预演模式，跳过复验")
        return 0
    if failed or bad:
        print("  [FAIL] 同步失败 %d 个，复验不一致 %d 个" % (len(failed), len(bad)))
        for x in failed + bad:
            print("    - %s" % x)
        return 1
    print("  [OK] %d 个文件全部逐字节一致" % len(files))

    if PRUNE and stale:
        if len(stale) > PRUNE_LIMIT:
            print("\n  [拒绝] 多余文件 %d 个，超过安全阀 %d —— "
                  "多半是扫描规则出错了，请先人工核对。" % (len(stale), PRUNE_LIMIT))
            return 1
        stamp = time.strftime("%Y%m%d_%H%M%S")
        q = os.path.join(os.path.dirname(DST), "_pruned_deploy_backup", stamp)
        moved = 0
        for rel in sorted(stale):
            src_p = os.path.join(DST, rel)
            dst_p = os.path.join(q, rel)
            try:
                os.makedirs(os.path.dirname(dst_p), exist_ok=True)
                os.replace(src_p, dst_p)
                moved += 1
            except OSError as e:
                print("    [失败] %s: %s" % (rel, e))
        print("\n=== 清理部署侧多余文件 ===")
        for rel in sorted(stale):
            print("  [已移出] %s" % rel)
        print("  共 %d 个，已移至 %s（可随时取回）" % (moved, q))
    elif PRUNE:
        print("\n  [清理] 无多余文件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
