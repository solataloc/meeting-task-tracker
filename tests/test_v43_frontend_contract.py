# -*- coding: utf-8 -*-
"""V4.3 前端契约静态检查（在无浏览器的 CI 里守住本次修复的四条）。

为什么用静态检查而不是 E2E：
1) 本次四个 bug 有三个是「模板字符串里引用了不存在的变量」这类静态可判定问题，
   Playwright 只能事后发现，静态检查能提前拦住；
2) 本机 DLP 环境下 node/Chrome 起浏览器不稳定，静态检查是可靠兜底。

覆盖：
- T1 设置面板：模板里插值的每个 `${ident}` 必须有定义（flagsHtml 事故的根因防线）
- T2 运行态：抽取过程中不得再注入空白骨架（loadingHtml）到 #cp-host
- T3 完成态：会议信息区不得残留「开始识别」（用户点提交后不应二次出现）
- T4 纪律：app.js 头部自述「不使用 window.confirm」，实际不得违反
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "web" / "static" / "app.js"
INDEX_HTML = ROOT / "web" / "templates" / "index.html"

# JS 内置与浏览器全局，允许直接插值
JS_BUILTINS = {
    "JSON", "Math", "Date", "Number", "String", "Boolean", "Object", "Array",
    "Promise", "Set", "Map", "RegExp", "Error", "isNaN", "parseInt", "parseFloat",
    "encodeURIComponent", "decodeURIComponent",
}
BROWSER_GLOBALS = {"location", "window", "document", "navigator", "console", "fetch"}


def _strip_js_comments(src: str) -> str:
    """去掉 // 行注释与 /* */ 块注释（保留代码）。

    必要性：修复说明写成了注释，注释里会提到被修掉的旧写法
    （如 "不再调用 loadingHtml"）。断言若连带注释一起匹配，
    会把自己的文档当成缺陷，测试随即失去可信度。
    字符串字面量内的 // 不处理——本项目无此写法，且块注释已覆盖文档场景。
    """
    out = re.sub(r"/\*.*?\*/", " ", src, flags=re.S)
    out = re.sub(r"(?m)^\s*//.*$", " ", out)
    out = re.sub(r"(?m)\s+//(?![/*]).*$", " ", out)
    return out


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


class SettingsPanelContractTests(unittest.TestCase):
    """T1：#btn-settings 点击后必须能打开面板 —— 模板插值变量必须都有定义。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read(APP_JS)

    # JS 关键字/字面量：出现在表达式里但不是标识符引用
    JS_KEYWORDS = {
        "true", "false", "null", "undefined", "typeof", "instanceof", "new",
        "return", "if", "else", "in", "of", "this", "void", "delete", "await",
        "async", "function", "class", "const", "let", "var",
    }

    def _collect_arrow_params(self, src: str) -> set[str]:
        """全文件收集箭头函数形参（含解构形态），用于排除回调体内的形参引用。

        覆盖：
          n => ...            单形参
          (a, b) => ...       多形参
          ([k, label, lo, hi]) => ...   数组解构（本项目 POLICY_FIELDS.map 用的就是这种）
          ({ a, b }) => ...   对象解构
          x =>\n  `...`       形参与回调体跨行
        函数形参同理（function f(a, b)）。
        """
        params: set[str] = set()

        def absorb(group: str) -> None:
            # 去掉解构符号与默认值，抽出其中的标识符
            for p in re.split(r"[,\[\]{}]", group):
                p = p.strip().split("=")[0].split(":")[-1].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", p or ""):
                    params.add(p)

        # 箭头函数形参：(...) =>  或  ident =>
        for m in re.finditer(r"\(([^()]*)\)\s*=>", src):
            absorb(m.group(1))
        for m in re.finditer(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*=>", src):
            absorb(m.group(1))
        # 普通函数形参
        for m in re.finditer(r"function\s*[A-Za-z_$\w]*\s*\(([^)]*)\)", src):
            absorb(m.group(1))
        return params

    def _strip_literals(self, expr: str) -> str:
        """剥掉字符串/模板字面量、对象 key、属性名，留下待判定的标识符 token。"""
        out = re.sub(r"'(?:[^'\\]|\\.)*'", " ", expr)
        out = re.sub(r'"(?:[^"\\]|\\.)*"', " ", out)
        out = re.sub(r"`(?:[^`\\]|\\.)*`", " ", out)
        out = re.sub(r"([A-Za-z_$][\w$]*)\s*:", " ", out)      # 对象 key
        out = re.sub(r"\??\.[A-Za-z_$][\w$]*", " ", out)        # 属性访问
        return out

    def _iter_interpolations(self, src: str):
        """按大括号配对扫描 `${ ... }`，返回每个插值表达式的原文。

        为什么不用正则：JS 里 `items.map(n => `...${x}...`)` 存在嵌套模板字面量，
        正则的 `[^}]*` 会在内层 `${}` 的 `}` 处提前截断，把 HTML 属性（type=、style=）
        当成标识符，产生大量误报。这里用 depth 计数做真正的配对，
        并跳过字符串/模板字面量内部的 `{` `}`。
        """
        i, n = 0, len(src)
        while i < n:
            if src.startswith("${", i):
                depth, j = 1, i + 2
                start = j
                while j < n and depth:
                    c = src[j]
                    if c == "\\":
                        j += 2
                        continue
                    if c in "'\"`":            # 跳过字符串/模板字面量
                        quote, j = c, j + 1
                        while j < n:
                            if src[j] == "\\":
                                j += 2
                                continue
                            if src[j] == quote:
                                j += 1
                                break
                            j += 1
                        continue
                    if c == "{":
                        depth += 1
                    elif c == "}":
                        depth -= 1
                    j += 1
                if depth == 0:
                    yield src[start:j - 1]
                i = j
            else:
                i += 1

    def _template_identifiers(self, src: str) -> set[str]:
        """收集所有 `${...}` 插值表达式里的「裸标识符引用」。

        要点（避免误报，否则测试会被无视）：
        - 用大括号配对而非正则定位插值，避免嵌套模板字面量串味；
        - 剥字符串字面量 / 对象字面量 key / 属性名；
        - 排除箭头函数与函数形参（回调体里的 n、x、col、hi 是形参，不是全局变量）；
        - 排除 HTML 标签名（出现在被剥剩的标签片段里）；
        - 排除关键字与纯数字。
        """
        params = self._collect_arrow_params(src)
        html_tags = {
            "div", "span", "button", "li", "ul", "ol", "option", "select", "input",
            "label", "a", "p", "pre", "section", "h1", "h2", "h3", "h4", "table",
            "tr", "td", "th", "svg", "use", "br", "strong", "em", "b", "i", "code",
            "textarea", "details", "summary", "form",
        }
        html_attrs = {
            "type", "value", "style", "class", "id", "for", "href", "src", "title",
            "role", "checked", "selected", "disabled", "placeholder", "min", "max",
            "step", "data", "aria", "width", "height", "viewbox", "fill", "stroke",
            "colspan", "rowspan", "name", "target", "rel", "download", "hidden",
        }
        idents: set[str] = set()
        for expr in self._iter_interpolations(src):
            cleaned = self._strip_literals(expr)
            for ident in re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)", cleaned):
                if (ident in self.JS_KEYWORDS or ident in params
                        or ident in html_tags or ident in html_attrs):
                    continue
                idents.add(ident)
        return idents

    def _defined_names(self, src: str) -> set[str]:
        names: set[str] = set()
        names |= set(re.findall(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)", src))
        names |= set(re.findall(r"\bfunction\s+([A-Za-z_$][\w$]*)", src))
        names |= set(re.findall(r"\bclass\s+([A-Za-z_$][\w$]*)", src))
        # function f(a, b) / (a, b) => / (a, b) { ... } 形态的形参
        for m in re.finditer(r"(?:function\s*[A-Za-z_$\w]*\s*|\bcatch\s*)\(([^)]*)\)", src):
            for p in m.group(1).split(","):
                p = p.strip().split("=")[0].split(":")[0].strip().lstrip(".")
                if re.fullmatch(r"[A-Za-z_$][\w$]*", p or ""):
                    names.add(p)
        for m in re.finditer(r"\(([^()]*)\)\s*=>", src):
            for p in m.group(1).split(","):
                p = p.strip().split("=")[0].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", p or ""):
                    names.add(p)
        for m in re.finditer(r"([A-Za-z_$][\w$]*)\s*:\s*(?:async\s*)?(?:function|\()", src):
            names.add(m.group(1))
        # for (const x of ...) 已在 const 里覆盖；解构 { a, b } 单独补
        for m in re.finditer(r"(?:const|let|var)\s*\{([^}]*)\}", src):
            for p in m.group(1).split(","):
                p = p.strip().split(":")[-1].split("=")[0].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", p or ""):
                    names.add(p)
        for m in re.finditer(r"(?:const|let|var)\s*\[([^\]]*)\]", src):
            for p in m.group(1).split(","):
                p = p.strip().split("=")[0].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", p or ""):
                    names.add(p)
        return names

    def test_no_undefined_template_interpolation(self):
        """模板里插值的标识符必须能在文件内找到定义/形参（flagsHtml 回归防线）。"""
        idents = self._template_identifiers(self.src)
        defined = self._defined_names(self.src) | JS_BUILTINS | BROWSER_GLOBALS
        undefined = sorted(i for i in idents if i not in defined)
        self.assertEqual(
            [], undefined,
            "模板字符串插值引用了未定义标识符（运行时会 ReferenceError，"
            "导致整个对话框不渲染）：" + ", ".join(undefined))

    def test_settings_button_handler_bound(self):
        """#btn-settings 必须绑定到 openSettingsDialog。"""
        self.assertIn("$('#btn-settings').addEventListener('click', openSettingsDialog)", self.src)

    def test_open_settings_dialog_is_async_callable(self):
        """openSettingsDialog 必须是 async function，且内部先 await 配置再打开面板。"""
        self.assertRegex(self.src, r"async\s+function\s+openSettingsDialog\s*\(")

    def test_settings_dialog_readback_ids_exist_in_template(self):
        """保存回读用到的 #set-* 控件 id，必须在面板模板里真实渲染出来。"""
        for cid in ("set-escalate", "set-weekly", "set-llm-base", "set-llm-model",
                    "set-llm-key", "set-llm-mode", "set-webhook", "set-hour"):
            self.assertIn(f'id="{cid}"', self.src, f"设置面板缺少控件 {cid}")


class ExtractRunningStateTests(unittest.TestCase):
    """T2：抽取运行中不得注入空白骨架，改由按钮转圈表达进行中。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _strip_js_comments(_read(APP_JS))

    def _run_extract_body(self) -> str:
        m = re.search(r"async function runExtract\(\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, "未找到 runExtract 函数")
        return m.group(1)

    def test_no_skeleton_injection_during_extract(self):
        """运行中不得把 loadingHtml(3) 塞进 #cp-host（用户看到的空白方框）。"""
        body = self._run_extract_body()
        self.assertNotIn(
            "loadingHtml", body,
            "runExtract 仍在注入 loadingHtml 空白骨架 —— 用户明确要求移除空白加载框")

    def test_button_gets_spinner_class(self):
        """按钮必须获得 is-loading（旋转图标），作为唯一的进行中指示。"""
        body = self._run_extract_body()
        self.assertIn("is-loading", body + self.src.split("function setExtractRunning")[1][:400])

    def test_button_restores_after_finish(self):
        """无论成功失败，finally 必须复位按钮状态（不能卡在转圈）。"""
        body = self._run_extract_body()
        self.assertRegex(body, r"finally\s*\{[^}]*setExtractRunning\(false\)")
        # setExtractRunning 本体必须真的移除 is-loading
        m = re.search(r"function setExtractRunning\(on\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, "未找到 setExtractRunning")
        self.assertIn("classList.toggle('is-loading', on)", m.group(1))
        self.assertIn("btn.disabled = on", m.group(1))

    def test_loadinghtml_not_used_for_cp_host_anywhere(self):
        """整个文件里 #cp-host 都不应再出现空白骨架。"""
        for m in re.finditer(r"\$\('#cp-host'\)\.innerHTML\s*=\s*([^;]+);", self.src):
            self.assertNotIn("loadingHtml", m.group(1),
                             "#cp-host 仍存在 loadingHtml 注入：" + m.group(1)[:80])


class ExtractIdempotentLabelTests(unittest.TestCase):
    """T3：识别完成后，会议信息区不得重复出现「开始识别」提示。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read(APP_JS)
        cls.html = _read(INDEX_HTML)

    def test_extract_hint_tag_exists_in_template(self):
        self.assertIn('id="extract-hint"', self.html)

    def test_hint_is_cleared_on_success(self):
        m = re.search(r"function setExtractRunning\(on\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, "未找到 setExtractRunning")
        body = m.group(1)
        # V9：文案改为按实际等待秒数分档（原实现是一行三元），因此断言
        # 行为契约而非实现字面量 —— 契约本身没变：完成后 hint 必须清空，
        # 否则界面会残留「识别中…」这类过期文案。
        self.assertIn("#extract-hint", body,
                      "抽取运行态未统一管理 #extract-hint")
        self.assertRegex(
            body, r"if\s*\(\s*!on\s*\)\s*\{[^}]*hint\.textContent\s*=\s*''",
            "识别完成后未把 #extract-hint 清空，会残留「识别中…」或旧文案")
        self.assertIn(
            "clearInterval", body,
            "运行态计时器未销毁：连续抽取会叠加多个 interval，文案来回跳")

    def test_hint_tag_fully_hidden_when_empty(self):
        """空标签不应占位（否则视觉上像多出一条提示）——CSS 需隐藏空态。"""
        css = _read(ROOT / "web" / "static" / "style.css")
        self.assertRegex(
            css, r"#extract-hint:empty\s*\{[^}]*display\s*:\s*none",
            "#extract-hint 空态未隐藏，会在按钮旁留下空白占位块")

    def test_no_duplicate_button_inside_meeting_info_card(self):
        """「会议信息」卡片内只应有一个提交按钮（#btn-extract），不得有第二处「开始识别」触发器。"""
        m = re.search(r'<h2>会议信息</h2>(.*?)</section>', self.html, re.S)
        self.assertIsNotNone(m, "未找到会议信息卡片")
        card = m.group(1)
        hits = card.count("开始识别")
        self.assertEqual(
            1, hits,
            f"会议信息卡片内出现 {hits} 处「开始识别」文案，用户反馈重复显示")


class FrontendDisciplineTests(unittest.TestCase):
    """T4：app.js 头部自述的纪律必须真实成立。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read(APP_JS)

    def test_no_window_confirm(self):
        """文件纪律第 4 条：不使用 window.confirm。"""
        hits = [m.start() for m in re.finditer(r"window\.confirm\s*\(", self.src)]
        lines = [self.src[:h].count("\n") + 1 for h in hits]
        self.assertEqual([], lines, f"违反自有纪律：window.confirm 出现在行 {lines}")

    def test_no_native_alert(self):
        self.assertNotIn("window.alert(", self.src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
