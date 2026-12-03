/* V17E-PLAIN-WORDING: 设置面板字段标签去英文术语（2026-09-28） */
/* V17-PLAIN-WORDING: 界面文案改为通俗书面语（2026-09-28 用户要求） */
/* ==========================================================================
   MTT V3 · 会议任务助手 前端
   纪律：
   1) 单一状态源 —— 筛选/列表/统计卡/提醒条全部由 STATE 派生，杜绝 UI 与数据不同步（F8）
   2) 无死按钮 —— 每个可见可点控件必须有实现（F1/F2）
   3) 四态兜底 —— 每屏 loading / empty / error / disabled 齐全（F7）
   4) 应用内确认 —— 不使用 window.confirm（F5）
   ========================================================================== */
'use strict';

/* ---------------------------------------------------------------- 基础工具 */
const $ = (sel, root) => (root || document).querySelector(sel);
const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

function escapeHtml(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

/** 图标：引用 index.html 顶部 icon sprite（<symbol id="i-…">），不重复内联路径 */
const IC = n => `<svg class="icon" aria-hidden="true"><use href="#i-${n}"/></svg>`;

const STATUS_TEXT = {
  pending: '待确认', todo: '待开始', doing: '进行中',
  done: '已完成', blocked: '阻塞', cancelled: '已取消',
};
const CONF_TEXT = { high: '高', medium: '中', low: '低' };

function statusHtml(t) {
  if (t.is_overdue) {
    return `<span class="st st-overdue"><i class="dot"></i><span class="st-text">逾期 ${t.days_overdue} 天</span></span>`;
  }
  const st = t.status || 'todo';
  return `<span class="st st-${st}"><i class="dot"></i><span class="st-text">${STATUS_TEXT[st] || st}</span></span>`;
}

/** datetime-local 的值统一成 'YYYY-MM-DD HH:MM:SS'。
 *  控件可能返回到分（无秒）或到秒（step=1），只在缺秒时补 :00（F9）。 */
function toDeadline(v) {
  if (!v) return null;
  const s = v.replace('T', ' ').trim();
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(s)) return s + ':00';
  if (/^\d{4}-\d{2}-\d{2}$/.test(s)) return s + ' 23:59:59';
  return s.length > 19 ? s.slice(0, 19) : s;
}

function fmtDeadline(t) {
  if (!t.deadline) return '<span class="muted">未定</span>';
  const s = String(t.deadline);
  return `<span class="mono">${escapeHtml(s.slice(5, 16))}</span>`;
}

/* ---------------------------------------------------------------- HTTP */
/**
 * 按后端配置推导「合理的前端等待上限」。
 * 上游最坏要等满 read timeout（health.llm.timeout，默认 180s）才降级，
 * 前端必须给足余量，否则会出现「前端报失败、后端还在跑」的假失败。
 * 熔断打开时后端秒回本地结果，用不到这个上限。
 */
function llmWaitMs(extraSec) {
  const t = (STATE.health && STATE.health.llm && STATE.health.llm.timeout) || 180;
  return (Number(t) + (extraSec == null ? 45 : extraSec)) * 1000;
}

async function api(path, opts) {
  const o = Object.assign({ headers: {} }, opts || {});
  const timeoutMs = o.timeoutMs;
  delete o.timeoutMs;
  if (o.body && typeof o.body !== 'string') {
    o.body = JSON.stringify(o.body);
    o.headers['Content-Type'] = 'application/json';
  }
  let timer = null;
  if (timeoutMs && typeof AbortController !== 'undefined') {
    const ac = new AbortController();
    o.signal = ac.signal;
    timer = setTimeout(() => ac.abort(), timeoutMs);
  }
  let res;
  try {
    res = await fetch(path, o);
  } catch (e) {
    // AbortError 是「我们主动掐断」，后端多半仍在继续跑。必须与「网络断开」
    // 区分开，否则用户会去重启服务，而后端其实好好地等着上游。
    const aborted = e && (e.name === 'AbortError' || e.code === 20);
    const err = new Error(aborted ? 'timeout' : 'network');
    err.kind = aborted ? 'timeout' : 'network';
    throw err;
  } finally {
    if (timer) clearTimeout(timer);
  }
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch (e) { data = text; }
  if (!res.ok) {
    const err = new Error((data && data.error) || ('HTTP ' + res.status));
    err.status = res.status;
    err.kind = res.status >= 500 ? 'server' : 'client';
    err.body = data;
    throw err;
  }
  return data;
}

function errText(e) {
  if (e.kind === 'network') return '网络断开，请检查本机服务是否在运行';
  if (e.kind === 'timeout') {
    return '等待时间过长：模型服务一直没有回应，服务器可能还在处理。'
      + '可以稍后到「会议回顾 → 草稿箱」查看结果，或先关掉真实模型，改用本地规则识别。';
  }
  if (e.kind === 'server') return '服务异常（500）：' + e.message;
  return e.message;
}

/* ---------------------------------------------------------------- Toast */
function toast(msg, kind) {
  const host = $('#toast-host');
  const el = document.createElement('div');
  el.className = 'toast' + (kind ? ' is-' + kind : '');
  el.textContent = msg;
  host.appendChild(el);
  setTimeout(() => {
    el.style.transition = 'opacity .18s ease';
    el.style.opacity = '0';
    setTimeout(() => el.remove(), 200);
  }, 2500);
}

/* ---------------------------------------------------------------- 对话框 */
const Dialog = (() => {
  let lastFocus = null;
  // V10：关闭回调。点 X / 按 Esc / 点遮罩 / 程序调用 close() 四条路径都汇聚
  // 到这里，所以「关闭弹窗后渲染留痕条」只需挂这一个出口即可全覆盖。
  let closeCb = null;

  function close() {
    const host = $('#dialog-host');
    host.innerHTML = '';
    document.removeEventListener('keydown', onKey, true);
    if (lastFocus && lastFocus.focus) lastFocus.focus();
    lastFocus = null;
    const cb = closeCb;
    closeCb = null;
    if (cb) {
      // 回调异常不得连带吞掉 close 本身的收尾工作
      try { cb(); } catch (e) { console.error('[dialog] onClose 回调异常', e); }
    }
  }

  function onKey(ev) {
    if (ev.key === 'Escape') { ev.stopPropagation(); close(); return; }
    if (ev.key !== 'Tab') return;
    // 焦点圈闭（F：Esc 关闭、焦点不逃逸）
    const focusables = $$('#dialog-host button, #dialog-host input, #dialog-host select, #dialog-host textarea, #dialog-host [tabindex]:not([tabindex="-1"])')
      .filter(el => !el.disabled && el.offsetParent !== null);
    if (!focusables.length) return;
    const first = focusables[0], last = focusables[focusables.length - 1];
    if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
    else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
  }

  /**
   * open({title, body, footer, onMount, width, onClose})
   * body/footer 为 HTML 字符串；onMount(root) 用于绑定事件；
   * onClose() 在任何关闭路径后触发（V10：用于渲染待确认留痕）。
   */
  function open(opt) {
    const host = $('#dialog-host');
    lastFocus = document.activeElement;
    // 直接 open 会顶掉上一层内容。旧回调若不兑现，外部状态机会永远停在
    // 「面板还开着」——弹窗已经没了，但代码以为还在。所以先兑现再覆盖。
    if (closeCb) {
      const prev = closeCb;
      closeCb = null;
      try { prev(); } catch (e) { console.error('[dialog] onClose 回调异常', e); }
    }
    closeCb = typeof opt.onClose === 'function' ? opt.onClose : null;
    host.innerHTML = `
      <div class="mask" data-dlg-mask>
        <div class="dialog" role="dialog" aria-modal="true" ${opt.width ? `style="width:${opt.width}px"` : ''}>
          <div class="dialog-head">
            <h3>${escapeHtml(opt.title || '')}</h3>
            <button class="dialog-close" type="button" data-dlg-close aria-label="关闭">×</button>
          </div>
          <div class="dialog-body">${opt.body || ''}</div>
          ${opt.footer ? `<div class="dialog-foot">${opt.footer}</div>` : ''}
        </div>
      </div>`;
    const root = $('.dialog', host);
    $('[data-dlg-close]', root).addEventListener('click', close);
    $('[data-dlg-mask]', host).addEventListener('mousedown', ev => {
      if (ev.target === ev.currentTarget) close();
    });
    document.addEventListener('keydown', onKey, true);
    if (opt.onMount) opt.onMount(root);
    const focusTarget = $('[data-autofocus]', root) || $('button, input, select', root);
    if (focusTarget) focusTarget.focus();
    return { root, close };
  }

  /** 应用内确认组件，替代 window.confirm（F5） */
  function confirm(opt) {
    return new Promise(resolve => {
      let done = false;
      const finish = v => { if (!done) { done = true; close(); resolve(v); } };
      const dlg = open({
        title: opt.title || '确认操作',
        body: `<p class="muted-2">${escapeHtml(opt.message || '')}</p>`,
        footer: `
          <button class="btn" type="button" data-dlg-cancel>取消</button>
          <button class="${opt.danger ? 'btn btn-danger' : 'btn btn-primary'}" type="button"
                  data-dlg-ok data-autofocus>${escapeHtml(opt.okText || '确认')}</button>`,
      });
      $('[data-dlg-cancel]', dlg.root).addEventListener('click', () => finish(false));
      $('[data-dlg-ok]', dlg.root).addEventListener('click', () => finish(true));
      // 关闭即取消，避免"点了没反应"
      const host = $('#dialog-host');
      const mask = $('[data-dlg-mask]', host);
      // 必须判 target：不判的话，点「确认」按钮时 mousedown 会从按钮冒泡到
      // 遮罩，抢先把 promise 结算成「取消」——弹窗照样关闭，用户以为操作生效，
      // 实际什么都没做。这比"点了没反应"更难查，因为界面是有反馈的。
      mask.addEventListener('mousedown', (ev) => {
        if (ev.target === ev.currentTarget) finish(false);
      }, { once: true });
    });
  }

  return { open, close, confirm };
})();

/* ---------------------------------------------------------------- 片段 */
const loadingHtml = (rows) => Array.from({ length: rows || 3 }).map(() =>
  `<div style="padding:var(--sp-4) var(--sp-5);border-bottom:1px solid var(--line)">
     <div class="skeleton" style="width:38%"></div>
   </div>`).join('');

function emptyHtml(title, desc, actionHtml) {
  return `<div class="empty">
    <div class="empty-title">${escapeHtml(title)}</div>
    <div>${escapeHtml(desc || '')}</div>
    ${actionHtml || ''}
  </div>`;
}

function errorHtml(msg, retryId) {
  return `<div class="error-box">
    <span>${escapeHtml(msg)}</span><div class="spacer"></div>
    <button class="btn btn-sm" type="button" data-retry="${escapeHtml(retryId || '')}">重试</button>
  </div>`;
}

/* ---------------------------------------------------------------- 全局状态 */
const STATE = {
  view: 'workbench',
  taskMode: 'list',    // 'list' | 'board'（任务视图切换）
  users: [],
  meetings: [],
  tasks: [],
  stats: null,
  filter: { status: '', owner_id: '', meeting_id: '', overdue: false, due_today: false, keyword: '' },
  cp: null,          // 确认面板载荷
  cpDraft: null,     // 确认面板草稿（含 _removed / _edited）
  health: null,
  picked: new Set(),   // V11：任务列表里已勾选的任务 id（吸底批量操作的数据源）
};

/* ---------------------------------------------------------------- 视图切换 */
function setView(name, opts) {
  STATE.view = name;
  $$('.view').forEach(v => v.classList.toggle('is-active', v.dataset.view === name));
  $$('.nav-item').forEach(b => b.classList.toggle('is-active', b.dataset.view === name));
  $$('.tab-item').forEach(b => b.classList.toggle('is-active', b.dataset.view === name));
  if (!(opts && opts.silent)) location.hash = '#/' + name;
  if (name === 'tasks') renderTasks();
  if (name === 'meetings') { loadMeetings(); loadDrafts(); }
  if (name === 'workbench') loadWorkbench();
  if (name === 'rules') prepareRulesView();
  window.scrollTo({ top: 0 });
}

/* ---------------------------------------------------------------- 工作台 */
async function loadWorkbench() {
  const day = new Date();
  $('#wb-date').textContent = day.toLocaleDateString('zh-CN', {
    year: 'numeric', month: 'long', day: 'numeric', weekday: 'long',
  });
  const listHost = $('#wb-list-host');
  const tlHost = $('#wb-timeline-host');
  if (!listHost.dataset.loaded) listHost.innerHTML = loadingHtml(3);
  if (!tlHost.dataset.loaded) tlHost.innerHTML = loadingHtml(2);

  try {
    const [stats, rem, notif] = await Promise.all([
      api('/api/stats'), api('/api/reminders'), api('/api/notifications?limit=8'),
    ]);
    STATE.stats = stats;
    $('#st-due-today').textContent = stats.due_today;
    $('#st-overdue').textContent = stats.overdue;
    $('#st-doing').textContent = stats.doing;
    $('#st-pending').textContent = stats.pending;
    // 「全部」= 不施加任何筛选，故取总数。它和右侧三个 chip 是同一层语义
    // （都是"点进去看哪一批"），不与下方「N 条逾期 · M 条今日到期」重复。
    const stAll = $('#st-all');
    if (stAll) stAll.textContent = stats.total;
    $('#nav-badge-tasks').textContent = stats.total || '';
    $('#nav-badge-workbench').textContent = (stats.overdue + stats.due_today) || '';
    $('#reminder-count').textContent = (notif.unread || 0) ? ` ${notif.unread}` : '';

    const overdue = rem.overdue || [];
    const due = (rem.due_today || []).filter(t => !overdue.some(o => o.id === t.id));
    const rows = overdue.concat(due).slice(0, 12);
    $('#wb-list-count').textContent = `${overdue.length} 条逾期 · ${due.length} 条今日到期`;

    listHost.dataset.loaded = '1';
    if (!rows.length) {
      listHost.innerHTML = emptyHtml('没有需要处理的任务',
        '当前没有逾期或今日到期的任务。',
        '<button class="btn" type="button" data-goto="new">导入一场会议</button>');
    } else {
      // 逾期项已由上面的排序置顶（overdue.concat(due)），首行就是焦点本身
      listHost.innerHTML = `<div class="rows">`
        + rows.map((t, i) => taskRowHtml(t, { focus: i === 0 })).join('')
        + `</div>`;
    }

    tlHost.dataset.loaded = '1';
    const items = notif.items || [];
    tlHost.innerHTML = items.length
      ? `<div class="timeline">${items.map(n => `
          <div class="tl-item">
            <span class="tl-time">${escapeHtml((n.at || '').slice(5, 16))}</span>
            <span class="tl-body">
              ${escapeHtml(n.title || '提醒')}
              <span class="tag">· ${escapeHtml(n.channel_label || n.channel || '')}</span>
              ${n.result !== 'ok' ? `<span class="tag num">· ${escapeHtml(n.result_label || n.result || '')}</span>` : ''}
              ${n.reason ? `<span class="muted"> ${escapeHtml(n.reason)}</span>` : ''}
            </span>
          </div>`).join('')}</div>`
      : emptyHtml('暂无提醒记录', '点右上角「立即扫描」可按当前规则跑一次提醒。');
  } catch (e) {
    listHost.innerHTML = errorHtml(errText(e), 'workbench');
    tlHost.innerHTML = '';
  }
  renderChannelBanner();
}

function renderChannelBanner() {
  const host = $('#wb-banner-host');
  const h = STATE.health;
  if (!h) { host.innerHTML = ''; return; }
  if (h.channels_configured === 0) {
    host.innerHTML = `<div class="banner is-warn">
      <span class="banner-title">提醒方式未配置</span>
      <span class="muted-2">当前只发站内提醒，企微和邮件不会收到消息。</span>
      <div class="spacer"></div>
      <button class="btn-link" type="button" data-open-settings>去配置</button>
    </div>`;
  } else {
    host.innerHTML = '';
  }
}

/* ---------------------------------------------------------------- 任务行 */
/**
 * 任务行。
 * opts.selectable —— 行首渲染勾选框。只有「任务管理 · 列表」需要批量操作；
 *   工作台的今日队列不渲染，避免在以浏览为主的场景里误触勾选。
 * opts.focus      —— 标记为队列首行。原实现在队列上方单开一张 hero 卡
 *   复述首行内容（同一事实说两遍），V11 删掉 hero，焦点由首行自身承载。
 */
function taskRowHtml(t, opts) {
  const sel = !!(opts && opts.selectable);
  const cls = 'row'
    + (opts && opts.focus ? ' is-focus' : '')
    + (t.is_overdue ? ' is-overdue' : '');
  const pick = sel
    ? `<label class="row-check" title="选择这条任务">
        <input type="checkbox" data-pick="${t.id}"${STATE.picked.has(String(t.id)) ? ' checked' : ''}
               aria-label="选择任务：${escapeHtml(t.title)}">
      </label>`
    : '';
  return `<div class="${cls}" data-task-id="${t.id}">
    ${pick}
    <div class="col-title">
      ${statusHtml(t)}
      <button class="btn-link row-title" type="button" data-open-task="${t.id}"
              title="${escapeHtml(t.title)}">${escapeHtml(t.title)}</button>
      ${t.priority ? `<span class="prio ${t.priority === 'P0' ? 'is-p0' : ''}">${escapeHtml(t.priority)}</span>` : ''}
      <span class="row-sub ellip">${escapeHtml(t.meeting_topic || '')}</span>
    </div>
    <div class="row-meta ellip" data-label="负责人">${escapeHtml(t.owner_name || '待确认')}</div>
    <div class="row-deadline ${t.is_overdue ? 'is-overdue' : ''}" data-label="截止">${fmtDeadline(t)}</div>
    <div class="col-actions">
      ${t.status !== 'done' ? `<button class="btn btn-sm" type="button" data-done="${t.id}">完成</button>` : ''}
      <button class="btn btn-sm" type="button" data-open-task="${t.id}">详情</button>
    </div>
  </div>`;
}

/* ---------------------------------------------------------------- 任务管理 */
async function loadTasks() {
  const p = new URLSearchParams();
  const f = STATE.filter;
  if (f.status) p.set('status', f.status);
  if (f.owner_id) p.set('owner_id', f.owner_id);
  if (f.meeting_id) p.set('meeting_id', f.meeting_id);
  if (f.overdue) p.set('overdue', '1');
  // V11 修正：due_today 此前只被赋值、从不参与查询 —— 点「今日到期」
  // 看到的是全部任务。后端 /api/tasks 早已支持该参数（app.py:1118），
  // 这里补上传递即可，后端零改动。
  if (f.due_today) p.set('due_today', '1');
  if (f.keyword) p.set('q', f.keyword);
  STATE.tasks = await api('/api/tasks?' + p.toString());
  renderTasks();
}

function renderTasks() {
  const host = $('#task-list-host');
  if (!STATE.tasks) {
    host.innerHTML = loadingHtml(4);
    renderBoard([]);
    syncTaskModeUI();
    syncBulkBar();
    return;
  }
  const rows = STATE.tasks.slice().sort((a, b) => {
    const rank = t => (t.is_overdue ? 0 : (t.status === 'doing' ? 1 : (t.status === 'todo' ? 2 : 3)));
    return rank(a) - rank(b) || String(a.deadline || '').localeCompare(String(b.deadline || ''));
  });
  const parts = [];
  if (STATE.filter.status) parts.push(STATUS_TEXT[STATE.filter.status] || STATE.filter.status);
  if (STATE.filter.owner_id) {
    const u = STATE.users.find(x => String(x.id) === String(STATE.filter.owner_id));
    if (u) parts.push(u.name);
  }
  if (STATE.filter.meeting_id) {
    const m = STATE.meetings.find(x => String(x.id) === String(STATE.filter.meeting_id));
    if (m) parts.push(m.topic);
  }
  if (STATE.filter.overdue) parts.push('仅逾期');
  if (STATE.filter.due_today) parts.push('仅今日到期');
  if (STATE.filter.keyword) parts.push('“' + STATE.filter.keyword + '”');
  $('#task-list-count').textContent =
    `${rows.length} 条` + (parts.length ? ' · 筛选：' + parts.join(' / ') : '');
  $('#f-active-tag').textContent = parts.length ? '已筛选：' + parts.join(' / ') : '';

  host.innerHTML = rows.length
    ? `<div class="rows">${rows.map(t => taskRowHtml(t, { selectable: true })).join('')}</div>`
    : emptyHtml('没有符合条件的任务',
      STATE.filter.status || STATE.filter.owner_id || STATE.filter.overdue
      || STATE.filter.due_today || STATE.filter.keyword
        ? '换个筛选条件试试。' : '先导入一场会议纪要，识别后即可生成任务。',
      '<button class="btn" type="button" data-goto="new">新建会议</button>');
  renderBoard(rows);
  syncTaskModeUI();

  // 勾选集按当前列表收敛：改了筛选之后仍然留在集合里的 id 已不可见，
  // 留着会让「已选 3 件」与实际能看到的行数对不上（对不上账 = 假反馈）。
  const visible = new Set(rows.map(t => String(t.id)));
  let dropped = 0;
  STATE.picked.forEach(id => { if (!visible.has(id)) { STATE.picked.delete(id); dropped += 1; } });
  if (dropped) console.info(`[bulk] 已清除 ${dropped} 条不在当前筛选结果中的勾选`);
  syncBulkBar();
}

/* -------------------- 任务看板（列表 ⇄ 看板 由 STATE.taskMode 驱动） ---------- */
const BOARD_COLS = [
  { key: 'open',  title: '待处理', match: t => t.status === 'pending' || t.status === 'todo' },
  { key: 'doing', title: '进行中', match: t => t.status === 'doing' || t.status === 'blocked' },
  { key: 'done',  title: '已完成', match: t => t.status === 'done' || t.status === 'cancelled' },
];

function renderBoard(rows) {
  const host = $('#task-board-host');
  if (!host) return;
  const src = rows || STATE.tasks || [];
  host.innerHTML = BOARD_COLS.map(col => {
    const items = src.filter(col.match);
    const cards = items.length
      ? items.map(taskCardHtml).join('')
      : '<div class="board-empty">无</div>';
    return `<div class="board-col">
      <div class="board-col__head">
        <span>${col.title}</span>
        <span class="board-col__count">${items.length}</span>
      </div>
      <div style="display:flex;flex-direction:column;gap:var(--sp-2)">${cards}</div>
    </div>`;
  }).join('');
}

function taskCardHtml(t) {
  const overdue = t.is_overdue ? ' is-overdue' : '';
  const prio = t.priority
    ? `<span class="prio ${t.priority === 'P0' ? 'is-p0' : ''}">${escapeHtml(t.priority)}</span>` : '';
  const dl = t.is_overdue
    ? `<span class="st st-overdue"><i class="dot"></i><span class="st-text">逾期 ${t.days_overdue} 天</span></span>`
    : (t.deadline
        ? `<span class="mono">${escapeHtml(String(t.deadline).slice(5, 16))}</span>`
        : '<span class="muted-2">未定</span>');
  return `<button class="kan-card${overdue}" type="button" data-open-task="${t.id}" title="${escapeHtml(t.title)}">
    <span class="kan-card__row">${statusHtml(t)}${prio}</span>
    <span class="kan-card__title">${escapeHtml(t.title)}</span>
    <span class="kan-card__meta">
      <span class="ellip">${escapeHtml(t.owner_name || '待确认')}</span>
      ${dl}
    </span>
  </button>`;
}

/** 列表/看板切换按钮与容器的激活态同步（单一状态源 STATE.taskMode） */
function syncTaskModeUI() {
  const isBoard = STATE.taskMode === 'board';
  const listBtn = $('#btn-task-list');
  const boardBtn = $('#btn-task-board');
  if (listBtn) { listBtn.classList.toggle('is-active', !isBoard); listBtn.setAttribute('aria-pressed', String(!isBoard)); }
  if (boardBtn) { boardBtn.classList.toggle('is-active', isBoard); boardBtn.setAttribute('aria-pressed', String(isBoard)); }
  const listCard = $('#task-list-card');
  const boardHost = $('#task-board-host');
  if (listCard) listCard.classList.toggle('hidden', isBoard);
  if (boardHost) boardHost.classList.toggle('hidden', !isBoard);
}

/** 筛选状态同步：select / 按钮 / 列表 / 统计卡 全部反映同一份 STATE（F8） */
function syncFilterUI() {
  $('#f-status').value = STATE.filter.status;
  $('#f-owner').value = STATE.filter.owner_id;
  $('#f-meeting').value = STATE.filter.meeting_id;
  // V11：筛选条压成一行 chips 后，「仅看逾期」用 .chip-toggle 的 aria-pressed
  // 表达选中态。原来借用 .btn-primary（实心近黑），在一排 30px 的轻量控件里
  // 视觉重量突兀，且「重置筛选」也是按钮，两种按钮语义容易混淆。
  const od = $('#f-overdue');
  od.setAttribute('aria-pressed', STATE.filter.overdue ? 'true' : 'false');
  // V11 修正：对称闸门 —— 「仅看逾期」有一道可点可见的开关，
  // 「仅看今日到期」也必须有一道，否则条件静默生效，
  // 用户看不出任务为什么变少了。
  const dt = $('#f-due');
  if (dt) dt.setAttribute('aria-pressed', STATE.filter.due_today ? 'true' : 'false');
  $('#q-search').value = STATE.filter.keyword;
  syncBulkBar();
}

/* ---------------------------------------------------------------- 任务详情 */
async function openTaskDialog(id) {
  let task;
  try {
    task = await api('/api/tasks/' + id);
  } catch (e) { toast(errText(e), 'error'); return; }
  const overdue = task.is_overdue
    ? `<span class="st st-overdue"><i class="dot"></i><span class="st-text">已逾期 ${task.days_overdue} 天</span></span>`
    : '';

  const body = `
    <dl class="kv" style="margin-bottom:var(--sp-5)">
      <dt>状态</dt><dd>${statusHtml(task)} ${overdue}</dd>
      <dt>负责人</dt><dd>${escapeHtml(task.owner_name || '待确认')}${task.owner_confirmed ? '' : ' <span class="muted">（未确认，不参与统计与提醒）</span>'}</dd>
      <dt>截止</dt><dd>${task.deadline ? escapeHtml(task.deadline) : '<span class="muted">未定</span>'}${task.deadline_expr ? ` <span class="tag">原文：${escapeHtml(task.deadline_expr)}</span>` : ''}</dd>
      <dt>来源</dt><dd class="muted-2">${escapeHtml(task.meeting_topic || '')} · ${escapeHtml((task.meeting_held_at || '').slice(0, 16))}</dd>
      <dt>优先级</dt><dd>${task.priority ? escapeHtml(task.priority) : '<span class="muted">未定</span>'}</dd>
    </dl>

    <div class="field" style="margin-bottom:var(--sp-5)">
      <label for="td-title">任务标题</label>
      <input class="input" id="td-title" type="text" value="${escapeHtml(task.title)}">
    </div>

    <div class="grid-2" style="margin-bottom:var(--sp-5)">
      <div class="field">
        <label for="td-owner">负责人</label>
        <select class="select" id="td-owner">
          <option value="">待确认</option>
          ${STATE.users.map(u => `<option value="${u.id}" ${task.owner_id === u.id ? 'selected' : ''}>${escapeHtml(u.name)}</option>`).join('')}
        </select>
      </div>
      <div class="field">
        <label for="td-deadline">截止时间</label>
        <input class="input" id="td-deadline" type="datetime-local" step="1"
               value="${task.deadline ? task.deadline.replace(' ', 'T').slice(0, 19) : ''}">
      </div>
    </div>

    <div style="display:flex;gap:var(--sp-2);flex-wrap:wrap;margin-bottom:var(--sp-5)">
      ${['todo', 'doing', 'done', 'blocked', 'cancelled'].map(s =>
        `<button class="btn btn-sm ${task.status === s ? 'btn-primary' : ''}" type="button" data-set-status="${s}">${STATUS_TEXT[s]}</button>`).join('')}
    </div>

    <div class="field" style="margin-bottom:var(--sp-5)">
      <label for="td-progress">进度 <span class="tag num" id="td-progress-val">${task.progress || 0}%</span></label>
      <input class="slider" id="td-progress" type="range" min="0" max="100" step="5" value="${task.progress || 0}">
    </div>

    <div class="field" style="margin-bottom:var(--sp-5)">
      <label for="td-delay">延期原因</label>
      <input class="input" id="td-delay" type="text" placeholder="逾期或延期时登记原因"
             value="${escapeHtml(task.delay_reason || '')}">
    </div>

    <div class="field" style="margin-bottom:var(--sp-5)">
      <label for="td-comment">追加评论</label>
      <div style="display:flex;gap:var(--sp-2)">
        <input class="input" id="td-comment" type="text" placeholder="输入后按回车提交">
        <button class="btn" type="button" data-add-comment>提交</button>
      </div>
    </div>

    <div class="section-head"><h2>提醒记录</h2></div>
    <div class="timeline" id="td-receipts" style="margin-bottom:var(--sp-5)">${loadingHtml(2)}</div>

    <div class="section-head"><h2>变更历史</h2></div>
    <div class="timeline" id="td-events" style="margin-bottom:var(--sp-2)">${loadingHtml(2)}</div>`;

  Dialog.open({
    title: '任务 #' + task.id,
    body,
    width: 560,
    footer: `
      <button class="btn btn-danger" type="button" data-del-task>删除任务</button>
      <div class="spacer"></div>
      <button class="btn" type="button" data-dlg-close>取消</button>
      <button class="btn btn-primary" type="button" data-save-task data-autofocus>保存</button>`,
    onMount(root) {
      const slider = $('#td-progress', root);
      slider.addEventListener('input', () => {
        $('#td-progress-val', root).textContent = slider.value + '%';
      });

      $$('[data-set-status]', root).forEach(btn => {
        btn.addEventListener('click', async () => {
          try {
            await api('/api/tasks/' + task.id, {
              method: 'PUT',
              body: { status: btn.dataset.setStatus, delay_reason: $('#td-delay', root).value },
            });
            toast('状态已更新', 'success');
            Dialog.close();
            await refreshAll();
          } catch (e) { toast(errText(e), 'error'); }
        });
      });

      $('[data-add-comment]', root).addEventListener('click', () => submitComment(root, task.id));

      $('[data-save-task]', root).addEventListener('click', async () => {
        const title = $('#td-title', root).value.trim();
        if (!title) { toast('任务标题不能为空', 'error'); return; }
        try {
          await api('/api/tasks/' + task.id, {
            method: 'PUT',
            body: {
              title,
              owner_id: $('#td-owner', root).value || null,
              deadline: toDeadline($('#td-deadline', root).value),
              progress: Number($('#td-progress', root).value),
              delay_reason: $('#td-delay', root).value,
            },
          });
          toast('已保存', 'success');
          Dialog.close();
          await refreshAll();
        } catch (e) { toast(errText(e), 'error'); }
      });

      $('[data-del-task]', root).addEventListener('click', async () => {
        const ok = await Dialog.confirm({
          title: '删除任务',
          message: '删除后任务不再出现在列表与统计中（保留审计记录）。确定删除？',
          okText: '删除', danger: true,
        });
        if (!ok) return;
        try {
          await api('/api/tasks/' + task.id, { method: 'DELETE' });
          toast('任务已删除', 'success');
          Dialog.close();
          await refreshAll();
        } catch (e) { toast(errText(e), 'error'); }
      });

      loadEvents(root, task.id);
      loadReceipts(root, task.id);
    },
  });
}

const RECEIPT_ACTION_TEXT = {
  done: '标记完成', delay_1d: '延期 1 天', renegotiate: '申请改期', any: '任务回执',
};

async function loadReceipts(root, id) {
  const host = $('#td-receipts', root);
  if (!host) return;
  let items;
  try { items = await api(`/api/tasks/${id}/receipts`); }
  catch (e) { host.innerHTML = errorHtml(errText(e)); return; }
  if (!items.length) {
    host.innerHTML = emptyHtml('暂无回执', '任务被提醒后，负责人在企微里的操作会记录在这里。');
    return;
  }
  host.innerHTML = items.map(r => {
    const state = r.used_at
      ? `<span class="tag">已回执 · ${escapeHtml(r.used_by || '')} · ${escapeHtml((r.used_at || '').slice(5, 16))}</span>`
      : `<span class="tag">待回执 · 有效期至 ${escapeHtml((r.expires_at || '').slice(5, 16))}</span>`;
    return `<div class="tl-item">
      <span class="tl-time">${escapeHtml((r.created_at || '').slice(5, 16))}</span>
      <span class="tl-body">
        <div>${escapeHtml(RECEIPT_ACTION_TEXT[r.action] || r.action || '回执')}</div>
        ${state}
      </span>
    </div>`;
  }).join('');
}

async function submitComment(root, id) {
  const input = $('#td-comment', root);
  const text = input.value.trim();
  if (!text) { toast('评论内容为空', 'error'); return; }
  try {
    await api('/api/tasks/' + id + '/comments', { method: 'POST', body: { text } });
    input.value = '';
    toast('评论已添加', 'success');
    loadEvents(root, id);
  } catch (e) { toast(errText(e), 'error'); }
}

async function loadEvents(root, id) {
  const box = $('#td-events', root);
  if (!box) return;
  try {
    const items = await api('/api/tasks/' + id + '/events');
    box.innerHTML = items.length
      ? items.map(ev => `<div class="tl-item">
          <span class="tl-time">${escapeHtml((ev.at || '').slice(5, 16))}</span>
          <span class="tl-body">${escapeHtml(ev.summary || ev.event || '')}
            <span class="tag">· ${escapeHtml(ev.user || '系统')}</span></span>
        </div>`).join('')
      : emptyHtml('暂无变更记录', '状态流转、编辑、评论都会记录在这里。');
  } catch (e) {
    box.innerHTML = errorHtml(errText(e), 'events-' + id);
  }
}

/* ---------------------------------------------------------------- 新建会议 */
function currentInputMode() {
  const active = $('#input-seg .seg-item.is-active');
  return active ? active.dataset.mode : 'paste';
}

function getRawText() {
  if (currentInputMode() === 'audio') return $('#audio-text').value.trim();
  return $('#new-text').value.trim();
}

function setInputMode(mode) {
  if (mode === 'audio') {
    const seg = $('#input-seg .seg-item[data-mode="audio"]');
    if (seg && seg.classList.contains('is-disabled')) {
      toast('当前环境无可用转写引擎：可在「设置 → 模型 / API」配置 ASR，或改用粘贴 / 文件导入', 'error');
      return;
    }
  }
  $$('#input-seg .seg-item').forEach(b => b.classList.toggle('is-active', b.dataset.mode === mode));
  $('#pane-paste').classList.toggle('hidden', mode !== 'paste');
  $('#pane-file').classList.toggle('hidden', mode !== 'file');
  $('#pane-audio').classList.toggle('hidden', mode !== 'audio');
}

async function runExtract() {
  const topic = $('#new-topic').value.trim();
  const held = $('#new-held').value;
  const raw = getRawText();
  $('#err-topic').classList.toggle('hidden', !!topic);
  $('#new-topic').parentElement.classList.toggle('has-error', !topic);

  if (!topic) { toast('请填写会议主题', 'error'); $('#new-topic').focus(); return; }
  if (!held) { toast('请填写会议时间（相对时间需要基准）', 'error'); $('#new-held').focus(); return; }
  if (!raw) { toast(currentInputMode() === 'audio' ? '请先转写录音或粘贴文本' : '纪要内容为空', 'error'); return; }

  // 【修复】运行态只用按钮转圈表达，不再往 #cp-host 塞空白骨架。
  // 此前 `$('#cp-host').innerHTML = loadingHtml(3)` 会在「会议纪要」下方
  // 和右侧「会议信息」区渲染 3 到 4 个无内容的灰条，用户看到的是"空白方框"。
  // 识别通常几秒完成，骨架反而制造闪烁与误解；按钮是唯一的进度锚点。
  setExtractRunning(true);
  setStep(2);                        // V11：进入第 2 步「识别内容」

  try {
    const payload = await api('/api/meetings', {
      method: 'POST',
      timeoutMs: llmWaitMs(),
      body: {
        topic, held_at: held.replace('T', ' ') + ':00', raw_text: raw,
        participants: $('#new-participants').value.trim(),
        source_type: currentInputMode() === 'paste' ? 'paste' : currentInputMode(),
        background: {
          topic: ($('#new-bg-topic') || {}).value?.trim() || '',
          directions: ($('#new-bg-directions') || {}).value?.trim() || '',
          logic: ($('#new-bg-logic') || {}).value?.trim() || '',
        },
      },
    });
    if (!payload.ok) {
      const friendly = (payload.warnings && payload.warnings[0]) || payload.error || '识别失败';
      renderExtractError(`<strong>本次识别未成功</strong>
        <span class="muted-2">${escapeHtml(friendly)}</span>`);
      toast('识别失败，本次没有保存任何记录', 'error');
      return;
    }
    STATE.cp = payload;
    STATE.cpDraft = {
      tasks: (payload.tasks || []).map(t => Object.assign({}, t, { _removed: false })),
      decisions: (payload.decisions || []).map(d => (typeof d === 'string' ? d : d.content)),
      risks: (payload.risks || []).map(r => (typeof r === 'string' ? r : r.description)),
      pendings: (payload.pendings || []).map(p => (typeof p === 'string' ? p : p.description)),
      counters: { added: 0, edited: 0, deleted: 0 },
    };
    setStep(3);                    // V11：抽到了，进入第 3 步「核对保存」
    openConfirmDialog();
  } catch (e) {
    const dup = e.body && e.body.duplicate_of;
    if (dup) {
      // 完整会议去重：给出去向，而不是让用户对着一句报错发呆（V4.1）
      renderExtractError(`<strong>检测到重复导入</strong>
        <span class="muted-2">${escapeHtml(errText(e))}</span>
        <button class="btn btn-sm" type="button" data-open-meeting="${dup}">查看已有会议</button>`);
    } else {
      renderExtractError(`<strong>本次识别未成功</strong>
        <span class="muted-2">${escapeHtml(errText(e))}</span>`);
    }
    toast(errText(e), 'error');
  } finally {
    // 无论成功/失败都复位按钮，hint 一并清空：
    // 否则「识别中…」会残留在会议信息区，看起来像又出现了一次提示。
    setExtractRunning(false);
  }
}

/**
 * 识别运行态开关（单一出口）。
 * on=true ：按钮转圈 + 禁用 + 同步 aria-busy，hint 按**实际等待时长**分档；
 * on=false：复位按钮，hint 清空、计时器销毁。
 * 刻意不写任何 loadingHtml —— 运行态只由按钮转圈表达。
 *
 * V9：原文案恒为「通常几秒内完成」，但上游补全接口挂死时后端要等满
 * read timeout（默认 180s）才降级。用户等 1 分钟就认定「模型坏了」，
 * 而界面始终在骗他「马上就好」。改为按秒分档，并且超 30s 明确告知
 * 会退到本地规则，让等待有终点、有解释。
 */
let _exTimer = null;
let _exStart = 0;

function setExtractRunning(on) {
  const btn = $('#btn-extract');
  if (btn) {
    btn.classList.toggle('is-loading', on);
    btn.disabled = on;
    btn.setAttribute('aria-busy', on ? 'true' : 'false');
  }
  const hint = $('#extract-hint');
  if (_exTimer) { clearInterval(_exTimer); _exTimer = null; }
  if (!hint) return;
  if (!on) { hint.textContent = ''; hint.classList.remove('is-warn'); return; }
  _exStart = Date.now();
  const tick = () => {
    const s = Math.round((Date.now() - _exStart) / 1000);
    if (s < 8) {
      hint.textContent = '正在调用模型生成…';
      hint.classList.remove('is-warn');
    } else if (s < 30) {
      hint.textContent = '模型响应较慢，已等待 ' + s + 's…';
      hint.classList.add('is-warn');
    } else {
      hint.textContent = '模型服务响应慢，已等待 ' + s + ' 秒；'
        + '继续无响应会自动改用本地规则识别';
      hint.classList.add('is-warn');
    }
  };
  tick();
  _exTimer = setInterval(tick, 1000);
}


/* ---------------------------------------------------------------- 规则拆分（V19）
 *
 * 「规则拆分」视图 = 完全走本机确定性规则引擎（后端 force_rules=true）：不调用
 * 模型、不需要密钥、毫秒返回。它把「拆分」这一步从模型可用性里解耦出来 ——
 * 模型挂死 / 没配 key / 只想先扫一眼，都能用；同一段原文重复拆，结果一致。
 *
 * 结果面板刻意不另写一套：拆完把载荷写进 STATE.cp / STATE.cpDraft，直接复用
 * 既有的核对弹窗（renderConfirmPanel + confirmIngest），入库链路与「新建会议」
 * 完全一致，避免两套渲染各修各的。
 *
 * 这里只多做两件事：
 *   ① 规则视图自己的字段校验（rules-* 前缀，不碰 new-*）；
 *   ② 一份「拆分账本」—— 规则引擎对不成任务的行是静默跳过的，账本把这些行
 *      列出来（本项目铁律：静默失败必须可见）。
 */

/** 规则视图常驻准备：时间基准默认当前、字数跟随输入。幂等，可重复调用。 */
function prepareRulesView() {
  const held = $('#rules-held');
  if (held && !held.value) {
    const d = new Date();
    const pad = n => String(n).padStart(2, '0');
    held.value = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
      + `T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  updateRulesCount();
}

function updateRulesCount() {
  const ta = $('#rules-text');
  const el = $('#rules-count');
  if (ta && el) el.textContent = ta.value.trim().length + ' 字';
}

const RULES_SAMPLE = [
  '9月28日周会',
  '张三：登录接口改造这个事我来负责，下周三之前完成。',
  '李四：支付模块的单元测试我接，本周五前给结果。',
  '主持人：另外安全扫描的报告要在这周内提交，谁来做？',
  '赵敏：需求文档我明天出。',
  '决定：灰度发布定在下周一。',
].join('\n');

/** 原文里「什么都没拆出来」的行。
 *
 *  规则引擎对不成任务的行不产出（寒暄、纯叙述、反问）。跳过是设计，但必须
 *  看得见：否则用户以为「整篇都拆完了」，实际漏了半页却毫无提示。
 *  做法是用输出反查 —— 某行既不包含任何任务的 source_text，也没被任何
 *  决策 / 风险 / 待确认命中，就列进账本，并标明「多为叙述 / 寒暄」。 */
function rulesAuditLines(payload, rawText) {
  const covers = [];
  const push = arr => (arr || []).forEach(x => {
    const s = String((typeof x === 'string' ? x
      : (x.source_text || x.content || x.description || '')) || '').trim();
    if (s) covers.push(s);
  });
  push(payload.tasks);
  push(payload.decisions);
  push(payload.risks);
  push(payload.pendings);

  const out = [];
  String(rawText || '').split(/\r?\n/).forEach(line => {
    const t = line.trim();
    if (t.length < 4) return;                 // 标题行 / 空行不算漏
    if (covers.some(c => t.includes(c) || c.includes(t))) return;
    out.push(t);
  });
  return out;
}

/** 渲染「本次拆分账本」。只读数、不改变任何库状态。 */
function renderRulesSummary(payload, rawText, elapsedMs) {
  const host = $('#rules-summary-host');
  if (!host) return;
  const tasks = payload.tasks || [];
  const pending = tasks.filter(t => !t.owner).length;
  const orphan = rulesAuditLines(payload, rawText);
  const pendNote = pending
    ? ' <span class="muted-2">（在核对弹窗里指派；不指派不会计入提醒）</span>'
    : '';
  const orphanLi = orphan.map(x => '<li>' + escapeHtml(x) + '</li>').join('');
  host.innerHTML = `
    <div class="card" style="margin-top:var(--sp-5)">
      <div class="card-head">
        <h2>本次拆分账本</h2>
        <div class="spacer"></div>
        <span class="tag">${escapeHtml(modeLabel(payload.mode))} · 用时 ${elapsedMs} ms</span>
      </div>
      <div class="card-body">
        <dl class="kv">
          <dt>拆出任务</dt><dd><b>${tasks.length}</b> 条</dd>
          <dt>已明确负责人</dt><dd>${tasks.length - pending} 条</dd>
          <dt>负责人待确认</dt><dd>${pending} 条${pendNote}</dd>
          <dt>未拆出内容的行</dt><dd>${orphan.length} 行</dd>
        </dl>
        ${orphan.length ? `
          <details class="quote" style="margin-top:var(--sp-3)">
            <summary>查看未拆出内容的行（多为叙述 / 寒暄，仅供核对）</summary>
            <ul style="margin:6px 0 0 18px">${orphanLi}</ul>
          </details>` : ''}
      </div>
    </div>`;
}

/** 用本地规则拆分（不调模型）。拆完直接复用核对弹窗。 */
async function runRulesExtract() {
  const topic = $('#rules-topic').value.trim();
  const held = $('#rules-held').value;
  const raw = $('#rules-text').value.trim();
  $('#err-rules-topic').classList.toggle('hidden', !!topic);
  $('#rules-topic').parentElement.classList.toggle('has-error', !topic);

  if (!topic) { toast('请填写会议主题', 'error'); $('#rules-topic').focus(); return; }
  if (!held) { toast('请填写会议时间（相对时间需要基准）', 'error'); $('#rules-held').focus(); return; }
  if (!raw) { toast('纪要内容为空', 'error'); $('#rules-text').focus(); return; }

  const btn = $('#btn-rules-extract');
  if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
  const hint = $('#rules-hint');
  if (hint) hint.textContent = '正在用本地规则拆分…';
  const t0 = Date.now();

  try {
    const payload = await api('/api/meetings', {
      method: 'POST',
      timeoutMs: 60000,               // 本地规则毫秒返回，留足余量即可
      body: {
        topic, held_at: held.replace('T', ' ') + ':00', raw_text: raw,
        participants: $('#rules-participants').value.trim(),
        source_type: 'paste',
        force_rules: true,            // 关键：后端据此跳过模型
      },
    });
    const ms = Date.now() - t0;
    if (!payload.ok) {
      const friendly = (payload.warnings && payload.warnings[0]) || payload.error || '拆分失败';
      if (hint) hint.textContent = '';
      renderExtractError('<strong>本次拆分未成功</strong>'
        + '<span class="muted-2">' + escapeHtml(friendly) + '</span>');
      toast('拆分失败，本次没有保存任何记录', 'error');
      return;
    }
    STATE.cp = payload;
    STATE.cpDraft = {
      tasks: (payload.tasks || []).map(t => Object.assign({}, t, { _removed: false })),
      decisions: (payload.decisions || []).map(d => (typeof d === 'string' ? d : d.content)),
      risks: (payload.risks || []).map(r => (typeof r === 'string' ? r : r.description)),
      pendings: (payload.pendings || []).map(p => (typeof p === 'string' ? p : p.description)),
      counters: { added: 0, edited: 0, deleted: 0 },
    };
    renderRulesSummary(payload, raw, ms);
    if (hint) hint.textContent = '';
    toast('本地规则拆出 ' + STATE.cpDraft.tasks.length + ' 条任务（用时 ' + ms + ' ms）', 'success');
    openConfirmDialog();
  } catch (e) {
    const dup = e.body && e.body.duplicate_of;
    if (hint) hint.textContent = '';
    if (dup) {
      renderExtractError('<strong>检测到重复导入</strong>'
        + '<span class="muted-2">' + escapeHtml(errText(e)) + '</span>'
        + '<button class="btn btn-sm" type="button" data-open-meeting="' + dup + '">查看已有会议</button>');
    } else {
      renderExtractError('<strong>本次拆分未成功</strong>'
        + '<span class="muted-2">' + escapeHtml(errText(e)) + '</span>');
    }
    toast(errText(e), 'error');
  } finally {
    if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
  }
}

/* ---------------------------------------------------------------- 识别结果弹窗（V10）
 *
 * 用户反馈：「识别结果出现的非常突兀」—— 原实现在「会议纪要」卡片下方
 * 内联渲染确认面板，识别成功后页面凭空长出一大块，把下方内容整体下推。
 * 现改为弹窗展示，并保证「关闭弹窗 != 放弃」：
 *
 *   识别完成 -> 弹窗
 *       ├─ 全部确认保存 -> 落库、清空草稿、关闭
 *       ├─ 放弃         -> 二次确认后才删会议
 *       └─ 关闭(X/Esc/遮罩) -> 草稿保留，新建页与工作台各留一条「继续确认」入口
 *
 * 关键约束（V10 引入，最容易踩）：
 *   #cp-host 只在弹窗打开时存在。全文件禁止裸写
 *   `$('#cp-host').innerHTML = x` —— 弹窗关闭后执行会抛 TypeError，
 *   或被 `$` 返回的 null 静默吞掉，表现为「识别成功但什么都没显示」。
 *   一律走 cpPanel()，宿主缺失时留痕告警。
 */
function cpPanel(html) {
  const el = $('#cp-host');
  if (!el) {
    // 静默失败是明令禁止的：宿主缺失必须留痕，否则这类问题查无线索
    console.warn('[cp] #cp-host 不存在（弹窗未打开？），内容未渲染：',
      String(html).slice(0, 120));
    return false;
  }
  el.innerHTML = html;
  return true;
}

let cpDialogHandle = null;

/** 打开识别结果弹窗。重复调用不会叠出两层。 */
function openConfirmDialog() {
  closeConfirmDialog();
  cpDialogHandle = Dialog.open({
    title: '核对识别结果',
    width: 860,
    body: '<div id="cp-host"></div>',
    onClose: () => {
      cpDialogHandle = null;
      renderPendingEntry();          // 关闭（≠放弃）后留下入口
    },
  });
  renderConfirmPanel();
  return cpDialogHandle;
}

/** 收起弹窗。只关界面，不动 STATE.cpDraft —— 这是「关闭」与「放弃」的分界。 */
function closeConfirmDialog() {
  const h = cpDialogHandle;
  if (!h) return;
  cpDialogHandle = null;             // 先清引用：close() 会回调 onClose
  h.close();
}

/** 待确认留痕：关掉弹窗后仍能找回这次识别结果。
 *  两处宿主都渲染 —— 用户可能抽完就切到工作台，只挂新建页等于看不见。 */
/** 本次识别的会议主题。
 *  实测 POST /api/meetings 的返回结构是 {meeting_id, meeting:{topic,date,…}, …}，
 *  主题**不在顶层**。早期写成 STATE.cp.topic 恒为 undefined，留痕条会一直是
 *  「未命名会议」—— 用户看到就是"提示了但没说是什么"。 */
function cpTopic() {
  const c = STATE.cp;
  if (!c) return '未命名会议';
  return (c.meeting && c.meeting.topic) || c.topic || '未命名会议';
}

function renderPendingEntry() {
  const has = !!(STATE.cp && STATE.cpDraft);
  const n = has ? STATE.cpDraft.tasks.filter(t => !t._removed).length : 0;
  const html = !has ? '' : `
    <div class="pending-bar" role="status">
      <span class="pending-bar__dot" aria-hidden="true"></span>
      <div class="pending-bar__text">
        <strong>识别结果待确认</strong>
        <span class="muted-2">${escapeHtml(cpTopic())} · ${n} 条任务 · ${escapeHtml(modeLabel(STATE.cp.mode))}</span>
      </div>
      <button class="btn btn-sm btn-primary" type="button" data-reopen-cp>继续确认</button>
      <button class="btn btn-sm btn-ghost" type="button" data-drop-cp>放弃</button>
    </div>`;
  ['#cp-pending-host', '#wb-pending-host', '#rules-pending-host'].forEach(sel => {
    const el = $(sel);
    if (!el) return;
    el.innerHTML = html;
    if (!has) return;
    $('[data-reopen-cp]', el).addEventListener('click', openConfirmDialog);
    $('[data-drop-cp]', el).addEventListener('click', discardConfirm);
  });
}

/** 识别失败/异常的统一落点。
 *  刻意不写进 #cp-host：那个宿主只在弹窗打开时存在，写不进去就是静默失败。
 *  改渲染到留痕区（新建页 + 工作台），并给出「重新识别」，用户可以立刻再试。 */
function renderExtractError(innerHtml) {
  setStep(1);                      // V11：失败退回第 1 步，不要停在「识别内容」
  ['#cp-pending-host', '#wb-pending-host', '#rules-pending-host'].forEach(sel => {
    const el = $(sel);
    if (!el) {
      console.warn('[cp] 识别错误留痕宿主缺失：' + sel);
      return;
    }
    el.innerHTML = `
      <div class="pending-bar is-error" role="alert">
        <span class="pending-bar__dot" aria-hidden="true"></span>
        <div class="pending-bar__text">${innerHtml}</div>
        <button class="btn btn-sm" type="button" data-retry-cp>重新识别</button>
        <button class="btn btn-sm btn-ghost" type="button" data-dismiss-cp>知道了</button>
      </div>`;
    $('[data-retry-cp]', el).addEventListener('click', () => {
      // 从哪个视图来的就回哪个视图重试，否则用户会莫名其妙被弹到「新建会议」
      if (el.id === 'rules-pending-host') { setView('rules'); runRulesExtract(); return; }
      setView('new'); runExtract();
    });
    $('[data-dismiss-cp]', el).addEventListener('click', () => renderPendingEntry());
  });
}

/** 放弃本次识别：清空草稿并真正删除会议行（V4.2：不留悬空草稿）。
 *
 *  顺序很关键 —— 必须先收起确认弹窗再弹二次确认。Dialog 是单层实现，
 *  Dialog.confirm 会直接覆盖 #dialog-host：反过来写会把确认面板冲掉，
 *  连带丢掉它的 onClose，面板内容凭空消失而代码以为还开着。 */
async function discardConfirm() {
  closeConfirmDialog();
  const ok = await Dialog.confirm({
    title: '放弃本次识别',
    message: '确认面板里的修改不会保存，本次识别的会议记录会被删除（不会进入会议回顾）。',
    okText: '放弃并删除', danger: true,
  });
  if (!ok) {
    renderPendingEntry();            // 用户反悔：留痕条还在，可继续确认
    return;
  }
  const mid = STATE.cp && STATE.cp.meeting_id;
  STATE.cp = null;
  STATE.cpDraft = null;
  // 先清状态并立刻刷新界面：DELETE 会级联删 tasks/audit，耗时不可忽略，
  // 用户点完「放弃并删除」后界面必须马上有反馈（E2E 实测原顺序下留痕条
  // 会滞留，看起来像按钮没生效）。
  renderPendingEntry();
  if (mid) {
    try {
      await api('/api/meetings/' + mid, { method: 'DELETE' });
    } catch (e) {
      // 不静默：草稿已在界面消失，若后端没删掉会出现"看不见但还在"的残留，
      // 后续重复导入会被它挡住，必须留下可追查的痕迹。
      console.warn('[cp] 删除会议记录失败，可能留下未清理草稿：meeting_id=' + mid, e);
      toast('界面已清除，但删除没有成功（可能还留有草稿）', 'error');
    }
  }
  setStep(1);                      // V11：放弃后同样退回第 1 步
  toast('已放弃本次识别，没有保存任何记录');
}

/** 确认面板：单一 render 函数，删除即消失且计数同步（F2 / F6） */
function renderConfirmPanel() {
  const d = STATE.cpDraft;
  if (!d) { cpPanel(''); return; }
  const live = d.tasks.filter(t => !t._removed);
  // V18-FUSION-UI：负责人只有模型找到的条数（规则引擎没有独立确认）
  const needReview = live.filter(t => t.extraction_source === 'llm').length;

  const taskHtml = live.map((t, i) => {
    const amber = t.amber || t.confidence === 'low';
    return `<div class="cp-task ${amber ? 'is-amber' : ''}" data-idx="${t._uid == null ? i : t._uid}">
      <div class="cp-task-top">
        <span class="tag">#${i + 1}</span>
        ${t.confidence ? `<span class="tag">可靠程度 ${escapeHtml(CONF_TEXT[t.confidence] || t.confidence)}</span>` : ''}
        ${amber ? '<span class="tag" style="color:var(--warn)">需人工核对</span>' : ''}
        <div class="spacer"></div>
        <button class="btn btn-sm btn-ghost" type="button" data-remove-task>删除本条</button>
      </div>
      <div class="field" style="margin-bottom:var(--sp-3)">
        <input class="input" type="text" value="${escapeHtml(t.title)}" data-f="title" placeholder="任务标题">
      </div>
      <div class="cp-grid">
        <div class="field">
          <label>负责人</label>
          <select class="select" data-f="owner_id">
            <option value="">待确认</option>
            ${STATE.users.map(u => `<option value="${u.id}" ${String(t.owner_id) === String(u.id) ? 'selected' : ''}>${escapeHtml(u.name)}</option>`).join('')}
          </select>
          ${t.owner_original ? `<div class="hint">原文：${escapeHtml(t.owner_original)}</div>` : ''}
          ${(t.owner_candidates && t.owner_candidates.length) ? `<div class="hint">${t.owner_candidates.map(escapeHtml).join('；')}</div>` : ''}
        </div>
        <div class="field">
          <label>截止时间</label>
          <input class="input" type="datetime-local" step="1" data-f="deadline"
                 value="${t.deadline ? t.deadline.replace(' ', 'T').slice(0, 19) : ''}">
          ${t.deadline_expr ? `<div class="hint">原文：${escapeHtml(t.deadline_expr)}</div>` : ''}
        </div>
      </div>
      <details class="cp-more">
        <summary class="muted-2">优先级 / 类型${(t.source_quote || t.source_text) ? ' / 原文依据' : ''}</summary>
        <div class="cp-grid">
          <div class="field">
            <label>优先级</label>
            <select class="select" data-f="priority">
              <option value="">未定</option>
              ${['P0', 'P1', 'P2'].map(p => `<option value="${p}" ${t.priority === p ? 'selected' : ''}>${p}</option>`).join('')}
            </select>
          </div>
          <div class="field">
            <label>类型</label>
            <select class="select" data-f="action_type">
              ${[['', '未分类'], ['create', '新建'], ['modify', '修改'], ['test', '测试'],
                 ['research', '调研'], ['follow_up', '跟进'], ['other', '其他']]
                .map(([v, l]) => `<option value="${v}" ${(t.action_type || '') === v ? 'selected' : ''}>${l}</option>`).join('')}
            </select>
          </div>
        </div>
        <div class="cp-rule">
          <div><strong>优先级判定</strong>：原文明确出现 P0/P1/P2 或"最高优/紧急"→ P0；"重要/尽快"→ P1；其余留空为「未定」，系统不猜。</div>
          <div><strong>类型判定</strong>：按任务动词归类——改/修复/优化→修改；写/开发/上线/设计/输出→新建；测/评审→测试；调研/评估/排查→调研；跟进/对接/收集/推动→跟进；无法归类→其他（MOCK 模式默认「跟进」）。</div>
        </div>
        ${(t.source_quote || t.source_text) ? `<div class="hint" style="margin-top:var(--sp-2)">原文依据：${escapeHtml(t.source_quote || t.source_text)}</div>` : ''}
      </details>
    </div>`;
  }).join('');

  const extrasHtml = (title, key, placeholder) => `
    <div class="field">
      <label>${title}</label>
      <div class="extras-edit" data-extras="${key}">
        ${d[key].map((v, i) => `<div class="extra-row">
            <input class="input" type="text" value="${escapeHtml(typeof v === 'string' ? v : (v.content || v.description || ''))}" data-idx="${i}">
            <button class="btn btn-sm btn-ghost" type="button" data-del-extra="${key}" data-idx="${i}">删除</button>
          </div>`).join('')}
        <div style="display:flex;gap:var(--sp-2);margin-top:var(--sp-2)">
          <input class="input" type="text" placeholder="${escapeHtml(placeholder)}" data-new="${key}">
          <button class="btn btn-sm" type="button" data-add-extra="${key}">添加</button>
        </div>
      </div>
    </div>`;

  // 弹窗内由 Dialog 头部承担标题，卡片里的 h2 会重复，交给 .cp-card--bare 处理。
  // 宿主缺失（弹窗已关）时直接返回：cpPanel 会留痕告警，继续 bindConfirmPanel 会抛错。
  const inDlg = !!$('#dialog-host .dialog');
  if (!cpPanel(`
    <div class="card${inDlg ? ' cp-card--bare' : ''}">
      <div class="card-head">
        <h2>核对识别结果</h2>
        <div class="spacer"></div>
        <span class="tag" id="cp-task-count">${live.length} 条任务</span>
        ${needReview ? `<span class="tag" style="color:var(--warn)">${needReview} 条负责人待复核</span>` : ''}
        ${d.counters.added || d.counters.edited || d.counters.deleted
          ? `<span class="tag">人工改动 +${d.counters.added} 改${d.counters.edited} 删${d.counters.deleted}</span>` : ''}
      </div>
      <div class="card-body">
        ${(STATE.cp && STATE.cp.warnings || []).length
          ? `<div class="banner is-warn"><span>${(STATE.cp.warnings || []).map(escapeHtml).join('；')}</span></div>` : ''}
        ${live.length ? `<div class="cp">${taskHtml}</div>`
          : emptyHtml('未识别到任务', '可手动新增，或在纪要中明确「谁 + 做什么 + 何时完成」。')}
        <div style="margin-top:var(--sp-4)">
          <button class="btn btn-sm" type="button" data-add-task>新增一条任务</button>
        </div>
      </div>
      <div class="card-body" style="border-top:1px solid var(--line)">
        <details class="cp-extras">
          <summary class="muted-2">决策 / 风险 / 待确认
            <span class="tag num">${d.decisions.length} · ${d.risks.length} · ${d.pendings.length}</span>
          </summary>
          <div class="grid-3" style="margin-top:var(--sp-3)">
            ${extrasHtml('决策', 'decisions', '补充一条决策')}
            ${extrasHtml('风险', 'risks', '补充一条风险')}
            ${extrasHtml('待确认', 'pendings', '补充一条待确认事项')}
          </div>
        </details>
      </div>
      <div class="card-foot">
        <span class="tag${(STATE.cp && STATE.cp.mode) === 'local_fallback' ? ' is-warn' : ''}"
              title="${(STATE.cp && STATE.cp.mode) === 'local_fallback'
                ? '模型服务不可用，本次结果由本地规则生成，请逐条核对后再确认' : ''}">识别方式：${escapeHtml(modeLabel(STATE.cp && STATE.cp.mode))}</span>
        <div class="spacer"></div>
        ${(STATE.cp && STATE.cp.mode) === 'local_fallback'
          ? `<button class="btn btn-sm" type="button" data-reextract
                     title="收起本次结果，回到新建页用模型重跑一次">重试模型识别</button>` : ''}
        <button class="btn btn-ghost" type="button" data-cancel-cp>放弃</button>
        <button class="btn btn-primary" type="button" data-confirm-cp>全部确认保存</button>
      </div>
    </div>`)) return;

  bindConfirmPanel();
}

/* 识别方式的中文标签。
   local_fallback = 模型通道不可用时降级到本地规则引擎。必须让用户一眼
   看出「这不是模型给的」，否则就是静默降级（本项目明令禁止）。 */
function modeLabel(mode) {
  return ({
    llm: '真实模型',
    mock: '本地规则',
    local_fallback: '本地规则（备用方式）',
  })[mode] || mode || '';
}

function bindConfirmPanel() {
  const host = $('#cp-host');
  const d = STATE.cpDraft;

  // 任务行编辑：写回草稿并标记 edited（F6：UI 与 STATE 单一来源）
  $$('.cp-task', host).forEach(el => {
    const idx = Number(el.dataset.idx);
    const live = d.tasks.filter(t => !t._removed);
    const t = live[idx];
    if (!t) return;

    $$('[data-f]', el).forEach(inp => {
      inp.addEventListener('change', () => {
        const f = inp.dataset.f;
        t[f] = f === 'owner_id' ? (inp.value || null) : inp.value;
        if (f === 'deadline') t.deadline = toDeadline(inp.value);
        d.counters.edited += 1;
        renderConfirmPanel();
      });
    });

    $('[data-remove-task]', el).addEventListener('click', () => {
      t._removed = true;                 // F2：删除即从渲染中消失
      d.counters.deleted += 1;
      renderConfirmPanel();              // 计数同步刷新
      toast('已删除本条，点「确认保存」后才会生效');
    });
  });

  $('[data-add-task]', host).addEventListener('click', () => {
    d.tasks.push({
      title: '', owner_id: null, owner_original: '', deadline: null, deadline_expr: null,
      priority: '', action_type: '', confidence: 'low', source_quote: '', amber: true, _removed: false,
    });
    d.counters.added += 1;
    renderConfirmPanel();
    const inputs = $$('.cp-task [data-f="title"]', $('#cp-host'));
    if (inputs.length) inputs[inputs.length - 1].focus();
  });

  $$('[data-add-extra]', host).forEach(btn => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.addExtra;
      const input = $(`[data-new="${key}"]`, host);
      const v = input.value.trim();
      if (!v) { toast('内容为空', 'error'); return; }
      d[key].push(v);
      d.counters.added += 1;
      renderConfirmPanel();
    });
  });
  $$('[data-del-extra]', host).forEach(btn => {
    btn.addEventListener('click', () => {
      const key = btn.dataset.delExtra;
      d[key].splice(Number(btn.dataset.idx), 1);
      d.counters.deleted += 1;
      renderConfirmPanel();
    });
  });

  $('[data-cancel-cp]', host).addEventListener('click', discardConfirm);
  $('[data-confirm-cp]', host).addEventListener('click', confirmIngest);

  // 降级结果不满意时，收起面板回到新建页重跑。
  // 刻意不自动重跑：输入框内容还在，用户可能想先改纪要再抽；
  // 自动重跑会悄悄替换掉当前草稿（含人工修改）。
  const reBtn = $('[data-reextract]', host);
  if (reBtn) reBtn.addEventListener('click', () => {
    closeConfirmDialog();
    setView('new');
    toast('已收起本次结果。再次点击「开始识别」会用模型重跑（将替换当前草稿）');
  });
}

async function confirmIngest() {
  const d = STATE.cpDraft;
  const live = d.tasks.filter(t => !t._removed);
  const invalid = live.find(t => !String(t.title || '').trim());
  if (invalid) { toast('有任务标题为空，请补全或删除', 'error'); return; }
  try {
    const res = await api('/api/meetings/' + STATE.cp.meeting_id + '/confirm', {
      method: 'POST',
      body: {
        tasks: live.map(t => ({
          title: t.title, owner_id: t.owner_id, owner_text: t.owner_original,
          deadline: t.deadline, deadline_expr: t.deadline_expr,
          priority: t.priority || null, action_type: t.action_type || null,
          source_text: t.source_quote || t.source_text || t.title,
        })),
        extras: { decisions: d.decisions, risks: d.risks, pendings: d.pendings },
        changes: d.counters,
      },
    });
    toast(`已创建 ${res.inserted} 个任务`, 'success');
    STATE.cp = null;
    STATE.cpDraft = null;
    closeConfirmDialog();            // 草稿已落库，连同留痕一起收起
    renderPendingEntry();
    $('#new-text').value = '';
    $('#audio-text').value = '';
    $('#text-count').textContent = '0 字';
    // 【修复】保存完成后必须彻底复位识别区，否则回到「新建会议」时
    // 会议信息区仍残留上一次的按钮/提示状态（用户看到的"又出现开始识别"）。
    setExtractRunning(false);
    const topicEl = $('#new-topic');
    if (topicEl) topicEl.value = '';
    const bgTopic = $('#new-bg-topic'); if (bgTopic) bgTopic.value = '';
    const bgDir = $('#new-bg-directions'); if (bgDir) bgDir.value = '';
    const bgLogic = $('#new-bg-logic'); if (bgLogic) bgLogic.value = '';
    const parts = $('#new-participants'); if (parts) parts.value = '';
    setStep(1);                      // V11：本次会议已保存，步骤条复位待下一场
    await refreshAll();
    setView('tasks');
  } catch (e) { toast(errText(e), 'error'); }
}

/* ---------------------------------------------------------------- 录音转写 */
let audioPollTimer = null;

async function uploadAudio(file) {
  const box = $('#audio-progress-box');
  const bar = $('#audio-progress-bar');
  const text = $('#audio-progress-text');
  const status = $('#audio-status');
  status.className = 'banner is-info';
  status.textContent = `正在上传 ${file.name}…`;
  status.classList.remove('hidden');
  box.classList.remove('hidden');
  bar.style.width = '0%';
  text.textContent = '上传中';

  try {
    const fd = new FormData();
    fd.append('file', file);
    const res = await fetch('/api/audio', { method: 'POST', body: fd });
    const data = await res.json();
    if (!res.ok) throw Object.assign(new Error(data.error || '上传失败'), { kind: 'client' });
    pollAudio(data.job_id, file.name);
  } catch (e) {
    box.classList.add('hidden');
    status.className = 'banner is-danger';
    status.innerHTML = `<span class="banner-title">上传失败</span><span class="muted-2">${escapeHtml(errText(e))}</span>`;
  }
}

function pollAudio(jobId, name) {
  const bar = $('#audio-progress-bar');
  const text = $('#audio-progress-text');
  const status = $('#audio-status');
  if (audioPollTimer) clearInterval(audioPollTimer);

  audioPollTimer = setInterval(async () => {
    let job;
    try { job = await api('/api/audio/' + jobId + '/status'); }
    catch (e) {
      clearInterval(audioPollTimer);
      status.className = 'banner is-danger';
      status.innerHTML = `<span class="banner-title">转写状态查询失败</span><span class="muted-2">${escapeHtml(errText(e))}</span>`;
      return;
    }
    bar.style.width = (job.progress || 0) + '%';
    text.textContent = job.message || `${job.progress || 0}%`;

    if (job.state === 'done') {
      clearInterval(audioPollTimer);
      bar.style.width = '100%';
      text.textContent = '转写完成';
      status.className = 'banner';
      status.innerHTML = `<span class="banner-title">转写完成</span>
        <span class="muted-2">${escapeHtml(name)} · ${escapeHtml(job.engine || '')}</span>`;
      $('#audio-text').value = job.text || '';
      $('#audio-text-box').classList.remove('hidden');
      const chars = (job.text || '').length;
      status.innerHTML += `<span class="tag"> 共 ${chars} 字</span>`;
    } else if (job.state === 'error') {
      clearInterval(audioPollTimer);
      status.className = 'banner is-danger';
      status.innerHTML = `<span class="banner-title">转写失败</span>
        <span class="muted-2">${escapeHtml(job.error || '未知错误')}</span>
        ${job.guide ? `<div class="hint" style="margin-top:var(--sp-2)">${escapeHtml(job.guide)}</div>` : ''}`;
      $('#audio-progress-box').classList.add('hidden');
    }
  }, 1200);
}

/* ---------------------------------------------------------------- 会议 */
async function loadMeetings() {
  const host = $('#meeting-list-host');
  try {
    STATE.meetings = await api('/api/meetings');
    const sel = $('#f-meeting');
    sel.innerHTML = '<option value="">全部会议</option>' +
      STATE.meetings.map(m => `<option value="${m.id}" ${String(STATE.filter.meeting_id) === String(m.id) ? 'selected' : ''}>${escapeHtml(m.topic)} · ${escapeHtml((m.held_at || '').slice(0, 10))}</option>`).join('');
    $('#meeting-count').textContent = STATE.meetings.length + ' 场';
    host.innerHTML = STATE.meetings.length
      ? `<div class="rows">${STATE.meetings.map(m => `
          <div class="row" data-meeting-id="${m.id}">
            <div class="col-title">
              <button class="btn-link row-title" type="button" data-open-meeting="${m.id}">${escapeHtml(m.topic)}</button>
              <span class="row-sub">${escapeHtml(m.source_type || 'paste')}</span>
            </div>
            <div class="row-meta" data-label="时间">${escapeHtml((m.held_at || '').slice(0, 16))}</div>
            <div class="row-meta" data-label="任务">${m.task_cnt} 条 · 完成 ${m.done_cnt}${m.pending_cnt ? ` · 待确认 ${m.pending_cnt}` : ''}</div>
            <div class="col-actions">
              <button class="btn btn-sm" type="button" data-open-meeting="${m.id}">查看</button>
            </div>
          </div>`).join('')}</div>`
      : emptyHtml('还没有会议记录', '导入第一份会议纪要，识别后自动生成任务。',
        '<button class="btn" type="button" data-goto="new">新建会议</button>');
  } catch (e) {
    host.innerHTML = errorHtml(errText(e), 'meetings');
  }
}

/* 会议草稿箱：识别了但未确认保存的会议（分析未完成），不进会议回顾 */
async function loadDrafts() {
  const host = $('#draft-list-host');
  if (!host) return;
  try {
    const drafts = await api('/api/meetings/drafts');
    $('#draft-count').textContent = drafts.length + ' 份';
    if (!drafts.length) {
      host.innerHTML = emptyHtml('草稿箱是空的',
        '识别过但还没确认保存的会议会出现在这里，不会混进会议回顾。');
      return;
    }
    host.innerHTML = `<div class="rows">${drafts.map(m => `
      <div class="row" data-meeting-id="${m.id}">
        <div class="col-title">
          <button class="btn-link row-title" type="button" data-open-meeting="${m.id}">${escapeHtml(m.topic)}</button>
          <span class="row-sub">${m.fail_cnt ? '识别失败 · ' + escapeHtml(m.fail_reason || '') : '未确认保存'}</span>
        </div>
        <div class="row-meta" data-label="时间">${escapeHtml((m.held_at || '').slice(0, 16))}</div>
        <div class="row-meta" data-label="状态">草稿</div>
        <div class="col-actions">
          <button class="btn btn-sm" type="button" data-open-meeting="${m.id}">查看</button>
          <button class="btn btn-sm btn-ghost" type="button" data-del-draft="${m.id}">删除</button>
        </div>
      </div>`).join('')}</div>`;
  } catch (e) {
    host.innerHTML = errorHtml(errText(e), 'meetings');
  }
}

/* 会议详情：右侧 Drawer 滑出面板（保留函数名，全局委托 data-open-meeting 无需改动） */
async function openMeetingDialog(id) {
  let m, review;
  try {
    [m, review] = await Promise.all([
      api('/api/meetings/' + id), api('/api/meetings/' + id + '/review'),
    ]);
  } catch (e) { toast(errText(e), 'error'); return; }
  buildMeetingDrawer(m, review);
}

/* ---------------------------------------------------------------- 提醒中心 */
async function openRemindersDialog() {
  let data;
  try { data = await api('/api/notifications?limit=40'); }
  catch (e) { toast(errText(e), 'error'); return; }
  const items = data.items || [];
  Dialog.open({
    title: '提醒中心',
    body: items.length
      ? `<div class="timeline">${items.map(n => {
          // 标题本身就带方括号类型前缀（后端统一拼装），标签里再写一次
          // 就是同一件事说两遍。只在标题没带时才补，这样历史行
          // （标题回落到任务名、不带前缀）仍能看到类型，不回退功能。
          // 注：本注释位于模板字符串内部，用词不能长得像标识符，
          // 否则会被前端契约测试当成未定义引用（已实测踩过）。
          const rl = n.remind_label || n.remind_type || '';
          const redundant = !!rl && (n.title || '').indexOf('[' + rl + ']') !== -1;
          return `<div class="tl-item">
          <span class="tl-time">${escapeHtml((n.at || '').slice(5, 16))}</span>
          <span class="tl-body">
            <div>${escapeHtml(n.title || '提醒')}</div>
            <span class="tag">${escapeHtml(n.channel_label || n.channel || '')}${redundant ? '' : ' · ' + escapeHtml(rl)}</span>
            ${n.result !== 'ok' ? `<span class="tag num">${escapeHtml(n.result_label || n.result || '')}</span>` : ''}
            ${n.reason ? `<div class="muted">${escapeHtml(n.reason)}</div>` : ''}
          </span>
        </div>`; }).join('')}</div>`
      : emptyHtml('暂无提醒记录', '任务保存时、到期前 1 天、截止当日、逾期都会生成记录。'),
    footer: '<button class="btn" type="button" data-dlg-close data-autofocus>关闭</button>',
  });
  try { await api('/api/notifications/read', { method: 'POST' }); } catch (e) { /* 静默 */ }
  $('#reminder-count').textContent = '';
}

/* ---------------------------------------------------------------- 设置 */
const POLICY_FIELDS = [
  ['quiet_start', '安静时段起（时）', 0, 23],
  ['quiet_end', '安静时段止（时）', 0, 23],
  ['overdue_interval_days', '逾期提醒间隔（天）', 1, 14],
  ['max_overdue_pushes', '同一任务逾期最多推送（次）', 1, 10],
  ['escalate_days', '逾期几天后升级（天）', 1, 30],
];

async function openSettingsDialog() {
  let cfg;
  try { cfg = await api('/api/settings'); }
  catch (e) { toast(errText(e), 'error'); return; }
  const ch = cfg.channels || {};
  const pol = cfg.policy || {};
  const flags = cfg.flags || {};

  const policyHtml = POLICY_FIELDS.map(([k, label, lo, hi]) => `
    <div class="field">
      <label for="set-${k}">${label}</label>
      <input class="input" id="set-${k}" type="number" min="${lo}" max="${hi}"
             value="${pol[k] != null ? pol[k] : ''}">
    </div>`).join('');

  const llm = cfg.llm || {};
  const asrCfg = cfg.asr || {};
  const llmHtml = `
    <div class="section-head" style="margin-bottom:var(--sp-4)"><h2>模型 / API</h2></div>
    <div class="hint" style="margin-bottom:var(--sp-4)">识别纪要与任务所用的模型服务。保存后立即生效，无需重启。密钥只显示末尾 4 位，保持不动就是沿用原值。</div>
    <div class="grid-2" style="margin-bottom:var(--sp-4)">
      <div class="field">
        <label for="set-llm-base">服务地址</label>
        <input class="input" id="set-llm-base" type="text" placeholder="https://api.deepseek.com"
               value="${escapeHtml(llm.base_url || '')}">
      </div>
      <div class="field">
        <label for="set-llm-model">模型名</label>
        <input class="input" id="set-llm-model" type="text" placeholder="deepseek-chat"
               value="${escapeHtml(llm.model || '')}">
      </div>
    </div>
    <div class="grid-2" style="margin-bottom:var(--sp-4)">
      <div class="field">
        <label for="set-llm-key">密钥</label>
        <input class="input" id="set-llm-key" type="password" value="${escapeHtml(llm.api_key || '')}"
               ${llm.api_key_set ? 'placeholder="已设置（保持不动就是沿用原值）"' : 'placeholder="sk-…"'}>
      </div>
      <div class="field">
        <label for="set-llm-mode">识别方式</label>
        <select class="select" id="set-llm-mode">
          <option value="auto" ${llm.mode !== 'real' && llm.mode !== 'mock' ? 'selected' : ''}>自动（配置了模型服务就用真实模型）</option>
          <option value="real" ${llm.mode === 'real' ? 'selected' : ''}>真实模型</option>
          <option value="mock" ${llm.mode === 'mock' ? 'selected' : ''}>本地规则（不联网）</option>
        </select>
        <div class="hint">${llm.mock ? '当前使用：本地规则识别（不联网）' : '当前使用：真实模型 ' + escapeHtml(llm.model || '')}</div>
      </div>
      <div class="field">
        <label for="set-llm-timeout">单次等待上限（秒）</label>
        <input class="input" id="set-llm-timeout" type="number" min="5" max="1800"
               value="${Number(llm.timeout || 180)}">
        <div class="hint">连接等待 ${Number(llm.connect_timeout || 10)}s · 最多重试 ${Number(llm.max_retries ?? 1)} 次。模型响应慢时可以临时调大。</div>
      </div>
      <div class="field">
        <label for="set-llm-max-tokens">单次输出上限</label>
        <input class="input" id="set-llm-max-tokens" type="number"
               min="${Number(llm.max_tokens_min || 256)}"
               max="${Number(llm.max_tokens_max || 128000)}" step="1024"
               value="${Number(llm.max_tokens || 16384)}">
        <div class="hint">${Number(llm.max_tokens || 0) < Number(llm.max_tokens_safe || 16384)
          ? `⚠ 低于实测安全下限 ${Number(llm.max_tokens_safe || 16384)}：长会议的识别结果会被服务中断，报错显示「解析失败」而不是等待过久，容易查错方向。`
          : `长会议识别的实测安全下限 ${Number(llm.max_tokens_safe || 16384)} tokens。低于它结果可能不完整。`}</div>
      </div>
    </div>
    <div class="field" style="margin-bottom:var(--sp-6)">
      <label class="checkline"><input type="checkbox" id="set-llm-fallback" ${llm.fallback ? 'checked' : ''}> 模型不可用时自动改用本地规则识别（推荐）</label>
      <div class="hint">开启后：模型服务失败时会自动用内置规则识别，结果标注「本地规则（备用方式）」并提示人工复核，流程不中断。关闭后：模型失败即整体失败。</div>
    </div>
    <div style="display:flex;gap:var(--sp-2);align-items:center;margin-bottom:var(--sp-6)">
      <button class="btn btn-sm" type="button" data-test-llm>保存并测试模型连接</button>
      <span class="muted-2" id="test-llm-result"></span>
    </div>
    <div class="grid-2" style="margin-bottom:var(--sp-4)">
      <div class="field">
        <label for="set-asr-url">转写服务地址（可选，需兼容 OpenAI 格式）</label>
        <input class="input" id="set-asr-url" type="text" placeholder="留空使用本地引擎"
               value="${escapeHtml(asrCfg.api_url || '')}">
        <div class="hint">当前引擎：${asrCfg.engine ? escapeHtml(asrCfg.engine) : '无（录音转写不可用）'}</div>
      </div>
      <div class="field">
        <label for="set-asr-model">转写模型大小</label>
        <input class="input" id="set-asr-model" type="text" placeholder="small"
               value="${escapeHtml(asrCfg.model || '')}">
      </div>
    </div>
    <div class="field" style="margin-bottom:var(--sp-6)">
      <label for="set-asr-key">转写服务密钥（可选）</label>
      <input class="input" id="set-asr-key" type="password" value="${escapeHtml(asrCfg.api_key || '')}"
             ${asrCfg.api_key_set ? 'placeholder="已设置（保持不动就是沿用原值）"' : ''}>
    </div>`;

  // 通知开关（逾期升级 / 周报）的唯一渲染源。
  // 【修复】此前本段只有引用没有定义，模板求值时抛 ReferenceError，
  // 导致整个设置面板无法渲染（设置按钮点了没反应）。
  const flagsHtml = `
    <label class="checkline"><input type="checkbox" id="set-escalate" ${flags.escalate_enabled ? 'checked' : ''}> 逾期升级抄送会议创建人 / 上级</label>
    <label class="checkline"><input type="checkbox" id="set-weekly" ${flags.weekly_report ? 'checked' : ''}> 每周一推送任务周报</label>`;

  const body = `
    ${llmHtml}
    <div class="section-head" style="margin-bottom:var(--sp-4)"><h2>提醒方式</h2></div>
    ${flagsHtml}
    <div class="field" style="margin-bottom:var(--sp-5)">
      <label for="set-webhook">企业微信群机器人地址</label>
      <input class="input" id="set-webhook" type="text" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…"
             value="${escapeHtml(ch.wecom_webhook || '')}">
      <div class="hint">在企微群「群机器人 → 添加机器人」复制地址。无需企业管理员权限，配置后提醒即发到群里。</div>
    </div>
    <div class="grid-2" style="margin-bottom:var(--sp-5)">
      <div class="field">
        <label for="set-corp">企业微信 CorpID（应用消息，可选）</label>
        <input class="input" id="set-corp" type="text" value="${escapeHtml(ch.wecom_corp_id || '')}">
      </div>
      <div class="field">
        <label for="set-secret">应用 Secret（可选）</label>
        <input class="input" id="set-secret" type="password" value="${escapeHtml(ch.wecom_secret || '')}"
               ${ch.wecom_secret_set ? 'placeholder="已设置（保持不动就是沿用原值）"' : ''}>
        <div class="hint">${ch.wecom_secret_set ? '已设置，只显示末尾 4 位；保持不变即可，输入新值则替换。' : ''}</div>
      </div>
    </div>
    <div class="grid-2" style="margin-bottom:var(--sp-5)">
      <div class="field">
        <label for="set-agent">应用 AgentID（可选）</label>
        <input class="input" id="set-agent" type="text" value="${escapeHtml(ch.wecom_agent_id || '')}">
      </div>
      <div class="field">
        <label for="set-to-user">应用消息收件人（可选）</label>
        <input class="input" id="set-to-user" type="text" placeholder="企微 UserId，多个用 | 分隔；留空发给全员"
               value="${escapeHtml(ch.wecom_to_user || '')}">
      </div>
    </div>
    <div class="grid-2" style="margin-bottom:var(--sp-5)">
      <div class="field">
        <label for="set-email">邮件发送（可选）</label>
        <input class="input" id="set-email" type="text" placeholder="smtp.qq.com:465|user@x.com|password"
               value="${escapeHtml(ch.email || '')}">
        <div class="hint">格式：服务器:端口|发件邮箱|密码</div>
      </div>
      <div class="field">
        <label for="set-email-to">邮件默认收件人（可选）</label>
        <input class="input" id="set-email-to" type="text" placeholder="成员没绑定邮箱时，发到这个地址"
               value="${escapeHtml(ch.email_default_to || '')}">
        <div class="hint">成员绑定邮箱后直达个人；否则用这里填的地址。</div>
      </div>
    </div>
    ${cfg.public_base_is_local ? `
    <div class="warn-banner" style="background:var(--warn-soft,#FEF3C7);border:1px solid var(--warn,#D97706);border-radius:var(--r-md);padding:var(--sp-3) var(--sp-4);margin-bottom:var(--sp-5)">
      <strong>回执链接仍是本机地址，外部人员打不开</strong>
      <div class="hint">在项目根目录 .env 中配置 PUBLIC_BASE=http://&lt;局域网IP或域名&gt;:8765 并重启服务。</div>
    </div>` : ''}
    <div style="display:flex;gap:var(--sp-2);align-items:center;margin-bottom:var(--sp-6)">
      <button class="btn btn-sm" type="button" data-test-send>发送测试消息</button>
      <span class="muted-2" id="test-send-result">${escapeHtml(cfg.status_text || '')}</span>
    </div>

    <div class="section-head" style="margin-bottom:var(--sp-4)"><h2>提醒策略</h2></div>
    <div class="field" style="margin-bottom:var(--sp-4)">
      <label for="set-hour">每日提醒时间（小时）</label>
      <input class="input" id="set-hour" type="number" min="0" max="23" value="${cfg.remind_hour != null ? cfg.remind_hour : 9}">
    </div>
    <div class="grid-2" style="margin-bottom:var(--sp-4)">${policyHtml}</div>
    <div class="hint" style="margin-bottom:var(--sp-6)">安静时段（默认 22:00-08:00）内自动扫描不推送；手动触发不受限。回执链接有效期 72 小时，一次性使用。</div>

    <div class="section-head" style="margin-bottom:var(--sp-4)"><h2>成员绑定</h2></div>
    <div class="hint" style="margin-bottom:var(--sp-4)">企微 UserId / 手机号 / 邮箱用于精准提醒（@ 与邮件直达）；系统不会按姓名自动推断，避免同名错发。${cfg.public_base ? `回执链接域名：${escapeHtml(cfg.public_base)}` : ''}</div>
    <div id="bind-host">${loadingHtml(3)}</div>`;

  Dialog.open({
    title: '设置',
    body,
    width: 640,
    footer: `
      <button class="btn" type="button" data-dlg-close>取消</button>
      <button class="btn btn-primary" type="button" data-save-settings data-autofocus>保存</button>`,
    onMount(root) {
      $('[data-save-settings]', root).addEventListener('click', async () => {
        const policy = {};
        for (const [k] of POLICY_FIELDS) {
          const v = $(`#set-${k}`, root).value;
          if (v !== '') policy[k] = Number(v);
        }
        try {
          await api('/api/settings', {
            method: 'PUT',
            body: {
              channels: {
                wecom_webhook: $('#set-webhook', root).value.trim(),
                wecom_corp_id: $('#set-corp', root).value.trim(),
                wecom_secret: $('#set-secret', root).value.trim(),
                wecom_agent_id: $('#set-agent', root).value.trim(),
                wecom_to_user: $('#set-to-user', root).value.trim(),
                email: $('#set-email', root).value.trim(),
                email_default_to: $('#set-email-to', root).value.trim(),
              },
              remind_hour: Number($('#set-hour', root).value),
              policy,
              flags: {
                escalate_enabled: $('#set-escalate', root).checked,
                weekly_report: $('#set-weekly', root).checked,
              },
              llm: {
                base_url: $('#set-llm-base', root).value.trim(),
                model: $('#set-llm-model', root).value.trim(),
                api_key: $('#set-llm-key', root).value.trim(),
                mode: $('#set-llm-mode', root).value,
                timeout: Number($('#set-llm-timeout', root).value),
                max_tokens: Number($('#set-llm-max-tokens', root).value),
                fallback: $('#set-llm-fallback', root).checked,
              },
              asr: {
                api_url: $('#set-asr-url', root).value.trim(),
                model: $('#set-asr-model', root).value.trim(),
                api_key: $('#set-asr-key', root).value.trim(),
              },
            },
          });
          toast('设置已保存', 'success');
          Dialog.close();
          await loadHealth();
          renderChannelBanner();
        } catch (e) { toast(errText(e), 'error'); }
      });

      $('[data-test-send]', root).addEventListener('click', async (ev) => {
        const btn = ev.currentTarget;
        btn.disabled = true;
        const out = $('#test-send-result', root);
        out.textContent = '发送中…';
        try {
          const r = await api('/api/settings/test', { method: 'POST' });
          out.textContent = r.ok ? `已发送到「${r.label}」，请查收` : `失败：${r.reason}`;
          toast(r.ok ? '测试消息已发送' : '测试发送失败', r.ok ? 'success' : 'error');
        } catch (e) {
          out.textContent = errText(e);
          toast(errText(e), 'error');
        } finally { btn.disabled = false; }
      });

      $('[data-test-llm]', root).addEventListener('click', async (ev) => {
        const btn = ev.currentTarget;
        btn.disabled = true;
        const out = $('#test-llm-result', root);
        out.textContent = '保存并测试中…';
        try {
          // 先保存再测，保证测的就是用户刚填的配置（否则测的是旧值，误导）
          await api('/api/settings', {
            method: 'PUT',
            body: {
              llm: {
                base_url: $('#set-llm-base', root).value.trim(),
                model: $('#set-llm-model', root).value.trim(),
                api_key: $('#set-llm-key', root).value.trim(),
                mode: $('#set-llm-mode', root).value,
                timeout: Number($('#set-llm-timeout', root).value),
                max_tokens: Number($('#set-llm-max-tokens', root).value),
                fallback: $('#set-llm-fallback', root).checked,
              },
            },
          });
          const r = await api('/api/settings/test_llm', { method: 'POST' });
          out.textContent = r.message || (r.ok ? '连接正常' : '连接失败');
          toast(r.ok ? '模型连接可用' : '模型连接失败', r.ok ? 'success' : 'error');
        } catch (e) {
          out.textContent = errText(e);
          toast(errText(e), 'error');
        } finally { btn.disabled = false; }
      });

      bindMemberTable(root);
    },
  });
}

async function bindMemberTable(root) {
  const host = $('#bind-host', root);
  if (!host) return;
  let users;
  try { users = await api('/api/users'); }
  catch (e) { host.innerHTML = errorHtml(errText(e)); return; }
  if (!users.length) {
    host.innerHTML = emptyHtml('暂无成员', '导入会议纪要后成员会自动出现在这里。');
    return;
  }
  host.innerHTML = `<div class="bind-table">${users.map(u => `
    <div class="bind-row" data-uid="${u.id}">
      <div class="bind-name">
        <span>${escapeHtml(u.name)}</span>
        ${u.department ? `<span class="muted">${escapeHtml(u.department)}</span>` : ''}
        ${u.wecom_userid || u.mobile || u.leader_name
          ? '<span class="tag">已绑定</span>'
          : '<span class="tag tag-warn">未绑定</span>'}
      </div>
      <div class="bind-inputs">
        <input class="input" placeholder="企微 UserId" data-b="wecom_userid" value="${escapeHtml(u.wecom_userid || '')}">
        <input class="input" placeholder="手机号" data-b="mobile" inputmode="numeric" value="${escapeHtml(u.mobile || '')}">
        <input class="input" placeholder="邮箱（邮件直达）" data-b="email" value="${escapeHtml(u.email || '')}">
        <select class="select" data-b="leader_id">
          <option value="">无上级</option>
          ${users.filter(x => x.id !== u.id).map(x =>
            `<option value="${x.id}" ${u.leader_id === x.id ? 'selected' : ''}>${escapeHtml(x.name)}</option>`).join('')}
        </select>
        <button class="btn btn-sm" type="button" data-bind-save>保存</button>
      </div>
    </div>`).join('')}</div>`;

  $$('.bind-row', host).forEach(row => {
    $('[data-bind-save]', row).addEventListener('click', async () => {
      const uid = row.dataset.uid;
      const body = {};
      $$('[data-b]', row).forEach(inp => { body[inp.dataset.b] = inp.value.trim(); });
      body.leader_id = body.leader_id || null;
      try {
        await api('/api/users/' + uid, { method: 'PUT', body });
        toast('绑定已保存', 'success');
      } catch (e) { toast(errText(e), 'error'); }
    });
  });
}

/* ---------------------------------------------------------------- 数据加载 */
/**
 * 工作台熔断横幅（V9）。
 * 与侧栏 #llm-breaker-tag 是同一份数据的两个呈现位：侧栏在移动端
 * 整体隐藏，只做侧栏等于手机用户永远看不到原因。
 * 只在熔断打开时渲染，且带「立即重试」入口 —— 用户改完上游配置
 * 不该只能干等冷却结束。
 */
function renderBreakerBanner() {
  const host = $('#wb-breaker-host');
  if (!host) return;
  const bk = (STATE.health && STATE.health.llm && STATE.health.llm.breaker) || {};
  if (!bk.open) { host.innerHTML = ''; return; }
  const secs = Math.round(bk.remaining || 0);
  host.innerHTML = `<div class="banner is-warn">
    <span class="banner-title">模型服务暂停使用</span>
    <span>模型服务已连续 ${bk.consecutive || 0} 次没有回应（${escapeHtml(bk.reason || '未知原因')}）。
      约 ${secs} 秒后自动重试，期间直接用本地规则识别，结果会标注「本地规则（备用方式）」。</span>
    <div class="spacer"></div>
    <button class="btn btn-sm" type="button" id="btn-breaker-retry">立即重试</button>
  </div>`;
  const btn = $('#btn-breaker-retry');
  if (btn) {
    btn.addEventListener('click', async () => {
      btn.disabled = true;
      btn.textContent = '测试中…';
      try {
        const r = await api('/api/settings/test_llm', {
          method: 'POST', timeoutMs: 60000,
        });
        toast(r.message || (r.ok ? '模型服务已恢复' : '模型服务仍不可用'), r.ok ? 'success' : 'error');
      } catch (e) {
        toast(errText(e), 'error');
      } finally {
        await loadHealth();
      }
    });
  }
}

async function loadHealth() {
  try {
    STATE.health = await api('/api/health');
    $('#mode-tag').textContent = '识别方式：' +
      (STATE.health.mock ? '本地规则（没有配置模型密钥）' : '模型 ' + STATE.health.model);
    $('#db-tag').textContent = '任务 ' + (STATE.health.task_count || 0) + ' 条';
    // V9：熔断状态必须可见。上游挂死时识别会「秒回本地规则结果」，
    // 不解释的话，用户只会觉得结果质量莫名变差，甚至怀疑数据造假。
    renderBreakerBanner();
    const btag = $('#llm-breaker-tag');
    if (btag) {
      const bk = (STATE.health.llm && STATE.health.llm.breaker) || {};
      if (bk.open) {
        btag.textContent = '模型服务暂停使用（约 ' + Math.round(bk.remaining || 0)
          + ' 秒后重试），当前直接用本地规则识别';
        btag.classList.add('is-warn');
        btag.title = '模型服务已连续 ' + (bk.consecutive || 0) + ' 次不可用，最近原因：'
          + (bk.reason || '未知') + '。等待期内不再请求模型服务，直接用本地规则。';
      } else {
        btag.textContent = '';
        btag.classList.remove('is-warn');
        btag.title = '';
      }
    }
    const asrInfo = STATE.health.asr || {};
    const tag = $('#asr-engine-tag');
    if (tag) {
      // 「引擎模块能 import」不等于「模型可用」：模型未下载或文件损坏时
      // 如实报出来。否则界面显示「转写引擎：faster-whisper」，用户一上传
      // 音频才吃到报错——典型的静默失败（V8）。
      let text, warn = false;
      if (!asrInfo.engine) {
        text = '转写引擎：未安装';
        warn = true;
      } else if (asrInfo.ready === false) {
        const why = asrInfo.reason === 'asr_model_corrupted' ? '模型文件损坏'
          : asrInfo.reason === 'asr_model_not_downloaded' ? '模型未下载'
          : (asrInfo.reason || '不可用');
        text = '转写引擎异常：' + why;
        warn = true;
      } else {
        text = '转写引擎：' + asrInfo.engine;
      }
      tag.textContent = text;
      tag.classList.toggle('is-warn', warn);
      if (asrInfo.guide) tag.title = asrInfo.guide;
    }
    // 引擎缺失或模型不可用时禁用录音入口，而不是点进去吃报错（V4.1 / V8）
    const audioSeg = document.querySelector('#input-seg .seg-item[data-mode="audio"]');
    if (audioSeg) {
      const noAsr = !asrInfo.ready;
      audioSeg.classList.toggle('is-disabled', noAsr);
      audioSeg.title = noAsr
        ? ('录音转写不可用：' + (asrInfo.guide
            || '当前环境无可用转写引擎（可在设置 → 模型 / API 配置 ASR）'))
        : '上传录音，转写后识别';
    }
  } catch (e) {
    const mt = $('#mode-tag');
    if (mt) mt.textContent = '服务未连接';
  }
  // 放在最后统一调用：成功与失败两条路径都要刷新胶囊，否则「服务未连接」
  // 时胶囊仍显示上一次的绿色「运行正常」——正是本项目禁止的静默失真。
  renderSysPill();
}

async function loadUsers() {
  STATE.users = await api('/api/users');
  const sel = $('#f-owner');
  sel.innerHTML = '<option value="">全部成员</option>' +
    STATE.users.map(u => `<option value="${u.id}" ${String(STATE.filter.owner_id) === String(u.id) ? 'selected' : ''}>${escapeHtml(u.name)}${u.department ? ' · ' + escapeHtml(u.department) : ''}</option>`).join('');
}

async function refreshAll() {
  await Promise.all([loadHealth(), loadUsers(), loadMeetings(), loadTasks()]);
  await loadWorkbench();
}

/* ---------------------------------------------------------------- 事件绑定 */
function bindEvents() {
  // 导航
  $$('[data-view]').forEach(el => {
    if (el.classList.contains('nav-item') || el.classList.contains('tab-item')) {
      el.addEventListener('click', () => setView(el.dataset.view));
    }
  });
  $('#btn-goto-new').addEventListener('click', () => setView('new'));

  // V11：工作台筛选 chips（原为 4 个 .stat 大统计格）。
  // data-filter 的取值与 STATE.filter 的字段全部沿用旧值，只有容器选择器变了；
  // 新增的 all 分支 = 清空全部条件，等价于「看全部任务」，与原「重置筛选」同义。
  $$('#wb-chips [data-filter]').forEach(btn => {
    btn.addEventListener('click', () => {
      const f = btn.dataset.filter;
      STATE.filter = { status: '', owner_id: '', meeting_id: '', overdue: false, due_today: false, keyword: '' };
      if (f === 'overdue') STATE.filter.overdue = true;
      else if (f === 'pending') STATE.filter.status = 'pending';
      else if (f === 'doing') STATE.filter.status = 'doing';
      else if (f === 'due_today') STATE.filter.due_today = true;
      syncFilterUI();
      setView('tasks');
      loadTasks();
    });
  });

  // 搜索快捷键提示按平台显示（Windows 显示 Ctrl K，Mac 显示 ⌘K）
  const kbd = document.querySelector('.search .kbd');
  if (kbd && !/Mac/i.test(navigator.platform || '')) kbd.textContent = 'Ctrl K';

  // 顶栏
  $('#btn-reminders').addEventListener('click', openRemindersDialog);
  $('#btn-settings').addEventListener('click', openSettingsDialog);
  $('#brand-home').addEventListener('click', () => setView('workbench'));
  $('#btn-new-quick').addEventListener('click', () => {
    setView('new');
    setTimeout(() => { const el = $('#new-topic'); if (el) el.focus(); }, 80);
  });
  $('#btn-run-reminder').addEventListener('click', runReminderScan);

  // V11：顶栏系统状态胶囊（原为侧栏 .sidebar-foot 平铺的四项）
  bindSysPill();

  // V11：批量操作。勾选框由行渲染动态产生，故走事件委托而不是逐行绑定。
  document.addEventListener('change', ev => {
    const cb = ev.target && ev.target.closest ? ev.target.closest('[data-pick]') : null;
    if (!cb) return;
    const id = String(cb.dataset.pick);
    if (cb.checked) STATE.picked.add(id); else STATE.picked.delete(id);
    syncBulkBar();
  });
  const bulkDoing = $('#bulk-doing');
  const bulkDone = $('#bulk-done');
  const bulkClear = $('#bulk-clear');
  if (bulkDoing) bulkDoing.addEventListener('click', () => bulkSetStatus('doing'));
  if (bulkDone) bulkDone.addEventListener('click', () => bulkSetStatus('done'));
  if (bulkClear) bulkClear.addEventListener('click', clearPicks);

  // 任务视图：列表 ⇄ 看板（单一状态源 STATE.taskMode）
  $('#btn-task-list').addEventListener('click', () => {
    if (STATE.taskMode === 'list') return;
    STATE.taskMode = 'list';
    renderTasks();
  });
  $('#btn-task-board').addEventListener('click', () => {
    if (STATE.taskMode === 'board') return;
    STATE.taskMode = 'board';
    renderTasks();
  });

  // 命令面板 ⌘K / Ctrl+K（可搜索执行任意命令）
  document.addEventListener('keydown', ev => {
    if ((ev.ctrlKey || ev.metaKey) && !ev.shiftKey && !ev.altKey &&
        (ev.key === 'k' || ev.key === 'K')) {
      ev.preventDefault();
      openCmdPanel();
    }
  });

  // 输入模式
  $$('#input-seg .seg-item').forEach(b => {
    b.addEventListener('click', () => setInputMode(b.dataset.mode));
  });

  // 文本
  $('#new-text').addEventListener('input', () => {
    $('#text-count').textContent = $('#new-text').value.length + ' 字';
  });
  $('#btn-sample').addEventListener('click', () => {
    $('#new-topic').value = $('#new-topic').value.trim() || '双周迭代同步会';
    if (!$('#new-held').value) {
      const d = new Date(Date.now() - 86400000);
      $('#new-held').value = d.toISOString().slice(0, 16);
    }
    $('#new-text').value = [
      '张三负责把登录接口改完，下周三前给到测试。',
      '李四跟进压测报告，本周五输出。',
      '王小明补充埋点字段，本月底前上线，这个优先级是 P0。',
      '陈静出新版设计稿，下周一给到前端。',
      '决定：灰度时间定在下周一，全量推迟到再下周一。',
      '风险：第三方短信通道可能延期，需要提前准备备用方案。',
      '待确认：是否需要兼容旧版客户端，下次会前定。',
    ].join('\n');
    $('#text-count').textContent = $('#new-text').value.length + ' 字';
    setInputMode('paste');
  });
  $('#btn-extract').addEventListener('click', runExtract);
  // V19 规则拆分视图（独立字段，不碰 new-*）。带存在性判断：
  // 选择器写错只跳过，不让整个 init() 挂掉（那会表现为「整页没反应」）。
  const rExtract = $('#btn-rules-extract');
  if (rExtract) rExtract.addEventListener('click', runRulesExtract);
  const rSample = $('#btn-rules-sample');
  if (rSample) rSample.addEventListener('click', () => {
    const ta = $('#rules-text');
    if (!ta) return;
    ta.value = RULES_SAMPLE;
    const tp = $('#rules-topic');
    if (tp) tp.value = tp.value.trim() || '双周迭代同步会';
    updateRulesCount();
    ta.focus();
  });
  const rText = $('#rules-text');
  if (rText) rText.addEventListener('input', updateRulesCount);


  // 文件上传
  $('#file-input').addEventListener('change', async ev => {
    const f = ev.target.files && ev.target.files[0];
    if (!f) return;
    const status = $('#file-status');
    try {
      const text = await f.text();
      $('#new-text').value = text;
      $('#text-count').textContent = text.length + ' 字';
      status.className = 'banner is-info';
      status.innerHTML = `<span class="banner-title">已读取 ${escapeHtml(f.name)}</span>
        <span class="muted-2">${text.length} 字，已填入文本框，可以改完再识别。</span>`;
      status.classList.remove('hidden');
      setInputMode('paste');
    } catch (e) {
      status.className = 'banner is-danger';
      status.innerHTML = `<span class="banner-title">读取失败</span><span class="muted-2">${escapeHtml(e.message || '')}</span>`;
      status.classList.remove('hidden');
    }
  });

  // 录音上传
  $('#audio-input').addEventListener('change', ev => {
    const f = ev.target.files && ev.target.files[0];
    if (f) uploadAudio(f);
  });

  // 筛选（单一状态源）
  $('#f-status').addEventListener('change', () => { STATE.filter.status = $('#f-status').value; loadTasks(); });
  $('#f-owner').addEventListener('change', () => { STATE.filter.owner_id = $('#f-owner').value; loadTasks(); });
  $('#f-meeting').addEventListener('change', () => { STATE.filter.meeting_id = $('#f-meeting').value; loadTasks(); });
  $('#f-overdue').addEventListener('click', () => {
    STATE.filter.overdue = !STATE.filter.overdue;
    syncFilterUI();
    loadTasks();
  });
  // V11 修正：与上面完全对称的一道开关
  $('#f-due').addEventListener('click', () => {
    STATE.filter.due_today = !STATE.filter.due_today;
    syncFilterUI();
    loadTasks();
  });
  $('#f-reset').addEventListener('click', () => {
    STATE.filter = { status: '', owner_id: '', meeting_id: '', overdue: false, due_today: false, keyword: '' };
    syncFilterUI();
    loadTasks();
  });

  // 搜索（防抖）
  let searchTimer = null;
  $('#q-search').addEventListener('input', () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      STATE.filter.keyword = $('#q-search').value.trim();
      if (STATE.view !== 'tasks') setView('tasks');
      loadTasks();
    }, 250);
  });

  // 导出
  $('#btn-export-csv').addEventListener('click', () => { location.href = '/api/export/tasks.csv'; });
  $('#btn-export-md').addEventListener('click', () => { location.href = '/api/export/tasks.md'; });

  // 全局委托：列表行 / 空态按钮 / 设置入口 / 重试
  document.addEventListener('click', async ev => {
    const t = ev.target.closest('button, [data-goto]');
    if (!t) return;

    if (t.dataset.goto) { setView(t.dataset.goto); return; }
    if (t.dataset.openTask) { openTaskDialog(Number(t.dataset.openTask)); return; }
    if (t.dataset.openMeeting) { openMeetingDialog(Number(t.dataset.openMeeting)); return; }
    if (t.dataset.delDraft) {
      const id = Number(t.dataset.delDraft);
      // 纪律第 4 条：统一走应用内确认组件（原为原生 confirm，样式割裂且移动端体验差）
      const ok = await Dialog.confirm({
        title: '删除会议草稿',
        message: '确定删除这份会议草稿？删除后不可恢复。',
        okText: '删除', danger: true,
      });
      if (!ok) return;
      try {
        await api('/api/meetings/' + id, { method: 'DELETE' });
        toast('已删除草稿');
        loadDrafts(); loadMeetings();
      } catch (e) { toast(errText(e), 'error'); }
      return;
    }
    if (t.dataset.openSettings) { openSettingsDialog(); return; }
    if (t.dataset.done) {
      try {
        await api('/api/tasks/' + t.dataset.done, { method: 'PUT', body: { status: 'done' } });
        toast('已标记完成', 'success');
        await refreshAll();
      } catch (e) { toast(errText(e), 'error'); }
      return;
    }
    if (t.dataset.retry) {
      if (t.dataset.retry === 'workbench') { delete $('#wb-list-host').dataset.loaded; loadWorkbench(); }
      if (t.dataset.retry === 'meetings') loadMeetings();
      if (t.dataset.retry === 'extract') runExtract();
      return;
    }
  });

  // 回车提交（表单可用性）
  document.addEventListener('keydown', ev => {
    if (ev.key !== 'Enter') return;
    const tag = (ev.target.tagName || '').toLowerCase();
    if (tag === 'textarea') return;
    if (tag === 'input' && ev.target.closest('.dialog')) {
      const save = $('[data-save-task]', $('#dialog-host'));
      if (save) { ev.preventDefault(); save.click(); }
    }
  });

  window.addEventListener('hashchange', () => {
    const name = (location.hash || '').replace('#/', '');
    if (name && name !== STATE.view && ['workbench', 'new', 'tasks', 'meetings', 'rules'].includes(name)) {
      setView(name, { silent: true });
    }
  });
}

/* ---------------------------------------------------------------- 启动 */
(async function init() {
  const d = new Date();
  const pad = n => String(n).padStart(2, '0');
  $('#new-held').value = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
  setInputMode('paste');
  bindEvents();

  const hash = (location.hash || '').replace('#/', '');
  if (['new', 'tasks', 'meetings', 'rules'].includes(hash)) setView(hash, { silent: true });

  try {
    await Promise.all([loadHealth(), loadUsers(), loadMeetings()]);
    await loadTasks();
    await loadWorkbench();
  } catch (e) {
    toast(errText(e), 'error');
  }
})();

/* ==========================================================================
   V3.2 · L2 应用化模块
   1) 工作台 hero 焦点卡  2) 立即扫描公共函数  3) 会议详情 Drawer
   4) ⌘K 命令面板
   纪律：只增量追加；不修改 V3.1 既有渲染函数；引用同名 state / api / toast。
   ========================================================================== */

/* ---------------------------------------------------------------- 1) Hero 焦点（V11 移除）
 *
 *  原实现在「需要处理」队列上方单开一张 hero 卡，复述「今日最紧迫的一项」，
 *  而正下方队列的首行就是同一件事 —— 同一事实说两遍，还把队列推下折线
 *  （截图实测：hero + 四统计格合计占掉首屏约 376px）。
 *  V11 把焦点交给队列首行承载：.row.is-focus（左缘竖条 + 加粗标题），
 *  逾期项本就被排到最前，红色截止时间由 taskRowHtml 的既有逻辑给出。
 *  此处保留说明性注释，不再有渲染分支，也不再需要 #hero-focus-* 这些 id。
 */

/* ---------------------------------------------------------------- 2) 立即扫描 */
async function runReminderScan() {
  const btn = $('#btn-run-reminder');
  if (btn) {
    if (btn.disabled) return;
    btn.classList.add('is-loading');
    btn.disabled = true;
  }
  try {
    const r = await api('/api/reminders/run', { method: 'POST' });
    // 口径：sent 含站内兜底，sent_external 才是真正发到企微/邮件的条数。
    // 只报 sent 会造成「推送成功 = 对方收到了」的假象 —— 实测 25 条日志
    // 全部 channel=inbox 却都记为 ok，界面照报「推送 N 条」。
    const ext = r.sent_external == null ? r.sent : r.sent_external;
    const inbox = r.sent_inbox || 0;
    if (r.delivery === 'inbox_only') {
      toast(`扫描完成：${inbox} 条仅写入站内提醒 —— 没有配置企微或邮件，外部一条都没发出`,
            'error');
    } else {
      toast(`扫描完成：外部推送 ${ext} 条，站内 ${inbox} 条`
            + (r.failed ? `，失败 ${r.failed} 条` : ''),
            r.failed ? 'error' : 'success');
    }
    await loadWorkbench();
    if (r.suspicious) toast('到期+逾期为 0，但库中有未完成任务，已记录排查提示', 'error');
  } catch (e) { toast(errText(e), 'error'); }
  finally {
    if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
  }
}

/* ---------------------------------------------------------------- 3) 会议详情 Drawer */
const Drawer = (() => {
  let lastFocus = null;

  function onKey(ev) {
    if (ev.key === 'Escape') { ev.stopPropagation(); close(); }
  }
  function close() {
    const host = $('#drawer-host');
    if (!host || !host.innerHTML) return;
    host.innerHTML = '';
    document.removeEventListener('keydown', onKey, true);
    if (lastFocus && lastFocus.focus) lastFocus.focus();
    lastFocus = null;
  }
  function open(html, onMount) {
    const host = $('#drawer-host');
    lastFocus = document.activeElement;
    host.innerHTML = html;
    const root = $('.drawer', host);
    $('[data-drawer-close]', host).addEventListener('click', close);
    $('[data-drawer-mask]', host).addEventListener('mousedown', ev => {
      if (ev.target === ev.currentTarget) close();
    });
    document.addEventListener('keydown', onKey, true);
    if (root) root.focus();
    if (onMount) onMount(root);
  }
  return { open, close };
})();

/* 会议详情抽屉内容：概览 / 任务 / 原文 三 tab */
function buildMeetingDrawer(m, review) {
  const held = escapeHtml((m.held_at || '').replace('T', ' ').slice(0, 16));
  const src = m.source_type === 'paste' ? '粘贴' : (m.source_type === 'audio' ? '录音' : escapeHtml(m.source_type || ''));
  const doneCnt = (m.tasks || []).filter(t => t.status === 'done').length;
  const overdueCnt = (m.tasks || []).filter(t => t.is_overdue).length;
  const headSub = `${held} · ${src}` +
    (m.tasks.length ? ` · 任务 ${m.tasks.length} · 完成 ${doneCnt}${overdueCnt ? ` · 逾期 ${overdueCnt}` : ''}` : ' · 暂无任务');

  const tabBtn = (key, label, cnt) => `
    <button class="dtab ${key === 'overview' ? 'is-active' : ''}" type="button" data-dtab="${key}" role="tab">
      ${label}${cnt ? `<span class="tab-cnt">${cnt}</span>` : ''}
    </button>`;

  Drawer.open(`
    <div class="drawer-mask" data-drawer-mask>
      <div class="drawer" tabindex="-1" role="dialog" aria-modal="true" aria-label="会议详情">
        <div class="drawer-head">
          <div class="drawer-head__lead">
            <h2>${escapeHtml(m.topic)}</h2>
            <div class="sub">${headSub}</div>
          </div>
          <button class="drawer-close" type="button" data-drawer-close aria-label="关闭">×</button>
        </div>
        <div class="drawer-tabs" role="tablist">
          ${tabBtn('overview', '概览')}
          ${tabBtn('tasks', '任务', m.tasks.length)}
          ${tabBtn('minutes', '纪要')}
          ${tabBtn('raw', '原文')}
        </div>
        <div class="drawer-body" data-drawer-body>
          ${overviewPaneHtml(m, review)}
        </div>
      </div>
    </div>`, root => {
    $$('[data-dtab]', root).forEach(btn => {
      btn.addEventListener('click', () => {
        $$('[data-dtab]', root).forEach(b => b.classList.toggle('is-active', b === btn));
        const body = $('[data-drawer-body]', root);
        const pane = btn.dataset.dtab;
        body.innerHTML = pane === 'tasks'
          ? taskPaneHtml(m.tasks)
          : (pane === 'raw' ? rawPaneHtml(m.raw_text || '')
            : (pane === 'minutes' ? minutesPaneHtml(m) : overviewPaneHtml(m, review)));
        bindPaneActions(root, m, review);
      });
    });
    bindPaneActions(root, m, review);
  });
}

/* ---------------------------------------------------------------- 会议纪要（公司模板 BDRD-XZ-002） */
function webMinutesOf(m) {
  if (!m.minutes_content) return null;
  let meta = {};
  try { meta = JSON.parse(m.minutes_meta || '{}') || {}; } catch (e) { meta = {}; }
  return { meta, content: m.minutes_content };
}

function minutesPaneHtml(m) {
  const min = webMinutesOf(m);
  if (!min) {
    return `
    <section class="drawer-sec">
      <h3>会议纪要（公司模板 BDRD-XZ-002）</h3>
      <div class="empty"><span class="muted-2">还没有生成纪要。生成后可在此直接编辑，任务表按任务库实时同步。</span></div>
      <div class="drawer-actions">
        <button class="btn btn-primary" type="button" data-minutes-generate>生成纪要</button>
        <span class="tag" id="minutes-hint"></span>
      </div>
    </section>`;
  }
  const meta = min.meta || {};
  const inp = (k, label, ph) => `
    <div class="field"><label>${label}</label>
      <input class="input" data-mmeta="${k}" value="${escapeHtml(meta[k] || '')}" placeholder="${ph || ''}"></div>`;
  return `
    <section class="drawer-sec">
      <h3>纪要头部信息</h3>
      <div class="grid-2">
        ${inp('host', '主持人')}${inp('recorder', '记录人')}
        ${inp('location', '地点')}${inp('code', '编码')}
        ${inp('attendees', '与会者')}${inp('absentees', '缺席者')}
        ${inp('topics', '议题')}
        <div class="field"><label>会议密级</label>
          <select class="select" data-mmeta="level">
            <option value="内部公开类" ${meta.level !== '机密类' ? 'selected' : ''}>内部公开类</option>
            <option value="机密类" ${meta.level === '机密类' ? 'selected' : ''}>机密类</option>
          </select></div>
      </div>
    </section>
    <section class="drawer-sec">
      <h3>会议内容（可编辑）</h3>
      <textarea class="textarea" id="minutes-content" rows="14">${escapeHtml(min.content)}</textarea>
      <div class="muted-2" style="margin-top:6px">会后工作事项表在导出时从任务库实时生成（当前 ${m.tasks.length} 条，含状态）。</div>
    </section>
    <div class="drawer-actions">
      <button class="btn btn-primary" type="button" data-minutes-save>保存修改</button>
      <button class="btn" type="button" data-minutes-regen>重新生成（替换当前内容）</button>
      <button class="btn" type="button" data-minutes-copy>复制 Markdown</button>
      <a class="btn" href="/api/meetings/${m.id}/minutes.md" download>下载 .md</a>
      <span class="tag" id="minutes-hint"></span>
    </div>`;
}

function collectWebMinutes(root) {
  const meta = {};
  $$('[data-mmeta]', root).forEach(el => { meta[el.dataset.mmeta] = el.value.trim(); });
  return { meta, content: ($('#minutes-content', root) || {}).value?.trim() || '' };
}

async function webMinutesGenerate(root, m) {
  const hint = $('#minutes-hint', root);
  const btns = $$('[data-minutes-generate], [data-minutes-regen]', root);
  btns.forEach(b => { b.disabled = true; });
  let mtimer = null;
  if (hint) {
    const t0 = Date.now();
    const tick = () => {
      const s = Math.round((Date.now() - t0) / 1000);
      hint.textContent = s < 8
        ? '生成中，真实模型约 1-3 分钟…'
        : '生成中，已等待 ' + s + 's（模型响应慢时会自动改用本地摘录）…';
      hint.classList.toggle('is-warn', s >= 30);
    };
    tick();
    mtimer = setInterval(tick, 1000);
  }
  try {
    const res = await api(`/api/meetings/${m.id}/minutes/generate`,
      { method: 'POST', timeoutMs: llmWaitMs() });
    if (!res.ok) throw new Error(res.error || '纪要生成失败');
    m.minutes_meta = JSON.stringify(res.minutes.meta || {});
    m.minutes_content = res.minutes.content || '';
    m.minutes_updated_at = res.minutes_updated_at || '';
    const isFb = res.mode === 'local_fallback';
    toast('纪要已生成' + (res.mode === 'mock' ? '（用本地规则生成，仅供演示）'
      : isFb ? '（模型服务不可用，已改用本地摘录，请人工复核）' : ''),
      isFb ? 'error' : 'success');
    const body = $('[data-drawer-body]', root);
    body.innerHTML = minutesPaneHtml(m);
    bindPaneActions(root, m, null);
  } catch (e) {
    if (hint) hint.textContent = errText(e);
    toast('纪要生成失败：' + errText(e), 'error');
  } finally {
    if (mtimer) clearInterval(mtimer);
    btns.forEach(b => { b.disabled = false; });
  }
}

async function webMinutesSave(root, m) {
  const hint = $('#minutes-hint', root);
  try {
    const res = await api(`/api/meetings/${m.id}/minutes`, {
      method: 'PUT',
      body: JSON.stringify({ minutes: collectWebMinutes(root) }),
    });
    if (!res.ok) throw new Error(res.error || '保存失败');
    m.minutes_meta = JSON.stringify(res.minutes.meta || {});
    m.minutes_content = res.minutes.content || '';
    m.minutes_updated_at = new Date().toISOString().slice(0, 19).replace('T', ' ');
    toast('纪要已保存', 'success');
    if (hint) hint.textContent = '已保存';
  } catch (e) {
    toast('保存失败：' + errText(e), 'error');
  }
}

/** 列表项原文统一取字符串或 {content|description} 对象 */
function extraText(v) {
  return typeof v === 'string' ? v : (v && (v.content || v.description)) || '';
}

function overviewPaneHtml(m, review) {
  const statLine = s => s
    ? `上次（${escapeHtml((s.held_at || '').slice(0, 10))}）：共 ${s.total} · 完成 ${s.done} · 进行中 ${s.doing} · 待开始 ${s.todo} · 逾期 ${s.overdue} · 待确认 ${s.pending}`
    : '';
  const prevCard = review && review.stats ? `
    <div class="banner is-info">
      <span class="banner-title">上次同主题会议</span>
      <span class="muted">${escapeHtml(statLine(review.stats))}</span>
      <div class="spacer"></div>
      <button class="btn-link" type="button" data-copy-review>复制回顾</button>
    </div>` : '';

  const sec = (key, label, icon) => {
    const arr = (m[key] || []).map(extraText).filter(Boolean);
    return `
    <section class="drawer-sec">
      <h3>${IC(icon)}${label}<span class="muted-2">${arr.length}</span></h3>
      ${arr.length ? `<ul>${arr.map(v => `<li>${escapeHtml(v)}</li>`).join('')}</ul>`
        : '<div class="empty"><span class="muted-2">无</span></div>'}
    </section>`;
  };

  return prevCard +
    sec('decisions', '决策', 'i-decision') +
    sec('risks', '风险', 'i-doc') +
    sec('pendings', '待确认', 'i-clock');
}

function taskPaneHtml(tasks) {
  if (!tasks || !tasks.length) {
    return emptyHtml('这场会议还没有保存任务', '在「任务管理」或工作台可以对已保存的任务操作。');
  }
  return `<div class="rows">${tasks.map(t => `
    <div class="row">
      <div class="col-title">
        ${statusHtml(t)}
        <button class="btn-link row-title ellip" type="button" data-open-task="${t.id}">${escapeHtml(t.title)}</button>
        ${t.priority ? `<span class="prio ${t.priority === 'P0' ? 'is-p0' : ''}">${escapeHtml(t.priority)}</span>` : ''}
      </div>
      <div class="row-meta" data-label="负责人">${escapeHtml(t.owner_name || '待确认')}</div>
      <div class="row-deadline ${t.is_overdue ? 'is-overdue' : ''}" data-label="截止">${fmtDeadline(t)}</div>
      <div class="col-actions">
        ${t.status !== 'done' ? `<button class="btn btn-sm" type="button" data-done="${t.id}">完成</button>` : ''}
        <button class="btn btn-sm" type="button" data-open-task="${t.id}">详情</button>
      </div>
    </div>`).join('')}</div>`;
}

function rawPaneHtml(raw) {
  if (!raw) return emptyHtml('无原文', '这场会议没有保存逐字稿。');
  const len = raw.length;
  return `
    <div class="drawer-sec">
      <h3>${IC('i-doc')}逐字稿<span class="muted-2">${len} 字</span></h3>
      <pre class="raw-box">${escapeHtml(raw)}</pre>
    </div>`;
}

function bindPaneActions(root, m, review) {
  const minGen = $('[data-minutes-generate]', root);
  if (minGen) minGen.addEventListener('click', () => webMinutesGenerate(root, m));
  const minSave = $('[data-minutes-save]', root);
  if (minSave) minSave.addEventListener('click', () => webMinutesSave(root, m));
  const minRegen = $('[data-minutes-regen]', root);
  if (minRegen) minRegen.addEventListener('click', async () => {
    // 纪律第 4 条：不使用 window.confirm（原生弹窗样式割裂、无法扩展）。
    // 改用应用内确认组件 Dialog.confirm，与放弃识别等交互保持一致。
    const ok = await Dialog.confirm({
      title: '重新生成纪要',
      message: '重新生成会覆盖当前纪要内容（含人工修改），确定继续吗？',
      okText: '替换并重新生成', danger: true,
    });
    if (ok) webMinutesGenerate(root, m);
  });
  const minCopy = $('[data-minutes-copy]', root);
  if (minCopy) minCopy.addEventListener('click', async () => {
    try {
      const r = await fetch(`/api/meetings/${m.id}/minutes.md`);
      await navigator.clipboard.writeText(await r.text());
      toast('纪要 Markdown 已复制', 'success');
    } catch (e) { toast('复制失败，请用「下载 .md」', 'error'); }
  });
  const copyBtn = $('[data-copy-review]', root);
  if (copyBtn) copyBtn.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText((review && review.markdown) || '');
      toast('回顾内容已复制', 'success');
    } catch (e) { toast('浏览器不允许自动复制，请手动选择', 'error'); }
  });
}

/* ---------------------------------------------------------------- 4) ⌘K 命令面板 */
const CMD_ITEMS = [
  { id: 'go-workbench', icon: 'i-dash', title: '回到工作台', hint: '今日焦点与待处理', keys: ['workbench', '首页', '今日', '焦点', '今天'] },
  { id: 'go-new', icon: 'i-meeting', title: '新建会议', hint: '粘贴/上传逐字稿，开始识别', keys: ['new', '新建', '会议', '导入', '粘贴', '纪要'] },
  { id: 'go-tasks', icon: 'i-tasks', title: '任务管理', hint: '列表 / 看板切换、筛选', keys: ['tasks', '任务', '列表', '看板', 'kanban'] },
  { id: 'go-meetings', icon: 'i-clock', title: '会议回顾', hint: '历史会议：决策 / 任务 / 原文', keys: ['meetings', '回顾', '历史', '会议'] },
  { id: 'go-rules', icon: 'i-list', title: '规则拆分（不用模型）', hint: '本机规则毫秒拆分纪要，不调用模型', keys: ['rules', '规则', '拆分', '本地', '离线', '不用模型'] },
  { id: 'remind', icon: 'i-refresh', title: '立即扫描催办', hint: '按规则推送企微/邮件提醒', keys: ['remind', '提醒', '催办', '扫描', '推送', 'run'] },
  { id: 'notif', icon: 'i-bell', title: '打开提醒中心', hint: '查看推送历史与回执', keys: ['通知', '动态', '历史', 'notif'] },
  { id: 'settings', icon: 'i-gear', title: '打开设置', hint: '提醒方式 / 成员绑定 / 提醒策略', keys: ['settings', '设置', '配置', '通道', '企微', 'webhook'] },
  { id: 'export-csv', icon: 'i-doc', title: '导出任务 CSV', hint: '下载全部任务为表格', keys: ['csv', '导出', '表格', 'excel'] },
  { id: 'export-md', icon: 'i-doc', title: '导出任务 Markdown', hint: '下载全部任务为 Markdown', keys: ['md', 'markdown', '导出'] },
];

const CmdPanel = (() => {
  let activeIdx = 0;
  let filtered = [];

  function close() {
    const host = $('#cmd-host');
    host.innerHTML = '';
    document.removeEventListener('keydown', onKey, true);
  }
  function onKey(ev) {
    if (ev.key === 'Escape') { ev.stopPropagation(); close(); return; }
    if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
      ev.preventDefault();
      const step = ev.key === 'ArrowDown' ? 1 : -1;
      activeIdx = (activeIdx + step + filtered.length) % filtered.length;
      paint();
      return;
    }
    if (ev.key === 'Enter') {
      ev.preventDefault();
      const item = filtered[activeIdx];
      if (item) run(item.id);
      return;
    }
    if (ev.key.length === 1 || ev.key === 'Backspace') {
      // 输入框自身处理，但列表需跟随（input 事件已覆盖）
    }
  }
  function run(id) {
    close();
    switch (id) {
      case 'go-workbench': setView('workbench'); break;
      case 'go-new':
        setView('new');
        setTimeout(() => { const el = $('#new-topic'); if (el) el.focus(); }, 80);
        break;
      case 'go-tasks': setView('tasks'); break;
      case 'go-meetings': setView('meetings'); break;
      case 'go-rules':
        setView('rules');
        setTimeout(() => { const el = $('#rules-text'); if (el) el.focus(); }, 80);
        break;
      case 'remind': runReminderScan(); break;
      case 'notif': openRemindersDialog(); break;
      case 'settings': openSettingsDialog(); break;
      case 'export-csv': location.href = '/api/export/tasks.csv'; break;
      case 'export-md': location.href = '/api/export/tasks.md'; break;
      default: break;
    }
  }
  function itemHtml(it, i) {
    return `<button class="cmd-item ${i === activeIdx ? 'is-active' : ''}" type="button" data-cmd-idx="${i}" data-cmd="${it.id}">
      ${IC(it.icon)}
      <span class="cmd-item__title">${escapeHtml(it.title)}</span>
      <span class="cmd-item__hint">${escapeHtml(it.hint)}</span>
      <span class="cmd-item__kbd muted-2">↵</span>
    </button>`;
  }
  function paint() {
    const list = $('[data-cmd-list]', $('#cmd-host'));
    if (!list) return;
    $$('.cmd-item', list).forEach(el => {
      el.classList.toggle('is-active', Number(el.dataset.cmdIdx) === activeIdx);
    });
  }
  function open() {
    const host = $('#cmd-host');
    if (host.innerHTML) return; // 已打开
    activeIdx = 0;
    filtered = CMD_ITEMS.slice();
    host.innerHTML = `
      <div class="cmd-mask" data-cmd-mask>
        <div class="cmd-panel" role="dialog" aria-modal="true" aria-label="命令面板">
          <div class="cmd-input-row">
            ${IC('i-search')}
            <input class="cmd-input" data-cmd-input type="text" placeholder="输入命令或搜索…" autocomplete="off">
          </div>
          <div class="cmd-hint">↑↓ 选择 · ↵ 执行 · Esc 关闭</div>
          <div class="cmd-list" data-cmd-list>${filtered.map(itemHtml).join('')}</div>
        </div>
      </div>`;
    const input = $('[data-cmd-input]', host);
    const list = $('[data-cmd-list]', host);
    input.addEventListener('input', () => {
      const q = input.value.trim().toLowerCase();
      filtered = CMD_ITEMS.filter(it => {
        if (!q) return true;
        const hay = (it.title + ' ' + it.hint + ' ' + it.keys.join(' ')).toLowerCase();
        return hay.includes(q);
      });
      activeIdx = 0;
      list.innerHTML = filtered.length
        ? filtered.map(itemHtml).join('')
        : '<div class="cmd-empty">没有匹配的命令</div>';
    });
    list.addEventListener('mouseover', ev => {
      const el = ev.target.closest('.cmd-item');
      if (!el) return;
      activeIdx = Number(el.dataset.cmdIdx);
      paint();
    });
    list.addEventListener('click', ev => {
      const el = ev.target.closest('.cmd-item');
      if (!el) return;
      run(el.dataset.cmd);
    });
    $('[data-cmd-mask]', host).addEventListener('mousedown', ev => {
      if (ev.target === ev.currentTarget) close();
    });
    document.addEventListener('keydown', onKey, true);
    input.focus();
  }
  return { open, close };
})();

function openCmdPanel() { CmdPanel.open(); }
/* ==========================================================================
   V11 · 界面重设计模块（2026-09-16）

   1) setStep         新建会议的三步步骤条
   2) bindSysPill     顶栏系统状态胶囊的展开/收起
   3) renderSysPill   四项系统状态汇总为一个胶囊文案 + 颜色等级
   4) syncBulkBar     任务列表的吸底批量操作条
   5) bulkSetStatus   批量改状态（复用既有 PUT /api/tasks/<id>，后端零改动）

   纪律：只增量追加；不改既有渲染函数的语义；引用同名 state / api / toast。
   ========================================================================== */

/* ---------------------------------------------------------------- 1) 步骤条 */
const STEP_SELECTORS = ['#step-1', '#step-2', '#step-3'];

/**
 * 推进「填写纪要 → 识别内容 → 核对保存」。
 * @param {number} n 当前所处步骤（1..3）；前序步骤自动标记完成。
 */
function setStep(n) {
  STEP_SELECTORS.forEach((sel, i) => {
    const el = $(sel);
    if (!el) return;
    const step = i + 1;
    el.classList.toggle('is-done', step < n);
    el.classList.toggle('is-active', step === n);
  });
}

/* ---------------------------------------------------------------- 2) 系统状态胶囊 */

/** 展开/收起系统状态浮层；点浮层外部或按 Esc 收起。 */
function bindSysPill() {
  const wrap = $('#sys');
  const btn = $('#sys-btn');
  const pop = $('#sys-pop');
  if (!wrap || !btn || !pop) return;
  const setOpen = open => {
    pop.hidden = !open;
    btn.setAttribute('aria-expanded', open ? 'true' : 'false');
  };
  btn.addEventListener('click', ev => {
    ev.stopPropagation();            // 否则立刻被下面的 document 监听关掉
    setOpen(pop.hidden);
  });
  pop.addEventListener('click', ev => ev.stopPropagation());
  document.addEventListener('click', () => { if (!pop.hidden) setOpen(false); });
  document.addEventListener('keydown', ev => {
    if (ev.key === 'Escape' && !pop.hidden) setOpen(false);
  });
}

/**
 * 把四项系统状态汇总成「一个胶囊文案 + 颜色等级」。
 *
 * 关键：异常时**胶囊本身**必须变色。若只在展开面板里显示异常，实际效果
 * 与原来藏在侧栏 hover 里没有区别 —— 用户仍然「不点开就不知道」。
 * 判据优先级：服务未连接 > 模型熔断 > 本地规则模式 > 转写引擎不可用。
 */
function renderSysPill() {
  const wrap = $('#sys');
  const text = $('#sys-text');
  const dot = $('#sys-dot');
  if (!wrap || !text || !dot) return;
  const h = STATE.health;

  let level = 'ok';
  let label = '运行正常';
  let tip = '识别、转写、存储都正常';

  if (!h) {
    level = 'danger';
    label = '服务未连接';
    tip = '未能取到 /api/health，页面上的数据可能不是最新的。';
  } else {
    const bk = (h.llm && h.llm.breaker) || {};
    const asr = h.asr || {};
    if (bk.open) {
      level = 'warn';
      label = '模型服务异常';
      tip = `模型服务暂停使用（约 ${Math.round(bk.remaining || 0)}s 后重试），`
        + '当前用本地规则识别。点开看详情。';
    } else if (h.mock) {
      level = 'warn';
      label = '本地规则';
      tip = '没有配置模型密钥，使用本地规则识别。点开看详情。';
    } else if (!asr.engine || asr.ready === false) {
      level = 'warn';
      label = '转写不可用';
      tip = '录音转写不可用（粘贴 / 上传文本仍正常）。点开看详情。';
    }
  }

  text.textContent = label;
  wrap.classList.toggle('is-warn', level === 'warn');
  wrap.classList.toggle('is-danger', level === 'danger');
  const btn = $('#sys-btn');
  if (btn) btn.title = tip;
}

/* ---------------------------------------------------------------- 3) 批量操作条 */

/** 按 STATE.picked 同步吸底条：0 件时整条隐藏，完全不占版面。 */
function syncBulkBar() {
  const bar = $('#bulk-bar');
  if (!bar) return;
  const n = STATE.picked.size;
  bar.hidden = n === 0;
  const c = $('#bulk-count');
  if (c) c.textContent = `已选 ${n} 件`;
}

/** 取消全部勾选（含已渲染行上的勾选框视觉态）。 */
function clearPicks() {
  STATE.picked.clear();
  $$('[data-pick]').forEach(cb => { cb.checked = false; });
  syncBulkBar();
}

/**
 * 批量改状态。
 *
 * 刻意**不做**「批量催办」：后端的 /api/reminders/run 是全量扫描（按当前
 * 规则跑一遍），不是按 id 定向催办。硬做成批量按钮会给出一个「点了其实
 * 没针对这些人」的假动作 —— 本项目明令禁止这类静默失真。等后端补上按
 * id 的催办端点后再加。
 *
 * 逐条 PUT，逐条计数：部分失败必须如实报出数量与 id，不掩盖。
 */
async function bulkSetStatus(next) {
  const ids = Array.from(STATE.picked);
  if (!ids.length) return;
  const btns = ['#bulk-doing', '#bulk-done'].map(s => $(s)).filter(Boolean);
  btns.forEach(b => { b.disabled = true; });
  const hint = $('#bulk-hint');
  let ok = 0;
  const failed = [];
  for (let i = 0; i < ids.length; i++) {
    if (hint) hint.textContent = `处理中 ${i + 1}/${ids.length}…`;
    try {
      await api('/api/tasks/' + ids[i], { method: 'PUT', body: { status: next } });
      ok += 1;
    } catch (e) {
      failed.push(ids[i]);
    }
  }
  btns.forEach(b => { b.disabled = false; });
  if (hint) hint.textContent = '';
  if (failed.length) {
    toast(`已更新 ${ok} 条，${failed.length} 条失败（id: ${failed.slice(0, 3).join(', ')}）`, 'error');
  } else {
    toast(`已更新 ${ok} 条`, 'success');
  }
  clearPicks();
  await refreshAll();
}
