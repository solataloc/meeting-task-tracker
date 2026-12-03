/* 全面 bug 探测：加载 /desktop 并遍历主要交互，收集 pageerror/console.error/requestfailed。
 * 用法: node probe_desktop.js [outDir]   （需服务已跑在 127.0.0.1:8765）
 */
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const OUT = process.argv[2] || process.env.MTT_SHOT_DIR || "./_shots";
const BASE = "http://127.0.0.1:8765/desktop";

const errors = { pageerror: [], console: [], requestfailed: [], api: [], step: [], goto: [] };
const shots = [];
function log(k, m) { errors[k].push(m); }
function shot(page, name) {
  return page.screenshot({ path: path.join(OUT, name) }).then(() => shots.push(name)).catch(() => {});
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 960 }, deviceScaleFactor: 2 });
  const page = await ctx.newPage();

  page.on("pageerror", (e) => log("pageerror", e.message + " @ " + e.stack?.split("\n")[1] || ""));
  page.on("console", (m) => { if (m.type() === "error" || m.type() === "warning") log("console", `[${m.type()}] ${m.text()}`); });
  page.on("requestfailed", (r) => log("requestfailed", r.url() + " -> " + (r.failure()?.errorText || "?")));
  page.on("response", (r) => { if (r.url().includes("/api/") && r.status() >= 400) log("api", `${r.status()} ${r.url()}`); });

  const step = async (name, fn) => {
    try { await fn(); console.log("STEP OK:", name); }
    catch (e) { log("step", `${name} -> ${e.message}`); console.log("STEP FAIL:", name, "-", e.message); }
  };

  await page.goto(BASE, { waitUntil: "networkidle", timeout: 15000 }).catch(e => log("goto", e.message));
  await page.waitForTimeout(1200);

  // 1) 首屏：左栏会议列表是否渲染
  await step("首屏会议列表", async () => {
    await page.waitForSelector(".meet-item", { timeout: 8000 });
    const cnt = await page.locator("[data-mid], .m-list-item, .mtg-item").count();
    console.log("  会议条目数:", cnt);
  });
  await shot(page, "01-home.png");

  // 2) 点第一场会议 → 详情（记录是否触发 4xx/5xx 与渲染错误）
  await step("打开会议详情", async () => {
    const item = page.locator(".meet-item").first();
    await item.click();
    await page.waitForTimeout(1000);
    const hasTabs = await page.locator(".tabs, [data-tab], .tab").first().isVisible().catch(() => false);
    console.log("  详情 tabs 可见:", hasTabs);
  });
  await shot(page, "02-detail-notes.png");

  // 3) 切到 tasks tab（若有）
  await step("切换任务 tab", async () => {
    const t = page.locator('.tab:has-text("任务")').first();
    if (await t.isVisible().catch(() => false)) { await t.click(); await page.waitForTimeout(800); }
  });
  await shot(page, "03-detail-tasks.png");

  // 4) 切 raw tab
  await step("切换原文 tab", async () => {
    const t = page.locator('.tab:has-text("原文")').first();
    if (await t.isVisible().catch(() => false)) { await t.click(); await page.waitForTimeout(600); }
  });
  await shot(page, "04-detail-raw.png");

  // 5) 新建会议页面（先回首页，避免浮层残留）
  await step("打开新建会议", async () => {
    // 先 Esc 关闭任何浮层，再点新建会议
    await page.keyboard.press("Escape").catch(() => {});
    await page.waitForTimeout(200);
    // 顶栏"新建会议"按钮：优先 id 找不到就用 text
    const b = page.locator('#btn-new, button:has-text("新建会议")').first();
    await b.click();
    // 等 #new-view 出现
    await page.waitForSelector('#new-view:not([hidden])', { timeout: 5000 }).catch(() => {});
    await page.waitForTimeout(500);
    const vis = await page.locator("#new-view").isVisible().catch(() => false);
    console.log("  新建页可见:", vis);
  });
  await shot(page, "05-new-meeting.png");
  await shot(page, "05-new-meeting.png");
  await page.keyboard.press("Escape").catch(() => {});
  await page.waitForTimeout(300);

  // 6) 提醒中心
  await step("打开提醒中心", async () => {
    const b = page.locator('#btn-reminders').first();
    if (await b.isVisible().catch(() => false)) { await b.click(); await page.waitForTimeout(800); }
  });
  await shot(page, "06-reminders.png");
  await page.keyboard.press("Escape").catch(() => {});
  await page.waitForTimeout(300);

  // 7) 设置
  await step("打开设置", async () => {
    const b = page.locator('#btn-settings').first();
    if (await b.isVisible().catch(() => false)) { await b.click(); await page.waitForTimeout(800); }
    const vis = await page.locator(".modal:visible").first().isVisible().catch(() => false);
    console.log("  设置浮层可见:", vis);
  });
  await shot(page, "07-settings.png");
  await page.keyboard.press("Escape").catch(() => {});
  await page.waitForTimeout(300);

  // 8) 搜索框输入
  await step("搜索", async () => {
    const s = page.locator('input[type="search"], input[placeholder*="搜索"], .search input').first();
    if (await s.isVisible().catch(() => false)) {
      await s.fill("登录");
      await page.waitForTimeout(700);
    }
  });
  await shot(page, "08-search.png");

  await browser.close();

  console.log("\n========== 探测结果汇总 ==========");
  console.log("截图:", shots.length, "张 ->", shots.join(", "));
  for (const k of ["pageerror", "console", "requestfailed", "api", "step", "goto"]) {
    const list = errors[k];
    console.log(`\n[${k}] ${list.length} 条`);
    for (const m of list.slice(0, 20)) console.log("  -", m);
    if (list.length > 20) console.log(`  ... 其余 ${list.length - 20} 条略`);
  }
  const total = Object.values(errors).flat().length - errors.step.length;
  console.log("\n错误总数(不含步骤失败):", total);
  process.exit(total > 0 ? 2 : 0);
})();
