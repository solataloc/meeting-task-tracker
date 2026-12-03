/* L1 新功能截图：设置弹窗（成员绑定+策略）与任务详情（提醒记录） */
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const OUT = process.argv[2] || ".";
const BASE = "http://127.0.0.1:8765";

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  const page = await (await browser.newContext({
    viewport: { width: 1280, height: 900 }, deviceScaleFactor: 2,
  })).newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));

  await page.goto(BASE, { waitUntil: "networkidle" });
  await page.waitForTimeout(600);

  // 1) 设置弹窗
  await page.click("#btn-settings");
  await page.waitForTimeout(900);
  await page.screenshot({ path: path.join(OUT, "l1-1-settings.png"), fullPage: false });

  // 2) 任务详情（提醒记录区块）—— 必须点行内 [data-open-task] 按钮，整行 .row 不触发弹窗
  await page.keyboard.press("Escape");
  await page.waitForTimeout(300);
  // 弹窗总高约 1550px 超出默认视口，先拉高视口让弹窗完整可见
  await page.setViewportSize({ width: 1280, height: 2400 });
  await page.click('[data-view="tasks"].nav-item, [data-view="tasks"].tab-item').catch(() => {});
  const navTasks = page.locator('.nav-item[data-view="tasks"]');
  if (await navTasks.isVisible().catch(() => false)) await navTasks.click();
  await page.waitForSelector("#task-list-host .row", { timeout: 8000 });
  // 选有回执记录的任务（标题含"收银台"，DB 中有 10 条回执）
  const row = page.locator('#task-list-host .row', { hasText: "收银台" }).first();
  const target = (await row.isVisible().catch(() => false)) ? row : page.locator("#task-list-host .row").first();
  await target.locator("[data-open-task]").first().click();
  await page.waitForSelector("#dialog-host .dialog", { timeout: 8000 });
  // 等回执区异步加载完成：出现回执条目 .tl-item 或空态 .empty
  await page.waitForSelector("#td-receipts .tl-item, #td-receipts .empty", { timeout: 8000 });
  await page.waitForTimeout(400);
  // 弹窗已完整在视口内，元素截图输出紧凑主图
  await page.locator("#dialog-host .dialog").screenshot({ path: path.join(OUT, "l1-2-task-receipts.png") });

  console.log("screenshots done, JS errors:", errors.length);
  await browser.close();
  process.exit(errors.length ? 1 : 0);
})();
