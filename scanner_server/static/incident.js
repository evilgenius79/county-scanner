/* An incident's own page: what happened, where, and every recorded call that belongs to it. */
(async () => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const pad = (n) => String(n).padStart(2, '0');
  S.applyBranding();
  const id = location.pathname.split('/').pop();
  let token = '';
  try { token = localStorage.getItem('scanner_admin_token') || ''; } catch (e) { /* storage blocked */ }
  const adminApi = async (path, body) => {
    const r = await fetch(path, { method: body ? 'POST' : 'GET', headers: { 'X-Admin-Token': token, 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'not allowed');
    return d;
  };
  let i = null, owner = false;
  if (token) {                 // the site owner sees hidden incidents too, and gets the edit panel
    try { i = await adminApi('/api/admin/incident/' + id); owner = true; } catch (e) { i = null; }
  }
  try {
    if (!i) i = await S.api('/api/incidents/' + id);
  } catch (e) {
    $('inc').innerHTML = '<div class="empty-state">This incident could not be found. It may have been merged into another one. <a href="/today">See today\'s incidents</a></div>';
    return;
  }
  const cats = i.categories || {};
  const d = new Date(i.started_at * 1000);
  const day = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const sev = Math.max(0, Math.min(3, i.severity | 0));
  const tags = [];
  if (cats[i.category]) tags.push(`<span class="tag cat cat-${S.esc(i.category)}">${S.esc(cats[i.category])}</span>`);
  if (i.location && !S.NO_PLACE.test(i.location)) {
    tags.push(i.lat != null
      ? `<a class="tag loc" href="/map?day=${day}&i=${i.id}" title="Show on the map">⌖ ${S.esc(i.location)}</a>`
      : `<span class="tag loc">⌖ ${S.esc(i.location)}</span>`);
  }
  const when = d.toLocaleDateString([], { weekday: 'long', month: 'long', day: 'numeric', year: 'numeric' }) +
    ' at ' + d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  $('inc').innerHTML = `${owner && i.hidden ? '<div class="owner-note">Hidden: visitors cannot see this incident.</div>' : ''}<article class="inc sev-${sev}">
    <div class="inc-top"><span class="inc-title">${S.esc(i.title || 'Untitled incident')}</span>
      ${i.status === 'open' ? '<span class="open-dot">● ongoing</span>' : ''}</div>
    <div class="inc-when">${S.esc(when)}</div>
    ${tags.length ? `<div class="tags">${tags.join('')}</div>` : ''}
    ${i.summary ? `<div class="inc-sum">${S.esc(i.summary)}</div>` : ''}
    <div class="inc-actions"><a href="/today?day=${day}#inc-${i.id}">Everything from this day</a>${S.shareBtn('/i/' + i.id, i.title || 'Incident')}</div>
  </article>`;
  $('inc').insertAdjacentHTML('beforeend', S.alertsNudge('Want to know when something like this happens?'));
  $('links').innerHTML = S.reportBox('incident', i.id);
  if (owner) ownerPanel();
  const clips = i.clips || [];
  $('clipCount').textContent = clips.length
    ? `${clips.length} recorded call${clips.length === 1 ? '' : 's'}, oldest first` : 'No recordings are attached to this incident.';
  const holder = $('clips');
  holder.innerHTML = '';
  clips.forEach((c) => {
    const card = S.txCard(c, { withDate: false });
    if (c.hidden) card.querySelector('.foot').insertAdjacentHTML('afterbegin', '<span class="hidden-mark">hidden from visitors</span>');
    holder.append(card);
  });
  // the site owner's corrections: words, category, level, map pin, hide
  function ownerPanel() {
    const opt = (v, label, cur) => `<option value="${S.esc(v)}"${String(v) === String(cur) ? ' selected' : ''}>${S.esc(label)}</option>`;
    const edited = (i.edited || '').split(',').filter(Boolean);
    const all = i.clips || [];
    const callsHidden = all.length > 0 && all.every((c) => c.hidden);
    const el = document.createElement('section');
    el.className = 'panel owner-panel';
    el.innerHTML = `<h2>Edit this incident <span>only you see this</span></h2>
      <form id="ownerForm">
        <label>Title<input name="title" maxlength="200" value="${S.esc(i.title || '')}"></label>
        <label>Summary<textarea name="summary" rows="5" maxlength="4000">${S.esc(i.summary || '')}</textarea></label>
        <label>Location<input name="location" maxlength="300" value="${S.esc(i.location || '')}"></label>
        <div class="owner-row">
          <label>Kind<select name="category">${Object.entries(cats).map(([k, v]) => opt(k, v, i.category)).join('')}</select></label>
          <label>Level<select name="severity">${[[0, 'Routine'], [1, 'Minor'], [2, 'Significant'], [3, 'Major']].map(([k, v]) => opt(k, v, i.severity)).join('')}</select></label>
        </div>
        <label>Map pin (latitude, longitude; copy it from a map)<input name="pin" placeholder="40.1234, -85.5678" value="${i.lat != null ? i.lat.toFixed(5) + ', ' + i.lon.toFixed(5) : ''}"></label>
        <label class="owner-check"><input type="checkbox" name="hidden"${i.hidden ? ' checked' : ''}> Hide this incident from visitors, search engines and alerts</label>
        <label class="owner-check"><input type="checkbox" name="hide_calls"${callsHidden ? ' checked' : ''}> Also hide its recorded calls everywhere (Live, Archive, search, their own pages)</label>
        <div class="report-actions"><button type="submit" class="primary">Save</button>
          ${edited.length || i.pin_locked ? '<button type="button" id="ownerUnlock">Let the AI rewrite it again</button>' : ''}</div>
        <p class="hint" id="ownerMsg" role="status">${edited.length ? 'Corrected by hand (the AI leaves these alone): ' + S.esc(edited.join(', ')) + '. ' : ''}${i.pin_locked ? 'The pin was placed by hand.' : ''}</p>
      </form>`;
    $('inc').after(el);
    const form = el.querySelector('form'), msg = el.querySelector('#ownerMsg');
    const send = async (body) => {
      msg.classList.remove('err'); msg.textContent = 'Saving…';
      try { await adminApi('/api/admin/incident/' + i.id, body); location.reload(); }
      catch (err) { msg.classList.add('err'); msg.textContent = err.message; }
    };
    form.addEventListener('submit', (e) => {
      e.preventDefault();
      const body = { title: form.title.value, summary: form.summary.value, location: form.location.value,
        category: form.category.value, severity: Number(form.severity.value), hidden: form.hidden.checked };
      if (form.hide_calls.checked !== callsHidden) body.hide_calls = form.hide_calls.checked;
      const was = i.lat != null ? i.lat.toFixed(5) + ', ' + i.lon.toFixed(5) : '';
      const pin = form.pin.value.trim();
      if (pin !== was) {
        if (!pin) body.pin = null;
        else {
          const m = pin.match(/^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$/);
          if (!m) { msg.classList.add('err'); msg.textContent = 'Write the pin as latitude, longitude. For example 40.1234, -85.5678'; return; }
          body.pin = [Number(m[1]), Number(m[2])];
        }
      }
      send(body);
    });
    const unlock = el.querySelector('#ownerUnlock');
    if (unlock) unlock.addEventListener('click', () => send({ unlock: true }));
  }

  // playing one call after another, like listening to the incident unfold
  holder.addEventListener('ended', (e) => {
    const next = e.target.closest('.tx')?.nextElementSibling?.querySelector('audio');
    if (next) next.play().catch(() => {});
  }, true);
})();
