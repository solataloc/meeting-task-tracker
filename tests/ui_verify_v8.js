/* MTT V8 界面实测：真实 Chrome 渲染 + 交互链路 + 截图。
 *
 * 覆盖本轮修复的界面缺口：
 *   - 侧边栏新增 #asr-engine-tag：转写引擎/模型状态此前有 JS 无元素，从不显示
 *   - loadHealth 用 asr.ready 判断，模型不可用时录音入口应禁用并说明原因
 *   - 顺带回归历史故障点：设置弹窗（曾因 flagsHtml 未定义整块打不开）
 *
 * 用法：
 *   设 NODE_PATH 指向含 playwright-core 的目录后
 *   node tests/ui_verify_v8.js [截图输出目录]
 * 退出码：0=全过 1=有失败
 */
"use strict";

const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const BASE = process.env.UI_BASE || "http://127.0.0.1:8765";
const OUT = process.argv[2] || path.join(__dirname, "..", "output", "ui_v8");

const RESULTS = [];
function C(name, ok, detail = "") {
  RESULTS.push([name, !!ok, String(detail).slice(0, 200)]);
  console.log(`  [${ok ? "PASS" : "FAIL"}] ${name}${detail ? "  -- " + detail : ""}`);
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  const ctx = await browser.newContext({
    viewport: { width: 1440, height: 900 },
    deviceScaleFactor: 1,
  });
  const page = await ctx.newPage();

  const jsErrors = [];
  page.on("pageerror", (e) => jsErrors.push("pageerror: " + e.message));
  page.on("console", (m) => {
    if (m.type() === "error") jsErrors.push("console: " + m.text());
  });
  const failedReqs = [];
  page.on("requestfailed", (r) => failedReqs.push(`${r.url()} ${r.failure()?.errorText}`));
  page.on("response", (r) => {
    if (r.status() >= 400) failedReqs.push(`${r.status()} ${r.url()}`);
  });

  console.log("=".repeat(72));
  console.log(`MTT V8 界面实测  |  ${BASE}`);
  console.log("=".repeat(72));

  // ---- 1. 加载首页 ----
  await page.goto(BASE, { waitUntil: "networkidle", timeout: 30000 });
  await page.waitForTimeout(1200);

  C("1.1 页面标题正确", (await page.title()).length > 0, await page.title());
  C("1.2 无 JS 运行时错误", jsErrors.length === 0, jsErrors.join(" | "));
  C("1.3 无静态资源加载失败",
    failedReqs.length === 0, failedReqs.slice(0, 4).join(" | "));

  // ---- 2. 系统运行状态（V11：从侧栏 foot 迁到顶栏胶囊）----
  // 迁移理由：侧栏默认 56px 折叠、靠 hover 才展开，原来这四项等于默认视图
  // 里看不见。迁移后真正要守的不变量是「不点开也能看见正常/异常」。
  const pill = await page.$("#sys-btn");
  C("2.0 顶栏系统状态胶囊存在", !!pill);
  if (pill) {
    const pText = (await pill.textContent() || "").trim();
    C("2.1 胶囊默认可见（不再靠 hover 侧栏才显示）",
      await pill.isVisible(), `文本="${pText}"`);
    C("2.2 胶囊文案已汇总状态",
      /运行正常|模型降级|本地规则|转写不可用|服务未连接/.test(pText), pText);

    // 展开看细项
    await pill.click();
    await page.waitForTimeout(250);
    const popOpen = await page.evaluate(() => {
      const p = document.querySelector("#sys-pop");
      return !!p && !p.hidden;
    });
    C("2.3 点击胶囊展开细项浮层", popOpen);

    const tag = await page.$("#asr-engine-tag");
    C("2.4 转写引擎状态元素存在（此前模板缺失，从不显示）", !!tag);
    if (tag) {
      const txt = (await tag.textContent() || "").trim();
      const cls = await tag.getAttribute("class") || "";
      C("2.5 状态文本已渲染", txt.length > 0, `文本="${txt}"`);
      C("2.6 正常状态不是警示样式", !cls.includes("is-warn"),
        `class="${cls}" 文本="${txt}"`);
      C("2.7 文本含引擎名", /faster-whisper|未安装|异常/.test(txt), txt);
    }
    const modeTxt = (await page.textContent("#mode-tag") || "").trim();
    const dbTxt = (await page.textContent("#db-tag") || "").trim();
    C("2.8 抽取模式标签正常", /模型|规则|未连接/.test(modeTxt), modeTxt);
    C("2.9 任务计数标签正常", /任务\s*\d+/.test(dbTxt), dbTxt);

    await page.keyboard.press("Escape");
    await page.waitForTimeout(250);
    const popClosed = await page.evaluate(() => {
      const p = document.querySelector("#sys-pop");
      return !!p && p.hidden;
    });
    C("2.10 Esc 可收起细项浮层", popClosed);
  }
  // 反向断言：导航栏不再承载系统状态。若将来有人把它塞回侧栏，这条会拦住。
  C("2.11 侧栏不再承载系统状态（.sidebar-foot 已移除）",
    (await page.$(".sidebar-foot")) === null);

  // ---- 3. 录音入口可用性（模型就绪时不应禁用）----
  const audioSeg = await page.$('#input-seg .seg-item[data-mode="audio"]');
  C("3.1 录音入口存在", !!audioSeg);
  if (audioSeg) {
    const disabled = await audioSeg.evaluate(
      (el) => el.classList.contains("is-disabled"));
    const title = await audioSeg.getAttribute("title") || "";
    C("3.2 模型就绪时录音入口可用", !disabled,
      `is-disabled=${disabled} title="${title.slice(0, 60)}"`);
  }

  // ---- 4. 视图切换 ----
  for (const view of ["tasks", "meetings", "new", "workbench"]) {
    const btn = await page.$(`.nav-item[data-view="${view}"]`);
    if (!btn) { C(`4.x 视图按钮 ${view} 存在`, false); continue; }
    await btn.click();
    await page.waitForTimeout(500);
    const active = await page.$(`section.view.is-active[data-view="${view}"]`);
    C(`4.x 切换到「${view}」视图`, !!active);
  }

  // ---- 5. 设置弹窗（历史故障：flagsHtml 未定义导致整块打不开）----
  const setBtn = await page.$("#btn-settings");
  C("5.1 设置按钮存在", !!setBtn);
  if (setBtn) {
    const before = jsErrors.length;
    await setBtn.click();
    await page.waitForTimeout(800);
    // 弹窗是 #dialog-host 动态注入（Dialog 模块 innerHTML 挂载），
    // 不是原生 <dialog>，所以断言宿主节点里有实际内容。
    const hostHtml = await page.evaluate(() => {
      const h = document.querySelector("#dialog-host");
      return h ? h.innerHTML.trim().length : -1;
    });
    C("5.2 设置弹窗可打开（历史 bug 点）", hostHtml > 200,
      `#dialog-host 内容长度=${hostHtml}`);
    const hasFields = await page.evaluate(() => {
      const h = document.querySelector("#dialog-host");
      return !!(h && h.querySelector("input, select, button"));
    });
    C("5.2b 设置弹窗含可交互控件", hasFields, `hasFields=${hasFields}`);
    C("5.3 打开设置未产生 JS 错误", jsErrors.length === before,
      jsErrors.slice(before).join(" | "));
    await page.keyboard.press("Escape");
    await page.waitForTimeout(400);
  }

  // ---- 6. 截图（各视图留档）----
  await page.click('.nav-item[data-view="workbench"]').catch(() => {});
  await page.waitForTimeout(700);
  const shots = [];
  for (const [view, name] of [["workbench", "工作台"], ["tasks", "任务管理"],
                              ["meetings", "会议回顾"], ["new", "新建会议"]]) {
    const b = await page.$(`.nav-item[data-view="${view}"]`);
    if (!b) continue;
    await b.click();
    await page.waitForTimeout(600);
    const f = path.join(OUT, `v8-${view}.png`);
    await page.screenshot({ path: f, fullPage: false });
    shots.push(f);
    C(`6.x 截图 ${name}`, fs.existsSync(f) && fs.statSync(f).size > 8000,
      `${path.basename(f)} ${fs.existsSync(f) ? fs.statSync(f).size : 0}B`);
  }

  // 系统状态浮层特写（V11：截图目标由 .sidebar-foot 换成顶栏胶囊的展开面板）
  const pillShot = await page.$("#sys-btn");
  if (pillShot) {
    await pillShot.click();
    await page.waitForTimeout(250);
    const popEl = await page.$("#sys-pop");
    if (popEl) {
      const f = path.join(OUT, "v8-sys-pill.png");
      await popEl.screenshot({ path: f });
      C("6.y 系统状态浮层截图", fs.existsSync(f), path.basename(f));
    }
    await page.keyboard.press("Escape");
    await page.waitForTimeout(200);
  }

  // ---- 7. 移动端窄屏（同事手机扫码场景）----
  const mobile = await ctx.newPage();
  await mobile.setViewportSize({ width: 390, height: 844 });
  const mErr = [];
  mobile.on("pageerror", (e) => mErr.push(e.message));
  await mobile.goto(BASE, { waitUntil: "networkidle", timeout: 30000 });
  await mobile.waitForTimeout(1200);
  const mBody = await mobile.evaluate(() => document.body.scrollWidth);
  C("7.1 窄屏(390px)无横向溢出", mBody <= 400, `scrollWidth=${mBody}`);
  C("7.2 窄屏无 JS 错误", mErr.length === 0, mErr.join(" | "));
  const mShot = path.join(OUT, "v8-mobile.png");
  await mobile.screenshot({ path: mShot });
  C("7.3 窄屏截图", fs.existsSync(mShot), path.basename(mShot));

  await browser.close();

  const fails = RESULTS.filter(([, ok]) => !ok);
  console.log("\n" + "=".repeat(72));
  console.log(`用例 ${RESULTS.length} | 通过 ${RESULTS.length - fails.length} | 失败 ${fails.length}`);
  if (fails.length) {
    console.log("\n失败清单：");
    fails.forEach(([n, , d]) => console.log(`  ✗ ${n}  ${d}`));
  }
  console.log("结果:", fails.length ? "HAS FAILURES ✗" : "ALL PASS ✓");
  console.log(`截图目录: ${OUT}`);
  process.exit(fails.length ? 1 : 0);
})().catch((e) => {
  console.error("执行异常:", e && e.stack || e);
  process.exit(1);
});
