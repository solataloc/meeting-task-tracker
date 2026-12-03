/* V17E-PLAIN-WORDING: 设置面板字段标签去英文术语（2026-09-28） */
/* V17-PLAIN-WORDING: 界面文案改为通俗书面语（2026-09-28 用户要求） */
/* ==========================================================================
   MTT Desktop · 会议任务助手（Meetily 式文档工作台）
   闭环主干：导入逐字稿 → 识别审阅 → 任务流转 → 提醒催办
   零框架，全部 fetch 同源 API。设计纪律：无 emoji、token 色、语义状态。
   ========================================================================== */
'use strict';

/* ---------- helpers ---------- */
const $  = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}
function icon(name, size) {
  return `<svg class="icon ${size ? 'icon-' + size : ''}" aria-hidden="true"><use href="#${name}"/></svg>`;
}
function elIcon(name, cls) {
  const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  s.setAttribute('class', 'icon' + (cls ? ' ' + cls : ''));
  s.setAttribute('aria-hidden', 'true');
  const u = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  u.setAttribute('href', '#' + name);
  s.appendChild(u);
  return s;
}
function today() {
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}
function relDate(s) { // 'YYYY-MM-DD HH:MM:SS' -> 今天/昨天/日期
  if (!s) return '';
  const day = s.slice(0, 10);
  const t = s.slice(11, 16);
  if (day === today()) return '今天 ' + t;
  const y = new Date(Date.now() - 864e5);
  const p = n => String(n).padStart(2, '0');
  if (day === `${y.getFullYear()}-${p(y.getMonth() + 1)}-${p(y.getDate())}`) return '昨天 ' + t;
  return day + ' ' + t;
}
function fmtDL(s, short) { // deadline -> 今天/明天 HH:MM；完整 YYYY-MM-DD HH:MM；short=MM/DD
  if (!s) return '未设截止';
  const day = s.slice(0, 10);
  const hm = s.slice(11, 16);
  if (day === today()) return '今天 ' + hm;
  const y = new Date(Date.now() + 864e5);
  const p = n => String(n).padStart(2, '0');
  if (day === `${y.getFullYear()}-${p(y.getMonth() + 1)}-${p(y.getDate())}`) return '明天 ' + hm;
  return short ? day.slice(5).replace('-', '/') : s.slice(0, 16).replace('T', ' ');
}
function toast(msg, type) {
  const host = $('#toast-host');
  const t = document.createElement('div');
  t.className = 'toast' + (type ? ' is-' + type : '');
  t.textContent = msg;
  host.appendChild(t);
  setTimeout(() => { t.style.opacity = '0'; t.style.transition = 'opacity .18s'; }, 3200);
  setTimeout(() => t.remove(), 3450);
}
async function api(path, opt) {
  opt = opt || {};
  // 8 分钟兜底超时（LLM 端点单次识别实测约 3 分钟，重试后最坏 6 分钟）
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), opt.timeout || 480000);
  let r;
  try {
    r = await fetch(path, Object.assign(
      { headers: { 'Content-Type': 'application/json' }, signal: ctl.signal }, opt));
  } catch (e) {
    clearTimeout(timer);
    if (e.name === 'AbortError') throw new Error('等待时间过长，请检查服务是否还在运行');
    throw e;
  }
  clearTimeout(timer);
  let data = null;
  try { data = await r.json(); } catch (e) { /* empty */ }
  if (!r.ok) {
    const msg = (data && data.error) ? data.error : `请求失败 (HTTP ${r.status})`;
    const e = new Error(msg);
    e.status = r.status; e.data = data;
    throw e;
  }
  return data;
}
const errText = e => (e && e.message) ? e.message : '网络错误';
const STATUS_TEXT = { pending: '待认领', todo: '待办', doing: '进行中', done: '已完成', blocked: '受阻', cancelled: '已取消' };
const SRCTEXT = { paste: '粘贴', file: '文件', audio: '录音' };

/* ---------- state ---------- */
const S = {
  meetings: [], users: [], usersById: {},
  health: null, settings: null,
  selId: null, detail: null,
  tab: 'notes', tFilter: 'all',
  q: '', tasksIdx: [],
  cfDraft: null,
};

/* ---------- API 调用 ---------- */
async function loadHealth() {
  try { S.health = await api('/api/health'); } catch (e) { S.health = null; }
}
async function loadUsers() {
  try {
    S.users = await api('/api/users') || [];
    S.usersById = {};
    S.users.forEach(u => S.usersById[u.id] = u);
  } catch (e) { S.users = []; }
}
async function loadMeetings() {
  S.meetings = await api('/api/meetings') || [];
  renderList();
  if (S.meetings.length === 0) showPane('empty');
}
function footStatus(text, cls) {
  const f = $('#foot-status');
  f.textContent = text;
  const box = f.closest('.col-foot');
  box.className = 'col-foot' + (cls ? ' is-' + cls : '');
}

/* ---------- 会议列表 ---------- */
function renderList() {
  const host = $('#meeting-list');
  $('#meeting-count').textContent = String(S.meetings.length);
  const q = S.q.trim().toLowerCase();
  const mtgs = q
    ? S.meetings.filter(m => (m.topic || '').toLowerCase().includes(q) || (m.held_at || '').includes(q))
    : S.meetings;
  // 任务全文命中（会议已命中则不重复列该会议的任务）
  let taskHits = [];
  if (q) {
    const hitMid = new Set(mtgs.map(m => String(m.id)));
    taskHits = (S.tasksIdx || []).filter(t =>
      !t.deleted_at && !hitMid.has(String(t.meeting_id)) &&
      ((t.title || '') + ' ' + (t.owner_name || '') + ' ' + (t.meeting_topic || '')).toLowerCase().includes(q)
    ).slice(0, 15);
  }
  const parts = [];
  if (taskHits.length) {
    parts.push(`<div class="hit-head">任务 ${taskHits.length}</div>`);
    parts.push(taskHits.map(t => `
      <button class="meet-item task-hit" type="button" data-mid="${t.meeting_id}" data-task-hit="${t.id}" title="打开所属会议">
        <span class="mi-date">${t.status === 'done' ? '已完成' : (t.is_overdue ? '已逾期' : (t.status === 'doing' ? '进行中' : '任务'))} · ${esc(t.meeting_topic || '未命名会议')}</span>
        <span class="mi-topic">${esc(t.title)}</span>
        <span class="mi-sub">${esc(t.owner_name || '未定负责人')}${t.deadline ? ' · ' + esc(fmtDL(t.deadline, true)) : ''}</span>
      </button>`).join(''));
  }
  if (mtgs.length) {
    if (q && taskHits.length) parts.push(`<div class="hit-head">会议 ${mtgs.length}</div>`);
    parts.push(mtgs.map(m => {
      const total = m.task_cnt || 0;
      const done = m.done_cnt || 0;
      const pct = total ? Math.round(done / total * 100) : 0;
      const allDone = total > 0 && done === total;
      const failed = m.llm_status === 'failed';
      const pend = (m.pending_cnt || 0) > 0;
      let stateIco = '';
      if (failed) stateIco = `<span class="mi-state-ico is-err">${icon('i-alert', 12)}</span>`;
      else if (allDone) stateIco = `<span class="mi-state-ico is-ok">${icon('i-check', 12)}</span>`;
      else if (total > 0) stateIco = `<span class="mi-state-ico is-idle">${icon('i-circle', 12)}</span>`;
      const active = Number(m.id) === Number(S.selId) ? ' is-active' : '';
      return `<button class="meet-item${active}" type="button" data-id="${m.id}" data-goto-meeting>
        <span class="mi-date">${esc(relDate(m.held_at))}${pend ? ' · 待确认' : ''}</span>
        <span class="mi-topic">${esc(m.topic)}</span>
        <span class="mi-sub">
          ${stateIco}
          <span class="mi-prog"><i style="width:${pct}%"></i></span>
          <span class="mi-badge">${done}/${total}${failed ? ' · 识别失败' : ''}</span>
        </span>
      </button>`;
    }).join(''));
  }
  if (!parts.length) {
    host.innerHTML = `<div class="list-empty">${q ? '没有匹配的会议或任务' : '还没有会议'}</div>`;
    return;
  }
  host.innerHTML = parts.join('');
}
async function loadTasksIdx() {
  try { S.tasksIdx = await api('/api/tasks') || []; }
  catch (e) { S.tasksIdx = []; }
}

/* ---------- 视图 ---------- */
function showPane(mode) {
  $('#empty-state').hidden = mode !== 'empty';
  $('#new-view').hidden = mode !== 'new';
  $('#detail-view').hidden = mode !== 'detail';
  if (mode === 'detail' && S.detail) renderDetail();
}
function clearNew() {
  $('#raw-text').value = '';
  $('#in-topic').value = '';
  $('#in-participants').value = '';
  $('#in-held').value = defaultHeld();
}
function defaultHeld() {
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T09:00`;
}
function openNew() {
  clearNew();
  showPane('new');
  setTimeout(() => $('#raw-text').focus(), 30);
}

/* ---------- 会议详情 ---------- */
async function selectMeeting(id) {
  S.selId = Number(id);
  S.tab = 'notes'; S.tFilter = 'all';
  renderList();
  // 不先切空态：等详情返回后直接替换视图，避免主区闪现"还没有会议"
  try {
    S.detail = await api('/api/meetings/' + id);
    renderDetail();
    showPane('detail');
  } catch (e) {
    S.detail = null;
    toast(errText(e), 'error');
    showPane('empty');
  }
}
function renderDetail() {
  const d = S.detail;
  if (!d) return;
  $('#d-topic').textContent = d.topic || '未命名会议';
  const llm = $('#d-llm');
  if (d.llm_status === 'failed') { llm.hidden = false; llm.className = 'tag tag-danger'; llm.textContent = '识别失败'; }
  else if (S.health && S.health.mock) { llm.hidden = false; llm.className = 'tag tag-warn'; llm.textContent = '本地规则识别'; }
  else { llm.hidden = true; }
  $('#d-held').textContent = relDate(d.held_at);
  const srcEl = $('#d-source');
  const srcTxt = SRCTEXT[d.source_type] || '';
  if (srcTxt) { srcEl.hidden = false; srcEl.textContent = srcTxt; }
  else { srcEl.hidden = true; }
  const tasks = d.tasks || [];
  $('#tab-c-notes').textContent = String(((d.decisions || []).length) + ((d.risks || []).length) + ((d.pendings || []).length));
  $('#tab-c-tasks').textContent = String(tasks.length);
  if (S.tab === 'notes') renderNotes();
  else if (S.tab === 'tasks') renderTasksTab();
  else if (S.tab === 'minutes') renderMinutes();
  else renderRaw();
  setTabUI();
}
function setTabUI() {
  $$('#detail-tabs .tab').forEach(b => b.classList.toggle('is-active', b.dataset.tab === S.tab));
  $('#tab-notes').hidden = S.tab !== 'notes';
  $('#tab-tasks').hidden = S.tab !== 'tasks';
  $('#tab-minutes').hidden = S.tab !== 'minutes';
  $('#tab-raw').hidden = S.tab !== 'raw';
}
function switchTab(tab) {
  S.tab = tab;
  if (tab === 'notes') renderNotes();
  else if (tab === 'tasks') renderTasksTab();
  else if (tab === 'minutes') renderMinutes();
  else renderRaw();
  setTabUI();
}

/* --- 产出 Tab --- */
function renderNotes() {
  const d = S.detail;
  if (!d) return;
  const host = $('#tab-notes');
  const parts = [];
  // 上次会议回顾
  parts.push(`<div id="review-strip-wrap"></div>`);
  // 决策
  const dec = d.decisions || [];
  parts.push(secHtml('决策', dec.length, dec.map(x =>
    `<div class="item item-decision">
       <span class="item-ico">${icon('i-check', 16)}</span>
       <div class="item-body">
         <div class="item-title">${esc(typeof x === 'string' ? x : (x.content || ''))}</div>
         ${(typeof x === 'object' && x.decision_maker) ? `<div class="item-meta"><span class="tag">${esc(x.decision_maker)}</span></div>` : ''}
       </div>
     </div>`).join('')));
  // 风险
  const risk = d.risks || [];
  const riskLv = x => (x && x.level === 'high') ? 'tag-danger' : ((x && x.level === 'medium') ? 'tag-warn' : 'tag');
  parts.push(secHtml('风险', risk.length, risk.map(x =>
    `<div class="item item-risk">
       <span class="item-ico">${icon('i-alert', 16)}</span>
       <div class="item-body">
         <div class="item-title">${esc(typeof x === 'string' ? x : (x.description || ''))}</div>
         ${(typeof x === 'object' && x.level) ? `<div class="item-meta"><span class="tag ${riskLv(x)}">${esc(x.level)}</span></div>` : ''}
       </div>
     </div>`).join('')));
  // 待确认
  const pend = d.pendings || [];
  parts.push(secHtml('待确认', pend.length, pend.map(x =>
    `<div class="item item-pending">
       <span class="item-ico">${icon('i-clock', 16)}</span>
       <div class="item-body">
         <div class="item-title">${esc(typeof x === 'string' ? x : (x.description || ''))}</div>
       </div>
     </div>`).join('')));
  host.innerHTML = parts.join('');
  loadReviewStrip();
}
function secHtml(title, cnt, rows) {
  return `<section class="sec">
    <div class="sec-head"><h3>${title}</h3><span class="cnt">${cnt} 条</span></div>
    ${cnt ? `<div class="item-list">${rows}</div>` : '<div class="empty-line muted">无</div>'}
  </section>`;
}
async function loadReviewStrip() {
  const wrap = $('#review-strip-wrap');
  if (!wrap) return;
  if (!S.detail || !S.detail.prev_meeting_id) { wrap.innerHTML = ''; return; }
  try {
    const rv = await api('/api/meetings/' + S.detail.id + '/review');
    if (!rv || !rv.stats) { wrap.innerHTML = ''; return; }
    const st = rv.stats;
    const strip = document.createElement('div');
    strip.className = 'review-strip';
    strip.innerHTML = `<span class="rs-ico">${icon('i-flag', 18)}</span>
      <div class="rs-txt">
        <div class="rs-title">上次会议 · ${esc(st.topic || '')}（${String(st.held_at || '').slice(0, 10)}）</div>
        <div class="rs-sub">已完成 ${st.done} · 进行中 ${st.doing} · 逾期 ${st.overdue} · 待认领 ${st.pending}</div>
      </div>
      <button class="btn-link" type="button" data-prev="${rv.prev_meeting_id}">查看 →</button>`;
    wrap.appendChild(strip);
  } catch (e) { /* review 加载失败不阻塞 */ }
}

/* --- 任务 Tab --- */
function renderTasksTab() {
  const d = S.detail;
  if (!d) return;
  const host = $('#tab-tasks');
  const all = (d.tasks || []).slice();
  all.sort((a, b) => rank(a) - rank(b) || String(a.deadline || '').localeCompare(String(b.deadline || '')));
  const f = S.tFilter;
  const rows = all.filter(t => f === 'all' ? true : (f === 'pending' ? (t.owner_confirmed === 0 && t.status === 'pending') : t.is_overdue));
  const sum = { total: all.length, done: all.filter(t => t.status === 'done').length,
    pending: all.filter(t => t.owner_confirmed === 0 && t.status === 'pending').length,
    overdue: all.filter(t => t.is_overdue).length };
  const chip = (key, label, cnt) =>
    `<button class="f-chip${S.tFilter === key ? ' is-active' : ''}" type="button" data-f="${key}">${label}${cnt ? ' ' + cnt : ''}</button>`;
  const html = `<div class="task-toolbar">
      <div class="filters">
        ${chip('all', '全部', sum.total)}
        ${chip('pending', '待认领', sum.pending)}
        ${chip('overdue', '逾期', sum.overdue)}
      </div>
      <span class="task-sum">${sum.done}/${sum.total} 已完成${sum.overdue ? ' · ' + sum.overdue + ' 逾期' : ''}</span>
    </div>
    <div>${rows.length ? rows.map(taskRowHtml).join('') : `<div class="empty-line muted">没有符合筛选的任务。</div>`}</div>`;
  host.innerHTML = html;
}
function rank(t) {
  if (t.is_overdue) return 0;
  if (t.status === 'doing') return 1;
  if (t.status === 'todo') return 2;
  if (t.status === 'pending') return 3;
  return 4;
}
function taskRowHtml(t) {
  const stCls = t.is_overdue ? 'st-overdue' : 'st-' + t.status;
  const stIcon = t.status === 'done' ? 'i-check'
    : t.status === 'doing' ? 'i-half'
    : t.status === 'blocked' ? 'i-alert'
    : t.status === 'cancelled' ? 'i-close'
    : (t.is_overdue ? 'i-alert' : 'i-circle');
  const stTip = t.status === 'done' ? '已完成 · 点击重开'
    : t.status === 'doing' ? '进行中 · 点击完成'
    : t.status === 'blocked' ? '受阻 · 点击恢复推进'
    : t.status === 'cancelled' ? '已取消 · 点击重开'
    : (t.is_overdue ? '已逾期 · 点击推进' : (t.status === 'pending' ? '待认领（先指定负责人）' : '待办 · 点击开始'));
  const prio = t.priority ? `<span class="tag ${t.priority === 'P0' ? 'tag-danger' : t.priority === 'P1' ? 'tag-warn' : 'tag'}">${esc(t.priority)}</span>` : '';
  const lowConf = t.owner_confirmed === 0 && t.status === 'pending' ? `<span class="tag tag-ghost">待认领</span>` : '';
  const blocked = t.status === 'blocked' ? `<span class="tag tag-blocked">受阻</span>` : '';
  const owSel = ownerSelectHtml(t);
  const dl = deadlineChipHtml(t);
  return `<div class="trow ${t.status === 'done' ? 'is-done' : ''}${t.is_overdue ? ' is-overdue' : ''}" data-tid="${t.id}">
    <span class="t-state ${stCls}" title="${stTip}">
      <button type="button" data-act="step">${icon(stIcon, 14)}</button>
    </span>
    <div class="t-main">
      <div class="t-title">${esc(t.title)}</div>
      <div class="t-meta">${prio}${lowConf}${blocked}
        ${t.owner_name ? `<span>${esc(t.owner_name)}</span>` : ''}
        ${t.deadline_expr ? `<span class="sep">·</span><span>${esc(String(t.deadline_expr || '').slice(0, 18))}</span>` : ''}
      </div>
    </div>
    <div class="t-side">
      <div class="t-owner">${owSel}</div>
      <div class="t-deadline">${dl}</div>
      <button class="t-del" type="button" title="删除任务" data-act="del">${icon('i-trash', 14)}</button>
    </div>
  </div>`;
}
function ownerSelectHtml(t) {
  const opts = ['<option value="">待认领</option>']
    .concat(S.users.map(u => `<option value="${u.id}" ${Number(t.owner_id) === Number(u.id) ? 'selected' : ''}>${esc(u.name)}${u.department ? ' · ' + esc(u.department) : ''}</option>`));
  const empty = !t.owner_id ? ' is-empty' : '';
  return `<select class="select${empty}" data-act="owner" aria-label="负责人">
    ${opts.join('')}</select>`;
}
function deadlineChipHtml(t) {
  const overdue = t.is_overdue;
  const none = !t.deadline;
  let label = none ? '＋ 设截止' : fmtDL(t.deadline);
  return `<span class="dl-chip ${none ? 'is-none' : ''}${overdue ? ' is-overdue' : ''}" data-act="dl" title="点击改期">
    ${icon(overdue ? 'i-alert' : 'i-clock', 12)}<span class="dl-txt">${esc(label)}</span>
  </span>`;
}

/* --- 原文 Tab --- */
function renderRaw() {
  const d = S.detail;
  if (!d) return;
  const host = $('#tab-raw');
  const raw = (d.raw_text || '');
  const n = raw.length;
  host.innerHTML = `<div class="raw-head">
      <span class="muted">逐字稿全文 · ${n.toLocaleString()} 字</span>
      <button class="btn btn-sm" type="button" id="btn-copy-raw">复制</button>
    </div>
    <div class="raw-box">${esc(raw) || '<span class="muted">（无原文）</span>'}</div>`;
  const b = $('#btn-copy-raw');
  if (b) b.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(raw); toast('原文已复制', 'success'); }
    catch (e) { toast('复制失败，请手动选择', 'error'); }
  });
}

/* ---------- 会议纪要（公司模板 BDRD-XZ-002） ---------- */
function minutesOf(d) {
  if (!d || !d.minutes_content) return null;
  let meta = {};
  try { meta = JSON.parse(d.minutes_meta || '{}') || {}; } catch (e) { meta = {}; }
  return { meta, content: d.minutes_content };
}

function renderMinutes() {
  const d = S.detail;
  if (!d) return;
  const host = $('#tab-minutes');
  const min = minutesOf(d);
  if (!min) {
    host.innerHTML = `<div class="minutes-wrap">
      <div class="raw-head"><span class="muted">按公司模板（BDRD-XZ-002）生成：头部信息 + 会议内容 + 会后工作事项</span></div>
      <div class="empty-box muted" style="padding:32px 0;text-align:center">
        还没有生成纪要。生成后可在此直接编辑，任务表按任务库实时同步。
      </div>
      <div style="text-align:center">
        <button class="btn btn-dark" type="button" id="btn-min-gen">生成纪要</button>
        <span id="minutes-note" class="muted note"></span>
      </div>
    </div>`;
    $('#btn-min-gen').addEventListener('click', () => minutesGenerate(host));
    return;
  }
  const m = min.meta || {};
  const inp = (k, label, ph) => `<div class="field-min"><label class="field-label">${label}</label>` +
    `<input class="input" data-mmeta="${k}" value="${esc(m[k] || '')}" placeholder="${ph || ''}"></div>`;
  host.innerHTML = `<div class="minutes-wrap">
    <div class="raw-head">
      <span class="muted">模板 BDRD-XZ-002 V1.1 · 生成于 ${(d.minutes_updated_at || '').slice(0, 16) || '—'}</span>
      <a class="btn btn-sm" href="/api/meetings/${d.id}/minutes.md" download>下载 .md</a>
    </div>
    <details class="bg-fold" open>
      <summary class="field-label" style="cursor:pointer">头部信息</summary>
      <div class="min-grid">
        ${inp('host', '主持人')}${inp('recorder', '记录人')}
        ${inp('location', '地点')}${inp('code', '编码')}
        ${inp('attendees', '与会者')}${inp('absentees', '缺席者')}
        ${inp('topics', '议题')}
        <div class="field-min"><label class="field-label">会议密级</label>
          <select class="input" data-mmeta="level">
            <option value="内部公开类" ${m.level !== '机密类' ? 'selected' : ''}>内部公开类</option>
            <option value="机密类" ${m.level === '机密类' ? 'selected' : ''}>机密类</option>
          </select></div>
      </div>
    </details>
    <label class="field-label">会议内容（可编辑）</label>
    <textarea id="minutes-content" class="textarea" rows="14">${esc(min.content)}</textarea>
    <div class="muted note">会后工作事项表在导出时从任务库实时生成（当前 ${String((d.tasks || []).length)} 条，含状态）。</div>
    <div class="min-actions">
      <button class="btn btn-dark" type="button" id="btn-min-save">保存修改</button>
      <button class="btn" type="button" id="btn-min-regen">重新生成（替换当前内容）</button>
      <button class="btn" type="button" id="btn-min-copy">复制 Markdown</button>
      <span id="minutes-note" class="muted note"></span>
    </div>
  </div>`;
  $('#btn-min-save').addEventListener('click', () => minutesSave(host));
  $('#btn-min-regen').addEventListener('click', () => {
    if (window.confirm('重新生成会覆盖当前纪要内容（含人工修改），确定吗？')) minutesGenerate(host);
  });
  $('#btn-min-copy').addEventListener('click', async () => {
    try {
      const r = await fetch(`/api/meetings/${d.id}/minutes.md`);
      const text = await r.text();
      await navigator.clipboard.writeText(text);
      toast('纪要 Markdown 已复制', 'success');
    } catch (e) { toast('复制失败，请用「下载 .md」', 'error'); }
  });
}

function collectMinutes(host) {
  const meta = {};
  $$('[data-mmeta]', host).forEach(el => { meta[el.dataset.mmeta] = el.value.trim(); });
  return { meta, content: $('#minutes-content').value.trim() };
}

async function minutesGenerate(host) {
  const d = S.detail;
  if (!d) return;
  const note = $('#minutes-note', host) || $('#minutes-note');
  const btn = $('#btn-min-gen', host) || $('#btn-min-regen', host);
  if (btn) { btn.classList.add('is-loading'); btn.disabled = true; }
  if (note) note.textContent = '纪要生成中…（真实模型约 1-3 分钟，请勿关闭）';
  try {
    const res = await api(`/api/meetings/${d.id}/minutes/generate`, { method: 'POST' });
    if (!res.ok) throw new Error(res.error || '纪要生成失败');
    S.detail.minutes_meta = JSON.stringify(res.minutes.meta || {});
    S.detail.minutes_content = res.minutes.content || '';
    S.detail.minutes_updated_at = res.minutes_updated_at || '';
    toast('纪要已生成' + (res.mode === 'mock' ? '（用本地规则生成，仅供演示）' : ''), 'success');
    renderMinutes();
  } catch (e) {
    if (note) note.textContent = errText(e);
    toast('纪要生成失败：' + errText(e), 'error');
  } finally {
    if (btn) { btn.classList.remove('is-loading'); btn.disabled = false; }
  }
}

async function minutesSave(host) {
  const d = S.detail;
  if (!d) return;
  const note = $('#minutes-note', host) || $('#minutes-note');
  try {
    const res = await api(`/api/meetings/${d.id}/minutes`, {
      method: 'PUT',
      body: JSON.stringify({ minutes: collectMinutes(host) }),
    });
    if (!res.ok) throw new Error(res.error || '保存失败');
    S.detail.minutes_meta = JSON.stringify(res.minutes.meta || {});
    S.detail.minutes_content = res.minutes.content || '';
    S.detail.minutes_updated_at = new Date().toISOString().slice(0, 19).replace('T', ' ');
    toast('纪要已保存', 'success');
    if (note) note.textContent = '已保存 ' + new Date().toLocaleTimeString();
  } catch (e) {
    toast('保存失败：' + errText(e), 'error');
  }
}

/* ---------- 任务操作 ---------- */
async function actStep(tid) {
  const t = findTask(tid);
  if (!t) return;
  let next;
  if (t.status === 'done' || t.status === 'cancelled') next = 'todo';
  else if (t.status === 'doing') next = 'done';
  else if (t.status === 'blocked') next = 'doing';
  else if (t.status === 'pending') {
    if (!t.owner_id) { toast('请先为任务指定负责人', 'error'); return; }
    next = 'doing';
  } else next = 'doing'; // todo -> doing
  try {
    await api('/api/tasks/' + tid, { method: 'PUT', body: JSON.stringify({ status: next }) });
    await reloadDetail(); toast(`已标记：${STATUS_TEXT[next] || next}`, 'success');
  } catch (e) { toast(errText(e), 'error'); }
}
async function actOwner(tid, val) {
  const oid = val ? Number(val) : null;
  try {
    const r = await api('/api/tasks/' + tid, { method: 'PUT', body: JSON.stringify({ owner_id: oid }) });
    toast(oid ? '负责人已确认' : '已改回待认领', 'success');
    await reloadDetail();
  } catch (e) { toast(errText(e), 'error'); }
}
async function actDeadline(tid, val) {
  try {
    let v = val ? val.replace('T', ' ') : '';
    if (v.length === 16) v += ':00'; // datetime-local 分钟精度 -> 补秒；带秒值原样保留
    await api('/api/tasks/' + tid, { method: 'PUT', body: JSON.stringify({ deadline: v }) });
    toast('截止时间已更新', 'success');
    await reloadDetail();
  } catch (e) { toast(errText(e), 'error'); }
}
async function actDel(tid, btn) {
  if (btn.dataset.arm === '1') {
    try {
      await api('/api/tasks/' + tid, { method: 'DELETE' });
      toast('任务已删除', 'success');
      btn.dataset.arm = ''; btn.textContent = '';
      btn.appendChild(elIcon('i-trash', 'icon-14'));
      await reloadDetail();
    } catch (e) { toast(errText(e), 'error'); }
  } else {
    btn.dataset.arm = '1';
    btn.textContent = '确认?';
    const restore = () => { btn.dataset.arm = ''; btn.textContent = ''; btn.appendChild(elIcon('i-trash', 'icon-14')); };
    setTimeout(restore, 2500);
  }
}
function findTask(tid) {
  return (S.detail.tasks || []).find(t => Number(t.id) === Number(tid));
}
async function reloadDetail() {
  const id = S.selId;
  if (!id) return;
  S.detail = await api('/api/meetings/' + id);
  await loadMeetings();
  await loadTasksIdx(); // 任务增删后同步搜索索引，防止任务搜索命中过期数据
  renderDetail();
  refreshReminderDot();
}

/* ---------- 事件绑定（委托） ---------- */
function bind() {
  // 全局事件委托：任务行操作 / 会议跳转 / tab 切换 / 筛选
  document.addEventListener('click', async (e) => {
    const trowBtn = e.target.closest('[data-act]');
    if (trowBtn && trowBtn.closest('.trow')) {
      e.preventDefault();
      const tid = trowBtn.closest('.trow').dataset.tid;
      const act = trowBtn.dataset.act;
      if (act === 'step') await actStep(tid);
      else if (act === 'owner') return; // change 事件处理
      else if (act === 'dl') { e.stopPropagation(); openDlEditor(trowBtn); return; }
      else if (act === 'del') { e.stopPropagation(); await actDel(tid, trowBtn); }
      return;
    }
    const go = e.target.closest('[data-goto-meeting]');
    if (go) { e.preventDefault(); const id = go.dataset.id || go.dataset.mid; if (id) selectMeeting(id); return; }
    const tabBtn = e.target.closest('[data-tab]');
    if (tabBtn) { switchTab(tabBtn.dataset.tab); return; }
    const fchip = e.target.closest('[data-f]');
    if (fchip) { S.tFilter = fchip.dataset.f; renderTasksTab(); return; }
    const prev = e.target.closest('[data-prev]');
    if (prev) { const pid = prev.dataset.prev; if (pid) selectMeeting(pid); return; }
  });

  // 负责人下拉 change
  document.addEventListener('change', (e) => {
    const sel = e.target.closest('select[data-act="owner"]');
    if (sel) { const tid = sel.closest('.trow').dataset.tid; actOwner(tid, sel.value); }
  });

  // 顶栏按钮
  $('#btn-top-new').addEventListener('click', openNew);
  $('#btn-empty-new').addEventListener('click', openNew);
  $('#btn-reminders').addEventListener('click', openReminders);
  $('#btn-settings').addEventListener('click', openSettings);

  // 返回列表
  $$('[data-back-list]').forEach(b => b.addEventListener('click', () => {
    if (S.selId) selectMeeting(S.selId); else showPane('empty');
  }));
  // 删除会议
  $('#btn-del-meeting').addEventListener('click', delMeeting);

  // 新建识别
  $('#btn-extract').addEventListener('click', doExtract);
  $('#btn-sample').addEventListener('click', fillSample);

  // 搜索
  $('#top-q').addEventListener('input', (e) => { S.q = e.target.value; renderList(); });

  // 确认浮层：勾选交互（点行空白处手动切换；点 checkbox 本身时原生 toggle 已生效，勿再反转）
  $('#dlg-confirm').addEventListener('click', (e) => {
    if (!e.target.closest('.modal')) return; // 背景/Esc 由通用委托关闭
    const row = e.target.closest('.cf-row');
    if (!row) return;
    const cb = row.querySelector('.cf-check');
    if (!cb) return;
    if (e.target !== cb) cb.checked = !cb.checked;
    row.classList.toggle('is-off', !cb.checked);
    updateCfCount();
  });
  $('#cf-cancel').addEventListener('click', abandonConfirm);
  $('#cf-ok').addEventListener('click', doConfirm);

  // 提醒中心
  $('#btn-scan').addEventListener('click', runScan);
  $('#rm-overdue').addEventListener('click', (e) => rmGo(e));
  $('#rm-due').addEventListener('click', (e) => rmGo(e));

  // 设置
  $('#btn-save-set').addEventListener('click', saveSettings);
  $('#btn-test-ch').addEventListener('click', testChannel);

  // 通用浮层关闭：右上角 X([data-close]) / 点击背景 / Esc
  // dlg-confirm 走 abandon（删除草稿会议），其余纯关闭
  function closeOverlay(ov) {
    if (ov.id === 'dlg-confirm') { abandonConfirm(); return; }
    ov.hidden = true;
  }
  document.addEventListener('click', (e) => {
    const closeBtn = e.target.closest('[data-close]');
    if (closeBtn) {
      const ov = document.getElementById(closeBtn.dataset.close);
      if (ov) closeOverlay(ov);
      return;
    }
    if (e.target.classList && e.target.classList.contains('overlay')) closeOverlay(e.target);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    const open = $$('.overlay').find(o => !o.hidden);
    if (open) closeOverlay(open);
  });
}
function rmGo(e) {
  const item = e.target.closest('.rm-item');
  if (!item) return;
  $$('.overlay').forEach(o => o.hidden = true);
  selectMeeting(item.dataset.mid).then(() => { switchTab('tasks'); });
}
function openDlEditor(chip) {
  if (chip.querySelector('input')) return;
  const cur = chip.closest('.trow').dataset.tid;
  const t = findTask(cur);
  const curVal = (t.deadline || '').slice(0, 16).replace(' ', 'T');
  const input = document.createElement('input');
  input.type = 'datetime-local';
  input.value = curVal;
  chip.innerHTML = '';
  chip.appendChild(input);
  input.focus();
  let done = false;
  const commit = async () => {
    if (done) return; done = true;
    if (input.value) await actDeadline(cur, input.value);
    else await actDeadline(cur, '');
  };
  input.addEventListener('change', commit);
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') { e.preventDefault(); commit(); }
    if (e.key === 'Escape') { done = true; reloadDetail(); }
  });
  input.addEventListener('blur', commit);
}

/* ---------- 新建 & 识别 ---------- */
async function doExtract() {
  const topic = $('#in-topic').value.trim();
  const held_at = $('#in-held').value;
  const raw_text = $('#raw-text').value.trim();
  const participants = $('#in-participants').value.trim();
  if (!topic) { toast('请填写会议主题', 'error'); $('#in-topic').focus(); return; }
  if (!held_at) { toast('请选择会议时间（相对截止解析基准）', 'error'); $('#in-held').focus(); return; }
  if (!raw_text) { toast('请粘贴会议逐字稿/纪要文本', 'error'); $('#raw-text').focus(); return; }
  const btn = $('#btn-extract');
  btn.classList.add('is-loading'); btn.disabled = true;
  const noteEl = $('#extract-note');
  noteEl.hidden = false;
  const t0 = Date.now();
  noteEl.textContent = '正在识别… 已等待 0s（通常 1–3 分钟，请不要关闭窗口）';
  const tick = setInterval(() => {
    noteEl.textContent = `正在识别… 已等待 ${Math.round((Date.now() - t0) / 1000)}s（通常 1–3 分钟，请不要关闭窗口）`;
  }, 1000);
  try {
    const res = await api('/api/meetings', {
      method: 'POST',
      body: JSON.stringify({
        topic, held_at: held_at.replace('T', ' '), raw_text, participants,
        source_type: 'paste',
        background: {
          topic: $('#in-bg-topic').value.trim(),
          directions: $('#in-bg-directions').value.trim(),
          logic: $('#in-bg-logic').value.trim(),
        },
      }),
    });
    if (!res.ok) throw new Error(res.warnings && res.warnings[0] ? res.warnings[0] : '识别失败，请稍后重试或手动处理');
    noteEl.hidden = true;
    openConfirm(res);
  } catch (e) {
    if (e.data && e.data.duplicate_of) {
      noteEl.textContent = '';
      noteEl.hidden = true;
      toast('检测到重复导入，已打开原会议', 'error');
      await loadMeetings(); selectMeeting(e.data.duplicate_of);
    } else {
      noteEl.textContent = errText(e);
      noteEl.hidden = false;
      toast(errText(e), 'error');
    }
  } finally {
    clearInterval(tick);
    btn.classList.remove('is-loading'); btn.disabled = false;
  }
}
function fillSample() {
  $('#in-topic').value = '示例 · 产品迭代周会';
  $('#in-held').value = defaultHeld();
  $('#in-participants').value = '张伟, 李娜';
  $('#raw-text').value =
`参会人：张伟、李娜、王强

张伟：上周说好的用户反馈收集，李娜你来牵头，周五前给到汇总。
李娜：可以，我周四先出一版初稿。
张伟：新功能灰度方案，风险在于老用户兼容。王强你评估一下，下周三之前给结论。
王强：收到，最迟周三。
张伟：App 崩溃率还有 0.3%，这个指标偏高，定个目标这季度压到 0.1% 以下。
李娜：决定用埋点平台替换自研方案，我来对接。
张伟：好，那就定了。下次周会前把灰度方案结论同步到文档。`;
}
function openConfirm(res) {
  const tasks = (res.tasks || []).map(t => Object.assign({}, t));
  S.cfDraft = {
    meeting_id: res.meeting_id,
    tasks,
    extras: {
      decisions: (res.decisions || []).map(x => typeof x === 'string' ? { content: x } : x),
      risks: (res.risks || []).map(x => typeof x === 'string' ? { description: x } : x),
      pendings: (res.pendings || []).map(x => typeof x === 'string' ? { description: x } : x),
    },
  };
  const note = [];
  if (res.meeting && res.meeting.participants && res.meeting.participants.length) note.push(`识别参会人：${res.meeting.participants.join('、')}`);
  if (res.mode === 'mock') note.push('当前用本地规则识别（没有配置模型密钥）');
  if (res.provisioned && res.provisioned.length) note.push(`新成员已建档：${res.provisioned.join('、')}（可在成员设置中完善）`);
  note.push(`共识别 ${tasks.length} 条候选任务`);
  $('#cf-note').textContent = note.join(' · ');
  if (tasks.length) {
    $('#cf-tasks').innerHTML = tasks.map((t, i) => {
      const amber = t.amber ? `<span class="tag tag-warn">需复核</span>` : '';
      const ownerChip = t.owner_name ? `<span class="tag tag-accent">${esc(t.owner_name)}${t.owner_confirmed ? '' : '（待确认）'}</span>` : `<span class="tag tag-ghost">待认领</span>`;
      const dlChip = t.deadline ? `<span class="tag">${esc(fmtDL(t.deadline))}</span>` : (t.deadline_expr ? `<span class="tag tag-ghost">截止未解析：${esc(String(t.deadline_expr).slice(0, 14))}</span>` : '');
      const prio = t.priority ? `<span class="tag ${t.priority === 'P0' ? 'tag-danger' : 'tag-warn'}">${esc(t.priority)}</span>` : '';
      return `<div class="cf-row">
        <input class="cf-check" type="checkbox" checked data-i="${i}">
        <div class="cf-main">
          <div class="cf-title">${esc(t.title)}</div>
          <div class="cf-meta">${prio}${ownerChip}${dlChip}${amber}</div>
        </div>
      </div>`;
    }).join('');
  } else {
    $('#cf-tasks').innerHTML = '<div class="cf-empty">未识别到明确任务。可放弃本次导入，稍后手动补充。</div>';
  }
  const extras = [];
  const dLen = (res.decisions || []).length, rLen = (res.risks || []).length, pLen = (res.pendings || []).length;
  function extrasUl(label, cnt, arr, pick) {
    if (!cnt) return '';
    const lis = arr.slice(0, 8).map(x => '<li>' + esc(typeof x === 'string' ? x : pick(x)) + '</li>').join('');
    return '<li class="ex-head">' + label + ' ' + cnt + ' 条</li><ul>' + lis + '</ul>';
  }
  if (dLen + rLen + pLen) {
    extras.push('<div class="extras-box"><h4>同时保存的内容</h4>'
      + extrasUl('决策', dLen, res.decisions || [], x => x.content || '')
      + extrasUl('风险', rLen, res.risks || [], x => x.description || '')
      + extrasUl('待确认', pLen, res.pendings || [], x => x.description || '')
      + '</div>');
  }
  $('#cf-extras').innerHTML = extras.join('');
  updateCfCount();
  $('#dlg-confirm').hidden = false;
}
function updateCfCount() {
  const n = $$('#cf-tasks .cf-check:checked').length;
  $('#cf-count').textContent = `保存 ${n} 条`;
}
async function doConfirm() {
  const d = S.cfDraft;
  if (!d) return;
  const btn = $('#cf-ok');
  btn.disabled = true; btn.textContent = '保存中…';
  const tasks = [];
  $$('#cf-tasks .cf-row').forEach(row => {
    const cb = row.querySelector('.cf-check');
    if (!cb || !cb.checked) return;
    const t = d.tasks[Number(cb.dataset.i)];
    if (!t) return;
    tasks.push({
      title: t.title,
      owner_id: t.owner_id || null,
      owner_text: t.owner_original || t.owner || '',
      deadline: t.deadline || null,
      deadline_expr: t.deadline_expr || null,
      priority: t.priority || null,
      action_type: t.action_type || null,
      source_text: t.source_text || t.title,
    });
  });
  try {
    const r = await api(`/api/meetings/${d.meeting_id}/confirm`, {
      method: 'POST',
      body: JSON.stringify({
        tasks,
        extras: d.extras || { decisions: [], risks: [], pendings: [] },
        changes: {},
      }),
    });
    toast(`已保存 ${r.inserted} 条任务`, 'success');
    $('#dlg-confirm').hidden = true;
    S.cfDraft = null;
    await loadMeetings();
    await loadTasksIdx(); // 新任务入搜索索引
    await selectMeeting(d.meeting_id);
  } catch (e) { toast(errText(e), 'error'); }
  finally {
    btn.disabled = false;
    // 必须恢复完整结构（含 #cf-count），textContent 会销毁 em 导致下次 openConfirm 崩溃
    btn.innerHTML = '确认保存 <em id="cf-count"></em>';
  }
}
async function abandonConfirm() {
  const d = S.cfDraft;
  $('#dlg-confirm').hidden = true;
  if (!d) return;
  S.cfDraft = null;
  try {
    await api('/api/meetings/' + d.meeting_id, { method: 'DELETE' });
    toast('已放弃本次导入', 'success');
  } catch (e) { /* 会议可能已存在,忽略 */ }
  await loadMeetings();
  await loadTasksIdx(); // 草稿已删，索引同步
  if (!S.meetings.length) showPane('empty');
  else if (!S.selId) selectMeeting(S.meetings[0].id);
  else selectMeeting(S.selId);
}

/* ---------- 删除会议 ---------- */
async function delMeeting() {
  if (!S.detail) return;
  const id = S.detail.id;
  const btn = $('#btn-del-meeting');
  if (btn.dataset.arm === '1') {
    try {
      await api('/api/meetings/' + id, { method: 'DELETE' });
      toast('会议已删除', 'success');
      btn.dataset.arm = ''; btn.title = '删除会议'; btn.innerHTML = ''; btn.appendChild(elIcon('i-trash', 'icon-16'));
      S.selId = null; S.detail = null;
      await loadMeetings();
      await loadTasksIdx(); // 会议级联删除任务，索引同步
      if (S.meetings.length) selectMeeting(S.meetings[0].id);
      else showPane('empty');
    } catch (e) { toast(errText(e), 'error'); }
  } else {
    btn.dataset.arm = '1';
    btn.textContent = '确认?';
    btn.style.cssText = 'color:var(--danger);font-size:12px;width:auto;padding:0 6px;';
    setTimeout(() => { btn.dataset.arm = ''; btn.textContent = ''; btn.style.cssText = ''; btn.appendChild(elIcon('i-trash', 'icon-16')); }, 3000);
  }
}

/* ---------- 提醒中心 ---------- */
async function openReminders() {
  const dlg = $('#dlg-reminders');
  dlg.hidden = false;
  $('#rm-overdue').innerHTML = '';
  $('#rm-due').innerHTML = '';
  $('#scan-result').textContent = '';
  try {
    const st = S.settings && S.settings.status_text ? S.settings.status_text : '';
    $('#rm-status').textContent = st || (S.health && S.health.channels_configured ? '' : '尚未配置提醒方式（在「设置」里填企微地址或应用信息）');
    const r = await api('/api/reminders');
    renderRmList('#rm-overdue', r.overdue || [], true);
    renderRmList('#rm-due', r.due_today || [], false);
    const n1 = (r.overdue || []).length, n2 = (r.due_today || []).length;
    $('#rm-foot').textContent = n1 + n2 ? `${n1} 条逾期 · ${n2} 条今日到期` : '当前没有逾期或今日到期任务';
  } catch (e) { toast(errText(e), 'error'); }
}
function renderRmList(sel, list, isOverdue) {
  const host = $(sel);
  if (!list.length) { host.innerHTML = '<div class="list-empty">无</div>'; return; }
  host.innerHTML = list.map(t =>
    `<div class="rm-item" data-mid="${t.meeting_id}">
      <button type="button">
        <span class="rm-when ${isOverdue ? 'is-danger' : ''}">${isOverdue ? `逾期 ${t.days_overdue || ''} 天` : esc(fmtDL(t.deadline, true))}</span>
        <span class="rm-ttl">${esc(t.title)}</span>
        <span class="rm-who">${esc(t.owner_name || '未定')}</span>
      </button>
    </div>`).join('');
}
async function runScan() {
  const btn = $('#btn-scan');
  btn.disabled = true;
  $('#scan-result').textContent = '扫描中…';
  try {
    const r = await api('/api/reminders/run', { method: 'POST' });
    // 口径：sent 含站内兜底，sent_external 才是真发到企微/邮件的条数
    const ext = r.sent_external == null ? r.sent : r.sent_external;
    const inbox = r.sent_inbox || 0;
    const msgs = [r.delivery === 'inbox_only'
      ? `仅站内 ${inbox} 条（没有配置企微或邮件，外部 0 条）`
      : `外部推送 ${ext} 条，站内 ${inbox} 条${r.failed ? '，失败 ' + r.failed : ''}`];
    if (r.suspicious) msgs.push('到期与逾期均为 0，但库中仍有未完成任务——已记录排查提示');
    $('#scan-result').textContent = msgs.join(' · ');
    await openReminders();
    refreshReminderDot();
    if (r.delivery === 'inbox_only') toast('提醒没有发出：还没有配置企微或邮件', 'error');
    else if (r.failed) toast('部分提醒推送失败', 'error');
    else toast(`提醒扫描完成：外部推送 ${ext} 条`, 'success');
  } catch (e) { $('#scan-result').textContent = errText(e); }
  finally { btn.disabled = false; }
}
async function refreshReminderDot() {
  const badge = $('#reminder-badge');
  try {
    const r = await api('/api/reminders');
    const n = (r.overdue || []).length + (r.due_today || []).length;
    badge.hidden = n === 0;
    badge.textContent = n > 99 ? '99+' : String(n);
  } catch (e) { badge.hidden = true; }
}

/* ---------- 设置 ---------- */
async function openSettings() {
  const dlg = $('#dlg-settings');
  dlg.hidden = false;
  try {
    S.settings = await api('/api/settings');
    const c = S.settings.channels || {};
    $('#set-webhook').value = c.wecom_webhook || '';
    $('#set-corp').value = c.wecom_corp_id || '';
    $('#set-agent').value = c.wecom_agent_id || '';
    $('#set-secret').value = c.wecom_secret || '';   // 掩码回显：保存时原样回传即保留旧值
    $('#set-to-user').value = c.wecom_to_user || '';
    $('#set-email').value = c.email || '';
    $('#set-email-to').value = c.email_default_to || '';
    $('#set-hour').value = S.settings.remind_hour || '9';
    $('#st-status').textContent = S.settings.status_text || '';
    $('#st-public-warn').hidden = !S.settings.public_base_is_local;
    renderSetUsers();
  } catch (e) { toast(errText(e), 'error'); }
}
function renderSetUsers() {
  const host = $('#set-users');
  if (!S.users.length) { host.innerHTML = '<div class="list-empty">通讯录为空（系统会从逐字稿里的人名自动整理）</div>'; return; }
  host.innerHTML = S.users.map(u =>
    `<div class="urow" data-uid="${u.id}">
      <span class="u-name" title="${esc(u.name)} ${esc(u.department || '')}">${esc(u.name)}</span>
      <span class="u-dept">${esc(u.department || '')}${u.position ? ' · ' + esc(u.position) : ''}</span>
      <input class="input u-id" type="text" placeholder="企微 UserId" value="${esc(u.wecom_userid || '')}" autocomplete="off">
      <input class="input u-email" type="text" placeholder="邮箱（邮件直达）" value="${esc(u.email || '')}" autocomplete="off">
    </div>`).join('');
  $$('#set-users .urow').forEach(row => {
    let timer;
    row.querySelectorAll('.u-id, .u-email').forEach(inp => {
      inp.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(saveUserBind, 600, row); });
      inp.addEventListener('blur', () => { clearTimeout(timer); saveUserBind(row); });
    });
  });
}
async function saveUserBind(row) {
  const uid = row.dataset.uid;
  const val = row.querySelector('.u-id').value.trim();
  const email = row.querySelector('.u-email').value.trim();
  try {
    await api('/api/users/' + uid, {
      method: 'PUT',
      body: JSON.stringify({ wecom_userid: val || '', email: email || '' }),
    });
  } catch (e) { toast(errText(e), 'error'); }
}
async function saveSettings() {
  const hour = parseInt($('#set-hour').value, 10);
  if (isNaN(hour) || hour < 0 || hour > 23) { toast('提醒时段须为 0-23', 'error'); return; }
  const old = S.settings || {};
  try {
    const r = await api('/api/settings', {
      method: 'PUT',
      body: JSON.stringify({
        channels: {
          wecom_webhook: $('#set-webhook').value.trim(),
          wecom_corp_id: $('#set-corp').value.trim(),
          wecom_agent_id: $('#set-agent').value.trim(),
          wecom_secret: $('#set-secret').value.trim(), // 掩码回传 -> 后端识别并保留旧值
          wecom_to_user: $('#set-to-user').value.trim(),
          email: $('#set-email').value.trim(),
          email_default_to: $('#set-email-to').value.trim(),
        },
        remind_hour: hour,
      }),
    });
    S.settings = Object.assign({}, old, { status_text: r.status_text });
    $('#st-status').textContent = r.status_text || '';
    toast('设置已保存', 'success');
    await loadHealth();
  } catch (e) { toast(errText(e), 'error'); }
}
async function testChannel() {
  try {
    const r = await api('/api/settings/test', { method: 'POST' });
    toast(r.msg || (r.ok ? '测试消息已发送' : '发送失败'), r.ok ? 'success' : 'error');
  } catch (e) { toast(errText(e), 'error'); }
}

/* ---------- 启动 ---------- */
async function init() {
  bind();
  await Promise.all([loadHealth(), loadUsers(), loadTasksIdx()]);
  $('#foot-status').textContent = '';
  try {
    await loadMeetings();
    footStatus(S.meetings.length ? `${S.meetings.length} 场会议 · 本地库` : '本地库 · 空', S.health && S.health.ok ? 'live' : 'err');
  } catch (e) {
    footStatus('数据库连接失败：' + errText(e), 'err');
  }
  if (S.meetings.length) {
    selectMeeting(S.meetings[0].id);
  } else {
    showPane('empty');
  }
  // 底栏状态合并为一条：会议数 + 通道健康，避免两条信息互相覆盖
  {
    const base = S.meetings.length ? `${S.meetings.length} 场会议 · 本地库` : '本地库 · 空';
    const noCh = S.health && S.health.channels_configured === 0;
    const srvOk = S.health && S.health.ok;
    footStatus(noCh ? base + ' · 未配置提醒方式' : base,
      noCh ? 'warn' : (srvOk ? 'live' : 'err'));
  }
  refreshReminderDot();
  // 全局静态下拉指针: 过滤 select 悬停白底
}

document.addEventListener('DOMContentLoaded', init);
