const tg = window.Telegram && window.Telegram.WebApp;
if (tg) {
  try {
    tg.ready();
    tg.expand();
    if (tg.setHeaderColor) tg.setHeaderColor('#f5efe2');
    if (tg.setBackgroundColor) tg.setBackgroundColor('#f5efe2');
  } catch (_) {}
}

let STATE = null;
let CURRENT_TAB = 'overview';
let KEY_SITE_FILTER = 'ALL';
let KEY_STATUS_FILTER = 'ALL';
let KEY_SEARCH = '';
let AUTO_REFRESH = true;

function haptic(kind = 'light') {
  try {
    if (tg && tg.HapticFeedback) {
      if (kind === 'success' || kind === 'error' || kind === 'warning') {
        tg.HapticFeedback.notificationOccurred(kind);
      } else {
        tg.HapticFeedback.impactOccurred(kind);
      }
    }
  } catch (_) {}
}

function toast(msg, kind = 'info') {
  if (kind === 'error') haptic('error');
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove('show'), 2500);
}

function fmt(n) {
  n = Number(n || 0);
  if (n >= 1e6) return (n / 1e6).toFixed(1).replace(/\.0$/, '') + 'm';
  if (n >= 1e3) return (n / 1e3).toFixed(1).replace(/\.0$/, '') + 'k';
  return String(n);
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

async function api(path, body = null) {
  const headers = { 'Content-Type': 'application/json' };
  if (tg && tg.initData) headers['X-Telegram-Init-Data'] = tg.initData;
  const res = await fetch(path, {
    method: body ? 'POST' : 'GET',
    headers,
    body: body ? JSON.stringify(body) : null,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.detail || data.error || ('HTTP ' + res.status));
    err.status = res.status;
    throw err;
  }
  return data;
}

function switchTab(name, btn) {
  CURRENT_TAB = name;
  haptic('light');
  document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  ['overview', 'sites', 'keys', 'settings'].forEach(t => {
    const el = document.getElementById('tab-' + t);
    el.classList.toggle('hidden', t !== name);
  });
}

function copyText(txt, btn = null) {
  haptic('light');
  const done = () => {
    toast('Copied to clipboard');
    if (btn) {
      const old = btn.textContent;
      btn.textContent = '✓ Copied';
      setTimeout(() => { btn.textContent = old; }, 1300);
    }
  };
  if (navigator.clipboard) {
    navigator.clipboard.writeText(txt).then(done).catch(() => toast(txt));
  } else {
    toast(txt);
  }
}

function pctBar(used, limit) {
  if (!limit || limit <= 0) return '';
  const pct = Math.min(100, Math.round((used / limit) * 100));
  const cls = pct >= 95 ? 'bad' : (pct >= 75 ? 'warn' : '');
  return `<div class="bar-wrap"><div class="bar-fill ${cls}" style="width:${pct}%"></div></div>`;
}

function fmtCountdown(nextTs) {
  if (!nextTs) return '';
  const left = Math.max(0, Math.floor(nextTs - Date.now() / 1000));
  const d = Math.floor(left / 86400);
  const h = Math.floor((left % 86400) / 3600);
  const m = Math.floor((left % 3600) / 60);
  return d > 0 ? `${d}d ${h}h${String(m).padStart(2, '0')}m` : `${h}h${String(m).padStart(2, '0')}m`;
}

function resetBadgeText(s) {
  if (!s.reset_mode) return '';
  const map = { day: 'Daily 00:00 UTC', week: 'Weekly Mon 00:00 UTC', month: 'Monthly 1st 00:00 UTC', hours: `Every ${s.reset_hours}h` };
  const cd = s.next_reset_ts ? fmtCountdown(s.next_reset_ts) : '';
  return `${map[s.reset_mode] || s.reset_mode}${cd ? ' · ' + cd : ''}`;
}

function showLockedState(reason) {
  document.getElementById('skelWrap').classList.add('hidden');
  document.querySelectorAll('.tab-panel').forEach(el => el.classList.add('hidden'));
  const nav = document.querySelector('.bottom-nav');
  if (nav) nav.classList.add('hidden');
  const pill = document.getElementById('storePill');
  if (pill) {
    pill.innerHTML = '<span class="dot bad"></span> locked';
    pill.className = 'pill bad';
  }
  const errEl = document.getElementById('authErr');
  errEl.classList.remove('hidden');
  errEl.innerHTML = `<strong>🔒 Locked — Open inside Telegram Mini App only</strong><div class="muted" style="margin-top:6px;">${esc(reason)}</div>`;
}

async function loadState(manual = false) {
  if (!tg || !tg.initData) {
    showLockedState('Open this dashboard from your Telegram bot (only authorized TELEGRAM_ADMIN_IDS accounts can access it).');
    return;
  }
  const ico = document.getElementById('refreshIco');
  if (ico && manual) ico.classList.add('spin');
  try {
    STATE = await api('/webapp/api/state');
    document.getElementById('authErr').classList.add('hidden');
    document.getElementById('skelWrap').classList.add('hidden');
    const nav = document.querySelector('.bottom-nav');
    if (nav) nav.classList.remove('hidden');
    ['overview', 'sites', 'keys', 'settings'].forEach(t => {
      document.getElementById('tab-' + t).classList.toggle('hidden', t !== CURRENT_TAB);
    });
    renderAll();
    if (manual) {
      haptic('success');
      toast('Synced');
    }
  } catch (e) {
    document.getElementById('skelWrap').classList.add('hidden');
    if (e && (e.status === 401 || e.status === 403)) {
      showLockedState(e.message);
    } else if (!STATE) {
      const errEl = document.getElementById('authErr');
      errEl.classList.remove('hidden');
      errEl.innerHTML = `<strong>Connection Issue</strong><div class="muted" style="margin-top:6px;">${esc(e.message)}</div>`;
    } else {
      toast(e.message, 'error');
    }
    if (manual) toast(e.message, 'error');
  } finally {
    if (ico) ico.classList.remove('spin');
  }
}

function renderAll() {
  if (!STATE) return;
  const h = STATE.health;
  const pill = document.getElementById('storePill');
  if (pill) {
    pill.innerHTML = `<span id="statusDot" class="dot ${h.store_ok ? '' : 'bad'}"></span> ${esc(h.store_ok ? h.store.split(':')[0] : 'store err')}`;
    pill.className = 'pill ' + (h.store_ok ? 'ok' : 'bad');
  }

  document.getElementById('ovKeys').textContent = `${h.keys_available}/${h.keys_total}`;
  document.getElementById('ovKeysSub').textContent = `${STATE.sites.length} site${STATE.sites.length === 1 ? '' : 's'} active`;
  document.getElementById('ovTokens').textContent = fmt(h.tokens_used_total);
  document.getElementById('ovTokensSub').textContent = h.tokens_capacity_total ? `of ${fmt(h.tokens_capacity_total)} cap` : 'unlimited cap';
  const totalReqs = STATE.keys.reduce((a, k) => a + (k.req_used || 0), 0);
  document.getElementById('ovReqs').textContent = fmt(totalReqs);
  document.getElementById('ovReqsSub').textContent = `port :${h.port || '-'}`;
  document.getElementById('ovEps').textContent = h.openai_endpoints_count;
  document.getElementById('ovEpsSub').textContent = h.openai_endpoints_synced_at ? 'auto-synced' : 'built-in catalog';

  renderOverviewSites();
  renderSites();
  renderKeyFilters();
  renderKeys();
  renderSettings();
}

function renderOverviewSites() {
  const html = STATE.sites.map(s => {
    const sk = STATE.keys.filter(k => k.site === s.id);
    const av = sk.filter(k => k.available).length;
    const ep = STATE.domain_url ? `${STATE.domain_url}/v${s.id.slice(1)}` : `/v${s.id.slice(1)}`;
    const rb = resetBadgeText(s);
    const cls = sk.length === 0 ? '' : (av === sk.length ? 'ok' : (av > 0 ? 'warn' : 'bad'));
    return `<div class="card interactive" onclick="jumpToSiteKeys('${esc(s.id)}')">
      <div class="row-nowrap">
        <div><strong>${esc(s.id)}</strong> ${s.title ? `<span class="pill">${esc(s.title)}</span>` : ''}</div>
        <span class="pill ${cls}">${av}/${sk.length} ready</span>
      </div>
      <div class="row" style="margin-top:8px;">
        <span class="mono">${esc(ep)}</span>
        <button class="btn sm" onclick="event.stopPropagation();copyText('${esc(ep)}', this)">Copy</button>
      </div>
      ${rb ? `<div class="muted" style="margin-top:6px;">🔁 ${esc(rb)}</div>` : ''}
    </div>`;
  }).join('');
  document.getElementById('ovSitesSummary').innerHTML = html;
}

function jumpToSiteKeys(sid) {
  KEY_SITE_FILTER = sid;
  const keysNav = document.querySelectorAll('.nav-btn')[2];
  switchTab('keys', keysNav);
  renderKeyFilters();
  renderKeys();
}

function renderSites() {
  const html = STATE.sites.map(s => {
    const sk = STATE.keys.filter(k => k.site === s.id);
    const av = sk.filter(k => k.available).length;
    const ep = STATE.domain_url ? `${STATE.domain_url}/v${s.id.slice(1)}` : `/v${s.id.slice(1)}`;
    const rb = resetBadgeText(s);
    const cls = sk.length === 0 ? '' : (av === sk.length ? 'ok' : (av > 0 ? 'warn' : 'bad'));
    return `<div class="card">
      <div class="row-nowrap">
        <div><strong>${esc(s.id)}</strong> ${s.title ? `<span class="pill">${esc(s.title)}</span>` : ''}</div>
        <span class="pill ${cls}">${av}/${sk.length} keys</span>
      </div>
      <div class="row" style="margin-top:8px;">
        <span class="muted">Proxy:</span>
        <span class="mono" style="flex:1;">${esc(ep)}</span>
        <button class="btn sm" onclick="copyText('${esc(ep)}', this)">Copy</button>
      </div>
      <div class="muted" style="margin-top:5px;">Upstream: <span class="mono">${esc(s.url)}</span></div>
      <div class="muted" style="margin-top:7px;">
        tok=${s.token_budget > 0 ? fmt(s.token_budget) : '∞'} ·
        req=${s.req_budget > 0 ? s.req_budget : '∞'} ·
        rpm=${s.req_per_min > 0 ? s.req_per_min + '/m' : '∞'} ·
        t/o=${s.timeout > 0 ? s.timeout + 's' : 'default'}
      </div>
      ${rb ? `<div class="muted" style="margin-top:4px;">🔁 ${esc(rb)}</div>` : ''}
      <div class="row" style="margin-top:10px;">
        <button class="btn sm primary" onclick="openEditSite('${esc(s.id)}')">Edit</button>
        <button class="btn sm" onclick="openSiteModels('${esc(s.id)}')">🧠 Models</button>
        <button class="btn sm" onclick="resetUsage('${esc(s.id)}')">Reset</button>
        ${STATE.sites.length > 1 && sk.length === 0 ? `<button class="btn sm danger" onclick="deleteSite('${esc(s.id)}')">Delete</button>` : ''}
      </div>
    </div>`;
  }).join('');
  document.getElementById('sitesList').innerHTML = html || '<div class="card muted">No sites configured.</div>';
}

function renderKeyFilters() {
  const siteChips = ['ALL', ...STATE.sites.map(s => s.id)].map(sid =>
    `<button class="chip ${KEY_SITE_FILTER === sid ? 'active' : ''}" onclick="setKeySiteFilter('${esc(sid)}')">${sid === 'ALL' ? 'All Sites' : esc(sid)}</button>`
  ).join('');
  document.getElementById('keySiteChips').innerHTML = siteChips;

  const statuses = [
    ['ALL', 'All'], ['READY', 'Ready'], ['PAUSED', 'Paused'], ['DISABLED', 'Disabled']
  ].map(([val, lbl]) =>
    `<button class="chip ${KEY_STATUS_FILTER === val ? 'active' : ''}" onclick="setKeyStatusFilter('${val}')">${lbl}</button>`
  ).join('');
  document.getElementById('keyStatusChips').innerHTML = statuses;
}

function setKeySiteFilter(sid) {
  haptic('light');
  KEY_SITE_FILTER = sid;
  renderKeyFilters();
  renderKeys();
}

function setKeyStatusFilter(st) {
  haptic('light');
  KEY_STATUS_FILTER = st;
  renderKeyFilters();
  renderKeys();
}

function onKeySearch(val) {
  KEY_SEARCH = (val || '').trim().toLowerCase();
  renderKeys();
}

function renderKeys() {
  const list = STATE.keys.filter(k => {
    if (KEY_SITE_FILTER !== 'ALL' && k.site !== KEY_SITE_FILTER) return false;
    if (KEY_STATUS_FILTER === 'READY' && (!k.available || k.disabled)) return false;
    if (KEY_STATUS_FILTER === 'PAUSED' && (k.available || k.disabled)) return false;
    if (KEY_STATUS_FILTER === 'DISABLED' && !k.disabled) return false;
    if (KEY_SEARCH && !(`${k.key} ${k.site} ${k.status_reason} #${k.index}`.toLowerCase().includes(KEY_SEARCH))) return false;
    return true;
  });

  const html = list.map(k => {
    const pillCls = k.disabled ? 'bad' : (k.available ? 'ok' : 'warn');
    const pillTxt = k.disabled ? 'disabled' : (k.available ? 'ready' : 'paused');
    return `<div class="card">
      <div class="row-nowrap">
        <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
          <strong>#${k.index}</strong>
          <span class="mono">${esc(k.key)}</span>
          <span class="pill">${esc(k.site)}</span>
          <span class="pill ${pillCls}">${pillTxt}</span>
        </div>
        <label class="switch" title="Enable/Disable">
          <input type="checkbox" ${k.disabled ? '' : 'checked'} onchange="toggleKey(${k.index}, this.checked)" />
          <span class="slider"></span>
        </label>
      </div>
      <div class="muted" style="margin-top:8px;">
        Tokens: <strong>${fmt(k.tokens_used)}</strong>${k.limit > 0 ? ' / ' + fmt(k.limit) : ''} ·
        Reqs: <strong>${k.req_used}</strong>${k.eff_req_limit > 0 ? ' / ' + k.eff_req_limit : ''} ·
        RPM: <strong>${k.rpm_used}</strong>${k.eff_rpm_limit > 0 ? ' / ' + k.eff_rpm_limit + '/m' : ''}
      </div>
      ${pctBar(k.tokens_used, k.limit)}
      <div class="row" style="margin-top:6px;">
        <span class="muted">ok=${k.success} fail=${k.fails} · ${esc(k.status_reason)}</span>
        <div style="display:flex;gap:6px;">
          <button class="btn sm primary" onclick="openEditKey(${k.index})">Limits</button>
          <button class="btn sm danger" onclick="deleteKey(${k.index})">Delete</button>
        </div>
      </div>
    </div>`;
  }).join('');
  document.getElementById('keysList').innerHTML = html || '<div class="card muted">No keys match this filter.</div>';
}

function renderSettings() {
  const h = STATE.health;
  document.getElementById('setDomain').textContent = STATE.domain_url || '(not set in .env)';
  document.getElementById('setPort').textContent = h.port || 8000;
  const cf = h.cloudflared || {};
  document.getElementById('setTunnel').textContent = cf.enabled
    ? `${cf.state}${cf.pid ? ' (pid ' + cf.pid + ')' : ''}${cf.error ? ' — ' + cf.error : ''}`
    : 'disabled (set CLOUDFLARED_TUNNEL_TOKEN in .env)';
  document.getElementById('setStore').textContent = h.store || 'file';
  document.getElementById('setEndpoints').textContent = `${h.openai_endpoints_count} endpoints`;
}

async function scanFreePorts() {
  const box = document.getElementById('freePortsBox');
  box.innerHTML = '<span class="muted">Scanning free ports…</span>';
  try {
    const start = parseInt(document.getElementById('portInput').value || '8000', 10) || 8000;
    const res = await api(`/webapp/api/port/check?start=${start}`);
    box.innerHTML = res.free_ports.map(p =>
      `<button class="chip" onclick="document.getElementById('portInput').value=${p}">${p} (free)</button>`
    ).join('') || '<span class="muted">None found in range</span>';
  } catch (e) {
    box.innerHTML = `<span class="muted">${esc(e.message)}</span>`;
  }
}

async function savePort() {
  const raw = document.getElementById('portInput').value.trim();
  if (!raw) return toast('Enter a port or "auto"', 'error');
  try {
    const r = await api('/webapp/api/port/set', { port: raw });
    haptic('success');
    toast(`Saved PORT=${r.port} (${r.note})`);
    await loadState();
  } catch (e) {
    toast(e.message, 'error');
  }
}

async function openSiteModels(sid) {
  openModal(`<h3>🧠 ${esc(sid)} Models</h3><div class="skel"></div><div class="row"><button class="btn" onclick="closeModal()">Close</button></div>`);
  try {
    const res = await api(`/webapp/api/sites/models?sid=${encodeURIComponent(sid)}`);
    if (!res.ok) throw new Error(res.error || 'Failed to load models');
    const items = res.models.map(m =>
      `<div class="model-item"><span class="mono">${esc(m)}</span><button class="btn sm" onclick="copyText('${esc(m)}', this)">Copy</button></div>`
    ).join('');
    openModal(`
      <h3>🧠 ${esc(sid)} Models (${res.models.length})</h3>
      <div class="model-list">${items || '<div class="muted">No models returned</div>'}</div>
      <div class="row"><button class="btn" onclick="closeModal()">Close</button></div>
    `);
  } catch (e) {
    openModal(`<h3>🧠 ${esc(sid)} Models</h3><div class="card muted">${esc(e.message)}</div><div class="row"><button class="btn" onclick="closeModal()">Close</button></div>`);
  }
}

function openModal(html) {
  document.getElementById('modalBody').innerHTML = html;
  document.getElementById('modalBg').classList.add('open');
}

function closeModal() {
  document.getElementById('modalBg').classList.remove('open');
}

function openAddKey() {
  const opts = STATE.sites.map(s => `<option value="${esc(s.id)}">${esc(s.id)}${s.title ? ' - ' + esc(s.title) : ''}</option>`).join('');
  openModal(`
    <h3>Add API Keys</h3>
    <div class="form-row"><label>Website Slot</label><select id="akSite">${opts}</select></div>
    <div class="form-row"><label>API Key(s) — comma, space, or newline separated</label>
      <textarea id="akVal" rows="3" placeholder="sk-key1, sk-key2, ..."></textarea>
    </div>
    <div class="row"><button class="btn" onclick="closeModal()">Cancel</button><button class="btn primary" onclick="submitAddKey()">Save Key(s)</button></div>
  `);
}

async function submitAddKey() {
  try {
    const r = await api('/webapp/api/keys/add', { site: document.getElementById('akSite').value, key: document.getElementById('akVal').value.trim() });
    haptic('success'); closeModal();
    toast(`Added ${r.added || 1} key(s)` + (r.duplicates ? ` (${r.duplicates} skipped)` : ''));
    await loadState();
  } catch (e) { toast(e.message, 'error'); }
}

function openAddSite() {
  openModal(`
    <h3>Add Upstream Website</h3>
    <div class="form-row"><label>Base URL (https://...)</label><input id="asUrl" placeholder="https://api.openai.com/v1" /></div>
    <div class="form-row"><label>Title (optional)</label><input id="asTitle" placeholder="OpenAI" /></div>
    <div class="row"><button class="btn" onclick="closeModal()">Cancel</button><button class="btn primary" onclick="submitAddSite()">Add Site</button></div>
  `);
}

async function submitAddSite() {
  try {
    await api('/webapp/api/sites/add', { url: document.getElementById('asUrl').value.trim(), title: document.getElementById('asTitle').value.trim() });
    haptic('success'); closeModal(); toast('Site added'); await loadState();
  } catch (e) { toast(e.message, 'error'); }
}

function openEditSite(sid) {
  const s = STATE.sites.find(x => x.id === sid);
  if (!s) return;
  openModal(`
    <h3>Edit ${esc(sid)}</h3>
    <div class="form-row"><label>Upstream URL</label><input id="esUrl" value="${esc(s.url)}" /></div>
    <div class="form-row"><label>Title</label><input id="esTitle" value="${esc(s.title)}" /></div>
    <div class="grid2">
      <div class="form-row"><label>Token Budget/Key (0=∞)</label><input id="esTok" type="number" value="${s.token_budget > 0 ? s.token_budget : 0}" /></div>
      <div class="form-row"><label>Req Budget/Key (0=∞)</label><input id="esReq" type="number" value="${s.req_budget > 0 ? s.req_budget : 0}" /></div>
      <div class="form-row"><label>Req/Min/Key (0=∞)</label><input id="esRpm" type="number" value="${s.req_per_min > 0 ? s.req_per_min : 0}" /></div>
      <div class="form-row"><label>Timeout sec (0=default)</label><input id="esTo" type="number" value="${s.timeout || 0}" /></div>
    </div>
    <div class="form-row"><label>Auto-Reset Schedule (UTC)</label>
      <select id="esReset">
        <option value="off" ${!s.reset_mode ? 'selected' : ''}>Off</option>
        <option value="day" ${s.reset_mode === 'day' ? 'selected' : ''}>Daily (00:00 UTC)</option>
        <option value="week" ${s.reset_mode === 'week' ? 'selected' : ''}>Weekly (Mon 00:00 UTC)</option>
        <option value="month" ${s.reset_mode === 'month' ? 'selected' : ''}>Monthly (1st 00:00 UTC)</option>
      </select>
    </div>
    <div class="row"><button class="btn" onclick="closeModal()">Cancel</button><button class="btn primary" onclick="submitEditSite('${esc(sid)}')">Save</button></div>
  `);
}

async function submitEditSite(sid) {
  try {
    const tok = parseInt(document.getElementById('esTok').value || '0', 10);
    const req = parseInt(document.getElementById('esReq').value || '0', 10);
    const rpm = parseInt(document.getElementById('esRpm').value || '0', 10);
    await api('/webapp/api/sites/update', {
      sid,
      url: document.getElementById('esUrl').value.trim(),
      title: document.getElementById('esTitle').value.trim(),
      token_budget: tok <= 0 ? -1 : tok,
      req_budget: req <= 0 ? -1 : req,
      req_per_min: rpm <= 0 ? -1 : rpm,
      timeout: parseInt(document.getElementById('esTo').value || '0', 10),
      reset_spec: document.getElementById('esReset').value,
    });
    haptic('success'); closeModal(); toast('Saved ' + sid); await loadState();
  } catch (e) { toast(e.message, 'error'); }
}

function openEditKey(index) {
  const k = STATE.keys.find(x => x.index === index);
  if (!k) return;
  openModal(`
    <h3>Key #${index} Limits</h3>
    <div class="muted" style="margin-bottom:10px;"><span class="mono">${esc(k.key)}</span></div>
    <div class="form-row"><label>Token Limit (0 = inherit, -1 = unlimited)</label>
      <input id="ekTok" type="number" value="${k.custom_limit || 0}" />
      <div class="chips" style="margin-top:6px;">
        <button class="chip" onclick="document.getElementById('ekTok').value=-1">∞</button>
        <button class="chip" onclick="document.getElementById('ekTok').value=100000">100k</button>
        <button class="chip" onclick="document.getElementById('ekTok').value=500000">500k</button>
        <button class="chip" onclick="document.getElementById('ekTok').value=1000000">1M</button>
      </div>
    </div>
    <div class="form-row"><label>Request Limit (0 = inherit, -1 = unlimited)</label><input id="ekReq" type="number" value="${k.req_limit || 0}" /></div>
    <div class="form-row"><label>Req/Min Limit (0 = inherit, -1 = unlimited)</label>
      <input id="ekRpm" type="number" value="${k.rpm_limit || 0}" />
      <div class="chips" style="margin-top:6px;">
        <button class="chip" onclick="document.getElementById('ekRpm').value=-1">∞</button>
        <button class="chip" onclick="document.getElementById('ekRpm').value=5">5/m</button>
        <button class="chip" onclick="document.getElementById('ekRpm').value=15">15/m</button>
        <button class="chip" onclick="document.getElementById('ekRpm').value=30">30/m</button>
      </div>
    </div>
    <div class="row"><button class="btn" onclick="closeModal()">Cancel</button><button class="btn primary" onclick="submitEditKey(${index})">Save Limits</button></div>
  `);
}

async function submitEditKey(index) {
  try {
    await api('/webapp/api/keys/limits', {
      index: String(index),
      token_limit: parseInt(document.getElementById('ekTok').value || '0', 10),
      req_limit: parseInt(document.getElementById('ekReq').value || '0', 10),
      rpm_limit: parseInt(document.getElementById('ekRpm').value || '0', 10),
    });
    haptic('success'); closeModal(); toast('Limits updated'); await loadState();
  } catch (e) { toast(e.message, 'error'); }
}

async function toggleKey(index, enabled) {
  try {
    await api('/webapp/api/keys/toggle', { index: String(index), enabled });
    haptic('success'); toast(enabled ? 'Enabled' : 'Disabled'); await loadState();
  } catch (e) { toast(e.message, 'error'); await loadState(); }
}

async function deleteKey(index) {
  if (!confirm('Delete key #' + index + '?')) return;
  try { await api('/webapp/api/keys/delete', { index: String(index) }); haptic('success'); toast('Deleted'); await loadState(); }
  catch (e) { toast(e.message, 'error'); }
}

async function deleteSite(sid) {
  if (!confirm('Delete site ' + sid + '?')) return;
  try { await api('/webapp/api/sites/delete', { sid }); haptic('success'); toast('Site deleted'); await loadState(); }
  catch (e) { toast(e.message, 'error'); }
}

async function resetUsage(site_id) {
  if (!confirm('Reset usage counters' + (site_id ? ' for ' + site_id : ' across ALL sites') + '?')) return;
  try { await api('/webapp/api/reset', { site_id }); haptic('success'); toast('Counters reset'); await loadState(); }
  catch (e) { toast(e.message, 'error'); }
}

async function syncEndpoints() {
  try {
    const r = await api('/webapp/api/endpoints/sync', {});
    haptic('success'); toast('Synced ' + r.count + ' endpoints'); await loadState();
  } catch (e) { toast(e.message, 'error'); }
}

document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

loadState();
setInterval(() => { if (AUTO_REFRESH && !document.hidden && tg && tg.initData) loadState(false); }, 15000);
setInterval(() => { if (STATE) { renderOverviewSites(); renderSites(); } }, 30000);
