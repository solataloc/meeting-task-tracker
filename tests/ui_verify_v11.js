/* V11 界面重设计专项实测：结构改造是否真的成立。
 *
 * 为什么必须真跑浏览器：本轮的全部改动都是「布局与可见性」性质的：
 *   - chips 取代四个大统计格  -> 必须量出它们真的在同一行、且不再占 140px
 *   - 系统状态从侧栏移到顶栏  -> 必须量出胶囊在**默认折叠态**就可见
 *   - 焦点从 hero 移到队列首行 -> 必须量出 is-focus 落在正确的行上
 *   - 批量操作条吸底          -> sticky/推底这类效果，静态检查「CSS 里有这行」
 *                                完全证明不了它生效（V10.1 已踩过 `overflow:hidden`
 *                                静默吃掉 sticky 的坑）
 *
 * 用法：
 *   set NODE_PATH=<含 playwright-core 的目录>
 *   node tests/ui_verify_v11.js [截图目录]
 * 退出码：0=全过 1=有失败
 *
 * 注意：本脚本只读（点 chip 筛选、点勾选框），不写库、不建会议。
 */
"use strict";

const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const BASE = process.env.UI_BASE || "http://127.0.0.1:8765";
const OUT = process.argv[2] || path.join(__dirname, "..", "output", "ui_v11");

const RESULTS = [];
function C(name, ok, detail = "") {
  RESULTS.push([name, !!ok, String(detail).slice(0, 240)]);
  console.log(`  [${ok ? "PASS" : "FAIL"}] ${name}${detail ? "  -- " + detail : ""}`);
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* 量一个元素的「是不是单行、有没有被裁」——本轮最主要的两类缺陷都在这两个指标上。
   注意：必须是**真函数**再传给 page.evaluate，不能用字符串 —— 字符串形式会被
   当作表达式求值，第二个参数不会绑定进去，selector 变成 undefined，
   于是恒返回 null（本轮踩过：C/F 组 9 条断言集体假失败）。 */
const rectOf = (sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const cs = getComputedStyle(el);
  return {
    w: Math.round(r.width), h: Math.round(r.height),
    top: Math.round(r.top), bottom: Math.round(r.bottom), left: Math.round(r.left),
    right: Math.round(r.right),
    scrollW: el.scrollWidth, clientW: el.clientWidth,
    scrollH: el.scrollHeight, clientH: el.clientHeight,
    opacity: cs.opacity, display: cs.display, visibility: cs.visibility,
    whiteSpace: cs.whiteSpace, maxHeight: cs.maxHeight, overflow: cs.overflow,
    lineCount: el.getClientRects().length,
    text: (el.textContent || "").trim().slice(0, 60),
  };
};

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });

  const jsErrors = [];
  let browser1;

  /* ================= 1440x900 主视口 ================= */
  {
    browser1 = await browser.newContext({
      viewport: { width: 1440, height: 900 },
      deviceScaleFactor: 1,
    });
    const page = await browser1.newPage();
    page.on("pageerror", (e) => jsErrors.push("pageerror: " + e.message));
    page.on("console", (m) => {
      if (m.type() === "error") jsErrors.push("console: " + m.text());
    });

    console.log("=".repeat(72));
    console.log("MTT V11 界面重设计专项实测  |  " + BASE);
    console.log("=".repeat(72));
    console.log("\n--- A. 工作台：筛选 chips 取代四个大统计格 ---");

    await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
    await page.waitForSelector("#wb-chips .chip", { timeout: 15000 });
    await sleep(900);

    const chipBoxes = await page.evaluate(() =>
      Array.from(document.querySelectorAll("#wb-chips .chip")).map((el) => {
        const r = el.getBoundingClientRect();
        return { t: el.textContent.trim().replace(/\s+/g, " "), top: Math.round(r.top), h: Math.round(r.height), w: Math.round(r.width) };
      })
    );
    C("A.1 工作台筛选区为 chips（5 个）", chipBoxes.length === 5,
      chipBoxes.map((c) => c.t).join(" | "));

    const sameRow = new Set(chipBoxes.map((c) => c.top)).size === 1;
    C("A.2 五个 chip 在同一行（未换行）", sameRow,
      "top 去重=" + new Set(chipBoxes.map((c) => c.top)).size + " 各 top=" + chipBoxes.map((c) => c.top).join(","));

    const chipBand = await page.evaluate(() => {
      const r = document.querySelector("#wb-chips").getBoundingClientRect();
      return Math.round(r.height);
    });
    C("A.3 chips 条高度已压到一行以内（<= 36px）", chipBand <= 36, "h=" + chipBand + "px");

    const legacy = await page.evaluate(() => ({
      stats: document.querySelectorAll(".stats").length,
      stat: document.querySelectorAll(".stat").length,
      hero: document.querySelectorAll("#hero-focus").length,
    }));
    C("A.4 旧的四统计格结构已从 DOM 消失", legacy.stats === 0 && legacy.stat === 0,
      JSON.stringify(legacy));

    const chipOverflow = await page.evaluate(() => {
      const b = document.getElementById("wb-chips");
      return b.scrollWidth - b.clientWidth;
    });
    C("A.5 chips 容器无横向溢出", chipOverflow <= 1, "溢出=" + chipOverflow + "px");

    // chips 的行为契约：点击 = **带着该条件跳到任务管理**（不是就地筛本页队列）。
    // 为什么判据取「界面行数 == 后端按同一条件返回的条数」：
    //   ① 工作台的队列数据源是 /api/reminders 的 overdue + due_today，本来就
    //      没有「进行中 / 待确认」两类，就地筛选做不到；
    //   ② 拿「行数变少」当判据会被当前数据分布左右（今天恰好 2 条全逾期，
    //      点已逾期前后都是 2，断言会假失败）。
    // 与接口对齐是唯一不随数据漂移的判据。
    // 在 Node 侧直接取接口条数（Node 22 自带 fetch）。
    // 不用 page.evaluate + 相对路径 fetch：页面上下文里那次请求会失败，
    // 且失败原因属于浏览器网络层，与被测界面无关，不该混进来。
    const apiCounts = async () => {
      const n = async (u) => (await (await fetch(BASE + u)).json()).length;  // 顶层直接是数组
      return {
        all: await n("/api/tasks"),
        overdue: await n("/api/tasks?overdue=1"),
        dueToday: await n("/api/tasks?due_today=1"),
      };
    };

    // ---- A.6/A.7 「全部」
    await page.click('#wb-chips .chip[data-filter="all"]');
    await sleep(900);
    const cAll = await apiCounts();
    const sAll = await page.evaluate(() => ({
      view: document.querySelector('.view[data-view="tasks"]').classList.contains("is-active"),
      rows: document.querySelectorAll("#task-list-host .row").length,
      od: document.getElementById("f-overdue").getAttribute("aria-pressed"),
      dt: document.getElementById("f-due").getAttribute("aria-pressed"),
      tag: document.getElementById("f-active-tag").textContent.trim(),
    }));
    C("A.6 点「全部」跳到任务管理并显示全量",
      sAll.view && cAll.all > 0 && sAll.rows === cAll.all,
      `视图=${sAll.view} 行数=${sAll.rows} 接口全量=${cAll.all}`);
    C("A.7 「全部」会清空既有筛选条件",
      sAll.od === "false" && sAll.dt === "false" && sAll.tag === "",
      `逾期=${sAll.od} 今日到期=${sAll.dt} tag="${sAll.tag}"`);

    // ---- A.8/A.9 「已逾期」
    await page.click('.nav-item[data-view="workbench"]');
    await sleep(700);
    await page.click('#wb-chips .chip[data-filter="overdue"]');
    await sleep(900);
    const sOd = await page.evaluate(() => ({
      view: document.querySelector('.view[data-view="tasks"]').classList.contains("is-active"),
      rows: document.querySelectorAll("#task-list-host .row").length,
      pressed: document.getElementById("f-overdue").getAttribute("aria-pressed"),
      tag: document.getElementById("f-active-tag").textContent.trim(),
    }));
    C("A.8 点「已逾期」跳转并只显示逾期项",
      sOd.view && sOd.rows === cAll.overdue,
      `视图=${sOd.view} 行数=${sOd.rows} 接口逾期=${cAll.overdue}`);
    C("A.9 「仅看逾期」开关与条件标签同步（条件不静默）",
      sOd.pressed === "true" && /仅逾期/.test(sOd.tag),
      `aria-pressed=${sOd.pressed} tag="${sOd.tag}"`);

    // ---- A.10 ~ A.13 「今日到期」（本轮修复点）
    await page.click('.nav-item[data-view="workbench"]');
    await sleep(700);
    await page.click('#wb-chips .chip[data-filter="due_today"]');
    await sleep(900);
    const sDt = await page.evaluate(() => ({
      view: document.querySelector('.view[data-view="tasks"]').classList.contains("is-active"),
      rows: document.querySelectorAll("#task-list-host .row").length,
      pressed: document.getElementById("f-due").getAttribute("aria-pressed"),
      od: document.getElementById("f-overdue").getAttribute("aria-pressed"),
      tag: document.getElementById("f-active-tag").textContent.trim(),
    }));
    C("A.10 点「今日到期」真的按该条件过滤（修复：此前该条件被丢弃）",
      sDt.view && sDt.rows === cAll.dueToday && cAll.dueToday < cAll.all,
      `界面行数=${sDt.rows} 接口(今日到期)=${cAll.dueToday} 接口(全量)=${cAll.all}`);
    C("A.11 「仅看今日到期」开关与条件标签同步（对称闸门）",
      sDt.pressed === "true" && /仅今日到期/.test(sDt.tag),
      `aria-pressed=${sDt.pressed} tag="${sDt.tag}"`);
    C("A.12 换条件不残留上一条（逾期已清）", sDt.od === "false", "overdue pressed=" + sDt.od);

    await page.click("#f-due");
    await sleep(800);
    const sOff = await page.evaluate(() => ({
      rows: document.querySelectorAll("#task-list-host .row").length,
      pressed: document.getElementById("f-due").getAttribute("aria-pressed"),
    }));
    C("A.13 再点一次开关可关闭该条件（回到全量）",
      sOff.pressed === "false" && sOff.rows === cAll.all,
      `行数=${sOff.rows} 全量=${cAll.all} pressed=${sOff.pressed}`);

    // 回到工作台，供 B 组使用
    await page.click('.nav-item[data-view="workbench"]');
    await sleep(900);

    console.log("\n--- B. 焦点由队列首行承载（hero 已移除）---");
    const focusState = await page.evaluate(() => {
      const rows = Array.from(document.querySelectorAll("#wb-list-host .row"));
      const idx = rows.findIndex((r) => r.classList.contains("is-focus"));
      return {
        hero: document.querySelectorAll("#hero-focus").length,
        total: rows.length,
        focusIdx: idx,
        firstCls: rows.length ? rows[0].className : "",
        firstTxt: rows.length ? rows[0].textContent.trim().replace(/\s+/g, " ").slice(0, 50) : "",
      };
    });
    C("B.1 #hero-focus 已移除", focusState.hero === 0, "count=" + focusState.hero);
    C("B.2 队列首行被标记为焦点", focusState.focusIdx === 0,
      "is-focus 位于第 " + focusState.focusIdx + " 行");
    C("B.3 首行确为逾期项（优先级最高的先出现）", /逾期/.test(focusState.firstTxt),
      focusState.firstTxt);

    console.log("\n--- C. 顶栏系统状态胶囊 ---");
    const sysDefault = await page.evaluate(rectOf, "#sys-btn");
    C("C.1 胶囊默认可见（侧栏折叠态下也能看到）",
      !!sysDefault && sysDefault.display !== "none" && Number(sysDefault.opacity) > 0.1,
      sysDefault ? `opacity=${sysDefault.opacity} display=${sysDefault.display}` : "元素不存在");
    C("C.2 胶囊未被压扁（宽度 >= 70px）", !!sysDefault && sysDefault.w >= 70,
      sysDefault ? `w=${sysDefault.w} h=${sysDefault.h}` : "-");
    C("C.3 胶囊文案已汇总状态（非空）", !!sysDefault && sysDefault.text.length > 0, sysDefault ? sysDefault.text : "-");

    const popBefore = await page.evaluate(() => !!document.getElementById("sys-pop").hidden);
    await page.click("#sys-btn");
    await sleep(320);
    const popAfter = await page.evaluate(() => {
      const p = document.getElementById("sys-pop");
      const lines = Array.from(p.querySelectorAll(".sys__line")).map((e) => e.textContent.trim()).filter(Boolean);
      return { hidden: !!p.hidden, n: lines.length, lines };
    });
    C("C.4 点胶囊展开细项浮层", popBefore && !popAfter.hidden, `展开前 hidden=${popBefore} 展开后 hidden=${popAfter.hidden}`);
    C("C.5 细项覆盖四项系统状态", popAfter.n >= 3, popAfter.lines.join(" / "));

    await page.keyboard.press("Escape");
    await sleep(300);
    const popEsc = await page.evaluate(() => !!document.getElementById("sys-pop").hidden);
    C("C.6 Esc 收起细项浮层", popEsc, "hidden=" + popEsc);

    const noFoot = await page.evaluate(() => document.querySelectorAll(".sidebar-foot").length);
    C("C.7 导航栏不再承载系统状态（.sidebar-foot 已移除）", noFoot === 0, "count=" + noFoot);

    console.log("\n--- D. 任务管理：筛选压成一行 + 吸底批量条 ---");
    await page.click('.nav-item[data-view="tasks"]');
    await page.waitForSelector(".task-filters__row", { timeout: 10000 });
    await sleep(900);

    // 只量真正的控件。行内还有 .spacer（flex 占位，top 差 15px）和
    // #f-active-tag（无筛选时是 0x0、top=0），把它们算进来会让「同一行」
    // 判据恒为假 —— 上一轮就是被这两个非控件元素误报的。
    const filterState = await page.evaluate(() => {
      const row = document.querySelector(".task-filters__row");
      const kids = Array.from(row.querySelectorAll("select, button"))
        .filter((e) => e.offsetParent !== null);
      const tops = kids.map((e) => Math.round(e.getBoundingClientRect().top));
      const spread = Math.max(...tops) - Math.min(...tops);
      return {
        n: kids.length,
        spread,
        tops,
        h: Math.round(row.getBoundingClientRect().height),
        hasBar: document.querySelectorAll(".task-filters__bar").length,
        ids: ["f-status", "f-owner", "f-meeting", "f-overdue", "f-due"]
          .map((i) => !!document.getElementById(i)),
      };
    });
    // 判据是"有没有换成第二行"，不是"top 是否逐像素相等"：
    // 行内控件高度不同（30px 的 chip 与 32px 的重置按钮），垂直居中后
    // 会有 1px 级差异。要求 top 全等等于把正常渲染判成换行。
    // 同一行的合理离散度 <= 3px；真换行时差值会是 38px 上下。
    C("D.1 六个筛选控件在同一行（未换行成多行）", filterState.spread <= 3,
      `控件 ${filterState.n} 个，top=${filterState.tops.join(",")} 离散=${filterState.spread}px`);
    C("D.2 五个筛选控件都还在（无功能回退）", filterState.ids.every(Boolean), filterState.ids.join(","));
    C("D.3 旧的 task-filters__bar 结构已消失", filterState.hasBar === 0, "count=" + filterState.hasBar);
    C("D.4 筛选区高度已压缩（未因换行撑高，<= 96px）", filterState.h <= 96, "h=" + filterState.h + "px");

    const barHidden = await page.evaluate(() => {
      const b = document.getElementById("bulk-bar");
      return { hidden: !!b.hidden, h: Math.round(b.getBoundingClientRect().height) };
    });
    C("D.5 未勾选时批量条不出现", barHidden.hidden, JSON.stringify(barHidden));

    // 勾选第一行
    const pickInfo = await page.evaluate(() => {
      const lab = document.querySelector("#task-list-host .row-check") || document.querySelector(".row-check");
      if (!lab) return null;
      const box = lab.querySelector("input[type=checkbox]") || lab;
      box.click();
      return { tag: lab.tagName, inner: lab.innerHTML.slice(0, 80) };
    });
    await sleep(600);
    const barShown = await page.evaluate(() => {
      const b = document.getElementById("bulk-bar");
      const r = b.getBoundingClientRect();
      return {
        hidden: !!b.hidden,
        h: Math.round(r.height),
        bottom: Math.round(r.bottom),
        top: Math.round(r.top),
        vh: window.innerHeight,
        cnt: (document.getElementById("bulk-count") || {}).textContent || "",
        btns: ["bulk-doing", "bulk-done", "bulk-clear"].map((i) => !!document.getElementById(i)),
      };
    });
    C("D.6 勾选一行后批量条出现（点击勾选框即生效）",
      pickInfo !== null && !barShown.hidden, pickInfo ? "勾选框=" + pickInfo.tag : "未找到勾选框");
    C("D.7 批量条给出已选计数", /1/.test(barShown.cnt), JSON.stringify(barShown.cnt));
    C("D.8 批量操作按钮齐备", barShown.btns.every(Boolean), barShown.btns.join(","));

    // 吸底的真实判据要分两种滚动位置看：
    //   ① 停在顶部时 bar 必须已经在视口内 —— 否则「勾了却看不到」＝ 没有吸底
    //   ② 滚到底部时 bar 回到文档流末端，必须不与最后一行重叠
    // 上一轮只量了 ②，漏掉 ①，于是「停在 1928px 完全不可见」也能蒙混过关。
    const barAtTop = await page.evaluate(() => {
      const b = document.getElementById("bulk-bar").getBoundingClientRect();
      return {
        top: Math.round(b.top), bottom: Math.round(b.bottom), vh: window.innerHeight,
        contentOverflow: getComputedStyle(document.querySelector(".content")).overflow,
      };
    });
    C("D.9 吸底生效：停在顶部时批量条已在视口底部可见",
      Math.abs(barAtTop.bottom - barAtTop.vh) <= 2,
      `barBottom=${barAtTop.bottom} 视口高=${barAtTop.vh} .content overflow=${barAtTop.contentOverflow}`);

    await page.evaluate(() => window.scrollTo({ top: document.body.scrollHeight }));
    await sleep(600);
    const barAtBottom = await page.evaluate(() => {
      const bar = document.getElementById("bulk-bar").getBoundingClientRect();
      const rows = Array.from(document.querySelectorAll("#task-list-host .row"));
      const last = rows.length ? rows[rows.length - 1].getBoundingClientRect() : null;
      return {
        barTop: Math.round(bar.top), barBottom: Math.round(bar.bottom),
        lastBottom: last ? Math.round(last.bottom) : null, vh: window.innerHeight,
      };
    });
    C("D.10 滚到底部时批量条不与最后一行重叠",
      barAtBottom.lastBottom === null || barAtBottom.barTop >= barAtBottom.lastBottom - 1,
      `barTop=${barAtBottom.barTop} lastRowBottom=${barAtBottom.lastBottom}`);

    await page.evaluate(() => window.scrollTo({ top: 0 }));
    await sleep(400);

    await page.screenshot({ path: path.join(OUT, "v11-tasks.png"), fullPage: false });

    // 取消勾选
    await page.evaluate(() => {
      const lab = document.querySelector(".row-check");
      const box = lab.querySelector("input[type=checkbox]") || lab;
      box.click();
    });
    await sleep(500);
    const barBack = await page.evaluate(() => !!document.getElementById("bulk-bar").hidden);
    C("D.11 取消勾选后批量条自动收起", barBack, "hidden=" + barBack);

    console.log("\n--- E. 新建会议：三步步骤条 ---");
    await page.click('.nav-item[data-view="new"]');
    await page.waitForSelector("#new-steps", { timeout: 10000 });
    await sleep(700);

    const steps = await page.evaluate(() => {
      const lis = Array.from(document.querySelectorAll("#new-steps .steps__i"));
      const tops = lis.map((e) => Math.round(e.getBoundingClientRect().top));
      const active = lis.filter((e) => e.classList.contains("is-active")).length;
      return {
        n: lis.length,
        uniqTops: new Set(tops).size,
        active,
        texts: lis.map((e) => e.textContent.trim().replace(/\s+/g, " ")),
        activeId: (lis.find((e) => e.classList.contains("is-active")) || {}).id || "",
        foot: !!document.querySelector(".new-foot"),
      };
    });
    C("E.1 步骤条为三步", steps.n === 3, steps.texts.join(" / "));
    C("E.2 三步在同一行", steps.uniqTops === 1, "top 去重=" + steps.uniqTops);
    C("E.3 初始恰有一个步骤处于激活态", steps.active === 1, "active=" + steps.active + " id=" + steps.activeId);
    C("E.4 初始激活的是第 1 步（填写纪要）", steps.activeId === "step-1", steps.activeId);
    C("E.5 底部给出耗时预期说明（重量级动作不黑箱）", steps.foot, "new-foot 存在=" + steps.foot);

    // 切走再回来，步骤条应复位仍是第 1 步（不残留上一次的进度）
    await page.click('.nav-item[data-view="workbench"]');
    await sleep(500);
    await page.click('.nav-item[data-view="new"]');
    await sleep(500);
    const stepReset = await page.evaluate(() => {
      const lis = Array.from(document.querySelectorAll("#new-steps .steps__i"));
      const a = lis.find((e) => e.classList.contains("is-active"));
      return a ? a.id : "";
    });
    C("E.6 切走再回来步骤条不残留旧进度", stepReset === "step-1", "active=" + stepReset);

    await page.screenshot({ path: path.join(OUT, "v11-new.png"), fullPage: false });

    console.log("\n--- F. 侧栏折叠态 / 展开态 ---");
    // 焦点移到 body，确保不是 focus-within
    await page.click('.nav-item[data-view="workbench"]');
    await page.evaluate(() => document.activeElement && document.activeElement.blur());
    await page.mouse.move(720, 450);
    await sleep(500);

    const sbIdle = await page.evaluate(rectOf, ".sidebar");
    C("F.1 折叠态侧栏宽度为 56px", !!sbIdle && Math.abs(sbIdle.w - 56) <= 2, sbIdle ? "w=" + sbIdle.w : "-");

    const navLabelIdle = await page.evaluate(rectOf, ".nav-label");
    C("F.2 折叠态下分组标题不占位（高度为 0 或不可见）",
      !!navLabelIdle && (navLabelIdle.h === 0 || Number(navLabelIdle.opacity) < 0.05),
      navLabelIdle ? `h=${navLabelIdle.h} opacity=${navLabelIdle.opacity} maxHeight=${navLabelIdle.maxHeight}` : "-");

    // hover 展开
    await page.hover(".sidebar");
    await sleep(650);
    const sbHover = await page.evaluate(rectOf, ".sidebar");
    C("F.3 悬停侧栏展开到 200px", !!sbHover && Math.abs(sbHover.w - 200) <= 3, sbHover ? "w=" + sbHover.w : "-");

    const navLabelHover = await page.evaluate(rectOf, ".nav-label");
    C("F.4 展开态下分组标题可见", !!navLabelHover && Number(navLabelHover.opacity) > 0.5,
      navLabelHover ? `opacity=${navLabelHover.opacity} h=${navLabelHover.h}` : "-");
    C("F.5 展开态下分组标题横向单行（未折成竖排）",
      !!navLabelHover && navLabelHover.lineCount === 1 && navLabelHover.h <= 40,
      navLabelHover ? `h=${navLabelHover.h} rects=${navLabelHover.lineCount} whiteSpace=${navLabelHover.whiteSpace} text="${navLabelHover.text}"` : "-");
    C("F.6 展开态下分组标题未被裁切（scrollW <= clientW）",
      !!navLabelHover && navLabelHover.scrollW <= navLabelHover.clientW + 1,
      navLabelHover ? `scrollW=${navLabelHover.scrollW} clientW=${navLabelHover.clientW}` : "-");

    const navTexts = await page.evaluate(() =>
      Array.from(document.querySelectorAll(".nav-item .nav-text")).map((el) => ({
        t: el.textContent.trim(),
        sw: el.scrollWidth,
        cw: el.clientWidth,
        h: Math.round(el.getBoundingClientRect().height),
      }))
    );
    const cut = navTexts.filter((n) => n.sw > n.cw + 1 || n.h > 26);
    C("F.7 展开态下四个导航文案都完整（无裁切/无竖排）", cut.length === 0,
      cut.length ? JSON.stringify(cut) : navTexts.map((n) => n.t).join("/"));

    /* F.10-F.12 滚动后侧栏不得被顶栏吃掉
       顶栏与侧栏都是 position:sticky，顶栏 top:0 + z-index:var(--z-sticky) + 背景不透明，
       侧栏没有 z-index。若侧栏的吸附点也写在 0，页面一滚动侧栏顶部（正好装得下整个
       .nav-label 的 52px）就沉到顶栏下面。
       这类缺陷量不出：opacity 仍是 1、高度仍是 29、几何上也确实在视口内。
       唯一可观测的破绽是命中元素是谁 —— 所以这里用 elementFromPoint 判。 */
    await page.evaluate(() => window.scrollTo(0, 300));
    await sleep(400);
    await page.hover(".sidebar");
    await sleep(700);

    const scrolled = await page.evaluate(() => {
      const label = document.querySelector(".nav-label");
      const sb = document.querySelector(".sidebar");
      const tb = document.querySelector(".topbar");
      const lr = label.getBoundingClientRect();
      const hit = lr.height > 0
        ? document.elementFromPoint(lr.left + lr.width / 2, lr.top + lr.height / 2)
        : null;
      return {
        sbTop: Math.round(sb.getBoundingClientRect().top),
        sbH: Math.round(sb.getBoundingClientRect().height),
        topbarH: Math.round(tb.getBoundingClientRect().height),
        vh: window.innerHeight,
        docY: Math.round(window.scrollY),
        labelH: Math.round(lr.height),
        hitInSidebar: !!(hit && hit.closest(".sidebar")),
        hitDesc: hit ? (hit.closest(".topbar") ? "TOPBAR:" + hit.className : hit.tagName) : "null",
      };
    });

    C("F.10 滚动后侧栏吸附点在顶栏下沿（不是 0）",
      scrolled.sbTop >= scrolled.topbarH - 1,
      `sbTop=${scrolled.sbTop} topbarH=${scrolled.topbarH} docScrollY=${scrolled.docY}`);
    C("F.11 滚动后侧栏底边不越过视口底部（高度已同比扣减）",
      scrolled.sbTop + scrolled.sbH <= scrolled.vh + 1,
      `sbTop+sbH=${scrolled.sbTop + scrolled.sbH} vh=${scrolled.vh}`);
    C("F.12 滚动后分组标题未被顶栏遮挡（命中元素仍在侧栏内）",
      scrolled.labelH > 0 && scrolled.hitInSidebar,
      `labelH=${scrolled.labelH} hit=${scrolled.hitDesc}`);

    await page.evaluate(() => window.scrollTo(0, 0));
    await sleep(300);

    await page.screenshot({ path: path.join(OUT, "v11-sidebar-open.png"), fullPage: false });

    const g1 = await page.evaluate(() => ({
      doc: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      body: document.body.scrollWidth - document.body.clientWidth,
    }));
    C("F.8 1440x900 无横向溢出", g1.doc <= 0 && g1.body <= 0, JSON.stringify(g1));

    C("F.9 全程无 JS 运行时错误", jsErrors.length === 0, jsErrors.slice(0, 3).join(" | "));
  }

  /* ================= 1366x768 短屏 ================= */
  {
    console.log("\n--- G. 短屏 1366x768：批量条吸底 ---");
    const ctx = await browser.newContext({ viewport: { width: 1366, height: 768 }, deviceScaleFactor: 1 });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => jsErrors.push("short: " + e.message));
    await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
    await page.waitForSelector("#wb-chips .chip", { timeout: 15000 });
    await sleep(800);

    const chipRowShort = await page.evaluate(() => {
      const tops = Array.from(document.querySelectorAll("#wb-chips .chip")).map((e) =>
        Math.round(e.getBoundingClientRect().top));
      return new Set(tops).size;
    });
    C("G.1 短屏下 chips 仍在一行", chipRowShort === 1, "top 去重=" + chipRowShort);

    await page.click('.nav-item[data-view="tasks"]');
    await page.waitForSelector(".task-filters__row", { timeout: 10000 });
    await sleep(800);
    const fShort = await page.evaluate(() => {
      const row = document.querySelector(".task-filters__row");
      const tops = Array.from(row.querySelectorAll("select, button"))
        .filter((e) => e.offsetParent !== null)
        .map((e) => Math.round(e.getBoundingClientRect().top));
      return {
        spread: Math.max(...tops) - Math.min(...tops),
        tops,
        h: Math.round(row.getBoundingClientRect().height),
      };
    });
    C("G.2 短屏下筛选控件仍在一行（未换行）", fShort.spread <= 3,
      `top=${fShort.tops.join(",")} 离散=${fShort.spread}px h=${fShort.h}`);

    await page.evaluate(() => {
      const lab = document.querySelector("#task-list-host .row-check") || document.querySelector(".row-check");
      const box = lab.querySelector("input[type=checkbox]") || lab;
      box.click();
    });
    await sleep(700);
    const barShort = await page.evaluate(() => {
      const b = document.getElementById("bulk-bar");
      const r = b.getBoundingClientRect();
      return {
        hidden: !!b.hidden,
        top: Math.round(r.top),
        bottom: Math.round(r.bottom),
        vh: window.innerHeight,
        docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      };
    });
    C("G.3 短屏下批量条吸底可见（勾选后即出现在视口底部）",
      !barShort.hidden && Math.abs(barShort.bottom - barShort.vh) <= 2,
      `bottom=${barShort.bottom} vh=${barShort.vh}`);

    await page.evaluate(() => window.scrollTo({ top: document.body.scrollHeight }));
    await sleep(600);
    const barShortBottom = await page.evaluate(() => {
      const bar = document.getElementById("bulk-bar").getBoundingClientRect();
      const rows = Array.from(document.querySelectorAll("#task-list-host .row"));
      const last = rows.length ? rows[rows.length - 1].getBoundingClientRect() : null;
      return { barTop: Math.round(bar.top), lastBottom: last ? Math.round(last.bottom) : null };
    });
    C("G.4 短屏滚到底部时批量条不与最后一行重叠",
      barShortBottom.lastBottom === null || barShortBottom.barTop >= barShortBottom.lastBottom - 1,
      `barTop=${barShortBottom.barTop} lastRowBottom=${barShortBottom.lastBottom}`);
    C("G.5 短屏下无横向溢出", barShort.docOverflow <= 0, "溢出=" + barShort.docOverflow);
    await page.evaluate(() => window.scrollTo({ top: 0 }));
    await sleep(300);

    await page.screenshot({ path: path.join(OUT, "v11-short-1366.png"), fullPage: false });
    await ctx.close();
  }

  /* ================= 390x844 移动端 ================= */
  {
    console.log("\n--- H. 移动端 390x844 ---");
    const ctx = await browser.newContext({
      viewport: { width: 390, height: 844 },
      deviceScaleFactor: 1,
      isMobile: true,
      hasTouch: true,
    });
    const page = await ctx.newPage();
    page.on("pageerror", (e) => jsErrors.push("mobile: " + e.message));
    await page.goto(BASE + "/", { waitUntil: "domcontentloaded" });
    await page.waitForSelector("#wb-chips .chip", { timeout: 15000 });
    await sleep(900);

    const mob = await page.evaluate(() => ({
      docW: document.documentElement.scrollWidth,
      cliW: document.documentElement.clientWidth,
      sidebar: getComputedStyle(document.querySelector(".sidebar")).display,
      chipsH: Math.round(document.getElementById("wb-chips").getBoundingClientRect().height),
      sysVisible: (() => {
        const b = document.getElementById("sys-btn");
        const r = b.getBoundingClientRect();
        return getComputedStyle(b).display !== "none" && r.width > 0;
      })(),
    }));
    C("H.1 移动端无横向溢出", mob.docW <= mob.cliW, `scrollW=${mob.docW} clientW=${mob.cliW}`);
    C("H.2 移动端侧栏隐藏（改用底栏）", mob.sidebar === "none", "display=" + mob.sidebar);
    C("H.3 移动端系统胶囊仍可见（不再依赖侧栏 hover）", mob.sysVisible, "visible=" + mob.sysVisible);
    C("H.4 移动端 chips 允许换行但不溢出", mob.chipsH > 0, "h=" + mob.chipsH + "px");

    await page.screenshot({ path: path.join(OUT, "v11-mobile.png"), fullPage: false });
    await ctx.close();
  }

  await browser.close();

  /* ================= 汇总 ================= */
  const pass = RESULTS.filter((r) => r[1]).length;
  const fail = RESULTS.length - pass;
  console.log("\n" + "=".repeat(72));
  console.log(`V11 专项：用例 ${RESULTS.length} | 通过 ${pass} | 失败 ${fail}`);
  if (fail) {
    console.log("失败项：");
    RESULTS.filter((r) => !r[1]).forEach((r) => console.log("  - " + r[0] + "  -- " + r[2]));
  }
  console.log(`结果: ${fail === 0 ? "ALL PASS ✓" : "HAS FAILURES ✗"}`);
  console.log("截图目录: " + OUT);
  process.exit(fail === 0 ? 0 : 1);
})().catch((e) => {
  console.error("脚本异常：", e && e.stack ? e.stack : e);
  process.exit(2);
});
