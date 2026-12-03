# -*- coding: utf-8 -*-
"""V10 抽取结果弹窗化契约（静态检查，与 test_v43_frontend_contract 同风格）。

背景（用户反馈）：
  「模型抽取还是不成功，而且抽取结果出现的非常突兀，利用一个更容易接受的
    方式来显示抽取结果，例如弹窗之类的，关闭弹窗后也会在页面某个地方标记留存」

原实现把确认面板内联渲染在「新建会议」左栏（#cp-host），抽取成功后页面
凭空长出一大块卡片，把下面的内容往下推 —— 用户描述为"突兀"。

本轮改成：抽取完成 -> 弹窗展示；关闭弹窗 != 放弃，草稿保留并在
新建页 / 工作台各留一条可重新打开的入口。

本文件守住的关键风险：
  R1  #cp-host 从模板移入弹窗后**只在弹窗打开时存在**。
      若仍有裸 `$('#cp-host').innerHTML = x`，弹窗关闭后执行会抛 TypeError
      或静默丢弃内容（`$` 返回 null）。这是最容易引入的静默失败，必须拦。
  R2  「关闭」必须不等于「放弃」。关闭走 closeConfirmDialog（保留草稿），
      只有显式放弃才 DELETE 会议。
  R3  留痕入口在新建页和工作台都要有，否则关掉弹窗等于结果丢了。
  R4  Dialog.close() 必须回调 onClose，否则点 X / 按 Esc / 点遮罩三条路径
      都不会渲染留痕条（三条路径都汇聚到 close()）。
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "web" / "static" / "app.js"
INDEX_HTML = ROOT / "web" / "templates" / "index.html"
STYLE_CSS = ROOT / "web" / "static" / "style.css"


def _strip_js_comments(src: str) -> str:
    """去掉注释，避免把自己写的修复说明当成缺陷证据（同 test_v43）。"""
    out = re.sub(r"/\*.*?\*/", " ", src, flags=re.S)
    out = re.sub(r"(?m)^\s*//.*$", " ", out)
    out = re.sub(r"(?m)\s+//(?![/*]).*$", " ", out)
    return out


class ConfirmDialogTemplateTests(unittest.TestCase):
    """R3：留痕入口的 DOM 宿主必须存在。"""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_cp_host_moved_out_of_template(self):
        """#cp-host 改由弹窗动态生成，模板里不应再静态存在。

        若模板仍留着静态 #cp-host，会出现两个同名元素（模板一个 + 弹窗一个），
        `$('#cp-host')` 随机命中前者，内容渲染到看不见的地方 —— 表现为
        「抽取成功但什么都没显示」。"""
        self.assertNotIn(
            'id="cp-host"', self.html,
            "index.html 仍有静态 #cp-host；该宿主已改为弹窗内动态生成")

    def test_pending_host_in_new_view(self):
        """新建页必须有待确认留痕位（关掉弹窗后仍有入口）。"""
        self.assertIn('id="cp-pending-host"', self.html,
                      "新建页缺少 #cp-pending-host，关闭弹窗后抽取结果无处留存")

    def test_pending_host_in_workbench(self):
        """工作台也必须有一条：用户可能抽完就切走，回工作台要有提示。"""
        self.assertIn('id="wb-pending-host"', self.html,
                      "工作台缺少 #wb-pending-host，切走后看不到待确认提醒")


class DialogOnCloseTests(unittest.TestCase):
    """R4：三条关闭路径（X / Esc / 遮罩）都汇聚到 Dialog.close()。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _strip_js_comments(APP_JS.read_text(encoding="utf-8"))

    def _dialog_body(self) -> str:
        i = self.src.find("const Dialog = (() => {")
        self.assertGreater(i, 0, "未找到 Dialog 定义")
        j = self.src.find("\n})();", i)
        self.assertGreater(j, i, "Dialog 定义块未正常结束")
        return self.src[i:j]

    def test_close_invokes_onclose_callback(self):
        body = self._dialog_body()
        m = re.search(r"function close\(\)\s*\{(.*?)\n  \}", body, re.S)
        self.assertIsNotNone(m, "未找到 Dialog.close()")
        self.assertTrue(
            re.search(r"closeCb|onClose", m.group(1)),
            "Dialog.close() 未回调 onClose —— 点 X / Esc / 遮罩关闭时"
            "留痕条不会渲染，用户会以为结果丢了")

    def test_open_accepts_onclose_option(self):
        body = self._dialog_body()
        m = re.search(r"function open\(opt\)\s*\{(.*?)\n  \}", body, re.S)
        self.assertIsNotNone(m, "未找到 Dialog.open()")
        self.assertIn("opt.onClose", m.group(1),
                      "Dialog.open 未读取 opt.onClose")

    def test_confirm_mask_cancel_only_on_blank_area(self):
        """点「确认」不能被遮罩的取消监听抢跑。

        E2E 实测（V10 8.2/8.3 连续两轮失败）：confirm 的 mask mousedown 监听
        没判 target，点「确认」按钮时事件从按钮冒泡到遮罩，先把 promise
        结算成「取消」—— 弹窗照样关闭，用户以为操作生效，实际什么都没做。
        """
        body = self._dialog_body()
        m = re.search(r"function confirm\(opt\)\s*\{(.*?)\n  \}", body, re.S)
        self.assertIsNotNone(m, "未找到 Dialog.confirm()")
        seg = m.group(1)
        self.assertIn("mousedown", seg, "confirm 未监听遮罩点击")
        self.assertRegex(
            seg, r"ev\.target\s*===\s*ev\.currentTarget",
            "confirm 的遮罩取消监听未判 target：点「确认」时 mousedown 冒泡会把"
            " promise 结算成取消，界面关了但行为没发生")


class CpHostSafetyTests(unittest.TestCase):
    """R1：禁止裸写 #cp-host —— 弹窗未开时它会静默失败。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _strip_js_comments(APP_JS.read_text(encoding="utf-8"))

    def test_no_bare_write_to_cp_host(self):
        hits = re.findall(r"\$\('#cp-host'\)\.innerHTML\s*=", self.src)
        self.assertEqual(
            [], hits,
            "#cp-host 仍存在裸赋值 %d 处；该元素只在弹窗打开时存在，"
            "裸写会在弹窗关闭后抛 TypeError 或静默丢内容。请改走 cpPanel()" % len(hits))

    def test_cp_panel_helper_exists_and_warns_when_missing(self):
        self.assertIn("function cpPanel(", self.src, "缺少 cpPanel() 写入出口")
        m = re.search(r"function cpPanel\(([^)]*)\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, "cpPanel 定义不完整")
        body = m.group(2)
        self.assertRegex(body, r"console\.(warn|error)\(",
                         "cpPanel 在宿主缺失时未留痕 —— 这就是静默失败")


class PendingEntryTests(unittest.TestCase):
    """R2/R3：关闭 != 放弃；两个宿主都要渲染。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _strip_js_comments(APP_JS.read_text(encoding="utf-8"))

    def test_render_pending_entry_writes_both_hosts(self):
        m = re.search(r"function renderPendingEntry\(\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, "未找到 renderPendingEntry()")
        body = m.group(1)
        self.assertIn("cp-pending-host", body, "留痕未渲染到新建页宿主")
        self.assertIn("wb-pending-host", body, "留痕未渲染到工作台宿主")

    def test_close_confirm_dialog_keeps_draft(self):
        """关闭弹窗只收起界面，不得清空 STATE.cpDraft。"""
        m = re.search(r"function closeConfirmDialog\(([^)]*)\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, "未找到 closeConfirmDialog()")
        body = m.group(2)
        self.assertNotRegex(
            body, r"STATE\.cpDraft\s*=\s*null",
            "closeConfirmDialog 清空了草稿 —— 关闭弹窗变成了放弃，用户会丢数据")

    def test_only_discard_and_confirm_clear_draft(self):
        """只有「放弃」与「确认入库」可以清空 STATE.cp / STATE.cpDraft。"""
        clearers = []
        for m in re.finditer(r"function (\w+)\(([^)]*)\)\s*\{(.*?)\n\}", self.src, re.S):
            if re.search(r"STATE\.cpDraft\s*=\s*null", m.group(3)):
                clearers.append(m.group(1))
        self.assertTrue(
            set(clearers) <= {"discardConfirm", "confirmIngest"},
            "以下函数会清空抽取草稿，超出允许集合：%s" % clearers)

    def test_run_extract_opens_dialog_on_success(self):
        m = re.search(r"async function runExtract\(\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, "未找到 runExtract()")
        self.assertIn("openConfirmDialog", m.group(1),
                      "抽取成功后未弹出确认弹窗（仍在内联渲染）")

    def test_run_extract_failure_is_not_silent(self):
        """失败必须可见：toast 之外还要在留痕区留痕，否则关闭后无从追查。"""
        m = re.search(r"async function runExtract\(\)\s*\{(.*?)\n\}", self.src, re.S)
        body = m.group(1)
        self.assertIn("toast(", body, "抽取失败未提示用户")
        self.assertTrue(
            "renderExtractError" in body or "cp-pending-host" in body,
            "抽取失败后没有可重新尝试的留痕入口")

    def test_fallback_offers_retry_entry(self):
        """降级结果必须给出重试入口。

        上游是间歇性故障（实测 /models 200 而 /chat/completions 超时），
        用户需要能在模型恢复后重跑，而不是只能重新开一条会议。
        """
        self.assertIn("data-reextract", self.src,
                      "降级结果未提供「重试模型抽取」入口")
        m = re.search(r"\[data-reextract\]", self.src)
        tail = self.src[m.start():m.start() + 600]
        self.assertIn("addEventListener", tail, "重试按钮未绑定事件（点了没反应）")

    def test_topic_read_from_meeting_object(self):
        """主题必须从 payload.meeting.topic 取。

        实测 POST /api/meetings 返回的是 {meeting_id, meeting:{topic,…}, …}，
        主题不在顶层。早先写成 STATE.cp.topic 恒为 undefined，
        E2E 里留痕条一直显示「未命名会议」。
        """
        m = re.search(r"function cpTopic\(\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, "未找到 cpTopic()")
        self.assertRegex(m.group(1), r"\bmeeting\b",
                         "cpTopic 未读取 meeting 对象，会退化成恒定的「未命名会议」")
        pending = re.search(r"function renderPendingEntry\(\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIn("cpTopic()", pending.group(1),
                      "留痕条未使用 cpTopic()")

    def test_discard_feedback_precedes_delete(self):
        """先给界面反馈再异步删除。

        DELETE 会级联清 tasks/audit，耗时不可忽略。若 renderPendingEntry 排在
        await 之后，用户点完「放弃并删除」界面会停滞 —— E2E 实测留痕条滞留。
        """
        m = re.search(r"async function discardConfirm\(\)\s*\{(.*?)\n\}", self.src, re.S)
        self.assertIsNotNone(m, "未找到 discardConfirm()")
        body = m.group(1)
        i_fb = body.find("renderPendingEntry()")
        i_del = body.find("method: 'DELETE'")
        self.assertGreater(i_del, -1, "discardConfirm 未调用删除接口")
        self.assertGreater(i_fb, -1, "discardConfirm 未刷新留痕区")
        self.assertLess(i_fb, i_del,
                        "留痕刷新排在删除之后，界面反馈会被级联删除的耗时挡住")
        self.assertNotRegex(
            body, r"catch\s*\(e\)\s*\{\s*/\*[^}]*\*/\s*\}",
            "删除失败被静默吞掉 —— 草稿可能已从界面消失但后端仍在，后续重复导入会被挡")



class NavLabelCollapseTests(unittest.TestCase):
    """侧栏折叠态（56px）必须隐藏「工作区」标签。

    实测缺陷：.nav-label 无折叠隐藏规则，中文标签在 56px 宽的侧栏里
    被强制换行成 4 行竖排字（39x63.1px），是页面上最刺眼的视觉噪声。
    """

    @classmethod
    def setUpClass(cls):
        cls.css = STYLE_CSS.read_text(encoding="utf-8")

    def test_nav_label_hidden_when_collapsed(self):
        style = re.sub(r"/\*.*?\*/", " ", self.css, flags=re.S)
        self.assertRegex(
            style, r"\.nav-label\s*\{[^}]*opacity\s*:\s*0",
            ".nav-label 折叠态未隐藏，会在 56px 侧栏里折成竖排中文")
        self.assertRegex(
            style, r"\.sidebar:hover\s+\.nav-label[^{]*\{[^}]*opacity\s*:\s*1",
            ".nav-label 展开态未恢复显示")

    def test_system_status_lives_in_topbar_not_sidebar(self):
        """V11：系统状态整体迁出导航栏，原「折叠态被裁切」问题随之消失。

        旧断言（V10.1）要求 .sidebar-foot 在折叠态收起 —— 治的是症状：
        那四项本就不属于导航职责，塞在侧栏里还得额外维护一套折叠规则。
        V11 抽到顶栏胶囊后元素已不存在，这里改守迁移后真正的不变量。
        """
        style = re.sub(r"/\*.*?\*/", " ", self.css, flags=re.S)
        self.assertNotIn(
            ".sidebar-foot", style,
            "侧栏仍在承载系统状态：该信息已迁至顶栏 .sys 胶囊，"
            "留在侧栏会重新引入「折叠态看不见」的老问题")

        sys_btn = re.search(r"\.sys__btn\s*\{([^}]*)\}", style)
        self.assertIsNotNone(sys_btn, "顶栏状态胶囊 .sys__btn 样式缺失")
        # flex:none 挂在包装层 .sys 上 —— 它才是顶栏 flex 行里的那一项；
        # 按钮在块级包装层内部，不需要自己再写一遍。
        sys_wrap = re.search(r"\.sys\s*\{([^}]*)\}", style)
        self.assertIsNotNone(sys_wrap, "顶栏状态胶囊包装层 .sys 样式缺失")
        self.assertIn("flex: none", sys_wrap.group(1),
                      "顶栏胶囊未固定宽度，会被搜索框挤压变形")

        html = INDEX_HTML.read_text(encoding="utf-8")
        i_pop = html.find('id="sys-pop"')
        self.assertGreater(i_pop, -1, "模板找不到顶栏状态浮层宿主 #sys-pop")
        # 浮层闭合标签之前的所有内容即为它的作用域
        seg = html[i_pop:html.find("</div>", html.rfind("llm-breaker-tag"))]
        for eid in ("mode-tag", "db-tag", "asr-engine-tag", "llm-breaker-tag"):
            self.assertIn('id="%s"' % eid, html,
                          "%s 缺失：JS 会取到 null 并被静默吞掉，状态不再更新" % eid)
            self.assertIn(eid, seg, "%s 不在 #sys-pop 内，顶栏胶囊拿不到它的值" % eid)


class DialogStickyFootTests(unittest.TestCase):
    """弹窗底部操作条必须吸底，否则「全部确认入库」在常见屏幕上不可见。

    实测（scripts/_diag_dialog_foot.js）：加吸底规则之前，
      1440x675 被滚动区切掉 236px、1366x768 切 191px、1440x900 切 128px，
      只有 1920x1080 刚好够。
    而「全部确认入库」是弹窗里唯一的正向出口 —— 用户不滚动就看不到怎么入库，
    等于这个弹窗没有出口。这不是审美问题，是功能不可达。
    """

    @classmethod
    def setUpClass(cls):
        cls.css = re.sub(r"/\*.*?\*/", " ", STYLE_CSS.read_text(encoding="utf-8"), flags=re.S)

    def test_foot_is_sticky(self):
        self.assertRegex(
            self.css,
            r"#dialog-host\s+\.dialog-body\s+\.cp-card--bare\s*>\s*\.card-foot\s*\{[^}]*position\s*:\s*sticky",
            "弹窗内底部操作条丢失吸底 —— 短屏下「全部确认入库」会被滚出可视区")

    def test_bare_card_does_not_clip(self):
        """sticky 的约束容器是「最近的非 visible overflow 祖先」。

        .card 默认 overflow:hidden（为了裁圆角方块），.cp-card--bare 若不重置，
        sticky 的约束容器就从 .dialog-body 退化成卡片自己（高度==内容高度），
        规则看着在、实际完全不生效 —— 实测白排查了一轮才发现。
        """
        self.assertRegex(
            self.css,
            r"\.cp-card--bare\s*\{[^}]*overflow\s*:\s*visible",
            ".cp-card--bare 未放开 overflow，position:sticky 会静默失效")

    def test_sticky_foot_background_opaque(self):
        """吸底条背景不能透明，否则滚动时正文从条下方透出、字叠字。"""
        m = re.search(
            r"#dialog-host\s+\.dialog-body\s+\.cp-card--bare\s*>\s*\.card-foot\s*\{([^}]*)\}",
            self.css)
        self.assertIsNotNone(m, "吸底规则不存在")
        body = m.group(1)
        self.assertRegex(body, r"background\s*:\s*var\(--surface\)",
                         "吸底条背景不是不透明色，滚动内容会透出来")
        self.assertNotRegex(body, r"background\s*:\s*transparent",
                            "吸底条背景透明，滚动内容会透出来")

    def test_sticky_foot_bleeds_symmetrically_with_body_padding(self):
        """负边距必须与 .dialog-body 的左右内边距对称抵消。

        不抵消 -> 滚动内容从条两侧的缝里透出；
        抵消过头 -> 出现横向滚动条。
        两边都取同一个 token，改其一必红。
        """
        m = re.search(
            r"#dialog-host\s+\.dialog-body\s+\.cp-card--bare\s*>\s*\.card-foot\s*\{([^}]*)\}",
            self.css)
        self.assertIsNotNone(m, "吸底规则不存在")
        body = m.group(1)
        self.assertRegex(body, r"margin\s*:[^;]*calc\(\s*-1\s*\*\s*var\(--sp-5\)\s*\)",
                         "吸底条没有用负边距铺满，正文会从条两侧的缝里透出")
        pacth = re.search(r"\.dialog-body\s*\{[^}]*padding\s*:\s*0\s+var\((--sp-\d+)\)", self.css)
        self.assertIsNotNone(pacth, ".dialog-body 的水平内边距写法变了，负边距的抵消前提失效")
        self.assertEqual(
            pacth.group(1), "--sp-5",
            "吸底条的负边距按 --sp-5 抵消，但 .dialog-body 左右内边距用的是 %s —— 不对等" % pacth.group(1))

    def test_sticky_foot_above_content(self):
        """吸底条要压在正文之上，否则滚到一半会被正文盖住。"""
        m = re.search(
            r"#dialog-host\s+\.dialog-body\s+\.cp-card--bare\s*>\s*\.card-foot\s*\{([^}]*)\}",
            self.css)
        self.assertIsNotNone(m, "吸底规则不存在")
        self.assertRegex(m.group(1), r"z-index\s*:\s*\d+",
                         "吸底条没有 z-index，滚动时可能被正文盖住")


if __name__ == "__main__":
    unittest.main(verbosity=2)
