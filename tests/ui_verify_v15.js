/* V15 界面实测：角标在折叠态到底可不可见 + 时间线还吐不吐枚举。
 *
 * 为什么必须真跑浏览器：
 *   这两处改动都是「可见性 / 文案」性质。
 *   - 「CSS 里写了 top:3px 且没有 opacity:0」完全证明不了角标看得见 ——
 *     可能被 clip、可能被图标盖住、可能父元素 overflow:hidden 吃掉。
 *     V11 脚本的注释已经点破过这一类假验证。
 *   - 「app.js 里不再出现 escapeHtml(n.channel)」证明不了页面上不出现
 *     "inbox" —— DOM 是运行时拼的，必须读渲染后的文本。
 *
 * 用法：
 *   set NODE_PATH=<含 playwright-core 的目录>
 *   node tests/ui_verify_v15.js [截图目录]
 * 退出码：0=全过 1=有失败
 *
 * 只读：不写库、不建会议、不发提醒。
 */
"use strict";

const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const BASE = process.env.UI_BASE || "http://127.0.0.1:8765";
const OUT = process.argv[2] || path.join(__dirname, "..", "output", "ui_v15");

const RESULTS = [];
function C(name, ok, detail = "") {
  RESULTS.push([name, !!ok, String(detail).slice(0, 260)]);
  console.log(`  [${ok ? "PASS" : "FAIL"}] ${name}${detail ? "  -- " + detail : ""}`);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* 量一个元素的可见性。必须传**真函数**给 page.evaluate：
   字符串形式会被当表达式求值、参数不绑定，恒返回 null（V11 踩过这坑）。 */
const probe = (sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const cs = getComputedStyle(el);
  const sid = document.querySelector(".sidebar");
  const sr = sid ? sid.getBoundingClientRect() : null;
  return {
    w: Math.round(r.width), h: Math.round(r.height),
    left: Math.round(r.left), right: Math.round(r.right),
    top: Math.round(r.top), bottom: Math.round(r.bottom),
    opacity: cs.opacity, display: cs.display, visibility: cs.visibility,
    position: cs.position,
    bg: cs.backgroundColor, color: cs.color,
    fontSize: cs.fontSize, fontWeight: cs.fontWeight,
    text: (el.textContent || "").trim(),
    // 是否落在侧栏可视区内（被 overflow:hidden 裁掉时这里会露馅）
    inSidebar: sr ? (r.left >= sr.left - 1 && r.right <= sr.right + 1) : null,
  };
};

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  const jsErrors = [];
  let failed = 0;

  try {
    const ctx = await browser.newContext({
      viewport: { width: 1440, height: 900 },
      deviceScaleFactor: 1,
    });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => jsErrors.push("pageerror: " + e.message));
    page.on("console", (m) => {
      if (m.type() === "error") jsErrors.push("console: " + m.text());
    });

    await page.goto(BASE + "/", { waitUntil: "networkidle" });
    await sleep(900);

    const html = await page.content();
    const hasLabels = html.indexOf("channel_label") !== -1;

    console.log("--- A. 折叠态角标（默认视角，全程不 hover 侧栏）---");
    // 确保鼠标不在侧栏上
    await page.mouse.move(1200, 700);
    await sleep(450);

    const wb = await page.evaluate(probe, "#nav-badge-workbench");
    C("A.1 工作台角标存在于 DOM", !!wb, wb ? `text="${wb.text}"` : "not found");
    if (wb) {
      C("A.2 折叠态下 opacity 不为 0（默认可见）",
        parseFloat(wb.opacity) > 0.01, `opacity=${wb.opacity}`);
      C("A.3 折叠态下 display 不为 none", wb.display !== "none", `display=${wb.display}`);
      C("A.4 折叠态下 visibility 可见", wb.visibility === "visible", wb.visibility);
      C("A.5 角标有实际尺寸（未被压扁）", wb.w > 0 && wb.h > 0, `w=${wb.w} h=${wb.h}`);
      C("A.6 角标落在侧栏可视区内（未被 overflow 裁掉）",
        wb.inSidebar === true, `inSidebar=${wb.inSidebar} left=${wb.left} right=${wb.right}`);
      C("A.7 角标是浮层定位（icon 右上角）而非行内",
        wb.position === "absolute", `position=${wb.position}`);
      C("A.8 背景是危险色（工作台 = 逾期+今日到期，告警语义）",
        wb.bg === "rgb(220, 38, 38)", `bg=${wb.bg}`);
      C("A.9 前景区分于背景（白字）", wb.color === "rgb(255, 255, 255)", wb.color);
      C("A.10 字号不超过 12px（不抢标题）",
        parseFloat(wb.fontSize) <= 12, `font-size=${wb.fontSize}`);
    }

    const tk = await page.evaluate(probe, "#nav-badge-tasks");
    if (tk) {
      C("A.11 任务管理角标折叠态同样可见",
        parseFloat(tk.opacity) > 0.01 && tk.w > 0, `opacity=${tk.opacity} w=${tk.w}`);
      C("A.12 任务总数用中性灰（不是危险色，避免全是红）",
        tk.bg !== "rgb(220, 38, 38)", `bg=${tk.bg}`);
    }

    // 空值守卫：把计数清空后角标必须整块消失（不留空圈、不占位）
    // 注意：清空后必须等一等再量。.nav-badge 有 120ms 的 opacity 过渡，
    // 立刻读 getComputedStyle 会拿到过渡中间值（仍是 1），一度被误判成
    // 「守卫没生效」—— 这是测出来的，不是猜的。
    await page.evaluate(() => {
      const el = document.querySelector("#nav-badge-tasks");
      if (el) el.textContent = "";
    });
    await sleep(400);
    const emptyState = await page.evaluate(() => {
      const el = document.querySelector("#nav-badge-tasks");
      if (!el) return null;
      const cs = getComputedStyle(el);
      const r = el.getBoundingClientRect();
      return {
        opacity: cs.opacity, display: cs.display,
        w: Math.round(r.width), h: Math.round(r.height),
      };
    });
    if (emptyState) {
      C("A.13 计数为空时整块消失（不占位、不留空圈）",
        emptyState.display === "none" && emptyState.w === 0 && emptyState.h === 0,
        `display=${emptyState.display} opacity=${emptyState.opacity} `
        + `w=${emptyState.w} h=${emptyState.h}`);
    }
    // 还原，避免影响后续断言
    await page.reload({ waitUntil: "networkidle" });
    await sleep(700);
    await page.mouse.move(1200, 700);
    await sleep(300);

    console.log("--- B. 展开态角标复位 ---");
    await page.hover(".sidebar");
    await sleep(520);
    const wbExp = await page.evaluate(probe, "#nav-badge-workbench");
    if (wbExp) {
      C("B.1 展开态角标回到行内布局", wbExp.position === "static",
        `position=${wbExp.position}`);
      C("B.2 展开态角标仍可见", parseFloat(wbExp.opacity) > 0.01, wbExp.opacity);
    }
    await page.mouse.move(1200, 700);
    await sleep(420);

    await page.screenshot({ path: path.join(OUT, "01_sidebar_collapsed.png") });
    await page.hover(".sidebar");
    await sleep(520);
    await page.screenshot({ path: path.join(OUT, "02_sidebar_expanded.png") });
    await page.mouse.move(1200, 700);
    await sleep(420);

    console.log("--- C. 工作台「最近提醒动态」不再吐枚举 ---");
    const tl = await page.evaluate(() => {
      const host = document.querySelector("#wb-timeline-host");
      if (!host) return null;
      const txt = (host.textContent || "").replace(/\s+/g, " ").trim();
      return {
        text: txt.slice(0, 400),
        len: txt.length,
        rows: host.querySelectorAll(".tl-item").length,
        hasInbox: /\binbox\b/.test(txt),
        hasOkEnum: /\bok\b/.test(txt),
        hasChinese: txt.indexOf("站内提醒") !== -1,
      };
    });
    if (!tl || tl.rows === 0) {
      C("C.1 工作台时间线有记录可供检查", false,
        tl ? `rows=${tl.rows}` : "host not found");
    } else {
      C("C.1 工作台时间线有记录可供检查", true, `rows=${tl.rows}`);
      C("C.2 时间线里不再出现原始枚举 inbox", !tl.hasInbox, tl.hasInbox ? "仍有 inbox" : "无");
      C("C.3 时间线里不再出现原始枚举 ok", !tl.hasOkEnum, tl.hasOkEnum ? "仍有 ok" : "无");
      C("C.4 时间线出现中文通道名「站内提醒」", tl.hasChinese, tl.text.slice(0, 150));
    }

    console.log("--- D. 提醒中心不再吐枚举 ---");
    // 打开提醒中心（顶栏铃铛 / NAV 里的入口）
    const opened = await page.evaluate(async () => {
      const btn = document.querySelector("[data-open-reminders],#btn-reminders,.topbar__icon-btn[title*='提醒']");
      if (btn) { btn.click(); return "clicked"; }
      return "no-button";
    });
    if (opened !== "clicked") {
      C("D.1 找到提醒中心入口", false, opened);
    } else {
      await sleep(900);
      const dlg = await page.evaluate(() => {
        /* 必须限定在 .dialog-body 内取时间线。
           直接 document.querySelector(".timeline") 会命中 DOM 里更靠前的
           工作台时间线 —— 那 D 组就成了 C 组的复制品，看起来全绿其实没测到
           提醒中心（假绿形态，本项目明令杜绝）。 */
        const box = document.querySelector(".dialog .dialog-body")
                 || document.querySelector(".dialog-body");
        const tl = box ? box.querySelector(".timeline") : null;
        if (!tl) return { missing: true, box: !!box };
        const txt = (tl.textContent || "").replace(/\s+/g, " ").trim();
        return {
          rows: tl.querySelectorAll(".tl-item").length,
          text: txt.slice(0, 400),
          hasInbox: /\binbox\b/.test(txt),
          hasOkEnum: /\bok\b/.test(txt),
          hasOverdue: /\boverdue\b/.test(txt),
          hasChinese: txt.indexOf("站内提醒") !== -1,
          // 逐行检查：标签里的类型是否与标题的 [前缀] 重复
          dup: Array.from(tl.querySelectorAll(".tl-item")).reduce((acc, el) => {
            const title = (el.querySelector(".tl-body > div") || {}).textContent || "";
            const tagEl = el.querySelector(".tag");
            const tag = tagEl ? tagEl.textContent : "";
            const m = title.match(/\[([^\]]+)\]/);
            if (m && tag.indexOf(m[1]) !== -1) acc.push(m[1]);
            return acc;
          }, []),
        };
      });
      if (!dlg || dlg.missing) {
        C("D.1 提醒中心渲染出时间线", false,
          dlg ? `dialog-body=${dlg.box} timeline=missing` : "evaluate null");
      } else {
        C("D.1 提醒中心渲染出时间线", dlg.rows > 0, `rows=${dlg.rows}`);
        C("D.2 提醒中心无 inbox 枚举", !dlg.hasInbox);
        C("D.3 提醒中心无 ok 枚举", !dlg.hasOkEnum);
        C("D.4 提醒中心无 overdue 枚举", !dlg.hasOverdue);
        C("D.5 提醒中心出现中文通道名", dlg.hasChinese, dlg.text.slice(0, 150));
        C("D.6 标签不重复标题已有的 [类型] 前缀（同一件事不说两遍）",
          dlg.dup.length === 0,
          dlg.dup.length ? `重复 ${dlg.dup.length} 行：${dlg.dup.slice(0, 4).join(",")}` : "无重复");
        await page.screenshot({ path: path.join(OUT, "03_reminders_dialog.png") });
      }
    }

    C("Z.1 全程无 JS 运行时错误", jsErrors.length === 0,
      jsErrors.slice(0, 3).join(" | "));

    await ctx.close();
  } finally {
    await browser.close();
  }

  failed = RESULTS.filter((r) => !r[1]).length;
  console.log("");
  console.log(`V15 专项：用例 ${RESULTS.length} | 通过 ${RESULTS.length - failed} | 失败 ${failed}`);
  console.log("结果: " + (failed === 0 ? "ALL PASS ✓" : "HAS FAILURES ✗"));
  console.log(`截图目录: ${OUT}`);
  process.exit(failed === 0 ? 0 : 1);
})().catch((e) => {
  console.error("V15 脚本自身异常:", e);
  process.exit(2);
});
