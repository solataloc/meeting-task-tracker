/* MTT UI 运行时探针：经 CDP 打开页面，捕获 console 错误/未捕获异常/网络失败。
 * 用法：先启动 chrome --headless=new --remote-debugging-port=9222 about:blank
 *       node tests/cdp_probe.js [url] [wait_ms]
 * 退出码：0=无 JS 错误；1=发现错误
 */
"use strict";
const url = process.argv[2] || "http://127.0.0.1:8765/";
const waitMs = parseInt(process.argv[3] || "5000", 10);

async function main() {
  const list = await (await fetch("http://127.0.0.1:9222/json/list")).json();
  const page = list.find((t) => t.type === "page");
  if (!page) throw new Error("no page target");
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  let id = 0;
  const pending = new Map();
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
      if (m.error) p.rej(new Error(m.error.message));
      else p.res(m.result);
    }
  };
  await new Promise((res) => (ws.onopen = res));

  const problems = [];
  ws.addEventListener("message", (ev) => {
    const m = JSON.parse(ev.data);
    if (m.method === "Runtime.exceptionThrown") {
      const d = m.params.exceptionDetails;
      problems.push(`EXCEPTION: ${d.text} ${(d.exception && d.exception.description) || ""} @${d.url || ""}:${d.lineNumber}`);
    } else if (m.method === "Runtime.consoleAPICalled" && ["error", "warning"].includes(m.params.type)) {
      const txt = m.params.args.map((a) => a.value || a.description || "").join(" ");
      problems.push(`CONSOLE.${m.params.type}: ${txt}`);
    } else if (m.method === "Log.entryAdded" && ["error", "warning"].includes(m.params.entry.level)) {
      problems.push(`LOG.${m.params.entry.level}: ${m.params.entry.text}`);
    } else if (m.method === "Network.loadingFailed") {
      problems.push(`NET: ${m.params.errorText} ${m.params.blockedReason || ""}`);
    }
  });

  await send("Page.enable");
  await send("Runtime.enable");
  await send("Log.enable");
  await send("Network.enable");
  await send("Page.navigate", { url });
  await new Promise((r) => setTimeout(r, waitMs));

  // 冒烟点：确认核心元素被 JS 填充（init 链路成功）
  const state = await send("Runtime.evaluate", {
    expression: `JSON.stringify({
      modeBadge: (document.querySelector('#mode-badge')||{}).textContent,
      statChips: document.querySelectorAll('#stat-strip .stat-chip').length,
      taskViews: document.querySelectorAll('main.view').length,
      confirmHidden: document.querySelector('#confirm-panel').hidden,
      maskHidden: document.querySelector('#edit-mask').hidden,
      toastHidden: document.querySelector('#toast').hidden
    })`,
    returnByValue: true,
  });
  console.log("STATE:", state.result.value);
  if (problems.length) {
    console.log("PROBLEMS(" + problems.length + "):");
    problems.forEach((p) => console.log(" - " + p.slice(0, 300)));
  } else {
    console.log("PROBLEMS: 0 (无 JS 运行时错误)");
  }
  ws.close();
  process.exit(problems.length ? 1 : 0);
}
main().catch((e) => { console.error("probe failed:", e.message); process.exit(2); });
