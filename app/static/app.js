/* Media Downloader dashboard - plain JS, no build step. */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

const state = {
  mode: 'bot', view: 'telegram', status: null, settings: null,
  chats: [], chatId: null, chatTimer: null, msgHtml: new Map(), oldest: 0,
  lastResults: null,
};

// ---------- helpers ----------
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const fmtSize = (b) => { if (!b) return '0 B'; const u = ['B', 'KB', 'MB', 'GB', 'TB']; const i = Math.min(4, Math.floor(Math.log(b) / Math.log(1024))); return (b / 1024 ** i).toFixed(i > 1 ? 1 : 0) + ' ' + u[i]; };
const fmtDur = (s) => { if (!s) return ''; s = Math.round(s); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60); return h ? `${h}h ${m}m` : `${m}m ${s % 60}s`; };
const fmtTime = (t) => { const d = new Date(t * 1000), now = new Date(); return d.toDateString() === now.toDateString() ? d.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) : d.toLocaleDateString([], {day: 'numeric', month: 'short'}); };
const safeUrl = (u) => /^(https?:\/\/|tg:\/\/)/i.test(String(u || '')) ? u : '#';
const linkify = (t) => esc(t).replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" target="_blank" rel="noopener noreferrer" style="color:var(--accent)">$1</a>');
const AV = ['#3b82f6', '#8b5cf6', '#ec4899', '#f59e0b', '#10b981', '#06b6d4', '#ef4444', '#6366f1'];
const avatar = (name, id) => `<div class="avatar" style="background:${AV[Math.abs(Number(id)) % AV.length]}">${esc((name || '?').trim().charAt(0).toUpperCase())}</div>`;

async function api(path, opts = {}) {
  const o = {method: 'GET', ...opts, headers: {'X-Requested-With': 'tgnas', ...(opts.headers || {})}};
  if (o.body && typeof o.body !== 'string') { o.body = JSON.stringify(o.body); o.headers['Content-Type'] = 'application/json'; }
  const r = await fetch(path, o);
  if (r.status === 401) { location.href = '/login'; throw new Error('Signed out'); }
  const data = r.headers.get('content-type')?.includes('json') ? await r.json() : null;
  if (!r.ok) { const e = new Error(data?.error || r.statusText); e.status = r.status; throw e; }
  return data;
}

let toastTimer;
function toast(msg, err = false) {
  const t = $('#toast'); t.textContent = msg; t.className = 'toast show' + (err ? ' err' : '');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.className = 'toast', 3500);
}

// ---------- status ----------
async function loadStatus() {
  state.status = await api('/api/status');
  const tg = state.status.telegram;
  const pTg = $('#pillTg'), pNas = $('#pillNas');
  pTg.className = 'pill ' + (tg.authorized ? 'ok' : (tg.configured && !tg.connected ? '' : 'bad'));
  pTg.textContent = tg.authorized ? `Telegram · ${tg.me?.name || ''}`
    : !tg.configured ? 'Telegram · set up'
    : !tg.connected ? 'Telegram · connecting…' : 'Telegram · sign in';
  pTg.title = tg.error || 'Telegram connection';
  const s = state.status;
  pNas.className = 'pill ' + (s.media_setup_needed ? '' : s.media_writable ? 'ok' : 'bad');
  pNas.textContent = s.media_setup_needed ? 'NAS · set up' : s.media_writable ? 'NAS ready' : (s.media_kind === 'smb' ? 'NAS unreachable' : 'NAS not writable');
  pNas.title = s.media_setup_needed ? 'Choose your NAS share in Settings. Until then movies are saved on the Docker VM'
    : s.media_writable
    ? s.media_root + (s.media_free != null ? ` · ${fmtSize(s.media_free)} free` : '')
    : (s.media_error || s.media_root) + ' (click to fix in Settings)';
  return state.status;
}

// ---------- views ----------
function showView(v) {
  state.view = v;
  $$('.rail-btn').forEach((b) => b.classList.toggle('active', b.dataset.view === v));
  $$('.view').forEach((s) => s.classList.toggle('active', s.id === 'view-' + v));
  if (v === 'downloads') loadDownloads();
  if (v === 'library') loadLibrary();
  if (v === 'settings') renderSettings();
}
$$('.rail-btn').forEach((b) => b.addEventListener('click', () => showView(b.dataset.view)));

// ---------- chats ----------
async function loadChats(refresh = false) {
  if (!state.status?.telegram.authorized) {
    $('#chatList').innerHTML = `<li class="loading">Connect Telegram to see your chats.</li>`;
    return;
  }
  try {
    state.chats = await api('/api/chats' + (refresh ? '?refresh=1' : ''));
    renderChats();
  } catch (e) { toast(e.message, true); }
}

function renderChats() {
  const f = $('#chatFilter').value.trim().toLowerCase();
  const list = state.chats.filter((c) => !f || c.name.toLowerCase().includes(f));
  $('#chatList').innerHTML = list.map((c) => `
    <li class="chat ${c.id === state.chatId ? 'active' : ''}" data-id="${c.id}">
      ${avatar(c.name, c.id)}
      <div class="chat-main">
        <div class="chat-name"><span style="overflow:hidden;text-overflow:ellipsis">${esc(c.name)}</span>
          ${c.kind !== 'user' ? `<span class="tag">${c.kind}</span>` : ''}${c.auto ? '<span class="tag auto">auto</span>' : ''}</div>
        <div class="chat-last">${esc(c.last)}</div>
      </div>
      <div class="chat-meta">${c.date ? fmtTime(c.date) : ''}${c.unread ? `<span class="unread">${c.unread}</span>` : ''}</div>
    </li>`).join('') || `<li class="loading">No chats match.</li>`;
}
$('#chatFilter').addEventListener('input', renderChats);
$('#chatsRefresh').addEventListener('click', () => loadChats(true));
$('#chatList').addEventListener('click', (e) => { const li = e.target.closest('.chat'); if (li) openChat(Number(li.dataset.id)); });

function showPane(which) {
  $('#threadEmpty').hidden = which !== 'empty';
  $('#threadInner').hidden = which !== 'thread';
  $('#resultsInner').hidden = which !== 'results';
  $('#view-telegram').classList.toggle('in-thread', which !== 'empty');
}

async function openChat(id, name) {
  if (state.chatId !== id) { state.msgHtml.clear(); $('#messages').innerHTML = '<div class="loading"><span class="spinner"></span> Loading messages…</div>'; }
  state.chatId = id;
  showView('telegram'); showPane('thread');
  const c = state.chats.find((x) => x.id === id);
  $('#threadName').textContent = c?.name || name || 'Chat';
  $('#threadSub').textContent = c ? ({bot: 'Bot', channel: 'Channel', group: 'Group', user: 'Private chat'}[c.kind]) : '';
  $('#autoToggle').checked = (state.settings?.auto_chats || []).map(Number).includes(id);
  renderChats();
  clearInterval(state.chatTimer);
  await refreshMessages(true);
  state.chatTimer = setInterval(() => refreshMessages(false), 3000);
}

async function refreshMessages(scrollBottom) {
  if (!state.chatId || $('#threadInner').hidden || document.hidden) return;
  const id = state.chatId, box = $('#messages');
  let msgs;
  try { msgs = await api(`/api/chats/${id}/messages?limit=40`); } catch (e) { if (scrollBottom) box.innerHTML = `<div class="loading">${esc(e.message)}</div>`; return; }
  if (id !== state.chatId) return;
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  if (box.querySelector('.loading')) box.innerHTML = '';
  if (!msgs.length) { box.innerHTML = '<div class="loading">No messages yet.</div>'; return; }
  state.oldest = msgs[0].id;
  patchMessages(box, msgs);
  if (scrollBottom || atBottom) box.scrollTop = box.scrollHeight;
}

// keyed update so polling doesn't flicker
function patchMessages(box, msgs) {
  const wanted = new Set(msgs.map((m) => String(m.id)));
  $$('.msg', box).forEach((el) => { if (!wanted.has(el.dataset.id)) { el.remove(); state.msgHtml.delete(el.dataset.id); } });
  let prev = null;
  for (const m of msgs) {
    const key = String(m.id), html = messageHtml(m);
    let el = box.querySelector(`.msg[data-id="${key}"]`);
    if (!el || state.msgHtml.get(key) !== html) {
      const tmp = document.createElement('div'); tmp.innerHTML = html;
      const fresh = tmp.firstElementChild;
      if (el) el.replaceWith(fresh); else if (prev) prev.after(fresh); else box.prepend(fresh);
      el = fresh; state.msgHtml.set(key, html);
    }
    prev = el;
  }
}

function messageHtml(m) {
  const buttons = m.buttons?.length ? `<div class="msg-buttons">${m.buttons.map((row) => `<div class="msg-btn-row">${row.map((b) =>
    b.url ? `<a class="kbd-btn" href="${esc(safeUrl(b.url))}" target="_blank" rel="noopener noreferrer">${esc(b.text)} ↗</a>`
          : `<button class="kbd-btn" data-action="click" data-chat="${m.chat_id}" data-msg="${m.id}" data-row="${b.row}" data-col="${b.col}">${esc(b.text)}</button>`
  ).join('')}</div>`).join('')}</div>` : '';
  return `<div class="msg ${m.out ? 'out' : ''}" data-id="${m.id}">
    ${!m.out && m.sender ? `<div class="msg-sender">${esc(m.sender)}</div>` : ''}
    ${m.media ? fileCard(m) : ''}
    ${m.text ? `<div class="msg-text">${linkify(m.text)}</div>` : ''}
    ${buttons}
    <div class="msg-time">${fmtTime(m.date)}${m.edit_date ? ' · edited' : ''}</div>
  </div>`;
}

const ICON_FILM = '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 4v16M17 4v16M3 9h4M3 15h4M17 9h4M17 15h4"/></svg>';
const ICON_FILE = '<svg viewBox="0 0 24 24"><path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/></svg>';

function langSelect(cls = '', value = '') {
  const langs = state.status?.languages || [];
  return `<select class="${cls}" aria-label="Language folder"><option value="">${value === null ? 'Move to…' : 'Auto-detect language'}</option>${langs.map((l) => `<option ${l === value ? 'selected' : ''}>${esc(l)}</option>`).join('')}</select>`;
}

function dlStateHtml(d) {
  if (!d) return '';
  if (d.status === 'done') return `<div class="dl-state done">✓ Saved${d.language ? ` to ${esc(d.language)}` : ''}</div>`;
  if (d.status === 'failed') return `<div class="dl-state failed">Failed</div>`;
  if (d.status === 'cancelled') return '';
  const pct = d.size ? Math.floor(100 * (d.done_bytes || 0) / d.size) : 0;
  const label = d.status === 'queued' ? 'Queued' : d.status === 'processing' ? 'Sorting…' : `${pct}%`;
  return `<div class="dl-state active">${label}<div class="bar"><i style="width:${d.status === 'processing' ? 100 : pct}%"></i></div></div>`;
}

function fileCard(m) {
  const f = m.media, d = m.download;
  const thumb = f.has_thumb ? `<div class="file-thumb" style="background-image:url('/api/thumb/${m.chat_id}/${m.id}')"></div>`
                            : `<div class="file-thumb">${f.video ? ICON_FILM : ICON_FILE}</div>`;
  const busy = d && ['queued', 'downloading', 'processing', 'done'].includes(d.status);
  const actions = f.downloadable ? `<div class="file-actions">
      ${busy ? dlStateHtml(d) : `${f.video ? langSelect('lang-pick') : ''}
        <button class="btn amber small" data-action="download" data-chat="${m.chat_id}" data-msg="${m.id}">
          ${d?.status === 'failed' ? 'Retry download' : 'Download to NAS'}</button>`}
    </div>` : '';
  return `<div class="file">${thumb}
    <div><div class="file-name">${esc(f.name)}</div>
      <div class="file-meta"><span>${fmtSize(f.size)}</span>${f.duration ? `<span>${fmtDur(f.duration)}</span>` : ''}${f.video ? '<span>video</span>' : ''}</div></div>
    ${actions}</div>`;
}

// message / result actions (event delegation)
document.addEventListener('click', async (e) => {
  const b = e.target.closest('[data-action]');
  if (!b) return;
  const act = b.dataset.action;
  if (act === 'download') {
    const lang = b.closest('.file, .result')?.querySelector('.lang-pick')?.value || null;
    b.disabled = true;
    try {
      await api('/api/downloads', {method: 'POST', body: {chat_id: Number(b.dataset.chat), msg_id: Number(b.dataset.msg), language: lang}});
      toast('Added to downloads'); pollBadge();
      if (!$('#resultsInner').hidden) { b.closest('.file-actions').innerHTML = dlStateHtml({status: 'queued'}); }
      else refreshMessages(false);
    } catch (err) { toast(err.message, true); b.disabled = false; }
  } else if (act === 'click') {
    b.disabled = true;
    try {
      const r = await api('/api/click', {method: 'POST', body: {chat_id: Number(b.dataset.chat), msg_id: Number(b.dataset.msg), row: Number(b.dataset.row), col: Number(b.dataset.col)}});
      if (r.answer) toast(r.answer);
    } catch (err) { toast(err.message, true); }
    b.disabled = false;
    setTimeout(() => refreshMessages(true), 900); setTimeout(() => refreshMessages(false), 2500);
  } else if (act === 'open-chat') {
    await openChat(Number(b.dataset.chat), b.dataset.name);
  } else if (act === 'dl-cancel' || act === 'dl-retry' || act === 'dl-remove') {
    const id = b.dataset.id;
    try {
      if (act === 'dl-cancel') await api(`/api/downloads/${id}/cancel`, {method: 'POST'});
      if (act === 'dl-retry') await api(`/api/downloads/${id}/retry`, {method: 'POST', body: {language: b.closest('.dl').querySelector('.retry-lang')?.value ?? null}});
      if (act === 'dl-remove') await api(`/api/downloads/${id}`, {method: 'DELETE'});
      loadDownloads();
    } catch (err) { toast(err.message, true); }
  }
});

document.addEventListener('change', async (e) => {
  const sel = e.target.closest('.move-lang');
  if (!sel || !sel.value) return;
  try { await api(`/api/downloads/${sel.dataset.id}/move`, {method: 'POST', body: {language: sel.value}}); toast(`Moved to ${sel.value}`); loadDownloads(); }
  catch (err) { toast(err.message, true); sel.value = ''; }
});

// composer
$('#composer').addEventListener('submit', async (e) => {
  e.preventDefault();
  const inp = $('#composerInput'), text = inp.value.trim();
  if (!text || !state.chatId) return;
  inp.value = '';
  try { await api('/api/send', {method: 'POST', body: {chat: String(state.chatId), text}}); refreshMessages(true); }
  catch (err) { toast(err.message, true); inp.value = text; }
});

$('#autoToggle').addEventListener('change', async (e) => {
  const set = new Set((state.settings.auto_chats || []).map(Number));
  e.target.checked ? set.add(state.chatId) : set.delete(state.chatId);
  try {
    state.settings = await api('/api/settings', {method: 'PUT', body: {auto_chats: [...set]}});
    state.chats.forEach((c) => c.auto = set.has(c.id)); renderChats();
    toast(e.target.checked ? 'Videos arriving in this chat will download automatically' : 'Auto-download off for this chat');
  } catch (err) { toast(err.message, true); e.target.checked = !e.target.checked; }
});

$('#backBtn').addEventListener('click', () => { clearInterval(state.chatTimer); state.chatId = null; showPane('empty'); renderChats(); });
$('#resultsBack').addEventListener('click', () => showPane('empty'));

// ---------- search ----------
$$('#searchForm .seg-btn').forEach((b) => b.addEventListener('click', () => {
  state.mode = b.dataset.mode;
  $$('#searchForm .seg-btn').forEach((x) => { x.classList.toggle('active', x === b); x.setAttribute('aria-checked', x === b); });
  $('#searchInput').placeholder = {bot: 'Search for a movie…', global: 'Search video files in all your chats…',
    link: 'Paste a movie page, file link or t.me link…'}[state.mode];
  $('#searchInput').focus();
}));

$('#searchForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const q = $('#searchInput').value.trim();
  if (!q) return;
  if (state.mode === 'link' || /^https?:\/\/\S+$/i.test(q)) {   // a pasted link works in any mode
    try {
      await api('/api/downloads/url', {method: 'POST', body: {url: q}});
      $('#searchInput').value = ''; toast('Added to downloads'); pollBadge(); showView('downloads');
    } catch (err) { toast(err.message, true); }
    return;
  }
  if (!state.status?.telegram.authorized) { openConnect(); return; }
  if (state.mode === 'bot') {
    const bot = state.settings?.search_bot;
    if (!bot) { toast('Set your search bot in Settings first', true); showView('settings'); return; }
    try {
      const r = await api('/api/send', {method: 'POST', body: {chat: bot, text: q}});
      await loadChats(true);
      await openChat(r.chat_id, bot);
      setTimeout(() => refreshMessages(true), 1500);
    } catch (err) { toast(err.message, true); }
  } else {
    showView('telegram'); showPane('results');
    clearInterval(state.chatTimer);
    $('#resultsTitle').textContent = `“${q}”`;
    $('#resultsSub').textContent = 'Searching your chats and channels…';
    $('#results').innerHTML = '<div class="loading"><span class="spinner"></span> Searching…</div>';
    try {
      const res = await api('/api/search?q=' + encodeURIComponent(q));
      $('#resultsSub').textContent = `${res.length} file${res.length === 1 ? '' : 's'} found`;
      $('#results').innerHTML = res.map((m) => `<div class="result">
          <div class="from"><a data-action="open-chat" data-chat="${m.chat_id}" data-name="${esc(m.chat_title)}">${esc(m.chat_title || 'Chat')}</a><span>${fmtTime(m.date)}</span></div>
          ${fileCard(m)}
          ${m.text ? `<div class="caption">${esc(m.text)}</div>` : ''}
        </div>`).join('') || '<div class="empty-state"><h2>Nothing found</h2><p>Global search only covers chats and channels you have joined. Try “Ask bot” instead.</p></div>';
    } catch (err) { $('#results').innerHTML = `<div class="loading">${esc(err.message)}</div>`; }
  }
});

// ---------- downloads ----------
let dlTimer;
async function loadDownloads() {
  clearTimeout(dlTimer);
  try {
    const rows = await api('/api/downloads');
    renderDownloads(rows); updateBadge(rows);
  } catch (e) { toast(e.message, true); }
  if (state.view === 'downloads') dlTimer = setTimeout(loadDownloads, 2000);
}

function renderDownloads(rows) {
  const box = $('#dlList');
  if (!rows.length) { box.innerHTML = '<div class="empty-state"><h2>No downloads yet</h2><p>Hit “Download to NAS” on any video in a chat, or turn on auto-download for your bot chat.</p></div>'; return; }
  // don't wipe a select the user is interacting with
  if (box.contains(document.activeElement) && document.activeElement.tagName === 'SELECT') return;
  box.innerHTML = rows.map((d) => {
    const pct = d.size ? Math.floor(100 * (d.done_bytes || 0) / d.size) : 0;
    const eta = d.speed && d.size ? Math.max(0, (d.size - d.done_bytes) / d.speed) : 0;
    const title = d.title ? `${d.title}${d.year ? ` (${d.year})` : ''}` : (d.file_name || d.url || 'Waiting for details…');
    const active = ['queued', 'downloading', 'processing'].includes(d.status);
    return `<div class="dl">
      <div>
        <div class="dl-title">${esc(title)}</div>
        <div class="dl-sub"><span class="status ${d.status}">${d.status}</span>
          ${d.language ? `<span class="lang-chip" title="${esc(d.language_source || '')}">${esc(d.language)}</span>` : (d.language_override ? `<span class="lang-chip">${esc(d.language_override)} (set)</span>` : '')}
          <span>${fmtSize(d.size)}</span><span>from ${esc(d.chat_title || 'Telegram')}</span>${d.copy_status ? `<span class="${d.copy_status.startsWith('No copy') ? 'copy-bad' : 'copy-ok'}">${esc(d.copy_status)}</span>` : ''}${d.source === 'url' ? `<span class="tag" title="${esc(d.url)}">link</span>` : ''}${d.auto ? '<span class="tag auto">auto</span>' : ''}
          ${d.title && d.file_name ? `<span class="mono" style="opacity:.7">${esc(d.file_name)}</span>` : ''}</div>
      </div>
      <div class="dl-actions">
        ${['queued', 'downloading'].includes(d.status) ? `<button class="btn ghost small danger" data-action="dl-cancel" data-id="${d.id}">Cancel</button>` : ''}
        ${['failed', 'cancelled'].includes(d.status) ? `${langSelect('retry-lang', d.language_override || '')}<button class="btn small" data-action="dl-retry" data-id="${d.id}">Retry</button>` : ''}
        ${d.status === 'done' ? langSelect('move-lang', null).replace('<select', `<select data-id="${d.id}"`) : ''}
        ${!active ? `<button class="icon-btn" title="Remove from list (keeps the file)" aria-label="Remove from list" data-action="dl-remove" data-id="${d.id}"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6 6 18"/></svg></button>` : ''}
      </div>
      ${d.status === 'downloading' ? `<div class="dl-progress"><div class="bar"><i style="width:${pct}%"></i></div><span class="mono">${pct}% · ${fmtSize(d.done_bytes)} / ${fmtSize(d.size)}${d.speed ? ` · ${fmtSize(d.speed)}/s · ${fmtDur(eta)} left` : ''}</span></div>` : ''}
      ${d.status === 'processing' ? `<div class="dl-progress"><span class="spinner"></span> Detecting language and moving to NAS…</div>` : ''}
      ${d.dest_path ? `<div class="dl-path">${esc(d.dest_path)}</div>` : ''}
      ${d.note ? `<div class="dl-note">${esc(d.note)}</div>` : ''}
      ${d.error ? `<div class="dl-err">${esc(d.error)}</div>` : ''}
    </div>`;
  }).join('');
}

function updateBadge(rows) {
  const n = rows.filter((d) => ['queued', 'downloading', 'processing'].includes(d.status)).length;
  const b = $('#dlBadge'); b.hidden = !n; b.textContent = n;
}
async function pollBadge() { try { updateBadge(await api('/api/downloads')); } catch {} }
setInterval(() => { if (state.view !== 'downloads' && !document.hidden) pollBadge(); }, 6000);

$('#clearDone').addEventListener('click', async () => { await api('/api/downloads/clear', {method: 'POST'}); loadDownloads(); });

// ---------- library ----------
async function loadLibrary() {
  $('#libRoot').textContent = state.status?.media_root || '';
  $('#libList').innerHTML = '<div class="loading"><span class="spinner"></span> Reading NAS…</div>';
  try {
    const groups = await api('/api/library');
    $('#libList').innerHTML = groups.map((g) => `<div class="lib-group">
        <h3>${esc(g.language)} <span>${g.count} item${g.count === 1 ? '' : 's'}</span></h3>
        <ul>${g.items.map((i) => `<li><div>${esc(i.name)}</div><span>${fmtSize(i.size)}</span></li>`).join('') || '<li class="muted">Empty</li>'}</ul>
      </div>`).join('') || '<div class="empty-state"><h2>Library is empty</h2><p>Downloaded movies will appear here grouped by language folder.</p></div>';
  } catch (e) { $('#libList').innerHTML = `<div class="loading">${esc(e.message)}</div>`; }
}

// ---------- settings ----------
const ORDER_INFO = {
  filename: ['Filename & caption', 'Looks for words like “Malayalam”, “Tamil”, “Hindi”, “Eng” in the file name or post text.'],
  audio: ['Audio track', 'Reads the language tag inside the video file with ffprobe after downloading.'],
  tmdb: ['TMDB original language', 'Looks the title up on The Movie Database (add a TMDB key further down this page).'],
};
let orderState = [];

function renderSettings() {
  const s = state.settings, st = state.status, f = $('#settingsForm');
  if (!s || !st) return;
  for (const k of ['search_bot', 'min_auto_mb', 'concurrency', 'fallback_language', 'path_template', 'other_folder']) f.elements[k].value = s[k] ?? '';
  renderCopyTo();
  $('#mediaRoot').textContent = st.media_root;
  const all = ['filename', 'audio', 'tmdb'];
  orderState = [...s.language_order, ...all.filter((x) => !s.language_order.includes(x))].map((k) => ({k, on: s.language_order.includes(k)}));
  renderOrder(); renderAuto(); renderAccount(); updatePreview(); loadStorage(); loadTmdb(); loadAccount();
}

// "Keep a copy in Telegram": your groups and channels, any called "downloads" first
function renderCopyTo() {
  const sel = $('#copyTo'), cur = String(state.settings?.copy_to || '');
  const chats = state.chats.filter((c) => c.kind === 'group' || c.kind === 'channel')
    .sort((a, b) => (/download/i.test(b.name) - /download/i.test(a.name)) || a.name.localeCompare(b.name));
  const opts = [['', "Don't keep a copy"], ['me', 'Saved Messages'], ...chats.map((c) => [String(c.id), c.name])];
  if (cur && !opts.some(([v]) => v === cur)) opts.push([cur, `Chat ${cur}`]);
  sel.innerHTML = opts.map(([v, n]) => `<option value="${esc(v)}" ${v === cur ? 'selected' : ''}>${esc(n)}</option>`).join('');
  sel.disabled = !state.status?.telegram.authorized && !cur;
}

// ---------- NAS storage ----------
let storageCfg = null, stType = 'smb';
const ST_FIELDS = ['server', 'share', 'folder', 'username', 'domain'];

async function loadStorage() {
  try { storageCfg = await api('/api/storage'); } catch (e) { stShow('bad', e.message); return; }
  const f = $('#storageForm');
  for (const k of ST_FIELDS) f.elements[k].value = storageCfg[k] || '';
  f.elements.password.value = '';
  f.elements.password.placeholder = storageCfg.has_password ? '•••••••• saved' : '';
  $('#pwHint').textContent = storageCfg.has_password ? 'Saved. Leave blank to keep it.' : 'Stored encrypted on this server and never shown again.';
  $('#localRoot').textContent = storageCfg.local_root;
  setStType(storageCfg.setup_needed ? 'smb' : (storageCfg.type || 'local'));
  const s = state.status;  // show how the saved location is doing right now
  if (storageCfg.setup_needed) {
    stShow('', 'Not set up yet. Until you save a location, movies are saved to a folder on the Docker VM.');
  } else if (s && s.media_kind === storageCfg.type) {
    s.media_writable ? stShow('ok', `In use: ${s.media_root}${s.media_free != null ? ` · ${fmtSize(s.media_free)} free` : ''}`)
                     : stShow('bad', s.media_error || 'Not reachable');
  } else stShow('', '');
}

function setStType(t) {
  stType = t;
  $$('#storageForm .seg-btn').forEach((b) => { b.classList.toggle('active', b.dataset.type === t); b.setAttribute('aria-checked', b.dataset.type === t); });
  $$('#storageForm [data-for]').forEach((el) => el.hidden = el.dataset.for !== t);
  $('#stTest').hidden = t !== 'smb';
}
$$('#storageForm .seg-btn').forEach((b) => b.addEventListener('click', () => { setStType(b.dataset.type); stShow('', ''); }));

function stShow(kind, text) {
  const el = $('#stResult');
  el.className = 'st-result' + (kind ? ' ' + kind : '');
  el.innerHTML = text ? (kind === 'busy' ? '<span class="spinner"></span> ' : kind === 'ok' ? '✓ ' : kind === 'bad' ? '✕ ' : '') + esc(text) : '';
}

function stBody() {
  const f = $('#storageForm').elements, body = {type: stType};
  if (stType === 'smb') { for (const k of ST_FIELDS) body[k] = f[k].value.trim(); body.password = f.password.value; }
  return body;
}

function stCheckText(r) {
  return `Connected to ${r.root}${r.free != null ? ` · ${fmtSize(r.free)} free` : ''}${r.writable ? ' · write test passed' : ''}`;
}

$('#stTest').addEventListener('click', async () => {
  const btn = $('#stTest'); btn.disabled = true; stShow('busy', 'Connecting…');
  try {
    const r = await api('/api/storage/test', {method: 'POST', body: stBody()});
    r.ok ? stShow('ok', stCheckText(r)) : stShow('bad', r.error);
  } catch (e) { stShow('bad', e.message); }
  btn.disabled = false;
});

$('#storageForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = $('#stSave'); btn.disabled = true;
  stShow('busy', stType === 'smb' ? 'Connecting and checking it can write…' : 'Saving…');
  try {
    const r = await api('/api/storage', {method: 'PUT', body: stBody()});
    storageCfg = r.storage;
    await loadStatus();
    $('#mediaRoot').textContent = state.status.media_root;
    await loadStorage();
    r.check.ok ? stShow('ok', 'Saved. ' + stCheckText(r.check)) : stShow('bad', 'Saved, but: ' + (r.check.error || 'not writable'));
    updatePreview();
    toast('New downloads will be saved to ' + state.status.media_root);
  } catch (err) { stShow('bad', err.message); }
  btn.disabled = false;
});

$('#pillNas').addEventListener('click', () => showView('settings'));

function renderOrder() {
  $('#langOrder').innerHTML = orderState.map((o, i) => `<li>
      <span class="num">${i + 1}</span>
      <input type="checkbox" data-i="${i}" ${o.on ? 'checked' : ''} aria-label="Use ${ORDER_INFO[o.k][0]}" ${o.k === 'tmdb' && !state.status.tmdb ? 'title="Add a TMDB key below to use this"' : ''}>
      <div class="txt">${ORDER_INFO[o.k][0]}${o.k === 'tmdb' && !state.status.tmdb ? ' <span class="tag">no key</span>' : ''}<small>${ORDER_INFO[o.k][1]}</small></div>
      <button type="button" class="icon-btn" data-up="${i}" aria-label="Move up" ${i === 0 ? 'disabled' : ''}><svg viewBox="0 0 24 24"><path d="M6 15l6-6 6 6"/></svg></button>
      <button type="button" class="icon-btn" data-down="${i}" aria-label="Move down" ${i === orderState.length - 1 ? 'disabled' : ''}><svg viewBox="0 0 24 24"><path d="M6 9l6 6 6-6"/></svg></button>
    </li>`).join('');
}
$('#langOrder').addEventListener('click', (e) => {
  const up = e.target.closest('[data-up]'), down = e.target.closest('[data-down]');
  const swap = (a, b) => { [orderState[a], orderState[b]] = [orderState[b], orderState[a]]; renderOrder(); };
  if (up) swap(+up.dataset.up, +up.dataset.up - 1);
  if (down) swap(+down.dataset.down, +down.dataset.down + 1);
});
$('#langOrder').addEventListener('change', (e) => { const i = e.target.dataset.i; if (i !== undefined) orderState[i].on = e.target.checked; });

function renderAuto() {
  const ids = (state.settings.auto_chats || []).map(Number);
  $('#autoList').innerHTML = ids.map((id) => {
    const c = state.chats.find((x) => x.id === id);
    return `<li><span>${esc(c?.name || 'Chat ' + id)}</span><button type="button" class="btn ghost small danger" data-unauto="${id}">Turn off</button></li>`;
  }).join('') || '<li class="muted">None yet. Open a chat (e.g. your movie bot) and switch on “Auto-download videos”.</li>';
}
$('#autoList').addEventListener('click', async (e) => {
  const b = e.target.closest('[data-unauto]'); if (!b) return;
  const ids = (state.settings.auto_chats || []).map(Number).filter((x) => x !== Number(b.dataset.unauto));
  state.settings = await api('/api/settings', {method: 'PUT', body: {auto_chats: ids}});
  state.chats.forEach((c) => c.auto = ids.includes(c.id)); renderAuto(); renderChats();
});

let editingTgKeys = false;

function renderAccount() {
  const tg = state.status.telegram, box = $('#tgAccount');
  const keyLine = tg.configured
    ? `<div class="keyline">API ID <span class="mono">${esc(tg.api_id)}</span> · ${tg.api_source === 'env' ? 'from .env' : 'saved here'}
         <button type="button" class="linkish" id="tgEditKeys">Change API keys</button></div>`
    : '';
  if (!tg.configured || editingTgKeys) {
    box.innerHTML = `
      ${tg.configured ? '' : '<p class="muted"><b>Step 1 of 2.</b> Telegram needs an API ID and hash of your own. They are free:</p>'}
      <ol class="steps">
        <li>Sign in at <a href="https://my.telegram.org" target="_blank" rel="noopener noreferrer">my.telegram.org</a> with your phone number.</li>
        <li>Open <b>API development tools</b> and create an app. Any name and short name will do.</li>
        <li>Copy <b>App api_id</b> and <b>App api_hash</b> into the boxes below.</li>
      </ol>
      <form id="tgKeysForm" class="grid2" autocomplete="off">
        <label>API ID<input name="api_id" inputmode="numeric" spellcheck="false" value="${esc(tg.api_id || '')}" placeholder="12345678"></label>
        <label>API hash<input name="api_hash" type="password" class="mono" spellcheck="false" autocomplete="off"
          placeholder="${tg.configured ? '•••••••• saved' : '32 letters and numbers'}">
          ${tg.configured ? '<small>Leave blank to keep the saved one.</small>' : ''}</label>
      </form>
      ${tg.error ? `<p class="form-error">${esc(tg.error)}</p>` : ''}
      <div class="actions">
        ${tg.api_source === 'dashboard' ? '<button type="button" class="btn ghost danger" id="tgKeysRemove">Remove keys</button>' : ''}
        ${editingTgKeys ? '<button type="button" class="btn ghost" id="tgKeysCancel">Cancel</button>' : ''}
        <button type="button" class="btn primary" id="tgKeysSave">${tg.configured ? 'Save keys' : 'Save and continue'}</button>
      </div>`;
  } else if (tg.authorized) {
    box.innerHTML = `<div class="acct">${avatar(tg.me.name, tg.me.id)}<div style="flex:1"><b>${esc(tg.me.name)}</b><div class="muted">${tg.me.username ? '@' + esc(tg.me.username) + ' · ' : ''}+${esc(tg.me.phone || '')}</div></div>
       <button type="button" class="btn ghost small danger" id="tgLogout">Disconnect</button></div>${keyLine}`;
  } else if (!tg.connected) {
    box.innerHTML = `<div class="acct"><span class="${tg.error ? 'form-error' : 'muted'}" style="flex:1">${tg.error ? esc(tg.error) : '<span class="spinner"></span> Connecting to Telegram…'}</span></div>${keyLine}`;
  } else {
    box.innerHTML = `<div class="acct"><span class="muted" style="flex:1"><b>Step 2 of 2.</b> Sign in with your phone number. Telegram sends you a code.</span>
       <button type="button" class="btn primary small" id="tgConnect">Connect Telegram</button></div>${keyLine}`;
  }
  $('#tgLogout')?.addEventListener('click', async () => {
    if (!confirm('Disconnect this Telegram account from the dashboard?')) return;
    await api('/api/tg/logout', {method: 'POST'}); await loadStatus(); renderAccount(); loadChats();
  });
  $('#tgConnect')?.addEventListener('click', openConnect);
  $('#tgEditKeys')?.addEventListener('click', () => { editingTgKeys = true; renderAccount(); $('#tgKeysForm input[name=api_id]').focus(); });
  $('#tgKeysCancel')?.addEventListener('click', () => { editingTgKeys = false; renderAccount(); });
  $('#tgKeysForm')?.addEventListener('submit', (e) => { e.preventDefault(); $('#tgKeysSave').click(); });
  $('#tgKeysSave')?.addEventListener('click', saveTgKeys);
  $('#tgKeysRemove')?.addEventListener('click', async () => {
    if (!confirm('Remove the Telegram API keys? Telegram stops working until you add them again.')) return;
    try { await api('/api/tg/api', {method: 'DELETE'}); editingTgKeys = false; await loadStatus(); renderAccount(); loadChats(); }
    catch (err) { toast(err.message, true); }
  });
}

async function saveTgKeys() {
  const f = $('#tgKeysForm').elements, btn = $('#tgKeysSave');
  btn.disabled = true;
  try {
    await api('/api/tg/api', {method: 'PUT', body: {api_id: f.api_id.value, api_hash: f.api_hash.value}});
    editingTgKeys = false;
    await loadStatus(); renderAccount();
    // wait for the reconnect, then go straight on to the phone-number step
    for (let i = 0; i < 40 && !state.status.telegram.connected && !state.status.telegram.error; i++) {
      await new Promise((r) => setTimeout(r, 1000));
      await loadStatus(); renderAccount();
    }
    const t = state.status.telegram;
    if (t.authorized) { toast('Telegram connected'); loadChats(true); }
    else if (t.connected) openConnect();
    else toast(t.error || 'Still connecting to Telegram…', !!t.error);
  } catch (err) { toast(err.message, true); }
  if (btn.isConnected) btn.disabled = false;
}

// ---------- TMDB ----------
async function loadTmdb() {
  try {
    const t = await api('/api/tmdb');
    $('#tmdbState').innerHTML = t.set ? `✓ A key is ${t.source === 'env' ? 'set in .env' : 'saved'}. Paste a new one to replace it.` : 'No key yet.';
    $('#tmdbRemove').hidden = t.source !== 'dashboard';
    $('#tmdbForm').elements.key.value = '';
  } catch (e) { $('#tmdbState').textContent = e.message; }
}
$('#tmdbForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = e.submitter; if (btn) btn.disabled = true;
  try { await api('/api/tmdb', {method: 'PUT', body: {key: e.target.elements.key.value}}); toast('TMDB key saved'); await loadStatus(); loadTmdb(); renderOrder(); }
  catch (err) { toast(err.message, true); }
  if (btn) btn.disabled = false;
});
$('#tmdbRemove').addEventListener('click', async () => {
  try { await api('/api/tmdb', {method: 'DELETE'}); toast('TMDB key removed'); await loadStatus(); loadTmdb(); renderOrder(); }
  catch (err) { toast(err.message, true); }
});

// ---------- dashboard login ----------
async function loadAccount() {
  try {
    const a = await api('/api/account'), f = $('#accountForm').elements;
    f.username.value = a.username || '';
    for (const k of ['current_password', 'new_password', 'confirm']) f[k].value = '';
    $('#accountNote').textContent = a.source === 'env'
      ? 'Your login comes from ADMIN_USER / ADMIN_PASSWORD in .env. Saving here moves it into the dashboard, and the .env values stop working.'
      : 'Changing these signs out every other browser.';
  } catch (e) { $('#accountMsg').textContent = e.message; }
}
$('#accountForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.target.elements, msg = $('#accountMsg');
  if (f.new_password.value !== f.confirm.value) { msg.textContent = "The new passwords don't match"; return; }
  msg.textContent = '';
  try {
    await api('/api/account', {method: 'PUT', body: {current_password: f.current_password.value, username: f.username.value,
      new_password: f.new_password.value || null}});
    await loadAccount();
    msg.textContent = 'Saved';
    toast('Login updated. Other browsers have been signed out');
  } catch (err) { msg.textContent = err.message; }
});

let previewTimer;
async function updatePreview() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(async () => {
    try {
      const r = await api('/api/preview-path', {method: 'POST', body: {file_name: $('#previewName').value, path_template: $('#settingsForm').elements.path_template.value}});
      $('#previewOut').textContent = '→ ' + r.path;
    } catch (e) { $('#previewOut').textContent = e.message; }
  }, 250);
}
$('#previewName').addEventListener('input', updatePreview);
$('#settingsForm').elements.path_template.addEventListener('input', updatePreview);

$('#settingsForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.target.elements;
  try {
    state.settings = await api('/api/settings', {method: 'PUT', body: {
      search_bot: f.search_bot.value, min_auto_mb: Number(f.min_auto_mb.value || 0), concurrency: Number(f.concurrency.value || 1),
      fallback_language: f.fallback_language.value || 'Unsorted', path_template: f.path_template.value, other_folder: f.other_folder.value || '_Other files',
      language_order: orderState.filter((o) => o.on).map((o) => o.k), copy_to: f.copy_to.value,
    }});
    $('#saveMsg').textContent = 'Saved'; setTimeout(() => $('#saveMsg').textContent = '', 2000);
  } catch (err) { toast(err.message, true); }
});

// ---------- telegram connect ----------
let connectStep = 'phone';
function setStep(step) {
  connectStep = step;
  $$('#connectForm [data-step]').forEach((d) => d.hidden = d.dataset.step !== step);
  $('#connectNext').textContent = step === 'phone' ? 'Send code' : 'Sign in';
  $('#connectHint').textContent = step === 'code' ? 'Telegram sent a code to your Telegram app (or SMS).'
    : step === 'password' ? 'Your account has two-step verification. Enter that password.'
    : 'Sign in with your Telegram account so the dashboard can search chats and download files.';
  $(`#connectForm [data-step="${step}"] input`)?.focus();
}
function openConnect() {
  if (!state.status?.telegram.configured) { showView('settings'); toast('Enter your Telegram API ID and hash first'); setTimeout(() => $('#tgKeysForm input[name=api_id]')?.focus(), 100); return; }
  $('#connectErr').textContent = ''; setStep('phone'); $('#connectDlg').showModal();
}
$('#pillTg').addEventListener('click', () => { if (!state.status?.telegram.authorized) openConnect(); });
$('#pillTg').style.cursor = 'pointer';
$('#connectCancel').addEventListener('click', () => $('#connectDlg').close());
$('#connectForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.target.elements, err = $('#connectErr'), btn = $('#connectNext');
  err.textContent = ''; btn.disabled = true;
  try {
    if (connectStep === 'phone') { await api('/api/tg/send-code', {method: 'POST', body: {phone: f.phone.value}}); setStep('code'); }
    else {
      const r = await api('/api/tg/sign-in', {method: 'POST', body: connectStep === 'code' ? {code: f.code.value} : {password: f.password.value}});
      if (r.need_password) setStep('password');
      else { $('#connectDlg').close(); f.password.value = ''; await loadStatus(); await loadChats(true); toast('Telegram connected'); if (state.view === 'settings') renderSettings(); }
    }
  } catch (ex) { err.textContent = ex.message; }
  btn.disabled = false;
});

$('#logoutBtn').addEventListener('click', async () => { await api('/api/logout', {method: 'POST'}); location.href = '/login'; });

// ---------- boot ----------
(async function boot() {
  try {
    await loadStatus();
    state.settings = await api('/api/settings');
    await loadChats();
    pollBadge();
    const t = state.status.telegram;
    if (t.configured && t.connected && !t.authorized) openConnect();
  } catch (e) { toast(e.message, true); }
  // keep the status pills fresh; load chats once Telegram finishes connecting
  setInterval(async () => {
    if (document.hidden) return;
    const was = state.status?.telegram.authorized;
    try { await loadStatus(); } catch { return; }
    if (!was && state.status.telegram.authorized) loadChats(true);
    // keep the Telegram card current while Settings is open (unless the keys form is being typed in)
    if (state.view === 'settings' && !editingTgKeys && !$('#tgAccount').contains(document.activeElement)) renderAccount();
  }, 15000);
})();
