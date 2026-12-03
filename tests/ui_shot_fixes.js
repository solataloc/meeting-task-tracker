/* MTT 修复验证截图：desktop 主界面 + 设置弹层 + 移动端三档断点。
 * 用法：NODE_PATH=<node workspace> node tests/ui_shot_fixes.js [outDir]
 * 退出码：0 = 无 JS 错误。
 */
"use strict";
const path = require("path");
const fs = require("fs");
const { chromium } = require("playwright-core");

const BASE = "http://127.0.0.1:8799/";
const OUT = process.argv[2] || path.join(__dirname, "..", "..", "output", "20260908-mtt-ui-fixes");
const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";

const SHOTS = [
  { name: "desktop-1366", width: 1366, height: 900 },
  { name: "tablet-768", width: 768, height: 900 },
  { name: "mobile-375", width: 375, height: 812 },
];

const errors = [];
(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  for (const vp of SHOTS) {
    const ctx = await browser.newContext({ viewport: { width: vp.width, height: vp.height } });
    const page = await ctx.newPage();
    page.on("console", (m) => { if (m.type() === "error") errors.push(`[${vp.name}] ${m.text()}`); });
    page.on("pageerror", (e) => errors.push(`[${vp.name}] pageerror: ${e.message}`));
    await page.goto(BASE + "desktop", { waitUntil: "networkidle" });
    await page.waitForTimeout(1200);
    await page.screenshot({ path: path.join(OUT, `${vp.name}.png`) });
    // 设置弹层（desktop 档额外截）
    if (vp.name === "desktop-1366") {
      await page.click("#btn-settings");
      await page.waitForTimeout(900);
      await page.screenshot({ path: path.join(OUT, `${vp.name}-settings.png`) });
    }
    // 移动端：新建会议视图（验证单列布局）
    if (vp.name === "mobile-375") {
      await page.click("#btn-top-new").catch(() => {});
      await page.waitForTimeout(600);
      await page.screenshot({ path: path.join(OUT, `${vp.name}-new.png`) });
    }
    await ctx.close();
  }
  await browser.close();
  console.log("截图完成 ->", OUT);
  console.log(errors.length ? "JS 错误:\n" + errors.join("\n") : "无 JS 错误 ✓");
  process.exit(errors.length ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(1); });
