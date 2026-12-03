/* 侧栏特写：把 56px 的折叠态侧栏按 4 倍像素密度裁出来，人眼可判。
 * 只读，仅出图。用法：node tests/ui_shot_v15_sidebar.js [输出目录]
 */
"use strict";
const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const BASE = process.env.UI_BASE || "http://127.0.0.1:8765";
const OUT = process.argv[2] || path.join(__dirname, "..", "output", "ui_v15");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  try {
    const ctx = await browser.newContext({
      viewport: { width: 1440, height: 900 },
      deviceScaleFactor: 4,               // 4x 放大，56px -> 224px
    });
    const page = await ctx.newPage();
    await page.goto(BASE + "/", { waitUntil: "networkidle" });
    await sleep(1000);
    await page.mouse.move(1200, 700);
    await sleep(500);

    const boxOf = async () => page.evaluate(() => {
      const el = document.querySelector(".sidebar");
      const r = el.getBoundingClientRect();
      return {
        x: Math.max(0, Math.round(r.left)),
        y: Math.max(0, Math.round(r.top)),
        width: Math.round(r.width),
        height: Math.min(Math.round(r.height), 240),
      };
    });

    let box = await boxOf();
    await page.screenshot({ path: path.join(OUT, "z1_collapsed_4x.png"), clip: box });
    console.log("collapsed clip:", JSON.stringify(box));

    await page.hover(".sidebar");
    await sleep(650);
    box = await boxOf();
    await page.screenshot({ path: path.join(OUT, "z2_expanded_4x.png"), clip: box });
    console.log("expanded  clip:", JSON.stringify(box));

    console.log("saved to", OUT);
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error("shot script failed:", e);
  process.exit(2);
});
