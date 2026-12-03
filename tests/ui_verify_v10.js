/* V10 端到端实测：抽取 -> 弹窗 -> 关闭留痕 -> 重新打开 -> 放弃清理。
 *
 * 为什么必须真跑浏览器：静态契约只证明"代码里有这个函数"，
 * 证明不了「关掉弹窗后留痕条真的出现、草稿真的还在」。
 *
 * 用法：
 *   set NODE_PATH=<含 playwright-core 的目录>
 *   node tests/ui_verify_v10.js [截图目录]
 * 退出码：0=全过 1=有失败
 *
 * 注意：本脚本会创建并删除一条测试会议（结尾走「放弃」清理），
 *       跑之前请确保服务在 127.0.0.1:8765 运行。
 */
"use strict";

const fs = require("fs");
const path = require("path");
const { chromium } = require("playwright-core");

const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const BASE = process.env.UI_BASE || "http://127.0.0.1:8765";
const OUT = process.argv[2] || path.join(__dirname, "..", "output", "ui_v10");

const RESULTS = [];
function C(name, ok, detail = "") {
  RESULTS.push([name, !!ok, String(detail).slice(0, 220)]);
  console.log(`  [${ok ? "PASS" : "FAIL"}] ${name}${detail ? "  -- " + detail : ""}`);
}

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 });
  const page = await ctx.newPage();

  const jsErrors = [];
  page.on("pageerror", (e) => jsErrors.push("pageerror: " + e.message));
  page.on("console", (m) => { if (m.type() === "error") jsErrors.push("console: " + m.text()); });

  console.log("=".repeat(72));
  console.log("MTT V10 识别结果弹窗 E2E  |  " + BASE);
  console.log("=".repeat(72));

  await page.goto(BASE, { waitUntil: "networkidle", timeout: 30000 });
  await page.waitForTimeout(1200);

  /* ---- 1. 侧栏折叠态：中文标签不得竖排（本轮修掉的丑点） ---- */
  const navLabel = await page.evaluate(() => {
    const el = document.querySelector(".nav-label");
    if (!el) return { exists: false };
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return { exists: true, w: +r.width.toFixed(1), h: +r.height.toFixed(1), opacity: cs.opacity };
  });
  C("1.1 侧栏折叠时「工作区」标签不占位（不再折成竖排）",
    navLabel.exists && navLabel.h < 20 && Number(navLabel.opacity) < 0.05,
    JSON.stringify(navLabel));

  /* ---- 2. 进入新建页并填写 ---- */
  await page.click('.nav-item[data-view="new"]');
  await page.waitForTimeout(500);
  await page.fill("#new-topic", "E2E 弹窗验证会议");
  await page.fill("#new-text",
    "张三负责把登录接口改完，下周三前给到测试。\n李四跟进压测报告，本周五输出。\n决定：灰度时间定在下周一。");
  await page.waitForTimeout(300);

  const heldVal = await page.inputValue("#new-held");
  C("2.1 会议时间已自动填充（相对时间有基准）", !!heldVal, heldVal || "(空)");
  C("2.2 弹窗在抽取前不存在", (await page.$("#dialog-host .dialog")) === null);

  /* ---- 3. 触发抽取 ---- */
  await page.click("#btn-extract");
  console.log("  ... 等待抽取（上游挂死时会等到超时后降级，约 20-190s）");

  let dlgOk = false;
  try {
    await page.waitForSelector("#dialog-host .dialog", { timeout: 220000 });
    dlgOk = true;
  } catch (e) { /* 下面统一断言 */ }
  C("3.1 抽取完成后弹出确认弹窗（不再内联插入页面）", dlgOk);
  if (!dlgOk) {
    const errBar = await page.$eval("#cp-pending-host", el => el.textContent.trim()).catch(() => "");
    console.log("      留痕区内容：" + errBar.slice(0, 200));
    await page.screenshot({ path: path.join(OUT, "v10-fail.png"), fullPage: true });
    await browser.close();
    process.exit(1);
  }
  await page.waitForTimeout(700);

  const dlgTitle = (await page.textContent("#dialog-host .dialog-head h3").catch(() => "")) || "";
  C("3.2 弹窗标题为「核对识别结果」", dlgTitle.includes("核对识别结果"), dlgTitle);

  const taskRows = await page.locator("#cp-host .cp-task").count();
  C("3.3 弹窗内渲染出任务行", taskRows > 0, taskRows + " 条");

  const cardBare = await page.locator("#cp-host .card.cp-card--bare").count();
  C("3.4 弹窗内卡片去掉重复标题（cp-card--bare）", cardBare > 0, cardBare + " 处");

  const dupTitle = await page.locator("#cp-host .card-head h2").first().isVisible().catch(() => false);
  C("3.5 卡片内不再重复显示「核对识别结果」标题", !dupTitle);

  const modeTag = (await page.textContent("#cp-host .card-foot .tag").catch(() => "")) || "";
  C("3.6 识别方式对用户可见（降级不得静默）", /识别方式/.test(modeTag), modeTag.slice(0, 60));

  // 上游是间歇性故障，降级结果必须给出重试入口，否则用户只能干等或重开一条会议
  const isFallback = /降级|本地规则/.test(modeTag);
  const reBtn = await page.locator("#cp-host [data-reextract]").count();
  C("3.7 降级结果提供「重试模型抽取」入口",
    isFallback ? reBtn > 0 : true,
    `降级=${isFallback} 按钮=${reBtn} 个`);

  /* 3.8/3.9：短屏下「全部确认保存」必须首屏可见。
     实测加吸底规则之前：1440x675 被切 236px、1366x768 切 191px、
     1440x900 切 128px —— 常见笔记本上唯一的正向出口是看不到的。
     静态断言证明不了 sticky 真的生效（祖先 overflow 非 visible 会让它静默失效），
     必须缩到短屏用真浏览器量。 */
  const origVp = page.viewportSize();
  await page.setViewportSize({ width: 1366, height: 768 });
  await page.waitForTimeout(350);
  await page.evaluate(() => {
    const b = document.querySelector("#dialog-host .dialog-body");
    if (b) b.scrollTop = 0;              // 明确回到顶部，不靠默认值
  });
  await page.waitForTimeout(150);

  const foot = await page.evaluate(() => {
    const body = document.querySelector("#dialog-host .dialog-body");
    const ok = document.querySelector("#dialog-host [data-confirm-cp]");
    const ft = document.querySelector("#dialog-host .cp-card--bare > .card-foot");
    if (!body || !ok) return null;
    const cs = getComputedStyle(body);
    const bb = body.getBoundingClientRect();
    const ob = ok.getBoundingClientRect();
    const fb = ft ? ft.getBoundingClientRect() : null;
    const padBoxL = bb.left + parseFloat(cs.borderLeftWidth);
    const padBoxR = bb.right - parseFloat(cs.borderRightWidth);
    return {
      cut: Math.round(Math.max(0, ob.bottom - bb.bottom)),
      visible: ob.top >= bb.top - 1 && ob.bottom <= bb.bottom + 1,
      ofxBody: body.scrollWidth - body.clientWidth,
      ofxDoc: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      bleedL: fb ? Math.round(fb.left - padBoxL) : null,
      bleedR: fb ? Math.round(padBoxR - fb.right) : null,
      needsScroll: body.scrollHeight > body.clientHeight + 2,
    };
  });

  C("3.8 短屏(1366x768)下「全部确认保存」首屏即可见（吸底生效）",
    !!foot && foot.visible && foot.cut === 0,
    foot ? `切掉=${foot.cut}px 可见=${foot.visible} 内容需滚动=${foot.needsScroll}` : "找不到按钮");

  C("3.9 吸底未撑出横向滚动条 / 且横向铺满（左右各贴边）",
    !!foot && foot.ofxBody <= 1 && foot.ofxDoc <= 1
      && Math.abs(foot.bleedL) <= 1 && Math.abs(foot.bleedR) <= 1,
    foot ? `横溢body=${foot.ofxBody} doc=${foot.ofxDoc} 左溢=${foot.bleedL} 右溢=${foot.bleedR}` : "找不到按钮");

  await page.setViewportSize(origVp);
  await page.waitForTimeout(300);

  await page.screenshot({ path: path.join(OUT, "v10-dialog.png") });

  /* ---- 4. 关闭弹窗（X）—— 必须留痕，且草稿不丢 ---- */
  await page.click("[data-dlg-close]");
  await page.waitForTimeout(500);
  C("4.1 点 X 后弹窗消失", (await page.$("#dialog-host .dialog")) === null);

  const pendingNew = await page.locator("#cp-pending-host .pending-bar").count();
  C("4.2 新建页出现「待确认」留痕条", pendingNew > 0, pendingNew + " 条");

  const pendingWb = await page.locator("#wb-pending-host .pending-bar").count();
  C("4.3 工作台同步出现留痕条（切走也能看见）", pendingWb > 0, pendingWb + " 条");

  const pendingText = (await page.textContent("#cp-pending-host .pending-bar").catch(() => "")) || "";
  C("4.4 留痕条含主题与任务数", /E2E 弹窗验证会议/.test(pendingText) && /条任务/.test(pendingText),
    pendingText.replace(/\s+/g, " ").slice(0, 120));

  await page.screenshot({ path: path.join(OUT, "v10-pending.png"), fullPage: true });

  /* ---- 5. 从留痕条重新打开，草稿必须完整 ---- */
  await page.click("#cp-pending-host [data-reopen-cp]");
  await page.waitForTimeout(600);
  C("5.1 点「继续确认」弹窗重新打开", (await page.$("#dialog-host .dialog")) !== null);
  const rows2 = await page.locator("#cp-host .cp-task").count();
  C("5.2 草稿完整保留（任务数一致）", rows2 === taskRows, `关闭前 ${taskRows} -> 重开 ${rows2}`);

  /* ---- 6. 编辑草稿后再关闭，修改也必须留存 ---- */
  const firstTitle = await page.inputValue("#cp-host .cp-task [data-f='title']");
  await page.fill("#cp-host .cp-task [data-f='title']", firstTitle + "（人工改）");
  await page.locator("#cp-host .cp-task [data-f='title']").first().press("Tab");
  await page.waitForTimeout(400);
  await page.click("[data-dlg-close]");
  await page.waitForTimeout(400);
  await page.click("#cp-pending-host [data-reopen-cp]");
  await page.waitForTimeout(600);
  const edited = await page.inputValue("#cp-host .cp-task [data-f='title']");
  C("6.1 关闭期间的编辑不丢失", /（人工改）/.test(edited), edited.slice(0, 60));

  /* ---- 7. Esc 关闭同样留痕（四条关闭路径共用 close()） ---- */
  await page.keyboard.press("Escape");
  await page.waitForTimeout(400);
  C("7.1 Esc 关闭后弹窗消失", (await page.$("#dialog-host .dialog")) === null);
  C("7.2 Esc 关闭后留痕条仍在",
    (await page.locator("#cp-pending-host .pending-bar").count()) > 0);

  /* ---- 8. 放弃 = 真删会议且清痕 ---- */
  await page.click("#cp-pending-host [data-drop-cp]");
  await page.waitForTimeout(500);
  C("8.1 点放弃先弹二次确认（不会静默删数据）",
    (await page.textContent("#dialog-host .dialog-head h3").catch(() => "")).includes("放弃"));
  await page.click("[data-dlg-ok]");
  await page.waitForTimeout(1200);
  C("8.2 确认放弃后留痕条消失", (await page.locator("#cp-pending-host .pending-bar").count()) === 0);
  C("8.3 确认放弃后工作台留痕条消失", (await page.locator("#wb-pending-host .pending-bar").count()) === 0);

  /* ---- 9. 移动端：留痕条不溢出、按钮可点 ---- */
  const m = await browser.newContext({
    viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true,
    userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
  });
  const pm = await m.newPage();
  await pm.goto(BASE, { waitUntil: "networkidle", timeout: 30000 });
  await pm.waitForTimeout(1000);
  const mOverflow = await pm.evaluate(() => ({
    scrollW: document.documentElement.scrollWidth,
    clientW: document.documentElement.clientWidth,
  }));
  C("9.1 移动端无横向溢出", mOverflow.scrollW <= mOverflow.clientW + 1, JSON.stringify(mOverflow));
  await pm.screenshot({ path: path.join(OUT, "v10-mobile.png"), fullPage: true });
  await m.close();

  C("10.1 全程无 JS 运行时错误", jsErrors.length === 0, jsErrors.slice(0, 3).join(" | "));

  await browser.close();

  const pass = RESULTS.filter(r => r[1]).length;
  console.log("-".repeat(72));
  console.log(`结果：PASS ${pass} / FAIL ${RESULTS.length - pass}   （截图在 ${OUT}）`);
  RESULTS.filter(r => !r[1]).forEach(r => console.log("  FAIL: " + r[0] + "  " + r[2]));
  process.exit(RESULTS.every(r => r[1]) ? 0 : 1);
})();
