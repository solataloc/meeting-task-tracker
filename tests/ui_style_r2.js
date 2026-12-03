/* R2 样式验证探针：柔和圆角 + 对称统一 + 去装饰 + 多视口（真实 Chrome CDP） */
const OUT_DIR = __dirname.replace(/tests$/, "");
const fs = require("fs");
const path = require("path");

const BASE = process.env.R2_BASE || "http://127.0.0.1:8766";

let failed = 0, passed = 0;
const events = { exceptions: [], console: [] };

function assert(name, cond, info = "") {
  if (cond) { passed++; console.log("  PASS  " + name); }
  else { failed++; console.log("  FAIL  " + name + (info ? "  [" + info + "]" : "")); }
}

async function main() {
  const pages = await fetch("http://127.0.0.1:9222/json/list").then((r) => r.json());
  const page = pages.find((p) => p.type === "page");
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let id = 0; const pend = new Map();
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pend.has(m.id)) { pend.get(m.id)(m); pend.delete(m.id); }
    else if (m.method === "Runtime.exceptionThrown") events.exceptions.push(m.params.exceptionDetails.text);
    else if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") events.console.push(m.params.args.map(a => a.value || a.description).join(" "));
  };
  const send = (method, params = {}) => new Promise((res) => { const i = ++id; pend.set(i, res); ws.send(JSON.stringify({ id: i, method, params })); });
  await new Promise((r) => (ws.onopen = r));
  await send("Runtime.enable"); await send("Page.enable"); await send("Log.enable");

  const evalJs = async (expression) => {
    const m = await send("Runtime.evaluate", { expression, returnByValue: true });
    if (m.result && m.result.exceptionDetails) throw new Error("eval: " + m.result.exceptionDetails.text);
    const v = m.result && m.result.result ? m.result.result.value : undefined;
    return v;
  };

  const waitFor = async (expr, timeout = 6000) => {
    const t0 = Date.now();
    while (Date.now() - t0 < timeout) {
      try { if (await evalJs(expr)) return true; } catch (e) { /* 页面尚未就绪 */ }
      await new Promise((r) => setTimeout(r, 150));
    }
    return false;
  };

  const shot = async (name) => {
    const m = await send("Page.captureScreenshot", { format: "png" });
    const data = m.result && m.result.data ? m.result.data : (m.result || {}).data;
    if (!data) { console.log("  [shot] 失败: 无 data"); return; }
    const f = path.join(OUT_DIR, name);
    fs.writeFileSync(f, Buffer.from(data, "base64"));
    console.log("  [shot] " + f);
  };

  const setViewport = async (w, h) => {
    await send("Emulation.setDeviceMetricsOverride", { width: w, height: h, deviceScaleFactor: 1, mobile: w <= 560 });
  };

  const clickTab = async (v) => {
    await evalJs(`(document.querySelector('.tab[data-view="${v}"]') || {}).click ? document.querySelector('.tab[data-view="${v}"]').click() : null`);
    await new Promise((r) => setTimeout(r, 350));
  };

  // ========== 1. 加载空态页面（input 视图） ==========
  console.log("== 1. 基础加载与圆角/装饰断言 ==");
  await send("Page.navigate", { url: BASE + "/" });
  const ready = await waitFor(`document.querySelectorAll('#stat-strip .stat-chip').length >= 9`);
  assert("页面初始化完成 (stat-chip>=9)", ready);
  await new Promise((r) => setTimeout(r, 400));

  const base = JSON.parse(await evalJs(`(() => {
    const cs = (s) => { const el = document.querySelector(s); return el ? getComputedStyle(el) : null; };
    const c = (s, p) => { const st = cs(s); return st ? st.getPropertyValue(p).trim() : "NO-EL"; };
    const css = (sel) => Array.from(document.styleSheets[0].cssRules).map(r => r.cssText).join("\\n");
    const root = getComputedStyle(document.documentElement);
    return JSON.stringify({
      r1: root.getPropertyValue('--radius-1').trim(), r2: root.getPropertyValue('--radius-2').trim(), r3: root.getPropertyValue('--radius-3').trim(),
      card: c('.card', 'border-radius'), input: c('#in-raw', 'border-radius'),
      btnPrimary: c('#btn-extract', 'border-radius'), btnGhost: c('.ghost-btn', 'border-radius'),
      tabs: c('.tabs', 'border-radius'), tab: c('.tab', 'border-radius'),
      mini: c('.mini-btn', 'border-radius') || 'NO-MINI', stat: c('.stat-chip', 'border-radius'),
      tag: c('.tag', 'border-radius') || 'NO-TAG', dialog: c('.dialog', 'border-radius'),
      brandBg: c('.brand-mark', 'background-image'), brandRadius: c('.brand-mark', 'border-radius'),
      brandShadow: c('.brand-mark', 'box-shadow'),
      scrollW: document.documentElement.scrollWidth, clientW: document.documentElement.clientWidth,
      cssText: css('.mini-btn') + "\\n" + css('.tag') + "\\n" + css('.actions') + "\\n" + css('.brand-mark'),
      softDoneH: root.getPropertyValue('--color-done-soft-h').trim(),
      softAccentH: root.getPropertyValue('--color-accent-soft-h').trim(),
    });
  })()`));
  assert("圆角 token r1=8px", base.r1 === "8px", base.r1);
  assert("圆角 token r2=10px", base.r2 === "10px", base.r2);
  assert("圆角 token r3=16px", base.r3 === "16px", base.r3);
  assert("大卡 .card 圆角=16px", base.card === "16px", base.card);
  assert("弹窗 .dialog 圆角=16px", base.dialog === "16px", base.dialog);
  assert("主/幽灵按钮圆角=10px", base.btnPrimary === "10px" && base.btnGhost === "10px", base.btnPrimary + "/" + base.btnGhost);
  assert("输入/文本域圆角=8px", base.input === "8px", base.input);
  assert("tab 分段容器圆角=10px、激活块=8px", base.tabs === "10px" && base.tab === "8px", base.tabs + "/" + base.tab);
  assert("tag 无 4px 直角残留(应为 8px)", base.tag === "8px" || base.tag === "NO-EL", base.tag);
  assert("stat-chip 胶囊 999px", base.stat === "999px", base.stat);
  assert("brand-mark 纯色(无渐变)", base.brandBg === "none", base.brandBg);
  assert("brand-mark 无投影装饰", base.brandShadow === "none", base.brandShadow);
  assert("hover 软色 token 已定义", base.softDoneH !== "" && base.softAccentH !== "", base.softDoneH + "/" + base.softAccentH);
  const cssT = base.cssText;
  assert("css 无硬编码 hover 色/直角(4px 6px)/渐变", !/#cdeedd|#dce6ff|linear-gradient|border-radius:\s*(4px|6px)\s/.test(cssT), "found-hardcode");
  assert("css gap 走 4pt token", /gap:\s*var\(--space-2\)/.test(cssT), "gap-raw");
  assert("无横向溢出(1280)", base.scrollW <= base.clientW, base.scrollW + ">" + base.clientW);

  // ========== 2. 任务视图（数据态） ==========
  console.log("== 2. 任务视图数据态 ==");
  await clickTab("tasks");
  const rows = await waitFor(`document.querySelectorAll('.task-row:not(.head)').length >= 3`);
  assert("任务行渲染 >=3", rows);
  const tv = JSON.parse(await evalJs(`(() => {
    const rows = Array.from(document.querySelectorAll('.task-row:not(.head)'));
    const ov = rows.find(r => r.querySelector('.deadline.overdue'));
    return JSON.stringify({
      count: rows.length,
      ovText: ov ? ov.querySelector('.deadline').textContent : '',
      pillR: (() => { const p = document.querySelector('.status-pill'); return p ? getComputedStyle(p).borderRadius : 'NO'; })(),
      rowR: rows[0] ? getComputedStyle(rows[0]).borderRadius : 'NO',
      miniR: rows[0] ? getComputedStyle(rows[0].querySelector('.mini-btn')).borderRadius : 'NO',
    });
  })()`));
  assert("逾期截止高亮存在", !!tv.ovText && tv.ovText.indexOf("逾期") >= 0, tv.ovText);
  assert("状态胶囊 999px", tv.pillR === "999px", tv.pillR);
  assert("任务行圆角=8px", tv.rowR === "8px", tv.rowR);
  assert("行内 mini 按钮圆角=8px", tv.miniR === "8px", tv.miniR);
  await shot("mtt_r2_1280_tasks.png");

  // ========== 3. 会议视图 ==========
  console.log("== 3. 会议视图 ==");
  await clickTab("meetings");
  const mRows = await waitFor(`document.querySelectorAll('.meeting-row').length >= 1`);
  assert("会议行渲染", mRows);
  const mv = JSON.parse(await evalJs(`(() => {
    const r = document.querySelector('.meeting-row');
    return JSON.stringify({ rowR: r ? getComputedStyle(r).borderRadius : 'NO' });
  })()`));
  assert("会议行圆角=8px", mv.rowR === "8px", mv.rowR);
  await shot("mtt_r2_1280_meetings.png");

  // ========== 4. 编辑 dialog ==========
  console.log("== 4. dialog ==");
  await clickTab("tasks");
  const opened = await waitFor(`document.querySelectorAll('.task-row:not(.head)').length >= 1`);
  if (opened) {
    await evalJs(`(() => {
      const row = document.querySelector('.task-row:not(.head)');
      const btn = row && Array.from(row.querySelectorAll('button')).find(b => /编辑|改|详情/.test(b.textContent));
      (btn || row.querySelector('.mini-btn') || {}).click ? (btn || row.querySelector('.mini-btn')).click() : null;
    })()`);
    const dlg = await waitFor(`document.querySelector('#edit-mask') && !document.querySelector('#edit-mask').hidden`);
    assert("编辑 dialog 打开", dlg);
    const dr = JSON.parse(await evalJs(`(() => {
      const d = document.querySelector('.dialog');
      return JSON.stringify({ r: d ? getComputedStyle(d).borderRadius : 'NO', lblGap: d ? getComputedStyle(d.querySelector('label')).rowGap : 'NO' });
    })()`));
    assert("dialog 圆角=16px", dr.r === "16px", dr.r);
    await shot("mtt_r2_1280_dialog.png");
    await evalJs(`(() => { const m = document.querySelector('#edit-mask'); if (m) m.hidden = true; })()`);
  } else {
    assert("编辑 dialog 打开", false, "无任务行");
  }

  // ========== 5. 多视口 ==========
  console.log("== 5. 响应式 ==");
  await clickTab("tasks");
  await setViewport(768, 1024);
  await new Promise((r) => setTimeout(r, 500));
  const w768 = JSON.parse(await evalJs(`(() => { const e = document.documentElement; return JSON.stringify({ sw: e.scrollWidth, cw: e.clientWidth }); })()`));
  assert("768 无横向溢出", w768.sw <= w768.cw, w768.sw + ">" + w768.cw);
  await shot("mtt_r2_768_tasks.png");

  await setViewport(375, 812);
  await new Promise((r) => setTimeout(r, 500));
  const w375 = JSON.parse(await evalJs(`(() => { const e = document.documentElement; return JSON.stringify({ sw: e.scrollWidth, cw: e.clientWidth }); })()`));
  assert("375 无横向溢出", w375.sw <= w375.cw, w375.sw + ">" + w375.cw);
  const lbl = await evalJs(`document.querySelectorAll('.task-row > div').length ? Array.from(document.querySelectorAll('.task-row > div')).every(d => getComputedStyle(d, '::before').content && getComputedStyle(d, '::before').content !== 'none') : true`);
  assert("375 字段标签(::before content)生效", lbl);
  await shot("mtt_r2_375_tasks.png");

  // ========== 汇总 ==========
  if (events.exceptions.length) { failed++; events.exceptions.forEach((e) => console.log("  JS 异常: " + e)); }
  if (events.console.length) { failed++; events.console.forEach((e) => console.log("  console 错误: " + e)); }
  console.log("----");
  console.log(`R2 结果: ${passed} PASS / ${failed} FAIL | JS异常=${events.exceptions.length} console错误=${events.console.length}`);
  ws.close();
  process.exit(failed ? 1 : 0);
}

main().catch((e) => { console.error("探针异常:", e.message); process.exit(2); });
