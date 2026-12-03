/* L1 新功能截图：设置弹窗（成员绑定+策略）与任务详情（提醒记录） */
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const BASE = "http://127.0.0.1:8765/desktop";

(async () => {
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  const page = await (await browser.newContext({
    viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1,
  })).newPage();
  const errors = [];
  page.on("pageerror", (e) => errors.push("pageerror: " + e.message));
  page.on("console", (m) => { if (m.type() === "error") errors.push("console: " + m.text()); });

  await page.goto(BASE, { waitUntil: "networkidle" });
  await page.waitForTimeout(1200);

  const info = await page.evaluate(() => {
    const candidates = ["#m-list .row", ".m-list .row", "#meeting-list .row", ".meetings .row", ".m-list-item", ".meeting-item", ".list-item", ".col-side .row", "aside .row"];
    for (const sel of candidates) {
      const el = document.querySelector(sel);
      if (el) return { hit: sel, html: el.outerHTML.slice(0, 800) };
    }
    const all = Array.from(document.querySelectorAll("*"));
    const cls = all.map(e => e.className).filter(c => typeof c === "string" && /m|meet|list|item|row|tab|nav/i.test(c));
    return { hit: "fallback", uniq: [...new Set(cls)].slice(0, 30) };
  });
  console.log("DOM info:", JSON.stringify(info, null, 2));
  console.log("JS errors:", errors.length);
  await browser.close();
  process.exit(errors.length ? 1 : 0);
})();
