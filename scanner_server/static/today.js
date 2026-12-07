/* Today page: the AI-written summary for a day, a week or a month, and the incidents behind it. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const pad = (n) => String(n).padStart(2, '0');
  const dayStr = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const parseDay = (s) => { const [y, m, d] = s.split('-').map(Number); return new Date(y, m - 1, d); };
  const today = () => dayStr(new Date());
  const NOUN = { day: 'day', week: 'week', month: 'month' };
  let mode = 'day';            // day | week | month
  let day = today();           // the day shown, or any day inside the week or month shown
  let seq = 0;                 // only the newest load may render

  // first day of the week (Sunday) or month that holds a day
  function startOf(m, s) {
    const d = parseDay(s);
    if (m === 'week') d.setDate(d.getDate() - d.getDay());
    if (m === 'month') d.setDate(1);
    return dayStr(d);
  }
  function endOf(m, s) {
    const d = parseDay(startOf(m, s));
    if (m === 'week') d.setDate(d.getDate() + 6);
    if (m === 'month') { d.setMonth(d.getMonth() + 1); d.setDate(0); }
    return dayStr(d);
  }
  function title() {
    const a = parseDay(startOf(mode, day));
    if (mode === 'day') return a.toLocaleDateString([], { weekday: 'long', month: 'long', day: 'numeric', year: 'numeric' });
    if (mode === 'month') return a.toLocaleDateString([], { month: 'long', year: 'numeric' });
    const b = parseDay(endOf(mode, day));
    const md = { month: 'long', day: 'numeric' };
    return `Week of ${a.toLocaleDateString([], md)} – ` +
      (a.getMonth() === b.getMonth() ? b.getDate() : b.toLocaleDateString([], md)) + `, ${b.getFullYear()}`;
  }

  function fromUrl() {
    const p = new URL(location.href).searchParams;
    const ok = (d) => d && /^\d{4}-\d{2}-\d{2}$/.test(d) && !isNaN(parseDay(d));
    if (ok(p.get('week'))) { mode = 'week'; day = p.get('week'); }
    else if (/^\d{4}-\d{2}$/.test(p.get('month') || '')) { mode = 'month'; day = p.get('month') + '-01'; }
    else if (ok(p.get('day'))) day = p.get('day');
    if (day > today()) day = today();
  }
  function shift(n) {
    const d = parseDay(startOf(mode, day));
    if (mode === 'day') d.setDate(d.getDate() + n);
    if (mode === 'week') d.setDate(d.getDate() + 7 * n);
    if (mode === 'month') d.setMonth(d.getMonth() + n);
    go(dayStr(d));
  }
  function go(d, m) {
    if (m) mode = m;
    if (startOf(mode, d) > today()) return;
    day = d > today() ? today() : d;
    const u = new URL(location.href); u.search = ''; u.hash = '';
    if (mode === 'week') u.searchParams.set('week', startOf('week', day));
    else if (mode === 'month') u.searchParams.set('month', day.slice(0, 7));
    else if (day !== today()) u.searchParams.set('day', day);
    history.replaceState(null, '', u);
    load();
  }

  function tagsHtml(i, cats, d) {
    const tags = [];
    if (cats[i.category]) tags.push(`<span class="tag cat cat-${S.esc(i.category)}">${S.esc(cats[i.category])}</span>`);
    if (i.location && !S.NO_PLACE.test(i.location)) {
      tags.push(i.lat != null
        ? `<a class="tag loc" href="/map?day=${d}&i=${i.id}" title="Show on the map">⌖ ${S.esc(i.location)}</a>`
        : `<span class="tag loc">⌖ ${S.esc(i.location)}</span>`);
    }
    return tags.length ? `<div class="tags">${tags.join('')}</div>` : '';
  }

  function incidentHtml(i, cats) {
    const clips = (i.clips || []).map((c) =>
      `<a href="/t/${c.id}" title="${S.esc(c.channel || '')}">${S.fmtTime(c.started_at)}</a>`).join('');
    const sev = Math.max(0, Math.min(3, i.severity | 0));
    return `<article class="inc sev-${sev}" id="inc-${i.id}">
      <div class="inc-top"><span class="inc-title">${S.esc(i.title || 'Untitled incident')}</span>
        ${i.status === 'open' ? '<span class="open-dot">● ongoing</span>' : ''}
        <span class="inc-time">${S.fmtTime(i.started_at)}</span></div>
      ${tagsHtml(i, cats, day)}
      ${i.summary ? `<div class="inc-sum">${S.esc(i.summary)}</div>` : ''}
      ${clips ? `<div class="inc-clips"><span>${i.clips.length} recording${i.clips.length === 1 ? '' : 's'}:</span>${clips}</div>` : ''}
      <div class="inc-actions"><a href="/i/${i.id}">Listen to this incident</a>${S.shareBtn('/i/' + i.id, i.title || 'Incident')}</div>
    </article>`;
  }

  // an incident in a week or month view: dated, and linked to its day for the recordings
  function periodIncidentHtml(i, cats) {
    const d = dayStr(new Date(i.started_at * 1000));
    const sev = Math.max(0, Math.min(3, i.severity | 0));
    return `<article class="inc sev-${sev}">
      <div class="inc-top"><a class="inc-title" href="/i/${i.id}">${S.esc(i.title || 'Untitled incident')}</a>
        <span class="inc-time">${S.fmtTime(i.started_at, true)}</span></div>
      ${tagsHtml(i, cats, d)}
      ${i.summary ? `<div class="inc-sum">${S.esc(i.summary)}</div>` : ''}
      <div class="inc-actions">${S.shareBtn('/i/' + i.id, i.title || 'Incident')}</div>
    </article>`;
  }

  function summaryHtml(s, empty) {
    if (!s) return `<div class="empty-state">${empty}</div>`;
    const going = mode === 'day' ? 'Day in progress' : `${mode === 'week' ? 'Week' : 'Month'} in progress`;
    return `<div class="summary-text">${S.esc(s.text)}</div>` +
      `<div class="summary-meta">${s.final ? 'Written' : going + ' · last updated'} ${S.fmtTime(s.created_at, true)}</div>`;
  }

  function fail(e) {
    $('summary').innerHTML = `<div class="empty-state">Error: ${S.esc(e.message)}</div>`;
    $('incidents').innerHTML = ''; $('incCount').textContent = '';
  }

  function fillPicker(values, label) {
    const pick = $('dayPick');
    pick.hidden = values.length < 2;
    pick.setAttribute('aria-label', `Jump to a ${NOUN[mode]}`);
    pick.innerHTML = `<option value="">Jump to a ${NOUN[mode]}…</option>` + values.map((x) =>
      `<option value="${S.esc(x)}">${S.esc(label(x))}</option>`).join('');
  }

  async function loadDay(mine) {
    let d;
    try { d = await S.api('/api/today', { day }); } catch (e) { if (mine === seq) fail(e); return; }
    if (mine !== seq) return;
    const list = d.incidents || [];
    $('summary').innerHTML = summaryHtml(d.summary,
      !d.enabled && !list.length ? 'Daily summaries are not switched on yet.'
        : list.length ? 'The summary has not been written yet.'
          : day === today() ? 'Nothing notable has been heard yet today.' : 'No summary for this day.');
    $('incCount').textContent = list.length ? `${list.length} incident${list.length === 1 ? '' : 's'}` : '';
    $('incidents').innerHTML = list.map((i) => incidentHtml(i, d.categories || {})).join('');
    if (location.hash && !load.jumped) {            // arriving from the map: go to that incident once
      const el = document.getElementById(location.hash.slice(1));
      if (el) { load.jumped = true; el.classList.add('inc-hit'); el.scrollIntoView({ block: 'center' }); }
    }
    fillPicker(d.days || [], (x) => parseDay(x).toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' }));
  }

  async function loadPeriod(mine) {
    let d;
    try { d = await S.api('/api/summary', { kind: mode, start: startOf(mode, day) }); } catch (e) { if (mine === seq) fail(e); return; }
    if (mine !== seq) return;
    const cats = d.categories || {};
    const st = d.stats || { transmissions: 0, incidents: 0, by_category: [] };
    $('summary').innerHTML = summaryHtml(d.summary,
      !d.enabled && !st.incidents ? 'Summaries are not switched on yet.'
        : st.incidents ? `The summary for this ${mode} has not been written yet.`
          : `Nothing was recorded for this ${mode}.`);
    const list = d.incidents || [];
    $('incCount').textContent = st.incidents
      ? `${st.incidents} incident${st.incidents === 1 ? '' : 's'} this ${mode}` +
        (list.length ? ` · the ${list.length} most significant ${list.length === 1 ? 'is' : 'are'} below` : '')
      : '';
    $('incidents').innerHTML = list.map((i) => periodIncidentHtml(i, cats)).join('');
    const arrests = d.arrests || [];
    $('arrestsTitle').textContent = `Arrests heard this ${mode}` + (arrests.length ? ` (${arrests.length})` : '');
    $('arrests').innerHTML = arrests.map((a) => {
      const where = a.location && !S.NO_PLACE.test(a.location) ? ` · ⌖ ${S.esc(a.location)}` : '';
      return `<div class="arrest"><span class="when">${S.fmtTime(a.started_at, true)}</span>
        <div><a href="/i/${a.id}">${S.esc(a.custody_note || a.title || 'Person taken into custody')}</a>
        <div class="what">${a.custody_note ? S.esc(a.title) : ''}${where}</div></div></div>`;
    }).join('') || `<p class="hint" style="margin:0">No arrests were heard on the radio this ${mode}.</p>`;
    const rows = [`<tr><td>Radio calls recorded</td><td>${st.transmissions.toLocaleString()}</td></tr>`,
      `<tr><td>Incidents</td><td>${st.incidents.toLocaleString()}</td></tr>`]
      .concat(st.by_category.map((c) => `<tr class="sub"><td>${S.esc(cats[c.category] || c.category)}</td><td>${c.n}</td></tr>`));
    $('stats').innerHTML = `<table class="stat-table">${rows.join('')}</table>`;
    $('days').innerHTML = (d.days || []).map((x) =>
      `<a href="/today?day=${x.day}">${S.esc(parseDay(x.day).toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' }))}` +
      `<span>${x.incidents} incident${x.incidents === 1 ? '' : 's'}</span></a>`).join('') ||
      '<p class="hint">No daily summaries in this period.</p>';
    fillPicker(d.periods || [], (x) => mode === 'month'
      ? parseDay(x).toLocaleDateString([], { month: 'long', year: 'numeric' })
      : 'Week of ' + parseDay(x).toLocaleDateString([], { month: 'short', day: 'numeric' }));
  }

  function load() {
    const mine = ++seq;
    $('dayTitle').textContent = title();
    const next = parseDay(startOf(mode, day));
    if (mode === 'day') next.setDate(next.getDate() + 1);
    if (mode === 'week') next.setDate(next.getDate() + 7);
    if (mode === 'month') next.setMonth(next.getMonth() + 1);
    $('nextDay').disabled = dayStr(next) > today();
    $('prevDay').title = `Previous ${NOUN[mode]}`; $('nextDay').title = `Next ${NOUN[mode]}`;
    document.querySelectorAll('#mode button').forEach((b) => b.classList.toggle('active', b.dataset.mode === mode));
    $('periodSide').hidden = mode === 'day';
    $('arrestsPanel').hidden = mode === 'day';
    return mode === 'day' ? loadDay(mine) : loadPeriod(mine);
  }

  $('prevDay').addEventListener('click', () => shift(-1));
  $('nextDay').addEventListener('click', () => shift(1));
  $('dayPick').addEventListener('change', (e) => { if (e.target.value) go(e.target.value); });
  $('mode').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-mode]');
    if (b && b.dataset.mode !== mode) go(day, b.dataset.mode);
  });

  S.applyBranding();
  fromUrl();
  load();
  setInterval(() => { if (!document.hidden && startOf(mode, day) === startOf(mode, today())) load(); }, 5 * 60 * 1000);
})();
