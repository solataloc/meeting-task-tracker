/* MTT UI E2E 探针 v3：真实浏览器驱动完整交互链路 + 修复回归验证。
 * 关键修正：API 直接造数后必须整页刷新（等价用户 F5），否则前端 MEETINGS/stats 缓存过期，
 *           会导致会议列表找不到行、stat chip 计数为 0、下拉筛选停留在上一屏 —— v2 失败根因。
 *
 * 链路A 冒烟：填表建会→抽取→确认面板→入库(dialog 自动接受)→任务视图→编辑dialog→会议视图→详情→回顾。
 * 链路B B3：放弃即删草稿会议；API 建空会 + 刷新后走详情"删除空会议"按钮(0任务才可见)。
 * 链路C B1/B4/B6：API 预置 逾期/待确认/今日到期 任务 + 刷新，UI 下拉真筛选、逾期天数≥1、今日到期 chip。
 * 用法：node tests/ui_e2e_probe.js   （需 9222 CDP 已启动；默认打 127.0.0.1:8766 测试库）
 * 退出码：0=全过 1=失败
 */
"use strict";

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const BASE = process.env.E2E_BASE || "http://127.0.0.1:8766";
const API = BASE.replace(/\/$/, "");
const TS = Date.now().toString(36);

function localYmd(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
const NOW = new Date();
const TODAY = localYmd(NOW);
const HELD_INPUT = `${TODAY}T09:00`;

async function api(path, opts = {}) {
  const resp = await fetch(API + path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  let data = null;
  try { data = await resp.json(); } catch (e) { /* ignore */ }
  if (!resp.ok) throw new Error((data && data.error) || `HTTP ${resp.status}`);
  return data;
}
async function mkMeeting(topic, heldAt, rawText) {
  return api("/api/meetings", {
    method: "POST",
    body: JSON.stringify({ topic, held_at: heldAt, participants: "张三,李四", raw_text: rawText }),
  });
}
async function confirmTasks(mid, tasks) {
  return api(`/api/meetings/${mid}/confirm`, {
    method: "POST",
    body: JSON.stringify({ tasks, extras: { decisions: [], risks: [], pendings: [] }, changes: { added: 0, edited: 0, deleted: 0 } }),
  });
}

async function main() {
  const list = await (await fetch("http://127.0.0.1:9222/json/list")).json();
  const page = list.find((t) => t.type === "page");
  if (!page) throw new Error("9222 无 page 目标");
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let id = 0;
  const pending = new Map();
  const problems = [];
  const send = (method, params = {}) =>
    new Promise((res, rej) => {
      const mid = ++id;
      pending.set(mid, { res, rej });
      ws.send(JSON.stringify({ id: mid, method, params }));
    });
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const p = pending.get(m.id);
      pending.delete(m.id);
      m.error ? p.rej(new Error(m.error.message)) : p.res(m.result);
    } else if (m.method === "Runtime.exceptionThrown") {
      const d = m.params.exceptionDetails;
      problems.push(`EXCEPTION: ${d.text} ${(d.exception && d.exception.description) || ""}`);
    } else if (m.method === "Runtime.consoleAPICalled" && m.params.type === "error") {
      problems.push("CONSOLE.error: " + m.params.args.map((a) => a.value || a.description || "").join(" "));
    } else if (m.method === "Page.javascriptDialogOpening") {
      send("Page.handleJavaScriptDialog", { accept: true }).catch(() => {});
    }
  };
  await new Promise((res) => (ws.onopen = res));

  const ev = async (expression) => {
    const r = await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
    return r.result && r.result.value;
  };
  async function reload() {
    await send("Page.navigate", { url: BASE + "/" });
    // init() 尾部 refreshStats 完成后 stat-strip 才有 9 个 chip —— 比 mode-badge 更可靠的"初始化完毕"标志
    return waitFor(`document.querySelectorAll('#stat-strip .stat-chip').length>=9`, "reload init", 10000);
  }
  async function waitFor(expr, desc, ms = 9000) {
    const t0 = Date.now();
    while (Date.now() - t0 < ms) {
      try { if (await ev(expr)) return true; } catch (e) { /* 页面切换瞬时 */ }
      await sleep(200);
    }
    problems.push(`TIMEOUT 等待: ${desc}`);
    return false;
  }
  const step = (name, ok, extra = "") => {
    console.log(`${ok ? "[PASS]" : "[FAIL]"} ${name}${extra ? " | " + extra : ""}`);
    return !!ok;
  };
  let allPass = true;
  const check = (name, cond, extra) => { allPass = step(name, cond, extra) && allPass; return !!cond; };

  await send("Page.enable");
  await send("Runtime.enable");
  await send("Page.navigate", { url: BASE + "/" });
  await waitFor(`document.querySelector('#mode-badge').textContent.indexOf('规则模式')>=0`, "init");
  check("页面加载(规则模式)", true, await ev(`document.querySelector('#mode-badge').textContent`));

  /* ============ 链路A：冒烟 ============ */
  const smkTopic = `E2E_冒烟_${TS}`;
  await ev(`document.querySelector('#in-topic').value=${JSON.stringify(smkTopic)};
    document.querySelector('#in-held').value=${JSON.stringify(HELD_INPUT)};
    document.querySelector('#in-participants').value='张三,李四,王小明';
    document.querySelector('#in-raw').value='张三负责下周三之前把支付接口改完，李四负责尽快完成测试。'; true`);
  await ev(`document.querySelector('#btn-extract').click(); true`);
  check("抽取→确认面板出现", await waitFor(`!document.querySelector('#confirm-panel').hidden`, "confirm-panel"),
    await ev(`document.querySelector('#cp-task-count') ? document.querySelector('#cp-task-count').textContent : '(无计数)'`));
  check("确认面板任务>0", (await ev(`document.querySelectorAll('#cp-tasks .cp-task').length`)) > 0);
  await ev(`document.querySelector('#btn-confirm').click(); true`);
  await waitFor(`document.querySelector('#toast').textContent.indexOf('已保存')>=0`, "入库 toast");
  check("入库 toast 出现", (await ev(`document.querySelector('#toast').textContent`)).indexOf("已保存") >= 0);
  await sleep(3600);
  check("toast 自动隐藏([hidden]修复)", await ev(`document.querySelector('#toast').hidden`));

  await ev(`document.querySelector('[data-view="tasks"]').click(); true`);
  await waitFor(`document.querySelectorAll('#task-list .task-row:not(.head)').length>=1`, "任务行");
  check("任务列表渲染", (await ev(`document.querySelectorAll('#task-list .task-row:not(.head)').length`)) >= 1);
  await ev(`document.querySelector('#task-list [data-act="edit"]').click(); true`);
  check("编辑 dialog 打开", await waitFor(`!document.querySelector('#edit-mask').hidden && document.querySelector('#ed-title')`, "edit-dialog"));
  check("dialog 有 aria 标题", (await ev(`document.querySelector('#ed-title').textContent.length`)) > 0);
  await ev(`document.querySelector('#ed-cancel').click(); true`);
  await sleep(300);
  check("取消关闭 dialog", await ev(`document.querySelector('#edit-mask').hidden`));

  await ev(`document.querySelector('[data-view="meetings"]').click(); true`);
  await waitFor(`document.querySelectorAll('.meeting-row').length>=1`, "meeting-row");
  check("会议列表渲染", (await ev(`document.querySelectorAll('.meeting-row').length`)) >= 1);
  await ev(`[...document.querySelectorAll('.meeting-row')].find(r=>r.textContent.indexOf(${JSON.stringify(smkTopic)})>=0).click(); true`);
  check("会议详情渲染任务", await waitFor(`!document.querySelector('#meeting-detail').hidden && document.querySelectorAll('#md-tasks .task-row').length>=1`, "detail"));
  await ev(`document.querySelector('#md-review').click(); true`);
  check("回顾卡生成", await waitFor(`!document.querySelector('#md-review-out').hidden`, "review-out"));

  /* ============ 链路B：B3 放弃即删草稿 ============ */
  const nBefore = (await api("/api/meetings")).length;
  await ev(`document.querySelector('[data-view="input"]').click(); true`);
  await sleep(400);
  const drftTopic = `E2E_草稿_${TS}`;
  await ev(`document.querySelector('#in-topic').value=${JSON.stringify(drftTopic)};
    document.querySelector('#in-held').value=${JSON.stringify(HELD_INPUT)};
    document.querySelector('#in-raw').value='张三负责完成联调。'; true`);
  await ev(`document.querySelector('#btn-extract').click(); true`);
  await waitFor(`!document.querySelector('#confirm-panel').hidden`, "草稿 confirm-panel");
  const nDuring = (await api("/api/meetings")).length;
  check("抽取即建行(后端有草稿会议)", nDuring === nBefore + 1, `${nBefore}→${nDuring}`);
  await ev(`document.querySelector('#btn-clear').click(); true`);
  await waitFor(`document.querySelector('#confirm-panel').hidden`, "放弃后面板隐藏");
  await sleep(600);
  const nAfter = (await api("/api/meetings")).length;
  const ghost = (await api("/api/meetings")).some((m) => m.topic === drftTopic);
  check("放弃即删草稿会议(B3)", nAfter === nBefore && !ghost, `会议数 ${nDuring}→${nAfter}, 残留=${ghost}`);

  /* 空会删除：API 建空会 → 刷新 → 详情里 md-del 应可见 → 点击删除 */
  const emptyTopic = `E2E_空会_${TS}`;
  const mk = await mkMeeting(emptyTopic, HELD_INPUT.replace("T", " "), "无任务占位文本。");
  check("空会议已创建", !!mk.meeting_id);
  await reload();
  await ev(`document.querySelector('[data-view="meetings"]').click(); true`);
  await waitFor(`[...document.querySelectorAll('.meeting-row')].some(r=>r.textContent.indexOf(${JSON.stringify(emptyTopic)})>=0)`, "空会行");
  await ev(`[...document.querySelectorAll('.meeting-row')].find(r=>r.textContent.indexOf(${JSON.stringify(emptyTopic)})>=0).click(); true`);
  await waitFor(`!document.querySelector('#meeting-detail').hidden`, "空会 detail");
  check("0任务详情显示删除按钮", await waitFor(`!document.querySelector('#md-del').hidden`, "md-del 可见"));
  await ev(`document.querySelector('#md-del').click(); true`);
  await waitFor(`document.querySelector('#meeting-detail').hidden`, "detail 关闭");
  await sleep(500);
  const ghost2 = (await api("/api/meetings")).some((m) => m.topic === emptyTopic);
  check("空会议删除按钮生效(B3)", !ghost2, `残留=${ghost2}`);

  /* ============ 链路C：B1/B4/B6 修复回归（预置后刷新） ============ */
  const users = await api("/api/users");
  const zhang = users.find((u) => u.name === "张三");
  const li = users.find((u) => u.name === "李四");

  const odMt = await mkMeeting(`E2E_逾期_${TS}`, "2026-08-20 10:00", "张三负责支付接口改造，李四负责回归测试。");
  await confirmTasks(odMt.meeting_id, [
    { title: "逾期任务-支付接口改造", owner_id: zhang.id, owner_text: "张三", deadline: "2026-08-21 23:59:59", deadline_expr: "尽快", priority: "P1", action_type: "modify", source_text: "张三负责支付接口改造" },
    { title: "待确认任务-回归测试", owner_id: null, owner_text: "", deadline: "", deadline_expr: "", priority: "", action_type: "", source_text: "李四负责回归测试" },
  ]);
  const dueMt = await mkMeeting(`E2E_今日_${TS}`, TODAY + " 08:00", "李四负责今日交付测试报告。");
  await confirmTasks(dueMt.meeting_id, [
    { title: "今日到期-测试报告", owner_id: li.id, owner_text: "李四", deadline: `${TODAY} 23:59:59`, deadline_expr: "今天", priority: "", action_type: "", source_text: "李四负责今日交付测试报告" },
  ]);
  await reload(); // 刷新让前端拉到全部新数据(真实用户 F5 路径)

  // 全部状态：应见 ≥5 行(冒烟2 + 逾期1 + 待确认1 + 今日1)
  await ev(`document.querySelector('[data-view="tasks"]').click(); true`);
  await waitFor(`document.querySelectorAll('#task-list .task-row:not(.head)').length>=5`, "全量任务5条");
  const allN = await ev(`document.querySelectorAll('#task-list .task-row:not(.head)').length`);
  check("预置任务全部可见(全量)", allN >= 5, `${allN} 行`);

  // B1a：下拉 __overdue → 应只留逾期 1 行（等它不再含待确认任务才算筛选完成）
  await ev(`document.querySelector('#f-status').value='__overdue'; document.querySelector('#f-status').dispatchEvent(new Event('change')); true`);
  await waitFor(`document.querySelector('#task-list').textContent.indexOf('逾期任务-支付接口改造')>=0 && document.querySelector('#task-list').textContent.indexOf('待确认任务-回归测试')<0`, "overdue 列表");
  const odTxt = await ev(`document.querySelector('#task-list').textContent`);
  const odRows = await ev(`document.querySelectorAll('#task-list .task-row:not(.head)').length`);
  check("B1 __overdue 下拉真筛选(非空态)", odRows >= 1 && odTxt.indexOf("逾期任务-支付接口改造") >= 0 && odTxt.indexOf("暂无匹配") < 0, `${odRows} 行`);
  check("B1 __overdue 只含逾期任务", odRows === 1 && odTxt.indexOf("待确认任务-回归测试") < 0, `${odRows} 行`);
  // B4：逾期标注 ≥1 天
  const odMark = odTxt.match(/逾期\s*(\d+)\s*天/);
  check("B4 逾期天数标注≥1天", !!odMark && parseInt(odMark[1], 10) >= 1, odMark ? odMark[0] : "无标注");

  // B1b：下拉 __unconfirmed → 应只留待确认 1 行
  await ev(`document.querySelector('#f-status').value='__unconfirmed'; document.querySelector('#f-status').dispatchEvent(new Event('change')); true`);
  const ucOk = await waitFor(`document.querySelector('#task-list').textContent.indexOf('待确认任务-回归测试')>=0 && document.querySelector('#task-list').textContent.indexOf('逾期任务-支付接口改造')<0`, "unconfirmed 列表");
  if (!ucOk) {
    console.log("  [DIAG-B1b] STATE.filters=", JSON.stringify(await ev(`STATE.filters`)));
    console.log("  [DIAG-B1b] select.value=", JSON.stringify(await ev(`document.querySelector('#f-status').value`)));
    console.log("  [DIAG-B1b] list=", JSON.stringify((await ev(`document.querySelector('#task-list').textContent`)).slice(0, 200)));
  }
  const ucTxt = await ev(`document.querySelector('#task-list').textContent`);
  const ucRows = await ev(`document.querySelectorAll('#task-list .task-row:not(.head)').length`);
  check("B1 __unconfirmed 下拉真筛选", ucRows === 1 && ucTxt.indexOf("待确认任务-回归测试") >= 0 && ucTxt.indexOf("逾期任务-支付接口改造") < 0, `${ucRows} 行`);

  // B6：重置 → 今日到期 chip 计数>0 → 点击 → 真筛选
  await ev(`document.querySelector('#btn-reset-filter').click(); true`);
  await sleep(800);
  const dueChip = await ev(`(()=>{const c=document.querySelector('#stat-strip [data-kind="due"]'); return c ? {n:c.dataset.n} : null;})()`);
  check("B6 今日到期 chip 计数>0(刷新后)", !!dueChip && Number(dueChip.n) >= 1, JSON.stringify(dueChip));
  await ev(`document.querySelector('#stat-strip [data-kind="due"]').click(); true`);
  await waitFor(`document.querySelector('#task-list').textContent.indexOf('今日到期-测试报告')>=0 && document.querySelector('#task-list').textContent.indexOf('逾期任务-支付接口改造')<0`, "due_today 列表");
  const dueTxt = await ev(`document.querySelector('#task-list').textContent`);
  const dueRows = await ev(`document.querySelectorAll('#task-list .task-row:not(.head)').length`);
  check("B6 今日到期 chip 真筛选", dueRows >= 1 && dueTxt.indexOf("今日到期-测试报告") >= 0 && dueTxt.indexOf("暂无匹配") < 0 && dueTxt.indexOf("逾期任务-支付接口改造") < 0, `${dueRows} 行`);

  console.log("\n===== UI E2E v3 汇总 =====");
  if (problems.length) {
    console.log(`运行时问题 ${problems.length} 条:`);
    problems.forEach((p) => console.log(" - " + p.slice(0, 240)));
  } else {
    console.log("运行时问题: 0");
  }
  console.log(allPass ? "ALL UI E2E v3 PASS" : "UI E2E v3 HAS FAILURES");
  ws.close();
  process.exit(allPass && !problems.length ? 0 : 1);
}
main().catch((e) => { console.error("e2e failed:", e.message); process.exit(2); });
