/* Archive page: faceted + full-text search with pagination. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const form = $('filters');
  const LIMIT = 25;
  let offset = 0, total = 0, facets = null, jumped = false;
  let seq = 0;                 // only the newest search may render
  let keepHash = true;         // the #t<id> jump target survives the first search only

  function params() {
    const fd = new FormData(form);
    const p = { q: fd.get('q'), system: fd.get('system'), group: fd.get('group'), channel: fd.get('channel'),
      device: fd.get('device'), has_transcript: fd.get('has_transcript'), min_duration: fd.get('min_duration'),
      order: fd.get('order'), limit: LIMIT, offset };
    if (fd.get('from')) p.since = new Date(fd.get('from')).getTime() / 1000;
    if (fd.get('to')) p.until = new Date(fd.get('to')).getTime() / 1000;
    return p;
  }

  function syncUrl() {
    const p = params(); delete p.limit; if (!offset) delete p.offset;
    const u = new URL(location.href); u.search = '';
    if (!keepHash) u.hash = '';
    Object.entries(p).forEach(([k, v]) => { if (v !== '' && v != null && v !== 'desc') u.searchParams.set(k, v); });
    history.replaceState(null, '', u);
  }

  function fromUrl() {
    const u = new URL(location.href);
    for (const [k, v] of u.searchParams) {
      if (k === 'since') form.from.value = toLocalInput(+v);
      else if (k === 'until') form.to.value = toLocalInput(+v);
      else if (k === 'offset') offset = Math.max(0, Math.floor(+v) || 0);
      else if (form.elements[k]) form.elements[k].value = v;
    }
  }
  function toLocalInput(ts) { const d = new Date(ts * 1000); if (isNaN(d)) return ''; d.setMinutes(d.getMinutes() - d.getTimezoneOffset()); return d.toISOString().slice(0, 16); }

  async function search() {
    const mine = ++seq;
    syncUrl(); keepHash = false;
    const res = $('results'); res.innerHTML = '<div class="empty-state"><span class="spin"></span>searching…</div>';
    try {
      const data = await S.api('/api/transmissions', params());
      if (mine !== seq) return;                           // a newer search has started
      total = data.total; res.innerHTML = '';
      if (!data.items.length) res.innerHTML = '<div class="empty-state">No recordings match.</div>';
      data.items.forEach((tx) => {
        const el = S.txCard(tx, { withDate: true, snippet: tx.snippet });
        const titleEl = el.querySelector('.title');
        titleEl.style.cursor = 'pointer';
        titleEl.title = 'filter by this channel';
        titleEl.addEventListener('click', (e) => {
          e.stopPropagation();
          form.system.value = tx.system || ''; fillGroups(); form.group.value = tx.grp || ''; fillChannels(); form.channel.value = tx.channel || '';
          offset = 0; search();
        });
        // Jump to that time of day in the chronological feed.
        const t = Math.round(tx.started_at);
        el.querySelector('.foot').insertAdjacentHTML('beforeend',
          `<a class="ctx" href="/archive?since=${t - 900}&until=${t + 900}&order=asc#t${tx.id}" title="See what else was on the air around this time">± 15 min</a>`);
        res.append(el);
      });
      $('count').textContent = `${total.toLocaleString()} recording${total === 1 ? '' : 's'}`;
      $('page').textContent = total ? `${offset + 1}–${Math.min(offset + LIMIT, total)}` : '';
      $('prev').disabled = offset === 0; $('next').disabled = offset + LIMIT >= total;
      jumpToHash();
    } catch (e) {
      if (mine !== seq) return;
      res.innerHTML = `<div class="empty-state">Error: ${S.esc(e.message)}</div>`;
    }
  }

  // Arriving with #t<id>: start on whichever page of the results holds that call.
  async function seekHash() {
    const m = /^#t(\d+)$/.exec(location.hash);
    if (!m) return;
    try {
      const tx = await S.api('/api/transmissions/' + m[1]);
      const p = params(); p.limit = 1; p.offset = 0;
      if (p.order === 'asc') p.until = tx.started_at; else p.since = tx.started_at;
      const n = (await S.api('/api/transmissions', p)).total;   // matches up to and including the target
      if (n > 0) offset = Math.floor((n - 1) / LIMIT) * LIMIT;
    } catch (e) { /* fall back to the page the URL asked for */ }
  }

  // When arrived from a "jump to this moment" click, scroll to and highlight that call once.
  function jumpToHash() {
    if (jumped) return;
    const m = /^#t(\d+)$/.exec(location.hash);
    if (!m) return;
    const card = $('results').querySelector(`[data-id="${m[1]}"]`);
    if (card) { jumped = true; card.classList.add('tx-focus'); card.scrollIntoView({ block: 'center', behavior: 'smooth' }); }
  }

  function fill(sel, items, current) {
    const cur = current ?? sel.value;
    sel.innerHTML = '<option value="">All</option>' + items.map((n) => `<option value="${S.esc(n)}">${S.esc(n)}</option>`).join('');
    if ([...sel.options].some((o) => o.value === cur)) sel.value = cur;
  }
  function fillGroups() {
    const sys = form.system.value;
    fill(form.group, uniq(facets.groups.filter((g) => !sys || g.system === sys).map((g) => g.name)));
  }
  function fillChannels() {
    const sys = form.system.value, grp = form.group.value;
    fill(form.channel, uniq(facets.channels.filter((c) => (!sys || c.system === sys) && (!grp || c.grp === grp)).map((c) => c.name)));
  }
  const uniq = (a) => [...new Set(a)];

  async function loadFacets() {
    facets = await S.api('/api/facets');
    fill(form.system, facets.systems.map((s) => s.name));
    fillGroups(); fillChannels();
  }

  async function loadStats() {
    const s = await S.api('/api/stats');
    $('stats').innerHTML = [
      [s.total.toLocaleString(), 'recordings'],
      [S.fmtDur(s.total_seconds), 'total air time'],
      [s.last_24h.toLocaleString(), 'last 24 hours'],
      [s.pending_transcripts, 'awaiting transcript'],
      [s.first_recording ? new Date(s.first_recording * 1000).toLocaleDateString() : '–', 'archive since'],
    ].map(([v, l]) => `<div class="stat"><div class="v">${v}</div><div class="l">${l}</div></div>`).join('');
    const tb = $('top').querySelector('tbody');
    tb.innerHTML = s.top_channels.map((c) => `<tr><td><a href="#" data-sys="${S.esc(c.system)}" data-grp="${S.esc(c.grp)}" data-ch="${S.esc(c.channel)}" style="color:${S.chanColor(c.system, c.channel)}">${S.esc(c.channel || '(unnamed)')}</a></td><td>${S.esc(c.system)}</td><td class="n">${c.n}</td><td class="n">${S.fmtDur(c.secs)}</td></tr>`).join('') || '<tr><td colspan="4" class="hint">nothing yet</td></tr>';
    tb.querySelectorAll('a').forEach((a) => a.addEventListener('click', (e) => {
      e.preventDefault(); form.system.value = a.dataset.sys; fillGroups(); form.group.value = a.dataset.grp; fillChannels(); form.channel.value = a.dataset.ch; offset = 0; search();
    }));
  }

  form.addEventListener('submit', (e) => { e.preventDefault(); offset = 0; search(); });
  form.system.addEventListener('change', () => { fillGroups(); fillChannels(); });
  form.group.addEventListener('change', fillChannels);
  $('reset').addEventListener('click', () => { form.reset(); offset = 0; fillGroups(); fillChannels(); search(); });
  $('prev').addEventListener('click', () => { offset = Math.max(0, offset - LIMIT); search(); });
  $('next').addEventListener('click', () => { offset += LIMIT; search(); });

  (async () => {
    S.applyBranding();
    fromUrl();
    await loadFacets().catch(() => {});
    fromUrl();
    loadStats().catch(() => {});
    await seekHash();
    search();
  })();
})();
