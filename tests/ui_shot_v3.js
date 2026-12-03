/* MTT V3 UI 走查：四档断点截图 + JS 错误探针 + 关键交互冒烟。
 *
 * 用法：
 *   NODE_PATH=<workspace>/node_modules node tests/ui_shot_v3.js [outDir]
 * 产物：outDir 下 1280/768/375/320 四档截图；控制台汇总 JS 错误与走查结果。
 * 退出码：0 = 无 JS 错误且走查项全过。
 */
"use strict";
const path = require("path");
const fs = require("fs");
const { chromium } = require("playwright-core");

const BASE = "http://127.0.0.1:8765/";
const OUT = process.argv[2] || path.join(__dirname, "..", "..", "output", "20260904-mtt-v3");
const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";

const VIEWPORTS = [
  { name: "1280", width: 1280, height: 900 },
  { name: "768", width: 768, height: 900 },
  { name: "375", width: 375, height: 812 },
  { name: "320", width: 320, height: 720 },
];

const errors = [];
const checks = [];
function check(name, cond, extra) {
  checks.push({ name, ok: !!cond, extra: extra || "" });
  console.log((cond ? "  PASS  " : "  FAIL  ") + name + (extra ? "  " + extra : ""));
}

async function newPage(browser, vp) {
  const ctx = await browser.newContext({
    viewport: { width: vp.width, height: vp.height },
    deviceScaleFactor: 1,
  });
  const page = await ctx.newPage();
  page.on("console", (m) => {
    if (m.type() === "error") errors.push(`[${vp.name}] console: ${m.text()}`);
  });
  page.on("response", (r) => {
    if (r.status() >= 400) errors.push(`[${vp.name}] HTTP ${r.status()}: ${r.url()}`);
  });
  page.on("pageerror", (e) => errors.push(`[${vp.name}] pageerror: ${e.message}`));
  page.on("requestfailed", (r) => {
    const u = r.url();
    if (!u.includes("favicon")) errors.push(`[${vp.name}] reqfail: ${u}`);
  });
  return { ctx, page };
}

async function shot(page, name) {
  await page.screenshot({ path: path.join(OUT, name + ".png"), fullPage: false });
}


async function nav(page, view) {
  // 窄屏侧栏隐藏、宽屏底部标签栏隐藏：挑当前可见的那个点
  const a = page.locator(`.nav-item[data-view="${view}"]`);
  if (await a.isVisible().catch(() => false)) return a.click();
  return page.locator(`.tab-item[data-view="${view}"]`).click();
}


async function nav(page, view) {
  // 窄屏侧栏隐藏、宽屏底部标签栏隐藏：挑当前可见的那个点
  const a = page.locator(`.nav-item[data-view="${view}"]`);
  if (await a.isVisible().catch(() => false)) return a.click();
  return page.locator(`.tab-item[data-view="${view}"]`).click();
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });

  for (const vp of VIEWPORTS) {
    const { ctx, page } = await newPage(browser, vp);
    await page.goto(BASE, { waitUntil: "networkidle" });
    await page.waitForTimeout(600);

    // --- 工作台 ---
    const statNum = await page.locator("#st-overdue").textContent();
    check(`${vp.name} 工作台统计卡已渲染`, statNum && statNum.trim() !== "–",
      `已逾期=${statNum}`);

    const hasScrollX = await page.evaluate(
      () => document.documentElement.scrollWidth > window.innerWidth + 1);
    check(`${vp.name} 无横向滚动`, !hasScrollX);
    await shot(page, `${vp.name}-1-workbench`);

    // --- 任务管理 ---
    await nav(page, "tasks");
    await page.waitForTimeout(500);
    const rowCount = await page.locator("#task-list-host .row").count();
    check(`${vp.name} 任务列表有数据`, rowCount > 0, `${rowCount} 行`);
    await shot(page, `${vp.name}-2-tasks`);

    // --- 新建会议 ---
    await nav(page, "new");
    await page.waitForTimeout(400);
    await shot(page, `${vp.name}-3-new`);

    // --- 会议回顾 ---
    await nav(page, "meetings");
    await page.waitForTimeout(500);
    const mCount = await page.locator("#meeting-list-host .row").count();
    check(`${vp.name} 会议列表有数据`, mCount > 0, `${mCount} 场`);
    await shot(page, `${vp.name}-4-meetings`);

    await ctx.close();
  }

  // --- 交互走查（1280 档）---
  const { ctx, page } = await newPage(browser, VIEWPORTS[0]);
  await page.goto(BASE, { waitUntil: "networkidle" });
  await page.waitForTimeout(500);

  // 示例纪要 -> 抽取 -> 确认面板
  await nav(page, "new");
  await page.click("#btn-sample");
  // 每次走查用独立主题，避免撞上「重复导入拦截」而误判为抽取失败
  await page.fill("#new-topic", "UI 走查会议 " + Date.now());
  await page.waitForTimeout(200);
  await page.click("#btn-extract");
  await page.waitForSelector("#cp-host .cp-task", { timeout: 20000 });
  const cpCount = await page.locator("#cp-host .cp-task").count();
  check("抽取后确认面板出现任务行", cpCount > 0, `${cpCount} 条`);
  await shot(page, "1280-5-confirm-panel");

  // 删除本条：应立即消失且计数刷新（F2）
  const before = await page.locator("#cp-task-count").textContent();
  await page.locator("#cp-host .cp-task [data-remove-task]").first().click();
  await page.waitForTimeout(300);
  const after = await page.locator("#cp-task-count").textContent();
  const visible = await page.locator("#cp-host .cp-task:visible").count();
  check("删除本条后立即消失", visible === cpCount - 1, `${cpCount} -> ${visible}`);
  check("删除后计数同步刷新", before !== after, `${before} -> ${after}`);

  // 任务详情弹窗（含编辑保存，F1）
  await nav(page, "tasks");
  await page.waitForTimeout(500);
  await page.locator("#task-list-host .row [data-open-task]").first().click();
  await page.waitForSelector("#dialog-host #td-title", { timeout: 5000 });
  check("任务详情弹窗可打开", true);
  const newTitle = "UI 走查改名 " + Date.now();
  await page.fill("#td-title", newTitle);
  await page.click("[data-save-task]");
  await page.waitForTimeout(800);
  const saved = await page.evaluate(async (t) => {
    const r = await fetch("/api/tasks");
    const j = await r.json();
    return j.some((x) => x.title === t);
  }, newTitle);
  check("编辑弹窗保存生效（F1）", saved);
  await shot(page, "1280-6-task-dialog");

  await ctx.close();

  // --- 静态走查：token 单一来源 / 禁用项 ---
  const cssFiles = ["web/static/style.css", "web/static/tokens.css"];
  for (const f of cssFiles) {
    const p = path.join(__dirname, "..", f);
    if (!fs.existsSync(p)) continue;
    const txt = fs.readFileSync(p, "utf8");
    if (f.endsWith("style.css")) {
      check("style.css 无 999px 胶囊", !/border-radius:\s*999px/.test(txt));
      check("style.css 无 font-weight:700", !/font-weight:\s*700/.test(txt));
      check("style.css 无 scale 弹跳", !/transform:\s*scale\(/.test(txt));
    }
  }
  const html = fs.readFileSync(path.join(__dirname, "..", "web", "templates", "index.html"), "utf8");
  const emoji = /[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}]/u;
  check("index.html 无 emoji", !emoji.test(html));

  await browser.close();

  console.log("\n===== UI 走查汇总 =====");
  const failed = checks.filter((c) => !c.ok);
  console.log(`走查项 ${checks.length} | 失败 ${failed.length}`);
  if (errors.length) {
    console.log(`JS 错误 ${errors.length} 条：`);
    errors.slice(0, 10).forEach((e) => console.log("  - " + e));
  } else {
    console.log("JS 错误：0 条");
  }
  process.exit(failed.length || errors.length ? 1 : 0);
})().catch((e) => {
  console.error("走查脚本异常：", e);
  process.exit(1);
});
