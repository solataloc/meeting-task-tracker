/* UI bugfix 验证：针对 9/8 修复的 6 个前端 bug 逐项断言。
 * 前置：MOCK 临时实例跑在 127.0.0.1:8766（MOCK_MODE=1 PORT=8766 DB_PATH=data/tracker_ui_test.db）
 * 用法: node tests/ui_bugfix_verify.js [outDir]
 */
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const OUT = process.argv[2] || process.env.MTT_SHOT_DIR || "./_shots";
const BASE = "http://127.0.0.1:8766/desktop";

const errors = [];
function shot(page, name) {
  return page.screenshot({ path: path.join(OUT, name) }).catch(() => {});
}
function assert(cond, name) {
  if (cond) { console.log("PASS:", name); }
  else { errors.push(name); console.log("FAIL:", name); }
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 960 }, deviceScaleFactor: 2 });
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errors.push("pageerror: " + e.message));

  await page.goto(BASE, { waitUntil: "networkidle", timeout: 15000 });
  await page.waitForTimeout(1000);

  // ---- V0: MOCK 实例就绪（空库 -> 显式等空态出现）----
  await page.waitForSelector("#empty-state:not([hidden])", { timeout: 20000 })
    .then(() => console.log("STEP OK: 空库空态显示"))
    .catch(async () => {
      // 库非空（上次残留）-> 清空后重载
      console.log("WARN: 库非空，清理残留会议");
      const list = await page.evaluate(async () => {
        const r = await fetch("/api/meetings").then(x => x.json());
        for (const m of r) await fetch(`/api/meetings/${m.id}?force=1`, { method: "DELETE" });
        return r.length;
      });
      console.log("  已清理:", list, "场");
      await page.reload({ waitUntil: "networkidle" });
      await page.waitForSelector("#empty-state:not([hidden])", { timeout: 15000 });
    });
  await page.click("#btn-empty-new");
  await page.waitForSelector("#new-view:not([hidden])", { timeout: 5000 });

  // ---- V1+V2: 第一次抽取 -> 确认面板 -> checkbox 行为 -> 入库 ----
  await page.click("#btn-sample");
  await page.click("#btn-extract");
  await page.waitForSelector("#dlg-confirm:not([hidden])", { timeout: 15000 });
  console.log("STEP OK: 第一次抽取 -> 确认面板打开");

  // V1a: 直接点击 checkbox 本身 -> checked 必须切换（修复前原生 toggle 被 JS 反转回去）
  const firstCb = page.locator("#cf-tasks .cf-row .cf-check").first();
  const before = await firstCb.isChecked();
  await firstCb.click();
  await page.waitForTimeout(150);
  const after = await firstCb.isChecked();
  assert(after !== before, "V1a checkbox 自身点击可切换勾选");

  // V1b: 点击行空白处 -> 反向切换
  const firstRow = page.locator("#cf-tasks .cf-row").first();
  await firstRow.locator(".cf-title").click();
  await page.waitForTimeout(150);
  assert((await firstCb.isChecked()) === before, "V1b 行空白处点击可反向切换");

  // 恢复全选
  if (!(await firstCb.isChecked())) await firstRow.locator(".cf-title").click();
  const cnt1 = await page.locator("#cf-count").textContent();
  console.log("  面板计数(第一次):", cnt1.trim());
  assert(/入库 \d+ 条/.test(cnt1), "V1c cf-count 计数正常渲染");

  await page.screenshot({ path: path.join(OUT, "01-confirm-first.png") });
  await page.click("#cf-ok");
  await page.waitForSelector("#dlg-confirm[hidden]", { state: "attached", timeout: 15000 }).catch(() => {});
  await page.waitForTimeout(1200);
  console.log("STEP OK: 确认保存完成");

  // ---- V2: 第二次抽取 -> 确认面板必须能再次打开且计数存在（修复前 #cf-count 被销毁 -> TypeError）----
  await page.click("#btn-top-new");
  await page.waitForSelector("#new-view:not([hidden])", { timeout: 5000 });
  await page.click("#btn-sample");
  // 改主题避免重复导入拦截
  await page.fill("#in-topic", "示例 · 产品迭代周会（二）");
  await page.click("#btn-extract");
  const opened2 = await page.waitForSelector("#dlg-confirm:not([hidden])", { timeout: 15000 })
    .then(() => true).catch(() => false);
  assert(opened2, "V2 第二次抽取确认面板可正常打开");
  if (opened2) {
    const cnt2 = await page.locator("#cf-count").textContent();
    console.log("  面板计数(第二次):", cnt2.trim());
    assert(/入库 \d+ 条/.test(cnt2), "V2b 第二次面板 cf-count 计数存在（em 未被销毁）");
    await page.screenshot({ path: path.join(OUT, "02-confirm-second.png") });
    await page.click("#cf-cancel"); // 放弃 -> 删除草稿
    await page.waitForTimeout(800);
  }

  // ---- V3: 搜索任务关键词 -> 点击任务命中条目 -> 打开所属会议（修复前 TypeError 无法跳转）----
  await page.fill("#top-q", "反馈");
  await page.waitForTimeout(500);
  const hitCount = await page.locator(".meet-item.task-hit").count();
  console.log("  任务命中条目数:", hitCount);
  assert(hitCount > 0, "V3a 搜索可命中任务条目");
  if (hitCount > 0) {
    await page.locator(".meet-item.task-hit").first().click();
    await page.waitForTimeout(1200);
    const detailVisible = await page.locator("#detail-view:not([hidden])").isVisible().catch(() => false);
    const topic = await page.locator("#d-topic").textContent().catch(() => "");
    assert(detailVisible && !!topic.trim(), `V3b 点击任务命中打开所属会议（topic=${topic.trim().slice(0, 18)}）`);
  }
  await page.screenshot({ path: path.join(OUT, "03-search-task-hit.png") });

  // ---- V4: 全程无 pageerror（已在 handler 收集）----
  const pageErrs = errors.filter(e => e.startsWith("pageerror"));
  assert(pageErrs.length === 0, "V4 全程无未捕获 JS 错误" + (pageErrs.length ? " -> " + pageErrs[0] : ""));

  await browser.close();
  console.log("\n==== RESULT:", errors.length ? "FAIL (" + errors.length + ")" : "ALL PASS", "====");
  if (errors.length) { errors.forEach(e => console.log(" -", e)); process.exit(1); }
})().catch(e => { console.error("FATAL:", e); process.exit(2); });
