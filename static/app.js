/* AI 陪伴 控制台 —— 零构建原生 JS */
'use strict';

const state = {
  token: '',
  ticket: '',
  chars: [],
  users: [],
  charId: null,
  view: 'timeline',
  filter: 'all',
  memUserId: '',
  memUserTouched: false,
  date: null,
  sse: null,
  health: {},
  liveThinking: null,
};

/* ---------------- 基础工具 ---------------- */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function toast(message, ms = 2600) {
  const node = $('#toast');
  node.textContent = message;
  node.classList.add('show');
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => node.classList.remove('show'), ms);
}

function fmtTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
}

function fmtDateTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}

async function refreshTicket() {
  try {
    const res = await fetch('/api/ticket', { method: 'POST', headers: authHeaders() });
    if (!res.ok) throw new Error('ticket failed');
    const data = await res.json();
    state.ticket = data.data.ticket;
  } catch (err) {
    state.ticket = state.token;
  }
  return state.ticket;
}

function authHeaders(extra = {}) {
  return Object.assign({ 'X-Console-Token': state.token }, extra);
}

async function api(path, options = {}) {
  const opts = Object.assign({}, options);
  opts.headers = authHeaders(opts.headers || {});
  if (opts.body && !(opts.body instanceof FormData)) {
    opts.headers['Content-Type'] = 'application/json';
    if (typeof opts.body !== 'string') opts.body = JSON.stringify(opts.body);
  }
  const res = await fetch('/api' + path, opts);
  if (res.status === 401) {
    toast('Token 失效，请用带 ?token= 的地址重新打开');
    throw new Error('unauthorized');
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const payload = await res.json();
      detail = payload.detail || payload.message || detail;
    } catch (_) { /* ignore */ }
    throw new Error(detail);
  }
  const type = res.headers.get('content-type') || '';
  if (type.includes('application/json')) {
    const payload = await res.json();
    return payload.data !== undefined ? payload.data : payload;
  }
  return res;
}

async function loadPromptDebug(el) {
  if (!el.open || el.dataset.loaded) return;
  el.dataset.loaded = '1';
  const pre = el.querySelector('pre');
  try {
    const d = await api(`/characters/${state.charId}/debug/${el.dataset.debug}`);
    const lines = [];
    lines.push(`逻辑日 ${d.logical_date || '-'} · 模式 ${d.mode || 'chat'} · 估算 ${d.estimated_tokens ?? '?'} tokens${d.counted_tokens ? '（实测 ' + d.counted_tokens + '）' : ''}`);
    if (d.notes && d.notes.length) lines.push('notes: ' + d.notes.join(', '));
    lines.push('', '===== systemInstruction =====', d.system || '');
    (d.messages || []).forEach((m, i) => {
      lines.push('', `===== #${i + 1} ${m.role} =====`);
      if (m.text) lines.push(m.text);
      (m.media || []).forEach((x) => lines.push(x));
    });
    pre.textContent = lines.join('\n');
  } catch (err) {
    pre.textContent = '载入失败: ' + err.message;
  }
}
window.loadPromptDebug = loadPromptDebug;

function mediaUrl(rel) {
  if (!rel) return '';
  const parts = String(rel).replace(/^media\//, '').split('/').map(encodeURIComponent);
  return `/api/characters/${state.charId}/media/${parts.join('/')}?token=${encodeURIComponent(state.token)}`;
}

function currentChar() {
  return state.chars.find((c) => String(c.id) === String(state.charId)) || null;
}

/* ---------------- 启动 ---------------- */
async function init() {
  const url = new URL(location.href);
  const urlToken = url.searchParams.get('token');
  if (urlToken) {
    localStorage.setItem('ai-companion-token', urlToken);
    url.searchParams.delete('token');
    history.replaceState(null, '', url.pathname + (url.search || ''));
  }
  state.token = localStorage.getItem('ai-companion-token') || '';
  await refreshTicket();
  bindNav();
  const initialView = url.searchParams.get('view');
  if (initialView && $(`#nav button[data-view="${initialView}"]`)) {
    state.view = initialView;
    $$('#nav button').forEach((b) => b.classList.toggle('active', b.dataset.view === initialView));
    $('#viewTitle').textContent = $(`#nav button[data-view="${initialView}"]`).textContent;
  }
  await loadHealth();
  await loadChars();
  await loadUsers();
  await render();
  connectSSE();
  setInterval(loadHealth, 15000);
}

function bindNav() {
  $$('#nav button').forEach((btn) => {
    btn.onclick = () => {
      $$('#nav button').forEach((b) => b.classList.remove('active'));
      btn.classList.add('active');
      state.view = btn.dataset.view;
      $('#viewTitle').textContent = btn.textContent;
      render();
    };
  });
  $('#charSelect').onchange = () => {
    state.charId = $('#charSelect').value;
    state.filter = 'all';
    state.memUserId = '';
    state.memUserTouched = false;
    state.date = null;
    render();
  };
}

async function loadHealth() {
  try {
    const health = await api('/health');
    state.health = health;
    const pill = $('#statusPill');
    const ok = health.status === 'ok';
    const bots = health.qq_bots || {};
    const online = Object.values(bots).filter((s) => s === 'connected').length;
    const total = Object.keys(bots).length;
    pill.textContent = `${ok ? '服务正常' : '服务异常'} · QQ ${online}/${total} 在线`;
    pill.className = ok ? 'ok' : 'bad';
  } catch (err) {
    $('#statusPill').textContent = '无法连接服务';
    $('#statusPill').className = 'bad';
  }
}

async function loadChars() {
  state.chars = await api('/characters');
  const select = $('#charSelect');
  select.innerHTML = state.chars.map((c) => `<option value="${c.id}">${esc(c.name)}</option>`).join('')
    || '<option value="">（还没有角色）</option>';
  if (!state.charId || !state.chars.some((c) => String(c.id) === String(state.charId))) {
    state.charId = state.chars[0] ? String(state.chars[0].id) : null;
  }
  if (state.charId) select.value = state.charId;
}

async function loadUsers() {
  state.users = await api('/users');
}

/* ---------------- 路由 ---------------- */
async function render() {
  const view = $('#view');
  if (!state.charId && state.view !== 'settings') {
    view.innerHTML = `<div class="card" style="max-width:560px;margin:40px auto">
      <h2>还没有角色</h2>
      <p class="muted small">先去「人设工坊」建一个，或者用 --demo 启动看演示数据。</p>
      <button class="btn primary" onclick="document.querySelector('[data-view=persona]').click()">去人设工坊</button>
    </div>`;
    return;
  }
  switch (state.view) {
    case 'timeline': return renderTimeline();
    case 'memory': return renderMemory();
    case 'contacts': return renderContacts();
    case 'persona': return renderPersona();
    case 'settings': return renderSettings();
    default: return renderTimeline();
  }
}

/* ---------------- 实时旁观 ---------------- */
async function renderTimeline() {
  const dates = await api(`/characters/${state.charId}/dates`).catch(() => []);
  if (!state.date) state.date = dates[0] || new Date().toISOString().slice(0, 10);
  const userOptions = [{ id: 'all', nickname: '全部（上帝视角）' }]
    .concat(state.users.filter((u) => String(u.active_character_id) === String(state.charId) || !u.active_character_id)
      .map((u) => ({ id: String(u.id), nickname: u.nickname })));

  $('#filters').innerHTML = `
    <select id="dateSel" class="ctl">
      ${(dates.length ? dates : [state.date]).map((d) => `<option ${d === state.date ? 'selected' : ''}>${d}</option>`).join('')}
    </select>
    <select id="userSel" class="ctl">
      ${userOptions.map((u) => `<option value="${u.id}" ${String(state.filter) === String(u.id) ? 'selected' : ''}>${esc(u.nickname)}</option>`).join('')}
    </select>
    <button class="btn" id="reloadBtn">刷新</button>`;

  $('#dateSel').onchange = (e) => { state.date = e.target.value; renderTimeline(); };
  $('#userSel').onchange = (e) => { state.filter = e.target.value; renderTimeline(); };
  $('#reloadBtn').onclick = () => renderTimeline();

  const data = await api(`/characters/${state.charId}/chats?date=${state.date}&user_id=${state.filter}&limit=300`);
  const messages = data.messages || [];
  const body = messages.length
    ? messages.map((m) => messageHtml(m)).join('')
    : '<div class="empty">这一天还没有对话</div>';

  $('#view').innerHTML = `<div class="timeline" id="timeline">
      <div class="day-sep">${esc(state.date)} · 逻辑日 04:00 起算</div>
      ${body}
      <div id="liveThought"></div>
    </div>`;
  const view = $('#view');
  requestAnimationFrame(() => { view.scrollTop = view.scrollHeight; });
}

function messageHtml(msg) {
  if (state.filter !== 'all' && String(msg.user_id) !== String(state.filter) && msg.role === 'user') return '';
  const isUser = msg.role === 'user';
  const badges = [];
  if (msg.is_proactive) badges.push('<span class="badge proactive">主动发起</span>');
  if (msg.send_status === 'failed') badges.push('<span class="badge fail">发送失败</span>');
  if (msg.send_status === 'ignored') badges.push('<span class="badge">未发送 · 主动不回</span>');
  if (msg.reply_status === 'failed') badges.push('<span class="badge fail">未回复</span>');
  if (msg.reply_status === 'ignored') badges.push('<span class="badge">未回复 · 主动不回</span>');

  let media = '';
  if (msg.media_type === 'image' && msg.media_path) {
    media = `<img src="${mediaUrl(msg.media_path)}" alt="${esc(msg.media_desc || '图片')}" loading="lazy">`;
  } else if (msg.media_type === 'voice' && msg.media_path && msg.media_path.endsWith('.wav')) {
    media = `<audio controls preload="none" src="${mediaUrl(msg.media_path)}"></audio>`;
  }
  const thoughtFold = msg.thought_summary
    ? `<details class="thought"><summary>思考过程</summary><div class="inner">${esc(msg.thought_summary)}</div></details>`
    : '';
  const debugFold = (msg.debug_id)
    ? `<details class="thought" data-debug="${esc(msg.debug_id)}" ontoggle="loadPromptDebug(this)"><summary>本次提示词的拼接结果</summary><div class="inner"><pre class="prompt-dbg">展开后载入…</pre></div></details>`
    : '';

  const meta = isUser
    ? `<span>${esc(msg.user_nickname || '对方')}</span><span>${fmtTime(msg.created_at)}</span>${badges.join('')}`
    : `<span>${esc(msg.user_nickname ? '发给 ' + msg.user_nickname : (currentChar() || {}).name || '角色')}</span><span>${fmtTime(msg.created_at)}</span>${badges.join('')}`;

  return `<div class="msg ${isUser ? 'user' : 'assistant'}" data-id="${esc(msg.id)}">
      <div class="bubble">${esc(msg.content || '')}${media}</div>
      ${thoughtFold}${debugFold}
      <div class="meta">${meta}</div>
    </div>`;
}

function appendLiveMessage(msg) {
  if (state.view !== 'timeline') return;
  const container = $('#timeline');
  if (!container) return;
  const sameDay = !state.date || (msg.created_at || '').slice(0, 10) === state.date
    || (new Date(msg.created_at) >= new Date(state.date + 'T04:00:00+08:00'));
  if (!sameDay) return;
  if (state.filter !== 'all' && String(msg.user_id) !== String(state.filter)) return;
  const wrapper = document.createElement('div');
  wrapper.innerHTML = messageHtml(msg);
  const node = wrapper.firstElementChild;
  if (!node) return;
  container.insertBefore(node, $('#liveThought'));
  const view = $('#view');
  requestAnimationFrame(() => { view.scrollTop = view.scrollHeight; });
}

/* ---------------- 记忆 ---------------- */
async function renderMemory() {
  const overview = await api(`/characters/${state.charId}/memory/overview`).catch(() => ({}));
  const memUsers = overview.users || [];
  if (!memUsers.some((u) => String(u.user_id) === String(state.memUserId))) state.memUserId = '';
  // 首次进入 / 切换角色后默认看第一个联系人，避免公共层“对话条数 0”的误解
  if (!state.memUserTouched && memUsers.length) {
    state.memUserId = String(memUsers[0].user_id);
    state.memUserTouched = true;
  }
  const uid = state.memUserId;
  const q = encodeURIComponent(uid);
  const [stats, items, ov] = await Promise.all([
    api(`/characters/${state.charId}/memory?user_id=${q}`).catch(() => ({ count: 0, db: '' })),
    api(`/characters/${state.charId}/memory/list?limit=50&user_id=${q}`).catch(() => []),
    uid ? api(`/characters/${state.charId}/memory/overview?user_id=${q}`).catch(() => ({})) : Promise.resolve(overview),
  ]);
  const l1 = (ov.l1 || '').trim();
  const l2 = ov.l2 || [];
  const l2Archived = ov.l2_archived || [];
  const summaries = ov.summaries || [];
  const promises = ov.promises || [];
  const vows = ov.vows || [];
  const st = ov.stereotype || {};
  const stText = (st.stereotype_text || '').trim();
  const stPending = Number(st.pending_turns || 0);
  const stMin = Math.max(1, Number(st.min_turns || 10));
  const stRemain = Math.max(0, stMin - stPending);

  const l2Html = l2.length ? `<table><thead><tr>
      <th>类型</th><th>重要度</th><th>内容</th><th>被想起</th>
    </tr></thead><tbody>
      ${l2.map((r) => `<tr>
        <td><span class="badge ${r.type === 'preference' ? 'ok' : ''}">${r.type === 'preference' ? '偏好' : '事实'}</span></td>
        <td class="muted small">${esc(Number(r.importance ?? 0).toFixed(1))}</td>
        <td>${esc(r.content || '')}</td>
        <td class="muted small">${esc(r.recall_count ?? 0)}</td>
      </tr>`).join('')}
    </tbody></table>` : '<div class="empty">还没有 L2 记忆，等每日精炼写入</div>';

  const promiseHtml = promises.length ? promises.map((p) => `
    <div style="margin:6px 0">
      <span class="badge">待办</span>
      ${esc(p.content || '')}
      ${p.due_date ? `<span class="muted small">（截止 ${esc(p.due_date)}）</span>` : ''}
    </div>`).join('') : '<div class="muted small">暂无未兑现承诺</div>';

  const vowHtml = vows.length ? vows.map((v) => `
    <div style="margin:6px 0">
      <span class="badge ok">誓言</span>
      ${esc(v.content || '')}
    </div>`).join('') : '<div class="muted small">暂无关系型誓言</div>';

  const summaryHtml = summaries.length ? summaries.map((s) => `
    <div style="margin:8px 0">
      <b>${esc(s.day)}</b>
      <div>${esc(s.content || '')}</div>
    </div>`).join('') : '<div class="muted small">还没有每日日记</div>';

  $('#filters').innerHTML = '';
  $('#view').innerHTML = `
    <div class="card">
      <h2>长期记忆</h2>
      <div class="field"><label>记忆归属</label>
        <select class="ctl" id="memUserSel">
          <option value="" ${uid === '' ? 'selected' : ''}>公共层（共享）</option>
          ${memUsers.map((u) => `<option value="${esc(u.user_id)}" ${String(uid) === String(u.user_id) ? 'selected' : ''}>${esc(u.nickname || ('用户 ' + u.user_id))} · ${esc(u.user_id)}</option>`).join('')}
        </select>
      </div>
      <div class="kv">
        <span>联系人</span><span>${esc(memUsers.length)} 人</span>
        <span>对话条数</span><span>${esc(stats.count ?? 0)}</span>
        <span>库文件</span><span class="mono small">${esc(stats.db || '-')}</span>
      </div>
      <p class="muted small" style="margin-top:8px">每天 04:00 结算时打分写入，并精炼出 L1 / L2；这里可以查看，也可以手动试召回。</p>
    </div>
    ${uid ? `<h3>主观刻板印象与直觉 <span class="muted small">${stRemain === 0 ? '已达到更新轮数，等 04:00 结算' : `距下次自动更新还差 ${stRemain} 轮（阈值 ${stMin}）`}</span></h3>
    <div class="card">
      <p class="muted small" style="margin-top:0">由角色在 04:00 按真实对话增量提炼，写在记忆快照最顶部；白天聊天不再额外查库。</p>
      <textarea class="ctl" id="stText" style="min-height:170px" placeholder="还没有提炼出刻板印象">${esc(stText)}</textarea>
      <div class="row" style="margin-top:8px">
        <button class="btn primary" id="stSave">保存</button>
        <button class="btn" id="stRun">立即更新</button>
        <span class="muted small" id="stHint"></span>
      </div>
    </div>` : ''}
    <h3>L1 核心画像</h3>
    <div class="card">${l1 ? `<div style="white-space:pre-wrap;line-height:1.75">${esc(l1)}</div>` : '<div class="empty">还没有 L1 画像，等每日精炼生成</div>'}</div>
    <h3>L2 记忆 <span class="muted small">活跃 ${l2.length} 条${l2Archived.length ? ` · 已归档 ${l2Archived.length} 条` : ''}</span></h3>
    <div class="card">${l2Html}</div>
    <h3>最近日记 / 待办承诺 / 关系誓言</h3>
    <div class="card">
      ${promiseHtml}
      <div style="height:1px;background:var(--line);margin:10px 0"></div>
      ${vowHtml}
      <div style="height:1px;background:var(--line);margin:10px 0"></div>
      ${summaryHtml}
    </div>
    <h3>召回测试</h3>
    <div class="row">
      <input id="memQuery" class="ctl" style="flex:1" placeholder="输入一句话，看会想起什么">
      <button class="btn primary" id="memRecall">召回</button>
    </div>
    <div id="memOut" class="panel-2 small" style="margin-top:10px;min-height:40px">—</div>
    <h3>最近写入</h3>
    <div class="card">${items.length ? `<table><thead><tr><th>时间</th><th>他说的</th><th>我回的</th><th>分</th></tr></thead><tbody>
      ${items.map((r) => `<tr><td class="muted small">${esc(r.happened_at || '')}</td>
        <td>${esc(r.user_text || '')}</td><td>${esc(r.reply_text || '')}</td>
        <td class="muted small">${esc((r.importance ?? 0).toFixed(1))}</td></tr>`).join('')}
    </tbody></table>` : '<div class="empty">还没有记忆，等 04:00 结算</div>'}</div>`;

  $('#memUserSel').onchange = () => {
    state.memUserId = $('#memUserSel').value;
    state.memUserTouched = true;
    renderMemory();
  };

  if (uid) {
    $('#stSave').onclick = async () => {
      try {
        await api(`/characters/${state.charId}/memory/stereotype`, {
          method: 'PUT',
          body: { user_id: uid, stereotype_text: $('#stText').value },
        });
        toast('刻板印象已保存，快照已刷新');
        renderMemory();
      } catch (err) { toast('保存失败：' + err.message); }
    };
    $('#stRun').onclick = async () => {
      const btn = $('#stRun');
      btn.disabled = true;
      $('#stHint').textContent = '更新中…';
      try {
        const out = await api(`/characters/${state.charId}/memory/stereotype/run`, {
          method: 'POST', body: { user_id: uid, force: true },
        });
        if (out.updated) toast(`已更新（${out.turns} 轮对话）`);
        else toast(out.reason === 'insufficient_turns' || out.reason === 'no_new_dialogs'
          ? '还没有新的对话，攒够轮数再试' : `未更新：${out.reason || '空输出'}`);
        renderMemory();
      } catch (err) {
        $('#stHint').textContent = '失败：' + err.message;
        btn.disabled = false;
      }
    };
  }

  $('#memRecall').onclick = async () => {
    const query = $('#memQuery').value.trim();
    if (!query) return;
    $('#memOut').textContent = '召回中…';
    try {
      const out = await api(`/characters/${state.charId}/memory/recall`, {
        method: 'POST', body: { query, user_id: state.memUserId },
      });
      const items = out.items || [];
      const l2Rows = out.l2_items || [];
      const head = `<div class="muted small" style="margin-bottom:6px">
          实际拼进 prompt 的块（语义 ${items.length} 条，L2 ${l2Rows.length} 条，附图 ${out.images || 0} 张）</div>
        <pre style="white-space:pre-wrap;background:var(--panel-2);border-radius:8px;padding:10px;margin:0 0 10px">${esc(out.block || '')}</pre>`;
      const semHtml = items.length ? items.map((r) => `
        <div style="margin:6px 0">
          <span class="muted small">${esc(r.happened_at)} · 相关度 ${r.rel} · 分数 ${r.score}</span>
          <div>${esc(r.user_name || '他')}：${esc(r.user_text)}</div>
          <div>${esc(r.assistant_name || '我')}：${esc(r.reply_text)}</div>
        </div>`).join('') : '<div class="muted small">语义召回：无</div>';
      const l2Html2 = l2Rows.length ? `<div class="muted small" style="margin:10px 0 4px">L2 召回（${l2Rows.length} 条）</div>` +
        l2Rows.map((r) => `
          <div style="margin:6px 0">
            <span class="muted small">#${esc(r.id)} · ${r.type === 'preference' ? '偏好' : '事实'} · 相关度 ${esc(r.rel ?? r.score)} · 综合分 ${esc(r.score)} · 重要度 ${esc(Number(r.importance ?? 0).toFixed(1))} · 被想起 ${esc(r.recall_count ?? 0)}</span>
            <div>${esc(r.content || '')}</div>
          </div>`).join('') : '<div class="muted small">L2 召回：无</div>';
      $('#memOut').innerHTML = head + semHtml + l2Html2;
    } catch (err) { $('#memOut').textContent = '失败：' + err.message; }
  };
}


/* ---------------- 联系人 ---------------- */
async function renderContacts() {
  const charOptions = state.chars.map((c) => `<option value="${esc(c.id)}">${esc(c.name)}</option>`).join('');
  $('#filters').innerHTML = `<select class="ctl" id="newUserChar" style="max-width:200px">${charOptions}</select>
    <button class="btn primary" id="addUser">新增联系人</button>`;
  $('#addUser').onclick = async () => {
    const nickname = prompt('联系人昵称');
    if (!nickname) return;
    await api('/users', { method: 'POST', body: { nickname, character_id: $('#newUserChar').value } });
    await loadUsers();
    renderContacts();
  };
  const charName = (cid) => {
    const c = state.chars.find((x) => String(x.id) === String(cid));
    return c ? c.name : '未指定';
  };
  $('#view').innerHTML = `<div class="card"><table>
    <thead><tr><th>昵称</th><th>角色 / bot</th><th>绑定状态</th><th>主动消息</th><th></th></tr></thead>
    <tbody>${state.users.map((u) => `
      <tr data-uid="${esc(u.id)}">
        <td><b>${esc(u.nickname)}</b><div class="small muted mono">${esc((u.qq_openid || '').slice(0, 12) || '未绑定')}</div></td>
        <td>${esc(charName(u.character_id || u.active_character_id))}</td>
        <td>${u.is_bound ? '<span class="badge ok">已绑定</span>' : '<span class="badge">未绑定</span>'}
            <button class="btn small" data-bind="${esc(u.id)}">绑定码</button></td>
        <td>${u.proactive_blocked ? `<span class="badge fail">已停用</span><div class="small muted">${esc(u.proactive_blocked_reason || '')}</div>`
              : '<span class="badge ok">正常</span>'}
            <button class="btn small" data-toggle="${esc(u.id)}" data-blocked="${u.proactive_blocked ? '1' : '0'}">${u.proactive_blocked ? '解除' : '停用'}</button></td>
        <td><button class="btn small danger" data-del-user="${esc(u.id)}">删除</button></td>
      </tr>`).join('')}
    </tbody></table></div>`;

  $$('[data-bind]').forEach((btn) => {
    btn.onclick = async () => {
      const out = await api(`/users/${btn.dataset.bind}/bind-code`, { method: 'POST' });
      toast(`绑定码 ${out.code}（${fmtDateTime(out.expires_at)} 前有效）`, 8000);
      prompt('把这句话发给对方：', `/绑定 ${out.code}`);
    };
  });
  $$('[data-toggle]').forEach((btn) => {
    btn.onclick = async () => {
      const blocked = btn.dataset.blocked !== '1';
      await api(`/users/${btn.dataset.toggle}/proactive-blocked`, { method: 'PUT', body: { blocked, reason: blocked ? 'manual' : null } });
      await loadUsers();
      renderContacts();
    };
  });
  $$('[data-del-user]').forEach((btn) => {
    btn.onclick = async () => {
      if (!confirm('删除这个联系人？（聊天记录保留）')) return;
      await api(`/users/${btn.dataset.delUser}`, { method: 'DELETE' });
      await loadUsers();
      renderContacts();
    };
  });
}

/* ---------------- 人设工坊 ---------------- */
async function renderPersona() {
  const char = currentChar();
  if (!char) return;
  const status = await api(`/characters/${state.charId}/context-status`).catch(() => null);
  const charUsers = state.users.filter((u) => String(u.character_id || u.active_character_id) === String(state.charId) && u.is_bound);
  $('#filters').innerHTML = `<button class="btn" id="newChar">新建角色</button>
    <label class="btn" style="cursor:pointer">导入卡片<input id="importCard" type="file" accept=".json,.png" hidden></label>`;
  $('#view').innerHTML = `
    <div class="diag" style="margin-bottom:14px">
      <div class="card"><div class="small muted">今日消息</div><b>${esc(status?.message_count ?? 0)} 条</b>
        <div class="small muted">发送预算 ${esc(status?.biz_budget ?? 3)} 条/轮</div></div>
    </div>
    <div class="grid" style="grid-template-columns:1.4fr 1fr">
      <div class="card">
        <h2>角色设定</h2>
        <div class="field"><label>名字</label><input class="ctl" id="cName" value="${esc(char.name)}"></div>
        <div class="field"><label>人设提示词（prompts/char_${esc(state.charId)}.md）</label><textarea class="ctl" id="cPrompt" style="min-height:420px">${esc(char.system_prompt || '')}</textarea>
          <div class="small muted">每个角色一个文件，含人设 / 情绪与行为 / 输出格式与示例；新建角色自动生成；保存后下一轮生效。</div></div>
        <div class="field"><label>语音音色</label><input class="ctl" id="cVoice" value="${esc(char.tts_voice || 'XiaoKong')}"></div>
        <div class="field"><label>语速</label><input class="ctl" id="cSpeed" type="number" step="0.1" min="0.5" max="2" value="${esc(char.tts_speed ?? 1.0)}"></div>
        <div class="row" style="margin-top:10px">
          <button class="btn primary" id="saveChar">保存设定</button>
          <button class="btn" id="exportSft">导出 SFT 语料</button>
          <button class="btn danger" id="delChar">删除角色</button>
        </div>
      </div>
      <div class="card">
        <h2>心跳</h2>
        <div class="field"><label>启用</label><input type="checkbox" id="hbEnabled" ${char.heartbeat_enabled ? 'checked' : ''}></div>
        <div class="field"><label>间隔（分钟）</label><input class="ctl" id="hbInterval" type="number" min="5" value="${esc(char.heartbeat_interval_minutes ?? 30)}"></div>
        <div class="field"><label>主动冷却（分钟）</label><input class="ctl" id="hbCooldown" type="number" min="1" value="${esc(char.heartbeat_cooldown_minutes ?? 20)}"></div>
        <div class="field"><label>作息开始</label><input class="ctl" id="hbStart" value="${esc(char.heartbeat_active_start || '07:00')}"></div>
        <div class="field"><label>作息结束</label><input class="ctl" id="hbEnd" value="${esc(char.heartbeat_active_end || '23:30')}"></div>
        <p class="small muted" style="margin:0 0 10px">已取消每日上限：由「主动冷却」+ 未回复熔断自动控制频率；每次沉默不会拉长周期。</p>
        <div class="field"><label>手动触发对象</label>
          <select class="ctl" id="hbUser">
            <option value="">自动（多人时由角色选）</option>
            ${charUsers.map((u) => `<option value="${esc(u.id)}">${esc(u.nickname || ('用户 ' + u.id))}</option>`).join('')}
          </select>
        </div>
        <div class="row"><button class="btn" id="hbTrigger">手动心跳一次</button></div>
        <p class="small muted" style="margin-top:10px">主动消息需要：对方已加机器人好友 + 开放平台已开通单聊主动消息权限 + 对方未拒收。三者缺一会被平台拒绝并在日志里留下明确原因。</p>
      </div>
      <div class="card">
        <h2>QQ 机器人</h2>
        ${(() => {
          const bot = char.qq || {};
          const label = { connected: '已连接', connecting: '连接中', unconfigured: '未配置', error: '连接失败', disabled: '总开关关闭' }[bot.status] || '未知';
          const cls = bot.status === 'connected' ? 'ok' : (bot.status === 'error' ? 'fail' : '');
          return `<p class="small muted" style="margin-top:0">这个角色自己的 bot · 状态 <span class="badge ${cls}">${label}</span></p>`;
        })()}
        <div class="field"><label>启用</label><input type="checkbox" id="qqBotEnabled" ${(char.qq?.enabled ?? true) ? 'checked' : ''}></div>
        <div class="field"><label>AppID</label><input class="ctl" id="qqBotAppId" value="${esc(char.qq?.app_id || '')}"></div>
        <div class="field"><label>AppSecret</label><input class="ctl" id="qqBotSecret" placeholder="${esc(char.qq?.app_secret || '未设置')}"></div>
        <div class="field"><label>沙箱</label><input type="checkbox" id="qqBotSandbox" ${char.qq?.sandbox ? 'checked' : ''}></div>
        <p class="small muted" style="margin-top:8px">一个角色连一个 QQ 机器人；保存后按角色重连，不用重启进程。绑定码只在这个角色的 bot 里有效。</p>
      </div>
      <div class="card">
        <h2>模型</h2>
        ${(() => {
          const over = char.llm || {};
          const independent = !!over.configured;
          const status = independent
            ? `独立模型（${over.model || over.effective_model || '已配置'}）`
            : `沿用全局（${over.global_model || over.effective_model || '-'}）`;
          return `<p class="small muted" style="margin-top:0">当前生效：<span class="badge ${independent ? 'ok' : ''}">${esc(status)}</span></p>
          <div class="field"><label>单独指定主模型</label><input type="checkbox" id="charLlmEnabled" ${independent ? 'checked' : ''}></div>
          <p class="small muted" id="charLlmHint" style="margin:0 0 10px">${independent ? '关闭后保存，将自动沿用系统设置里的全局主模型。' : '关闭状态：聊天使用系统设置里的全局主模型。'}</p>
          <div id="charLlmFields" style="display:${independent ? 'block' : 'none'}">
            <div class="field"><label>模型名</label><input class="ctl" id="charLlmModel" value="${esc(over.model || '')}" placeholder="${esc(over.global_model || '填写模型名')}"></div>
            <div class="field"><label>Base URL</label><input class="ctl" id="charLlmBase" value="${esc(over.base_url || '')}" placeholder="${esc(over.global_base_url || '留空沿用全局')}"></div>
            <div class="field"><label>API Key</label><input class="ctl" id="charLlmKey" placeholder="${esc(over.api_key || '留空沿用全局 Key')}"></div>
            <div class="field"><label>推理强度</label>
              <select class="ctl" id="charLlmEffort">
                ${[['', '沿用全局'], ['none', '关闭（none）'], ['low', '低（low）'], ['medium', '中（medium）'], ['high', '高（high）']]
                  .map(([v, label]) => `<option value="${v}" ${(over.reasoning_effort || '') === v ? 'selected' : ''}>${label}</option>`).join('')}
              </select></div>
            <div class="field"><label>最大输出 tokens</label><input class="ctl" id="charLlmMaxOut" type="number" min="256" value="${esc(over.max_output_tokens ?? '')}" placeholder="留空沿用全局"></div>
            <div class="row" style="margin-top:10px"><button class="btn" id="charLlmReset">恢复沿用全局</button></div>
          </div>`;
        })()}
      </div>
    </div>`;

  $('#saveChar').onclick = async () => {
    try {
      const secret = ($('#qqBotSecret').value || '').trim();
      const llmKey = ($('#charLlmKey').value || '').trim();
      const useCharLlm = $('#charLlmEnabled').checked;
      const charModel = $('#charLlmModel').value.trim();
      if (useCharLlm && !charModel) {
        toast('开启独立模型时请填写模型名');
        return;
      }
      await api(`/characters/${state.charId}`, {
        method: 'PUT',
        body: {
          name: $('#cName').value,
          system_prompt: $('#cPrompt').value,
          tts_voice: $('#cVoice').value,
          tts_speed: Number($('#cSpeed').value),
          heartbeat_enabled: $('#hbEnabled').checked,
          heartbeat_interval_minutes: Number($('#hbInterval').value),
          heartbeat_cooldown_minutes: Math.max(1, Number($('#hbCooldown').value) || 20),
          heartbeat_active_start: $('#hbStart').value,
          heartbeat_active_end: $('#hbEnd').value,
          qq: {
            enabled: $('#qqBotEnabled').checked,
            app_id: $('#qqBotAppId').value.trim(),
            sandbox: $('#qqBotSandbox').checked,
            ...(secret && !secret.startsWith('********') ? { app_secret: secret } : {}),
          },
          llm: useCharLlm ? {
            model: charModel,
            base_url: $('#charLlmBase').value.trim(),
            reasoning_effort: $('#charLlmEffort').value,
            max_output_tokens: $('#charLlmMaxOut').value ? Number($('#charLlmMaxOut').value) : '',
            ...(llmKey && !llmKey.startsWith('********') ? { api_key: llmKey } : {}),
          } : {},
        },
      });
      await loadChars();
      render();
      toast(useCharLlm ? '已保存；该角色使用独立模型' : '已保存；已恢复沿用全局主模型');
    } catch (err) { toast('失败：' + err.message); }
  };
  $('#charLlmEnabled').onchange = () => {
    const on = $('#charLlmEnabled').checked;
    $('#charLlmFields').style.display = on ? 'block' : 'none';
    $('#charLlmHint').textContent = on
      ? '开启后保存：仅这个角色使用下面的模型配置，留空项沿用全局。'
      : '关闭状态：保存后清除该角色的独立模型配置，使用系统设置里的全局主模型。';
  };
  $('#charLlmReset').onclick = async () => {
    if (!confirm('恢复沿用全局主模型？将删除该角色的独立模型配置。')) return;
    try {
      await api(`/characters/${state.charId}`, { method: 'PUT', body: { llm: {} } });
      await loadChars();
      render();
      toast('已恢复沿用全局主模型');
    } catch (err) { toast('恢复失败：' + err.message); }
  };
  $('#exportSft').onclick = () => {
    const url = `/api/characters/${state.charId}/export-sft?token=${encodeURIComponent(state.token)}`;
    window.open(url, '_blank');
  };
  $('#delChar').onclick = async () => {
    if (!confirm('删除这个角色及其全部数据？不可恢复。')) return;
    await api(`/characters/${state.charId}`, { method: 'DELETE' });
    state.charId = null;
    await loadChars();
    render();
  };
  $('#hbTrigger').onclick = async () => {
    toast('心跳中…');
    const target = ($('#hbUser')?.value || '').trim();
    const out = await api(`/characters/${state.charId}/heartbeat/trigger`, {
      method: 'POST',
      body: target ? { user_id: target } : {},
    });
    const who = out.user_id ? ` → 用户 ${out.user_id}` : '';
    toast(`决策：${out.decision}${out.reason ? '（' + out.reason + '）' : ''}${who}${out.error ? ' / ' + out.error : ''}`, 6000);
  };
  $('#newChar').onclick = async () => {
    const name = prompt('角色名');
    if (!name) return;
    const created = await api('/characters', { method: 'POST', body: { name } });
    await loadChars();
    state.charId = String(created.id);
    render();
  };
  $('#importCard').onchange = async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    const form = new FormData();
    form.append('file', file);
    try {
      const created = await api('/characters/import', { method: 'POST', body: form });
      await loadChars();
      state.charId = String(created.id);
      render();
      toast('已导入');
    } catch (err) { toast('导入失败：' + err.message); }
  };
}

/* ---------------- 系统设置 ---------------- */
async function renderSettings() {
  const cfg = await api('/settings');
  const health = state.health;
  const keepDays = Math.max(1, Number(cfg.limits?.media_keep_days || 90));
  $('#filters').innerHTML = '';
  $('#view').innerHTML = `
    <div class="diag" style="margin-bottom:16px">
      <div class="card"><div class="small muted">服务</div><b>${esc(health.status || '?')}</b><div class="small muted">v${esc(health.version || '')}</div></div>
      <div class="card"><div class="small muted">QQ</div><b>${esc(health.qq || '-')}</b>
        <div class="small muted">${Object.values(health.qq_bots || {}).filter((s) => s === 'connected').length} / ${Object.keys(health.qq_bots || {}).length} 个角色 bot 已连接 · ${health.bound_users || 0} 人 · 主动消息：${esc(
          health.channel_message
          || (health.proactive_channel === 'ok' ? '可用'
            : health.proactive_channel === 'no_permission' ? '无权限'
            : '未测试')
        )}</div></div>
      <div class="card"><div class="small muted">对话模型</div><b>${esc(health.chat_model || '-')}</b>
        <div class="small muted">${health.chat_ready ? '已配置 Key' : (health.chat_effective === 'mock' ? '未配置 Key · 当前走 Mock' : '未配置 Key')}</div></div>
      <div class="card"><div class="small muted">语音</div><b>${esc(health.tts || '-')}</b>
        <div class="small muted">WAV 直发 · 入站解码 ${esc(health.silk || '不可用')}</div></div>
    </div>
    <div class="grid" style="grid-template-columns:1fr 1fr">
      <div class="card">
        <h2>模型</h2>
        <div class="field"><label>Base URL</label><input class="ctl" id="llmBase" value="${esc(cfg.llm.base_url)}"></div>
        <div class="field"><label>模型</label><input class="ctl" id="llmModel" value="${esc(cfg.llm.model)}"></div>
        <div class="field"><label>API Key</label><input class="ctl" id="llmKey" placeholder="${esc(cfg.llm.api_key || '未设置')}"></div>
        <div class="field"><label>推理强度</label><select class="ctl" id="llmEffort">
          ${[['none', 'none（最快，无心里话）'], ['low', 'low（轻度推理 · 推荐）'], ['medium', 'medium'], ['high', 'high'], ['', '（不传，走模型默认）']]
            .map(([v, label]) => `<option value="${v}" ${(cfg.llm.reasoning_effort || '') === v ? 'selected' : ''}>${label}</option>`).join('')}
        </select></div>
        <div class="row"><button class="btn primary" id="saveLlm">保存</button><button class="btn" id="testLlm">测试连通</button></div>
        <div id="llmTest" class="small muted" style="margin-top:8px"></div>
        <details class="thought" style="margin-top:10px">
          <summary>高级参数（协议 / 输出上限 / 额外参数 / 代理）</summary>
          <div style="padding-top:10px">
            <div class="field"><label>协议</label><select class="ctl" id="llmProvider">
              <option value="openai" ${cfg.llm.provider === 'openai' ? 'selected' : ''}>OpenAI 兼容</option>
              <option value="mock" ${cfg.llm.provider === 'mock' ? 'selected' : ''}>Mock（演示）</option>
            </select></div>
            <div class="field"><label>最大输出 tokens</label><input class="ctl" id="llmMaxOut" type="number" min="256" value="${esc(cfg.llm.max_output_tokens || 4096)}"></div>
            <div class="field"><label>额外参数(JSON)</label><input class="ctl" id="llmExtra" value="${esc(JSON.stringify(cfg.llm.extra_body || {}))}" placeholder='{"thinking_budget": 300}'></div>
            <div class="field"><label>代理</label><input class="ctl" id="llmProxy" value="${esc(cfg.llm.proxy || '')}" placeholder="http://127.0.0.1:7890（可选）"></div>
          </div>
        </details>
        ${state.health.chat_ready ? '' : '<p class="small" style="color:var(--warn);margin-top:8px">还没有对话模型的 Key：现在跑的是 Mock。填好 Key 点保存，下一句就用真模型。</p>'}
      </div>
      <div class="card">
        <h2>QQ 机器人</h2>
        <div class="field"><label>总开关</label><input type="checkbox" id="qqEnabled" ${cfg.qq.enabled ? 'checked' : ''}></div>
        <div class="field"><label>输入中状态</label><input type="checkbox" id="qqTyping" ${cfg.qq.input_notify_enabled ? 'checked' : ''}></div>
        <div class="field"><label>它占回复名额</label><input type="checkbox" id="qqTypingCounts" ${cfg.qq.input_notify_counts ? 'checked' : ''}></div>
        <div class="row"><button class="btn primary" id="saveQq">保存</button></div>
        <p class="small muted" style="margin-top:8px">一角色一 bot：AppID / AppSecret 在「人设工坊 → 角色设定 → QQ 机器人」里按角色配置；这里只管总开关。</p>
        <p class="small muted">同一 msg_id 最多 4 次回复。输入中状态若计入名额，一轮只剩 2 条业务消息 + 1 次重试。</p>
      </div>
      <div class="card">
        <h2>语音（QQ bot）</h2>
        <div class="field"><label>启用</label><input type="checkbox" id="ttsEnabled" ${cfg.tts.enabled ? 'checked' : ''}></div>
        <div class="field"><label>API Key（留空则复用模型 Key）</label><input class="ctl" id="ttsKey" placeholder="${esc(cfg.tts.minimax_api_key || '复用「模型」里的 Key')}"></div>
        <div class="field"><label>模型</label><input class="ctl" id="ttsModel" value="${esc(cfg.tts.model)}"></div>
        <div class="field"><label>默认音色（角色没填时用）</label>
          <div class="row" style="flex-wrap:nowrap">
            <input class="ctl" id="ttsVoice" value="${esc(cfg.tts.voice)}" style="flex:1">
          </div>
        </div>
        <p class="small muted" style="margin:-2px 0 10px">
          入站语音直接用 QQ 官方附件里的 <code>asr_refer_text</code>（腾讯 ASR，免费即时），不额外调模型。
        </p>
        <div class="row"><button class="btn primary" id="saveTts">保存</button><button class="btn" id="testTts">试听</button></div>
      </div>
      <div class="card">
        <h2>记忆（打分 / 向量 / 重排）</h2>
        <div class="field"><label>统一 API Key</label><input class="ctl" id="memKey" placeholder="${esc(cfg.memory.api_key || cfg.llm.embedding_api_key || '留空保持原配置 / 沿用对话主模型 Key')}"></div>
        <p class="small muted" style="margin:-2px 0 10px">
          填写后同时用于记忆打分与向量/重排；留空则保持已有独立配置，没有配置时自动沿用对话主模型的 Key。
        </p>
        <div class="row"><button class="btn primary" id="saveMem">保存</button></div>
        <details class="thought" style="margin-top:10px">
          <summary>高级参数（向量 / 重排 / 打分模型，一般不用改）</summary>
          <div style="padding-top:10px">
            <div class="field"><label>打分模型 · Base URL（留空沿用对话模型）</label><input class="ctl" id="memBase" value="${esc(cfg.memory.base_url || '')}" placeholder="${esc(cfg.llm.base_url)}"></div>
            <div class="field"><label>打分模型 · 模型名</label><input class="ctl" id="memModel" value="${esc(cfg.memory.model || '')}" placeholder="${esc(cfg.llm.model)}"></div>
            <div class="field"><label>打分模型 · API Key</label><input class="ctl" id="memScoreKey" placeholder="${esc(cfg.memory.api_key || '留空 = 沿用对话模型 Key')}"></div>
            <div class="field"><label>向量嵌入 · 模型</label><input class="ctl" id="memEmbedModel" value="${esc(cfg.llm.embedding_model || 'qwen3-vl-embedding')}" placeholder="qwen3-vl-embedding"></div>
            <div class="field"><label>向量嵌入 · API Key</label><input class="ctl" id="memEmbedKey" placeholder="${esc(cfg.llm.embedding_api_key || '未设置')}"></div>
            <div class="field"><label>重排 · 模型</label><input class="ctl" id="memRerankModel" value="${esc(cfg.llm.rerank_model || 'qwen3-vl-rerank')}" placeholder="qwen3-vl-rerank"></div>
            <p class="small muted" style="margin:6px 0 0">
              走百炼<b>多模态</b>接口 · 1024 维 · 图文同一空间。换嵌入模型后旧向量会全部失效，需要重算。
            </p>
          </div>
        </details>
      </div>
      <div class="card">
        <h2>数据</h2>
        <div class="row">
          <a class="btn" href="/api/backup/export?token=${encodeURIComponent(state.token)}" download>导出备份 ZIP</a>
          <label class="btn" style="cursor:pointer">导入备份<input id="backupFile" type="file" accept=".zip" hidden></label>
          <button class="btn" id="cleanupMedia">清理旧媒体（保留 ${keepDays} 天）</button>
        </div>
        <p class="small muted" style="margin-top:8px">备份不含 <code>data/.secret.key</code>；密钥丢了配置就解不开（会退回默认）。请单独保管。</p>
        ${(() => {
          const m = health.media_db || {};
          if (!m.count) return '<p class="small muted">媒体库：还没有附件入库。</p>';
          const kinds = m.kinds || {};
          const mb = ((m.b64_chars || 0) * 3 / 4 / 1024 / 1024).toFixed(1);
          return `<p class="small muted">媒体库：<b>${m.count}</b> 条（图 ${kinds.image || 0} / 语音 ${kinds.voice || 0} / 视频 ${kinds.video || 0}）· 已算向量 ${m.with_vec || 0} · 约 ${mb} MB（base64 存在记忆库里）</p>`;
        })()}
      </div>
    </div>`;

  const save = async (body) => {
    try { await api('/settings', { method: 'PUT', body }); toast('已保存'); }
    catch (err) { toast('保存失败：' + err.message); }
  };
  $('#saveLlm').onclick = () => {
    let extra = {};
    try { extra = JSON.parse($('#llmExtra').value || '{}'); } catch (_) { toast('额外参数不是合法 JSON'); return; }
    save({ llm: {
      provider: $('#llmProvider').value, base_url: $('#llmBase').value, model: $('#llmModel').value,
      proxy: $('#llmProxy').value,
      reasoning_effort: $('#llmEffort').value || null,
      max_output_tokens: Number($('#llmMaxOut').value) || 4096,
      extra_body: extra,
      ...(($('#llmKey').value || '').trim() ? { api_key: $('#llmKey').value.trim() } : {}),
    }});
  };
  $('#testLlm').onclick = async () => {
    $('#llmTest').textContent = '测试中…';
    const out = await api('/settings/test-llm', { method: 'POST' }).catch((e) => ({ ok: false, error: e.message }));
    $('#llmTest').textContent = out.ok ? '可用：' + (out.reply || '') : '失败：' + (out.error || '');
  };
  $('#saveQq').onclick = () => save({ qq: {
    enabled: $('#qqEnabled').checked,
    input_notify_enabled: $('#qqTyping').checked, input_notify_counts: $('#qqTypingCounts').checked,
  }});
  $('#saveTts').onclick = () => save({ tts: {
    enabled: $('#ttsEnabled').checked, model: $('#ttsModel').value, voice: $('#ttsVoice').value,
    ...(($('#ttsKey').value || '').trim() ? { minimax_api_key: $('#ttsKey').value.trim() } : {}),
  }});
  $('#testTts').onclick = async () => {
    const res = await fetch('/api/settings/test-tts', { method: 'POST', headers: authHeaders() });
    if (!res.ok) return toast('试听失败：' + (await res.text()).slice(0, 120));
    const blob = await res.blob();
    new Audio(URL.createObjectURL(blob)).play();
  };
  $('#saveMem').onclick = () => {
    const unifiedKey = ($('#memKey').value || '').trim();
    const scoreKey = ($('#memScoreKey').value || '').trim();
    const embedKey = ($('#memEmbedKey').value || '').trim();
    const mem = { base_url: $('#memBase').value.trim(), model: $('#memModel').value.trim() };
    const effectiveScoreKey = scoreKey || unifiedKey;
    if (effectiveScoreKey) mem.api_key = effectiveScoreKey;
    const llm = { embedding_model: $('#memEmbedModel').value.trim() || 'qwen3-vl-embedding' };
    const effectiveEmbedKey = embedKey || unifiedKey;
    if (effectiveEmbedKey) llm.embedding_api_key = effectiveEmbedKey;
    llm.rerank_model = $('#memRerankModel').value.trim() || 'qwen3-vl-rerank';
    save({ memory: mem, llm });
  };
  $('#backupFile').onchange = async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    const form = new FormData();
    form.append('file', file);
    try {
      const out = await api('/backup/import', { method: 'POST', body: form });
      toast(`已导入 ${out.copied} 个文件，重启后生效`);
    } catch (err) { toast('导入失败：' + err.message); }
  };
  $('#cleanupMedia').onclick = async () => {
    const out = await api('/settings/cleanup-media', { method: 'POST', body: { keep_days: keepDays } });
    toast(`已清理 ${out.removed} 个文件（保留 ${out.keep_days} 天）`);
  };
}

/* ---------------- SSE ---------------- */
function connectSSE() {
  if (state.sse) state.sse.close();
  const source = new EventSource(`/api/events/stream?ticket=${encodeURIComponent(state.ticket)}`);
  state.sse = source;

  const on = (name, handler) => source.addEventListener(name, (event) => {
    try { handler(JSON.parse(event.data)); } catch (err) { console.warn('SSE parse', name, err); }
  });

  on('message_created', (payload) => {
    if (String(payload.character_id) !== String(state.charId)) return;
    if (state.view === 'timeline') appendLiveMessage(payload.message);
    if (payload.message.role === 'user') loadUsers().then(() => {});
  });

  on('thought_chunk', (payload) => {
    if (String(payload.character_id) !== String(state.charId)) return;
    if (state.view !== 'timeline') return;
    let holder = $('#liveThought');
    if (!holder) return;
    if (!state.liveThinking) {
      state.liveThinking = document.createElement('div');
      state.liveThinking.className = 'msg assistant';
      state.liveThinking.innerHTML = `<details class="thought" open><summary>正在想…</summary><div class="inner"></div></details>`;
      holder.appendChild(state.liveThinking);
    }
    state.liveThinking.querySelector('.inner').textContent += payload.text;
  });

  const clearThinking = () => {
    if (state.liveThinking) { state.liveThinking.remove(); state.liveThinking = null; }
  };
  on('message_created', clearThinking);
  on('message_updated', () => { if (state.view === 'timeline') renderTimeline(); });
  on('heartbeat', (payload) => {
    if (payload.decision === 'proactive') toast('角色主动发起了对话');
  });
  
  source.onerror = () => {
    $('#statusPill').textContent = '实时流断开，正在重连…';
    $('#statusPill').className = 'bad';
    setTimeout(async () => { await refreshTicket(); connectSSE(); }, 3000);
  };
}

init().catch((err) => {
  console.error(err);
  toast('初始化失败：' + err.message);
});


