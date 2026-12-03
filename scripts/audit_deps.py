# -*- coding: utf-8 -*-
"""依赖完整性审计：找出「源码真的 import 了」但 requirements.txt 没列的第三方包。

用法：.venv\\Scripts\\python.exe scripts\\audit_deps.py
只读，不改任何文件。退出码恒为 0（缺依赖是信息，不是本脚本的失败）。

判定分四类，**分类错误的方向比数量更重要**：
  [真缺]      源码必需、且代码里没有容错，requirements 也没写 —— 换机器装完就崩。必须修。
  [可选]      未安装，但代码用 try/except ImportError 或 _has_module() 显式容错，
              缺了只是少一个能力。可以不装，但应在 requirements 里注明。
  [已声明-可选] requirements.txt 里写了但处于注释状态（按需取消注释即可启用）。
  [本地]      项目内模块（含目录），不是第三方包。

V13 修复的四处误判（这些误判都曾把好代码报成问题，噪声一多真缺就没人看了）：
  1. 本地模块当第三方包：`scripts/reminder_engine.py` 被测试导入，旧版硬编码的
     LOCAL 白名单没收录它，就报成「未安装的包」。现在改为**扫描项目 .py 文件名 +
     目录名**自动识别（新增本地模块不用再改这里，和 sync_deploy_v8.py 改用排除法
     是同一个道理：白名单一定会漏）。
  2. 只看 `__init__.py` 判目录：本项目靠 `sys.path.insert` 后 `import scripts.x`，
     而 `scripts/`、`tests/` 并无 `__init__.py`（隐式命名空间包），于是又漏了两个。
  3. requirements 里注释掉的声明被无视：`# pyttsx3` 这类行旧版在 `split("#")[0]`
     时整行丢掉，于是「已声明为可选」被读成「没声明」。
  4. 可选性判据太粗：旧版只要文件里出现过 "ImportError" 字样就认定该模块可选。
     现在用 ast 精确判断「这一行 import 是否位于捕获 ImportError 的 try 块内」。
     判错方向很关键 —— 把真缺误判成可选＝漏报，是本项目最忌讳的方向。
"""
import ast
import os
import re
import sys
from importlib.metadata import distributions

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {".venv", "__pycache__", ".git", "node_modules",
             "_pruned_deploy_backup", "backup",   # backup=变异/补丁的历史快照，非源码
             ".chrome-probe", ".pytest_cache", ".local"}

IMPORT_RE = re.compile(r"^\s*(?:from\s+([A-Za-z_][\w.]*)\s+import|import\s+([A-Za-z_][\w.,\s]*))")
# requirements 里一行算合法包声明的形状：名字 + 可选 extras / 版本约束
PKG_SPEC_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.\-]*(\[[^\]]*\])?\s*([<>=!~]=?[^;]*)?$")
# 捕获这些的 except 才算「对缺失做了容错」
GUARD_EXC = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


def package_to_tops():
    """包名 -> 它提供的顶层模块名集合（按实际安装的 dist-info 读）。"""
    m = {}
    for d in distributions():
        try:
            name = d.metadata["Name"]
        except Exception:
            continue
        tops = set()
        for f in (d.files or []):
            p = str(f)
            if p.endswith(".py") and "/" in p.replace("\\", "/"):
                tops.add(p.replace("\\", "/").split("/")[0])
            elif p.endswith(".py"):
                tops.add(p[:-3])
        if name:
            m.setdefault(name.lower(), set()).update(tops)
    return m


def local_modules():
    """项目内的模块名：既包括 `<name>.py`/`<name>/__init__.py`，也包括含 .py 的目录。

    目录名必须算进来 —— 本项目靠 `sys.path.insert(...)` 之后 `import scripts.x`、
    `import tests.y`，而这些目录并没有 `__init__.py`（PEP 420 隐式命名空间包），
    只认 `__init__.py` 就会把它们报成「未安装的包」。
    """
    names = set()
    root_abs = os.path.abspath(ROOT)
    for dp, dn, fn in os.walk(ROOT):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        has_py = False
        for f in fn:
            if not f.endswith(".py"):
                continue
            has_py = True
            if f != "__init__.py":
                names.add(f[:-3])
        if has_py and os.path.abspath(dp) != root_abs:
            names.add(os.path.basename(dp))
    return names


def guarded_lines(src):
    """返回「被 try/except ImportError 包住的 import」的行号集合（1 基）。

    用 ast 而非缩进正则：正则要在 else/finally/嵌套 try 上猜层级，猜错就可能
    把「真缺」判成「可选」—— 正是最不该出的那种错。
    """
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return set()
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        catches = False
        for h in node.handlers:
            t = h.type
            if t is None:
                catches = True            # 裸 except
            elif isinstance(t, ast.Name) and t.id in GUARD_EXC:
                catches = True
            elif isinstance(t, ast.Tuple):
                if any(isinstance(e, ast.Name) and e.id in GUARD_EXC
                       for e in t.elts):
                    catches = True
        if not catches:
            continue
        # 只看 try 体；handler 里的 import（兜底实现）不算被保护
        for sub in node.body:
            for n in ast.walk(sub):
                if isinstance(n, (ast.Import, ast.ImportFrom)):
                    out.add(n.lineno)
    return out


def scan_uses():
    """{模块名: [(相对路径, 行号, 是否被 try/except 保护)]}"""
    used = {}
    for dp, dn, fn in os.walk(ROOT):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        for f in fn:
            if not f.endswith(".py"):
                continue
            p = os.path.join(dp, f)
            rel = os.path.relpath(p, ROOT)
            try:
                src = open(p, "rb").read().decode("utf-8")
            except Exception:
                continue
            lines = src.split("\n")
            guarded = guarded_lines(src)
            for i, line in enumerate(lines, 1):
                m = IMPORT_RE.match(line)
                if not m:
                    continue
                if m.group(1):
                    mods = [m.group(1).split(".")[0]]
                else:
                    # 注意 `import app as app_mod`：按逗号切后还要再取第一个词，
                    # 否则整串 "app as app_mod" 会被当成模块名（曾是误报来源）
                    mods = [x.strip().split()[0].split(".")[0]
                            for x in m.group(2).split(",") if x.strip()]
                for mod in mods:
                    if mod:
                        used.setdefault(mod, []).append((rel, i, i in guarded))
    return used


def parse_requirements():
    """-> (生效声明集合, 注释声明集合)"""
    p = os.path.join(ROOT, "requirements.txt")
    raw = open(p, "rb").read().decode("utf-8")
    active, commented = set(), set()

    def pick(text):
        """从一段文本里抠出包名（可能含 `a + b` 这种并列写法）。"""
        out = set()
        # 先砍掉第一次出现的中文说明，再按并列符切
        cut = re.split(r"[^\x00-\x7f]", text, maxsplit=1)[0]
        for piece in re.split(r"[+,]", cut):
            s = piece.strip()
            if s and PKG_SPEC_RE.match(s):
                out.add(re.split(r"[<>=!~\[;]", s)[0].strip().lower())
        return out

    for ln in raw.split("\n"):
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            if stripped.startswith("#"):
                # 注释里也可能写着「按需取消注释」的包名，例如 `# pyttsx3`
                commented |= pick(stripped[1:])
            continue
        body = stripped.split("#")[0].strip()
        if body:
            active |= pick(body)
    return active, commented


def main() -> int:
    pkg_tops = package_to_tops()
    top_owner = {}
    for pkg, tops in pkg_tops.items():
        for t in tops:
            top_owner.setdefault(t, pkg)

    used = scan_uses()
    local = local_modules()
    active, commented = parse_requirements()
    std = set(sys.stdlib_module_names)

    third = {m: v for m, v in used.items()
             if m not in std and m not in local and not m.startswith("_")}
    local_used = sorted(m for m in used if m in local and m not in std)

    real_missing, optional, declared_optional, ok = [], [], [], []
    for mod in sorted(third):
        refs = third[mod]
        guarded = all(r[2] for r in refs)
        srcs = ["%s:%d" % (r[0], r[1]) for r in refs[:3]]
        owner = top_owner.get(mod)
        has_module_probe = False
        for r in refs:
            try:
                blob = open(os.path.join(ROOT, r[0]), "rb").read().decode("utf-8")
            except Exception:
                continue
            if ('_has_module("%s")' % mod in blob
                    or "_has_module('%s')" % mod in blob):
                has_module_probe = True
                break
        tolerant = guarded or has_module_probe

        if owner is None:
            # 没装。代码有容错就是「可选」，没有就是真缺
            (optional if tolerant else real_missing).append((mod, srcs))
            continue
        if owner in active or mod in active:
            ok.append((mod, owner))
        elif owner in commented or mod in commented:
            declared_optional.append((mod, owner, srcs))
        elif tolerant:
            optional.append((mod, srcs))
        else:
            real_missing.append((mod, srcs, owner))

    print("=" * 74)
    print("[真缺] 源码必需、但 requirements.txt 未声明 —— 换机器装完就会缺")
    if not real_missing:
        print("  （无）")
    for item in real_missing:
        mod, srcs = item[0], item[1]
        owner = item[2] if len(item) > 2 else "（未安装）"
        print("  %-18s 包=%-22s 引用: %s" % (mod, owner, ", ".join(srcs)))

    print()
    print("[可选] 代码已显式容错（try/except ImportError 或 _has_module 探测）")
    if not optional:
        print("  （无）")
    for mod, srcs in optional:
        print("  %-18s 引用: %s" % (mod, ", ".join(srcs)))

    print()
    print("[已声明-可选] requirements.txt 中处于注释状态（按需取消注释即可启用）")
    if not declared_optional:
        print("  （无）")
    for mod, owner, srcs in declared_optional:
        print("  %-18s 包=%-22s 引用: %s" % (mod, owner, ", ".join(srcs[:2])))

    print()
    print("[本地] 项目内模块/目录，非第三方包（早期版本误报为「未安装的包」）")
    print("  " + (", ".join(local_used) if local_used else "（无）"))

    print()
    print("[已声明] %d 个第三方模块匹配 requirements" % len(ok))
    for mod, owner in ok:
        print("  %-18s <- %s" % (mod, owner))

    print()
    print("[提示] requirements 里声明但源码未直接 import 的包（可能是运行时依赖，需人工判断）")
    used_owners = {o for _, o in ok}
    ghosts = [d for d in sorted(active)
              if d and d not in used_owners and not any(d == m for m in third)]
    if not ghosts:
        print("  （无）")
    for d in ghosts:
        print("  ?", d)
    return 0


if __name__ == "__main__":
    sys.exit(main())
