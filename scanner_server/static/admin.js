/* Admin dashboard: visitor stats, per-visitor history, bot log, and tools — all behind the admin token. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  let token = '';
  try { token = localStorage.getItem('scanner_admin_token') || ''; } catch (e) { /* storage blocked */ }

  async function api(path, opts) {
    const r = await fetch(path, { ...opts, headers: { 'X-Admin-Token': token, ...((opts || {}).headers || {}) } });
    if (r.status === 403) { throw new Error('forbidden'); }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.json();
  }

  // ---- formatting ----
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const fmt = (n) => (n == null ? '–' : Number(n).toLocaleString());
  function dur(s) {
    s = Math.round(s || 0);
    if (s < 60) return s + 's';
    if (s < 3600) return Math.floor(s / 60) + 'm ' + String(s % 60).padStart(2, '0') + 's';
    return Math.floor(s / 3600) + 'h ' + String(Math.floor((s % 3600) / 60)).padStart(2, '0') + 'm';
  }
  function when(ts) {
    if (!ts) return '–';
    const d = new Date(ts * 1000);
    const now = Date.now() / 1000;
    const diff = now - ts;
    if (diff < 90) return 'just now';
    if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
    if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
    return d.toLocaleDateString([], { month: 'short', day: 'numeric' }) + ' ' +
           d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }
  const shortId = (h) => '#' + String(h || '').slice(0, 6);
  const uaShort = (ua) => {
    if (!ua) return 'unknown';
    const m = ua.match(/(Chrome|Firefox|Safari|Edg|Edge|OPR|Opera)\/[\d.]+/);
    const os = ua.match(/\((?:[^)]*?)(Windows[^;)]*|Mac OS X[^;)]*|Android[^;)]*|iPhone[^;)]*|iPad[^;)]*|Linux[^;)]*)/);
    const b = m ? m[0].split('/')[0].replace('Edg', 'Edge') : 'browser';
    return b + (os ? ' · ' + os[1].replace('Mac OS X', 'macOS') : '');
  };

  // ---- auth ----
  function showLogin(msg) { $('login').style.display = ''; $('app').style.display = 'none';
    $('signout').style.display = 'none'; $('loginErr').textContent = msg || ''; }
  function showApp() { $('login').style.display = 'none'; $('app').style.display = '';
    $('signout').style.display = ''; }

  async function enter() {
    try { await api('/api/admin/check'); } catch (e) { showLogin('Invalid token.'); return; }
    loadReports();          // so the Reports tab shows how many are waiting
    showApp();
    loadAll();
  }
  $('signin').addEventListener('click', () => {
    token = $('tok').value.trim();
    try { localStorage.setItem('scanner_admin_token', token); } catch (e) { /* */ }
    enter();
  });
  $('tok').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('signin').click(); });
  $('signout').addEventListener('click', (e) => {
    e.preventDefault();
    try { localStorage.removeItem('scanner_admin_token'); } catch (ex) { /* */ }
    token = ''; showLogin('');
  });

  // ---- tabs ----
  document.querySelectorAll('.ad-tabs button').forEach((b) => b.addEventListener('click', () => {
    document.querySelectorAll('.ad-tabs button').forEach((x) => x.classList.toggle('active', x === b));
    document.querySelectorAll('.section').forEach((s) => s.classList.toggle('active', s.id === 'tab-' + b.dataset.tab));
    const t = b.dataset.tab;
    if (t === 'map') loadMap(); else if (t === 'visitors') loadVisitors();
    else if (t === 'bots') loadBots(); else if (t === 'notes') loadNotes();
    else if (t === 'ai') loadAi();
    else if (t === 'reports') loadReports();
    else if (t === 'facebook') loadFacebook();
  }));

  // ---- loaders ----
  async function loadAll() { loadOverview(); loadVisitors(); loadMap(); loadBots(); loadStatus(); loadOwner(); }

  async function loadOverview() {
    let d;
    try { d = await api('/api/admin/visitors?days=14'); } catch (e) { return; }
    const b = d.bots || {};
    const cards = [
      { cls: 'live', big: fmt(d.online_now), lbl: 'online now' },
      { big: fmt(d.today_hits), lbl: 'views today', sub: fmt(d.today_visitors) + ' visitors' },
      { big: fmt(d.total_hits), lbl: 'views all-time', sub: fmt(d.unique_total) + ' unique' },
      { big: fmt(d.window_hits), lbl: 'views (14 days)', sub: fmt(d.window_visitors) + ' visitors' },
      { cls: 'bot', big: fmt(b.today_blocked), lbl: 'bots blocked today', sub: fmt(b.today_seen) + ' seen' },
      { cls: 'bot', big: fmt(b.total_blocked), lbl: 'bots blocked all-time', sub: fmt(b.total_seen) + ' seen' },
    ];
    $('cards').innerHTML = cards.map((c) =>
      `<div class="card ${c.cls || ''}"><div class="big">${c.big}</div><div class="lbl">${c.lbl}</div>` +
      `${c.sub ? `<div class="sub">${c.sub}</div>` : ''}</div>`).join('');
  }

  async function loadVisitors() {
    let d;
    try { d = await api('/api/admin/visitor-list?limit=500'); } catch (e) { return; }
    const rows = d.visitors || [];
    $('visCount').textContent = '· ' + rows.length + ' total';
    const tb = $('visTable').querySelector('tbody');
    tb.innerHTML = rows.map((v) =>
      `<tr class="clk" data-id="${esc(v.id)}">
        <td><span class="vid">${esc(shortId(v.id))}</span><div class="ua">${esc(uaShort(v.user_agent))}</div></td>
        <td class="mono">${v.ip ? esc(v.ip) : '<span class="muted">–</span>'}</td>
        <td>${v.location ? esc(v.location) : '<span class="muted">–</span>'}</td>
        <td class="mono">${fmt(v.hits)}</td>
        <td class="mono">${dur(v.connect_s)}</td>
        <td class="mono">${v.listen_s > 0 ? dur(v.listen_s) : '<span class="muted">–</span>'}</td>
        <td>${when(v.last_ts)}</td>
      </tr>`).join('') ||
      '<tr><td colspan="7" class="muted">No visitors recorded yet.</td></tr>';
    tb.querySelectorAll('tr.clk').forEach((tr) => tr.addEventListener('click', () => openVisitor(tr.dataset.id)));
  }

  async function loadMap() {
    let d;
    try { d = await api('/api/admin/locations'); } catch (e) { return; }
    const pts = d.points || [];
    const located = pts.filter((p) => p.lat != null && p.lon != null);
    const remote = located.filter((p) => p.status !== 'local').length;
    $('locMeta').textContent = '· ' + remote + ' mapped' +
      (d.pending ? ' · ' + d.pending + ' resolving…' : '');
    // plot pins on the equirectangular basemap: x = (lon+180)/360, y = (90-lat)/180
    $('mapPts').innerHTML = located.map((p) => {
      const left = ((p.lon + 180) / 360) * 100;
      const top = ((90 - p.lat) / 180) * 100;
      const place = [p.city, p.region, p.country].filter(Boolean).join(', ') || p.ip;
      const label = place + ' · ' + p.hits + ' visit' + (p.hits === 1 ? '' : 's');
      return `<span class="map-pin ${p.status === 'local' ? 'local' : ''}" ` +
        `style="left:${left.toFixed(2)}%;top:${top.toFixed(2)}%" data-label="${esc(label)}" ` +
        `data-id="${esc(p.ip_hash || '')}"></span>`;
    }).join('');
    $('mapPts').querySelectorAll('.map-pin').forEach((el) =>
      el.addEventListener('click', () => { if (el.dataset.id) openVisitor(el.dataset.id); }));
    const tb = $('locTable').querySelector('tbody');
    tb.innerHTML = pts.map((p) => {
      const place = esc([p.city, p.region, p.country].filter(Boolean).join(', ') ||
        (p.status === 'local' ? 'Local' : '')) || '<span class="muted">locating…</span>';
      return `<tr class="clk" data-id="${esc(p.ip_hash || '')}">
        <td class="mono">${esc(p.ip)}</td>
        <td>${place}</td>
        <td class="muted">${p.isp ? esc(p.isp) : '–'}</td>
        <td class="mono">${fmt(p.hits)}</td>
        <td class="mono">${p.listen_s > 0 ? dur(p.listen_s) : '<span class="muted">–</span>'}</td>
        <td>${when(p.last_ts)}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="6" class="muted">No visitor locations yet.</td></tr>';
    tb.querySelectorAll('tr.clk').forEach((tr) =>
      tr.addEventListener('click', () => { if (tr.dataset.id) openVisitor(tr.dataset.id); }));
  }

  // ---- map pan/zoom (CSP-safe: pure CSS transform on #mapView, no external library) ----
  function setupMapZoom() {
    const wrap = $('mapWrap'), view = $('mapView');
    if (!wrap || !view) return;
    const MIN = 1, MAX = 8;
    let z = 1, tx = 0, ty = 0;

    function apply() {
      z = Math.max(MIN, Math.min(MAX, z));
      const w = wrap.clientWidth, h = wrap.clientHeight;   // natural (unscaled) viewport size
      tx = Math.max(w * (1 - z), Math.min(0, tx));          // keep the scaled map covering the frame
      ty = Math.max(h * (1 - z), Math.min(0, ty));
      view.style.setProperty('--z', z);
      view.style.setProperty('--tx', tx.toFixed(2) + 'px');
      view.style.setProperty('--ty', ty.toFixed(2) + 'px');
      view.style.setProperty('--inv', 1 / z);              // pins counter-scale so they stay a constant size
    }
    // zoom to level nz while keeping the content point under (px, py) — wrap-local pixels — fixed
    function zoomAt(px, py, nz) {
      nz = Math.max(MIN, Math.min(MAX, nz));
      const cx = (px - tx) / z, cy = (py - ty) / z;
      z = nz; tx = px - cx * z; ty = py - cy * z; apply();
    }
    const local = (e) => { const r = wrap.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
    const ctr = () => [wrap.clientWidth / 2, wrap.clientHeight / 2];

    wrap.addEventListener('wheel', (e) => {
      e.preventDefault();
      const [px, py] = local(e);
      zoomAt(px, py, z * (e.deltaY < 0 ? 1.2 : 1 / 1.2));
    }, { passive: false });

    // drag to pan (1 pointer) + pinch to zoom (2 pointers); works for mouse and touch
    const pts = new Map();
    let panned = false, lastDist = 0;
    wrap.addEventListener('pointerdown', (e) => {
      if (e.target.closest('.map-ctrls')) return;   // let the +/−/reset buttons handle their own taps
      pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
      try { wrap.setPointerCapture(e.pointerId); } catch (_) { /* */ }
      panned = false;
      if (pts.size === 2) { const a = [...pts.values()]; lastDist = Math.hypot(a[0].x - a[1].x, a[0].y - a[1].y); }
    });
    wrap.addEventListener('pointermove', (e) => {
      const p = pts.get(e.pointerId); if (!p) return;
      const dx = e.clientX - p.x, dy = e.clientY - p.y; p.x = e.clientX; p.y = e.clientY;
      if (pts.size === 1) {
        if (Math.abs(dx) + Math.abs(dy) > 2) { panned = true; wrap.classList.add('grabbing'); }
        tx += dx; ty += dy; apply();
      } else if (pts.size === 2) {
        const a = [...pts.values()], dist = Math.hypot(a[0].x - a[1].x, a[0].y - a[1].y);
        const r = wrap.getBoundingClientRect();
        const mx = (a[0].x + a[1].x) / 2 - r.left, my = (a[0].y + a[1].y) / 2 - r.top;
        if (lastDist > 0) zoomAt(mx, my, z * (dist / lastDist));
        lastDist = dist; panned = true;
      }
    });
    function up(e) {
      pts.delete(e.pointerId);
      try { wrap.releasePointerCapture(e.pointerId); } catch (_) { /* */ }
      if (pts.size < 2) lastDist = 0;
      if (pts.size === 0) wrap.classList.remove('grabbing');
    }
    wrap.addEventListener('pointerup', up);
    wrap.addEventListener('pointercancel', up);
    // a drag ends in a click — swallow it (capture phase) so panning doesn't also open a visitor
    wrap.addEventListener('click', (e) => {
      if (panned) { e.stopPropagation(); e.preventDefault(); panned = false; }
    }, true);

    $('mapZoomIn').addEventListener('click', () => { const [x, y] = ctr(); zoomAt(x, y, z * 1.4); });
    $('mapZoomOut').addEventListener('click', () => { const [x, y] = ctr(); zoomAt(x, y, z / 1.4); });
    $('mapReset').addEventListener('click', () => { z = 1; tx = 0; ty = 0; apply(); });
    apply();
  }

  async function loadBots() {
    let d;
    try { d = await api('/api/admin/bots?days=14&recent=60'); } catch (e) { return; }
    $('botTop').querySelector('tbody').innerHTML = (d.top || []).map((t) =>
      `<tr><td>${esc(t.label)}</td><td class="muted">${esc(t.category)}</td><td class="mono">${fmt(t.hits)}</td>
        <td class="mono ${t.blocked ? 'tag-blocked' : ''}">${fmt(t.blocked)}</td></tr>`).join('') ||
      '<tr><td colspan="4" class="muted">No bots logged yet.</td></tr>';
    $('botRecent').querySelector('tbody').innerHTML = (d.recent || []).map((r) =>
      `<tr><td class="muted">${when(r.ts)}</td><td>${esc(r.label)} <span class="muted">(${esc(r.category)})</span></td>
        <td class="mono muted">${esc(r.path)}</td>
        <td class="${r.blocked ? 'tag-blocked' : 'tag-ok'}">${r.blocked ? 'blocked' : 'allowed'}</td></tr>`).join('') ||
      '<tr><td colspan="4" class="muted">Nothing recent.</td></tr>';
  }

  async function loadStatus() {
    let s;
    try { s = await (await fetch('/api/status', token ? { headers: { 'X-Admin-Token': token } } : {})).json(); } catch (e) { return; }
    const sc = s.scanner || {}, tr = s.transcription || {}, au = s.audio || {}, rec = s.recording || {};
    const kv = [
      ['Server', 'v' + (s.version || '?') + ' · up ' + dur(s.uptime)],
      ['Scanner', (sc.system || sc.channel || 'idle') + (sc.rssi_pct != null ? ' · RSSI ' + sc.rssi_pct + '%' : '')],
      ['Recording', rec.format + ' · ' + fmt(rec.count) + ' clips · ' + fmt(rec.discarded) + ' discarded'],
      ['Audio', (au.source || '?') + ' · ' + (au.level_db != null ? au.level_db + ' dB' : '')],
      ['Transcription', (tr.enabled ? (tr.model + ' @ ' + tr.device) : 'disabled') +
        ' · ' + (tr.status || '') + ' · backlog ' + fmt(tr.backlog)],
      ['Listeners', fmt(s.listeners) + ' (' + fmt(s.audio_listeners) + ' on audio)'],
    ];
    try {                       // devices signed up for alerts, and what they chose
      const p = await api('/api/admin/push');
      const subs = p.subscribers || [];
      const n = (f) => subs.filter(f).length;
      const kinds = ['fire', 'crash', 'police', 'medical', 'weather', 'other']
        .map((t) => t + ' ' + n((x) => (x.prefs.types || []).includes(t))).join(', ');
      const newest = subs.length ? ' · newest ' + new Date(subs[0].created_at * 1000).toLocaleDateString([], { month: 'short', day: 'numeric' }) : '';
      kv.push(['Alerts', !p.status.ready ? 'off' + (p.status.error ? ' · ' + p.status.error : '')
        : fmt(subs.length) + ' device' + (subs.length === 1 ? '' : 's') + ' signed up' + newest +
          ' · ' + fmt(p.status.sent_since_start) + ' sent since restart']);
      if (subs.length) {
        kv.push(['Alert choices', kinds + ' · major only ' + n((x) => x.prefs.level === 3) +
          ' · chosen towns ' + n((x) => (x.prefs.towns || []).length)]);
      }
    } catch (e) { /* older server or alerts off */ }
    $('statusKv').innerHTML = kv.map(([k, v]) => `<b>${esc(k)}</b><span>${esc(v)}</span>`).join('');
    showHealth(s.health);
  }

  // ---- problem alerts for the owner: this device is told when the audio, cable or transcription fails ----
  let ownerOn = false, ownerEndpoint = null;
  async function thisDevice() {
    if (!('serviceWorker' in navigator) || !('PushManager' in window)) return null;
    const reg = await navigator.serviceWorker.getRegistration('/sw.js');
    const sub = reg && await reg.pushManager.getSubscription();
    return sub ? sub.endpoint : null;
  }
  async function loadOwner(change) {
    const btn = $('ownerBtn'), msg = $('ownerMsg');
    if (!btn) return;
    try {
      ownerEndpoint = await thisDevice();
      if (!ownerEndpoint) {
        btn.hidden = true;
        msg.innerHTML = 'To be told on this device when something on the site breaks, first <a href="/alerts">turn alerts on</a> here, then come back.';
        return;
      }
      const body = { endpoint: ownerEndpoint };
      if (typeof change === 'boolean') body.on = change;
      const r = await api('/api/admin/push/owner', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      ownerOn = !!r.on;
      btn.hidden = false;
      btn.textContent = ownerOn ? 'Stop problem alerts on this device' : 'Send problem alerts to this device';
      msg.textContent = ownerOn ? 'This device is told when the audio, the data cable or transcription stops working, and when it is fixed.'
        + (r.devices > 1 ? ` ${r.devices} devices in all.` : '')
        : 'Get a notification here when the audio, the data cable or transcription stops working.';
    } catch (e) { msg.textContent = e.message === 'forbidden' ? '' : 'Problem alerts: ' + e.message; }
  }
  if ($('ownerBtn')) $('ownerBtn').addEventListener('click', () => loadOwner(!ownerOn));

  // health banner: only when the server reports a health object
  function showHealth(h) {
    const box = $('health');
    if (!box) return;
    if (!h || typeof h !== 'object') { box.hidden = true; return; }
    const probs = Array.isArray(h.problems) ? h.problems : [];
    const ok = h.ok !== false && !probs.length;
    const now = Date.now() / 1000;
    box.className = 'health ' + (ok ? 'ok' : 'bad');
    box.innerHTML = ok ? '<b>✓ All systems OK</b>' :
      `<b>⚠ ${probs.length || 'A'} problem${probs.length === 1 || !probs.length ? '' : 's'} right now</b>` +
      (probs.length ? '<ul>' + probs.map((p) =>
        `<li>${esc(p.message || p.code || 'unknown problem')}` +
        (p.since > 0 ? ` <span class="h-age">for ${dur(Math.max(0, now - p.since))}</span>` : '') + '</li>').join('') + '</ul>' : '');
    box.hidden = false;
  }

  // ---- visitor drawer ----
  function closeDrawer() { $('drawer').classList.remove('open'); $('drawerBg').classList.remove('open'); }
  $('drawerX').addEventListener('click', closeDrawer);
  $('drawerBg').addEventListener('click', closeDrawer);

  async function openVisitor(id) {
    $('drawerBody').innerHTML = '<p class="hint">loading…</p>';
    $('drawer').classList.add('open'); $('drawerBg').classList.add('open');
    let d;
    try { d = await api('/api/admin/visitor/' + encodeURIComponent(id)); } catch (e) {
      $('drawerBody').innerHTML = '<p class="hint" style="color:var(--bad)">Could not load visitor.</p>'; return;
    }
    const max = Math.max(1, ...(d.daily || []).map((x) => x.hits));
    const bars = (d.daily || []).map((x) =>
      `<i style="height:${Math.round(3 + 34 * x.hits / max)}px" title="${esc(x.day)}: ${x.hits}"></i>`).join('');
    const sessions = (d.session_list || []).map((s) =>
      `<tr><td class="muted">${when(s.connected_at)}</td><td class="mono">${dur(s.duration_s)}</td>
        <td class="mono">${s.audio_s > 0 ? dur(s.audio_s) : '<span class="muted">–</span>'}</td></tr>`).join('') ||
      '<tr><td colspan="3" class="muted">No live sessions recorded.</td></tr>';
    $('drawerBody').innerHTML =
      `<h2><span class="vid">${esc(shortId(d.id))}</span></h2>
       <div class="kv">
         <b>IP address</b><span>${d.ip ? esc(d.ip) : '–'}</span>
         <b>Location</b><span>${d.geo ? esc([d.geo.city, d.geo.region, d.geo.country].filter(Boolean).join(', ') || d.geo.country || '–') : '–'}</span>
         <b>Network</b><span>${d.geo && d.geo.isp ? esc(d.geo.isp) : '–'}</span>
         <b>Visits</b><span>${fmt(d.hits)}</span>
         <b>Days seen</b><span>${fmt(d.days)}</span>
         <b>Time on site</b><span>${dur(d.connect_s)}</span>
         <b>Listened</b><span>${d.listen_s > 0 ? dur(d.listen_s) : '–'}</span>
         <b>Live sessions</b><span>${fmt(d.sessions)}</span>
         <b>First seen</b><span>${when(d.first_ts)}</span>
         <b>Last seen</b><span>${when(d.last_ts)}</span>
       </div>
       <h3 class="muted" style="font-size:12px;text-transform:uppercase;letter-spacing:.06em">Daily views</h3>
       <div class="bars">${bars || '<span class="muted">—</span>'}</div>
       <h3 class="muted" style="font-size:12px;text-transform:uppercase;letter-spacing:.06em;margin-top:14px">Live sessions</h3>
       <table class="grid"><thead><tr><th>When</th><th>On site</th><th>Listened</th></tr></thead><tbody>${sessions}</tbody></table>
       <h3 class="muted" style="font-size:12px;text-transform:uppercase;letter-spacing:.06em;margin-top:14px">Device</h3>
       <p class="ua" style="max-width:none;white-space:normal">${esc((d.user_agents || [])[0] || 'unknown')}</p>`;
  }

  // ---- site notes ----
  const NOTE_LVL = { info: 'Info', ok: 'Resolved', warn: 'Warning', maint: 'Maintenance' };
  let editingNote = null, notesCache = [];

  function noteForm() {
    return { level: $('nLevel').value, title: $('nTitle').value.trim(), body: $('nBody').value.trim(),
             pinned: $('nPinned').checked, active: $('nActive').checked };
  }
  function resetNoteForm() {
    editingNote = null;
    $('nLevel').value = 'info'; $('nTitle').value = ''; $('nBody').value = '';
    $('nPinned').checked = false; $('nActive').checked = true;
    $('nPost').textContent = 'Post note'; $('nCancel').style.display = 'none';
  }
  async function loadNotes() {
    try { notesCache = (await api('/api/admin/notes')).notes || []; } catch (e) { return; }
    $('notesList').innerHTML = notesCache.map((n) =>
      `<div class="note-item ${esc(n.level)}${n.active ? '' : ' off'}">
        <div class="ni-main">
          <div class="ni-top"><span class="ni-lvl">${esc(NOTE_LVL[n.level] || n.level)}</span>
            ${n.pinned ? '<span class="ni-pin">📌 pinned</span>' : ''}
            ${n.active ? '' : '<span class="ni-off">hidden</span>'}
            <span class="muted">${when(n.created_at)}</span></div>
          ${n.title ? `<div class="ni-title">${esc(n.title)}</div>` : ''}
          <div class="ni-body">${esc(n.body) || '<span class="muted">(no body)</span>'}</div>
        </div>
        <div class="ni-actions">
          <button data-act="toggle" data-id="${n.id}">${n.active ? 'Hide' : 'Show'}</button>
          <button data-act="edit" data-id="${n.id}">Edit</button>
          <button data-act="del" data-id="${n.id}" class="danger">Delete</button>
        </div>
      </div>`).join('') || '<p class="muted">No notes yet. Post one above and it appears on the live page.</p>';
    $('notesList').querySelectorAll('button[data-act]').forEach((b) =>
      b.addEventListener('click', () => noteAction(b.dataset.act, Number(b.dataset.id))));
  }
  async function noteAction(act, id) {
    const n = notesCache.find((x) => x.id === id);
    if (act === 'edit' && n) {
      editingNote = id;
      $('nLevel').value = n.level; $('nTitle').value = n.title || ''; $('nBody').value = n.body || '';
      $('nPinned').checked = !!n.pinned; $('nActive').checked = !!n.active;
      $('nPost').textContent = 'Save changes'; $('nCancel').style.display = '';
      window.scrollTo({ top: 0, behavior: 'smooth' }); $('nBody').focus();
    } else if (act === 'toggle' && n) {
      try { await api('/api/admin/notes/' + id, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ active: !n.active }) }); loadNotes(); } catch (e) { /* */ }
    } else if (act === 'del') {
      if (!confirm('Delete this note? This cannot be undone.')) return;
      try { await api('/api/admin/notes/' + id, { method: 'DELETE' }); if (editingNote === id) resetNoteForm(); loadNotes(); } catch (e) { /* */ }
    }
  }
  $('nPost').addEventListener('click', async () => {
    const btn = $('nPost');
    if (btn.disabled) return;
    const f = noteForm();
    if (!f.title && !f.body) { $('nMsg').textContent = 'Write a title or body first.'; return; }
    $('nMsg').textContent = 'saving…';
    btn.disabled = true;                                   // one request per tap
    try {
      if (editingNote) await api('/api/admin/notes/' + editingNote, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(f) });
      else await api('/api/admin/notes', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(f) });
      $('nMsg').textContent = 'saved ✓'; resetNoteForm(); loadNotes();
      setTimeout(() => { $('nMsg').textContent = ''; }, 2500);
    } catch (e) { $('nMsg').textContent = 'error: ' + e.message; }
    btn.disabled = false;
  });
  $('nCancel').addEventListener('click', resetNoteForm);

  // ---- training export ----
  $('bExport').addEventListener('click', async () => {
    $('exportMsg').textContent = 'exporting…';
    try {
      const r = await api('/api/admin/export/training', { method: 'POST' });
      $('exportMsg').textContent = `done: ${r.train} train / ${r.val} val → ${r.dir}`;
    } catch (e) { $('exportMsg').textContent = 'error: ' + e.message; }
  });

  // ---- Claude features ----
  const AI_STATE = { off: 'off (ai.enabled is false in config.yaml)', 'no api key': 'waiting for an API key in config.yaml',
    ready: 'running', error: 'error' };
  // the site's Facebook Page: connect it and choose what is posted
  const postJson = (path, body) => api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  function fbMsg(text, bad) { $('fbMsg').textContent = text || ''; $('fbMsg').style.color = bad ? 'var(--bad)' : ''; }
  async function loadFacebook() {
    let s;
    try { s = await api('/api/admin/facebook'); } catch (e) { $('fbState').innerHTML = '<p class="hint">Not available on this server.</p>'; return; }
    const o = s.options;
    $('fbConnect').hidden = s.connected; $('fbOptions').hidden = !s.connected;
    $('fbState').innerHTML = !s.available ? '<p>Facebook posting is switched off in the server settings.</p>'
      : s.connected
        ? `<p><b>Connected to ${esc(s.page_name || 'the Page')}.</b> ${fmt(s.posted_since_start)} posts since the last restart` +
          (s.last_daily ? ` · last daily summary posted for ${esc(s.last_daily)}` : '') + '</p>' +
          (s.error ? `<p style="color:var(--bad)">${esc(s.error)}</p>` : '')
        : '<p><b>Not connected.</b> Nothing is being posted.</p>';
    if (s.error && s.connected) $('fbConnect').hidden = false;      // let the owner connect again
    $('fbEnabled').checked = o.enabled; $('fbIncidents').checked = o.incidents; $('fbDaily').checked = o.daily;
    $('fbLevel').value = String(o.level);
    $('fbTypes').innerHTML = s.types.map((t) => `<label><input type="checkbox" value="${esc(t.id)}"${o.types.includes(t.id) ? ' checked' : ''}> ${esc(t.label)}</label>`).join('');
  }
  $('fbDoConnect').addEventListener('click', async () => {
    fbMsg('Connecting…');
    const body = { app_id: $('fbAppId').value.trim(), app_secret: $('fbSecret').value.trim(), user_token: $('fbToken').value.trim() };
    if (!$('fbPickWrap').hidden) body.page_id = $('fbPick').value;
    try {
      const d = await postJson('/api/admin/facebook/connect', body);
      if (d.choose) {
        $('fbPick').innerHTML = d.choose.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
        $('fbPickWrap').hidden = false;
        return fbMsg('That account manages more than one Page. Choose one and press Connect again.');
      }
      $('fbSecret').value = ''; $('fbToken').value = ''; $('fbPickWrap').hidden = true;
      fbMsg('Connected to ' + (d.page_name || 'the Page') + '.');
      loadFacebook();
    } catch (e) { fbMsg(e.message, true); }
  });
  $('fbSave').addEventListener('click', async () => {
    const types = [...document.querySelectorAll('#fbTypes input:checked')].map((x) => x.value);
    if (!types.length) return fbMsg('Choose at least one kind of incident.', true);
    try {
      await postJson('/api/admin/facebook/settings', { enabled: $('fbEnabled').checked, incidents: $('fbIncidents').checked,
        daily: $('fbDaily').checked, level: Number($('fbLevel').value), types });
      fbMsg('Saved.');
    } catch (e) { fbMsg(e.message, true); }
  });
  $('fbTest').addEventListener('click', async () => {
    fbMsg('Posting…');
    try { await postJson('/api/admin/facebook/test'); fbMsg('Posted. Look at the Page; from a browser that is not signed in to Facebook too, to be sure the public can see it.'); loadFacebook(); }
    catch (e) { fbMsg(e.message, true); loadFacebook(); }
  });
  $('fbDisconnect').addEventListener('click', async () => {
    try { await postJson('/api/admin/facebook/disconnect'); fbMsg('Disconnected. Nothing more will be posted.'); loadFacebook(); }
    catch (e) { fbMsg(e.message, true); }
  });

  // problems reported by visitors, and the incidents hidden from them
  async function loadReports() {
    let d;
    try { d = await api('/api/admin/reports'); } catch (e) { return; }
    const list = d.reports || [], fresh = list.filter((r) => r.status === 'new').length;
    $('repBadge').hidden = !fresh; $('repBadge').textContent = fresh;
    $('repList').innerHTML = list.map((r) => {
      const href = (r.kind === 'incident' ? '/i/' : '/t/') + r.ref_id;
      return `<div class="rep${r.status === 'done' ? ' done' : ''}">
        <div class="rep-top"><b>${esc((d.reasons || {})[r.reason] || r.reason)}</b>
          <a href="${href}" target="_blank" rel="noopener">${esc(r.about || (r.kind + ' #' + r.ref_id))}</a>${r.hidden ? '<span class="muted">(hidden)</span>' : ''}</div>
        <div class="rep-msg">${esc(r.message)}</div>
        <div class="rep-meta">${new Date(r.at * 1000).toLocaleString()}${r.contact ? ' · reply to: ' + esc(r.contact) : ''}
          · <button data-rep="${r.id}" data-to="${r.status === 'done' ? 'new' : 'done'}">${r.status === 'done' ? 'Reopen' : 'Mark done'}</button></div></div>`;
    }).join('') || '<p class="hint">No reports yet.</p>';
    $('hiddenList').innerHTML = (d.hidden || []).map((h) =>
      `<div><a href="/i/${h.id}" target="_blank" rel="noopener">${esc(h.title || 'Incident #' + h.id)}</a> <span class="muted">${new Date(h.started_at * 1000).toLocaleDateString()}</span></div>`).join('') ||
      '<p class="hint">No incident is hidden. To hide one, open its page and use the edit box.</p>';
    const hc = d.hidden_calls || [];
    if (hc.length) {
      $('hiddenList').insertAdjacentHTML('beforeend', `<p class="hint" style="margin-top:12px">${hc.length} hidden call${hc.length === 1 ? '' : 's'}:</p>` +
        hc.map((c) => `<div><a href="/t/${c.id}" target="_blank" rel="noopener">${esc(c.channel || 'Call')} #${c.id}</a> <span class="muted">${new Date(c.started_at * 1000).toLocaleString()}</span></div>`).join(''));
    }
  }
  document.addEventListener('click', async (e) => {
    const b = e.target.closest ? e.target.closest('button[data-rep]') : null;
    if (!b) return;
    try { await api('/api/admin/reports/' + b.dataset.rep, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ status: b.dataset.to }) }); } catch (err) { return; }
    loadReports();
  });

  async function loadAi() {
    let d;
    try { d = await api('/api/admin/ai?days=30'); } catch (e) { $('aiKv').innerHTML = `<span class="muted">${esc(e.message)}</span>`; return; }
    const s = d.status || {}, f = s.features || {}, c = s.clips || {};
    const on = (v) => (v ? 'on' : 'off');
    const kv = [
      ['State', AI_STATE[s.state] || s.state || '–'],
      ['Spent today', '$' + Number(s.spent_today || 0).toFixed(2) + ' of $' + Number(s.budget || 0).toFixed(2) + ' daily limit'],
      ['Models', (s.bulk_model || '–') + ' (clips, incidents) · ' + (s.smart_model || '–') + ' (summary, questions)'],
      ['Features', `clip clean-up ${on(f.enrich)} · incidents ${on(f.incidents)} · summaries ${on(f.summaries)} · questions ${on(f.ask)} · push alerts ${on(f.push_alerts)}`],
      ['Clips', `${fmt(c.done)} processed · ${fmt(c.skipped)} skipped · ${fmt(c.waiting)} not yet looked at · ${fmt(c.error)} failed · ${fmt(s.backlog)} queued now`],
    ];
    if (s.error) kv.push(['Last error', s.error]);
    $('aiKv').innerHTML = kv.map(([k, v]) => `<b>${esc(k)}</b><span>${esc(v)}</span>`).join('');
    const ready = s.state === 'ready';
    ['aiBackfill', 'aiSummarize', 'askGo'].forEach((id) => { $(id).disabled = !ready; });
    $('askPub').innerHTML = `<b>Public Ask page</b><span>${esc(on(f.ask_public))} · $${Number(s.ask_public_spent || 0).toFixed(2)} of $${Number(s.ask_public_budget || 0).toFixed(2)} used today</span>`;
    try {
      const log = await api('/api/admin/ask/log');
      $('askLog').querySelector('tbody').innerHTML = (log.items || []).map((x) =>
        `<tr><td style="white-space:nowrap">${esc(new Date(x.at * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }))}</td>` +
        `<td class="muted">${esc((x.ip_hash || '').slice(0, 6))}</td><td>${esc(x.question)}</td>` +
        `<td class="muted">${x.ok ? esc((x.answer || '').slice(0, 220)) + ((x.answer || '').length > 220 ? '…' : '') : 'failed: ' + esc(x.answer)}</td></tr>`
      ).join('') || '<tr><td colspan="4" class="muted">no questions yet</td></tr>';
    } catch (e) { /* leave the table as it was */ }
    try {
      const m = await api('/api/admin/map');
      $('mapKv').innerHTML = `<b>Local map data</b><span>${m.ready ? 'loaded' : 'missing - run tools\\fetch_osm_geo.py'}</span>` +
        `<b>Incidents</b><span>${fmt(m.placed)} on the map · ${fmt(m.not_found)} could not be placed · ${fmt(m.waiting)} waiting · ${fmt(m.incidents)} in all</span>`;
    } catch (e) { /* leave */ }
    $('aiUsage').querySelector('tbody').innerHTML = (d.usage || []).map((u) =>
      `<tr><td>${esc(u.day)}</td><td>${esc(u.feature)}</td><td>${esc(u.model)}</td><td>${fmt(u.calls)}</td>` +
      `<td>${fmt(u.input_tokens + u.cache_read + u.cache_write)}</td><td>${fmt(u.output_tokens)}</td><td>$${Number(u.cost_usd).toFixed(3)}</td></tr>`
    ).join('') || '<tr><td colspan="7" class="muted">nothing yet</td></tr>';
  }
  $('mapRebuild').addEventListener('click', async () => {
    try {
      const r = await api('/api/admin/map/rebuild', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      $('mapMsg').textContent = `${fmt(r.reset)} incidents queued; they are looked up over the next few minutes`;
    } catch (e) { $('mapMsg').textContent = 'error: ' + e.message; }
  });
  $('aiBackfill').addEventListener('click', async () => {
    $('aiMsg').textContent = 'queueing…';
    try {
      const r = await api('/api/admin/ai/backfill', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ days: +$('aiDays').value }) });
      $('aiMsg').textContent = `${fmt(r.queued)} clips queued`;
    } catch (e) { $('aiMsg').textContent = 'error: ' + e.message; }
    loadAi();
  });
  $('aiSummarize').addEventListener('click', async () => {
    $('aiMsg').textContent = 'working… (can take a minute)';
    try {
      const r = await api('/api/admin/ai/summarize', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ day: $('aiDay').value || '' }) });
      $('aiMsg').textContent = `${r.day}: ${fmt(r.incidents_changed)} incidents updated; summary ${r.summary ? 'rewritten' : 'not written (nothing notable)'}` +
        (r.clips_not_yet_labelled ? ` · ${fmt(r.clips_not_yet_labelled)} clips from that day are not processed yet (use "Process older clips" first)` : '');
    } catch (e) { $('aiMsg').textContent = 'error: ' + e.message; }
    loadAi();
  });
  async function ask() {
    const q = $('askQ').value.trim();
    if (!q) return;
    $('askGo').disabled = true;
    $('askA').textContent = 'Looking through the archive…';
    try {
      const r = await api('/api/admin/ask', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question: q }) });
      // "clip 12345" in the answer becomes a link to that recording
      $('askA').innerHTML = esc(r.answer || '(no answer)').replace(/\bclip #?(\d{1,9})\b/g, '<a href="/t/$1" target="_blank" rel="noopener">clip $1</a>');
    } catch (e) { $('askA').textContent = 'Error: ' + e.message; }
    $('askGo').disabled = false;
  }
  $('askGo').addEventListener('click', ask);
  $('askQ').addEventListener('keydown', (e) => { if (e.key === 'Enter') ask(); });

  // refresh overview + status periodically while open
  setInterval(() => { if ($('app').style.display !== 'none') { loadOverview(); loadStatus(); } }, 30000);

  setupMapZoom();
  if (token) enter(); else showLogin('');
})();
