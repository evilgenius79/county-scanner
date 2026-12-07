/* Admin-only transcript review: hear a clip, fix Whisper's draft, save as training data. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  let token = '';
  try { token = localStorage.getItem('scanner_admin_token') || ''; } catch { }
  let current = null;        // the clip being reviewed
  let queue = [];            // prefetched upcoming clips
  let handled = new Set();   // ids dealt with this session (so re-review doesn't loop back)
  let busy = false;

  async function api(path, opts = {}) {
    const r = await fetch(path, { ...opts, headers: { 'X-Admin-Token': token, ...(opts.headers || {}) } });
    if (r.status === 403) { throw { auth: true }; }
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.json();
  }

  // ---- auth gate ----
  function showLogin(msg) {
    $('app').style.display = 'none';
    $('login').style.display = '';
    $('loginErr').textContent = msg || '';
    $('tok').focus();
  }
  async function enter() {
    try { await api('/api/admin/check'); $('login').style.display = 'none'; $('app').style.display = ''; start(); }
    catch (e) { if (e.auth) showLogin('Token rejected.'); else showLogin(e.message); }
  }
  $('signin').addEventListener('click', () => {
    token = $('tok').value.trim();
    try { localStorage.setItem('scanner_admin_token', token); } catch { }
    enter();
  });
  $('tok').addEventListener('keydown', (e) => { if (e.key === 'Enter') $('signin').click(); });
  $('signout').addEventListener('click', () => { try { localStorage.removeItem('scanner_admin_token'); } catch { } token = ''; showLogin(''); });

  // ---- queue ----
  function filters() {
    // tolerate an older cached review.html: fall back to the legacy #unrev checkbox if #filter is absent
    const status = $('filter') ? $('filter').value : ($('unrev') && !$('unrev').checked ? 'all' : '');
    return { mode: ($('mode') || {}).value || 'worst', status, min_duration: ($('minlen') || {}).value || 0 };
  }
  async function refill() {
    const f = filters();
    const p = new URLSearchParams({ mode: f.mode, status: f.status, min_duration: f.min_duration, limit: 8 });
    const data = await api('/api/admin/review/next?' + p.toString());
    // drop any we're showing, have queued, or already handled this session
    const seen = new Set([current && current.id, ...queue.map((x) => x.id), ...handled].filter(Boolean));
    queue.push(...data.items.filter((x) => !seen.has(x.id)));
  }
  async function next() {
    if (!queue.length) { try { await refill(); } catch (e) { if (e.auth) return showLogin('Session expired.'); } }
    current = queue.shift() || null;
    render();
    if (queue.length < 3) refill().catch(() => { });
  }

  function confColor(c) {
    if (c == null) return 'hsl(200 10% 40%)';
    // avg logprob: ~ -0.2 good … -1.2 poor
    const t = Math.max(0, Math.min(1, (-c) / 1.2));
    return `hsl(${Math.round(130 - 130 * t)} 60% 40%)`;
  }
  function fmtDur(s) { return (s || 0).toFixed(1) + 's'; }

  function render() {
    if (!current) { $('card').style.display = 'none'; $('empty').style.display = ''; return; }
    $('card').style.display = ''; $('empty').style.display = 'none';
    const c = current;
    const when = new Date(c.started_at * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    const conf = c.confidence == null ? 'n/a' : c.confidence.toFixed(2);
    $('meta').innerHTML =
      `<span><b>${esc([c.system, c.grp, c.channel].filter(Boolean).join(' › ') || 'Unknown')}</b></span>` +
      `<span>${fmtDur(c.duration)}</span>` +
      `<span>confidence <span class="rv-conf" style="background:${confColor(c.confidence)};color:#fff">${conf}</span></span>` +
      `<span>${when}</span><span>#${c.id}</span>` +
      (c.review_status ? `<span class="rv-conf" style="background:#2b3a4a;color:#cfe8ff">${esc(c.review_status)}</span>` : '');
    const p = $('player'); p.src = '/audio/' + c.id; p.play().catch(() => { });
    $('draft').textContent = 'Whisper draft: ' + (c.transcript || '(empty)');
    // when re-reviewing an already-handled clip, start from the saved correction; otherwise the Whisper draft
    $('rvText').value = (c.corrected && c.corrected.length) ? c.corrected : (c.transcript || '');
    $('rvText').focus();
    $('rvText').setSelectionRange($('rvText').value.length, $('rvText').value.length);
  }

  async function save(status) {
    if (busy || !current) return;
    busy = true;
    const text = $('rvText').value;
    const id = current.id;
    try {
      const r = await api('/api/admin/review/' + id, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status, text }),
      });
      updateCounts(r.stats);
      handled.add(id);          // don't loop back to it this session (it still matches the re-review filter)
    } catch (e) { if (e.auth) { busy = false; return showLogin('Session expired.'); } alert(e.message); }
    busy = false;
    next();
  }

  function updateCounts(s) {
    if (!s) return;
    $('counts').innerHTML = `reviewed <b>${s.reviewed}</b> / ${s.total} &nbsp; training-ready <b>${s.training_ready}</b>`;
    $('prog').style.width = (s.total ? (s.reviewed / s.total * 100) : 0) + '%';
  }

  // ---- buttons + keys ----
  $('bSave').addEventListener('click', () => save('corrected'));
  $('bApprove').addEventListener('click', () => save('approved'));
  $('bSkip').addEventListener('click', () => save('skipped'));
  $('bJunk').addEventListener('click', () => { if (confirm('Delete this clip permanently?')) save('junk'); });
  $('bReplay').addEventListener('click', () => { const p = $('player'); p.currentTime = 0; p.play(); });
  ['mode', 'filter', 'unrev', 'minlen'].forEach((id) =>
    $(id) && $(id).addEventListener('change', () => { queue = []; handled.clear(); next(); }));

  document.addEventListener('keydown', (e) => {
    if ($('app').style.display === 'none') return;
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) { e.preventDefault(); save('corrected'); return; }
    if (e.target.id === 'rvText') {
      // inside the editor, only Ctrl+Enter / Esc act; letters type normally
      if (e.key === 'Escape') $('rvText').blur();
      return;
    }
    // plain letters only: Ctrl+A / Ctrl+D etc. keep their browser meaning, and typing in a filter is not a shortcut
    if (e.ctrlKey || e.metaKey || e.altKey || e.repeat) return;
    if (e.target.closest && e.target.closest('input, select, textarea')) return;
    if (e.key === 'a' || e.key === 'A') { e.preventDefault(); save('approved'); }
    else if (e.key === 's' || e.key === 'S') { e.preventDefault(); save('skipped'); }
    else if (e.key === 'r' || e.key === 'R') { e.preventDefault(); $('bReplay').click(); }
    else if (e.key === 'd' || e.key === 'D') { e.preventDefault(); $('bJunk').click(); }
    else if (e.key === 'e' || e.key === 'E') { e.preventDefault(); $('rvText').focus(); }
  });

  $('bExport').addEventListener('click', async () => {
    $('exportMsg').textContent = 'exporting…';
    try {
      const r = await api('/api/admin/export/training', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      $('exportMsg').textContent = `wrote ${r.train} train + ${r.val} val clips to ${r.dir}`;
    } catch (e) { $('exportMsg').textContent = 'error: ' + (e.message || 'failed'); }
  });

  async function start() {
    try { updateCounts(await api('/api/admin/review/stats')); } catch (e) { if (e.auth) return showLogin(''); }
    next();
  }

  // boot
  if (token) enter(); else showLogin('');
})();
