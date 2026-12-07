/* Map page: incidents with a position, coloured by how significant they looked. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const COLORS = ['#8b98a8', '#4fc3f7', '#ffb74d', '#ff5f5f'];
  const APPROX = { street: 'somewhere along this street', place: 'at this landmark', block: 'about this block' };
  const pad = (n) => String(n).padStart(2, '0');
  const dayOf = (ts) => { const d = new Date(ts * 1000); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
  const params = new URL(location.href).searchParams;
  let day = /^\d{4}-\d{2}-\d{2}$/.test(params.get('day') || '') ? params.get('day') : '';
  let days = 0;                           // 0 = today (or the day in the link)
  let focus = +params.get('i') || 0;      // incident to open on arrival
  let seq = 0;
  const markers = new Map();

  const map = L.map('map', { zoomControl: true, attributionControl: true }).setView(...(() => { const c = (document.body.dataset.centre || '').split(',').map(Number); return c.length === 3 && c.every(Number.isFinite) ? [[c[0], c[1]], c[2]] : [[0, 0], 2]; })());
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 18, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" rel="noopener">OpenStreetMap</a> contributors',
  }).addTo(map);
  const layer = L.layerGroup().addTo(map);

  function popupHtml(i, cats) {
    const approx = APPROX[i.geo_precision];
    return `<b>${S.esc(i.title || 'Incident')}</b><br>` +
      `<span class="pm">${S.fmtTime(i.started_at, true)}${cats[i.category] ? ' · ' + S.esc(cats[i.category]) : ''}</span><br>` +
      `<span class="pm">⌖ ${S.esc(i.location)}${approx ? ' — position is approximate, ' + approx : ''}</span>` +
      (i.summary ? `<br>${S.esc(i.summary)}` : '') +
      `<br><a href="/i/${i.id}">Recordings and details →</a>`;
  }

  function listHtml(i, cats, pinned) {
    const sev = Math.max(0, Math.min(3, i.severity | 0));
    return `<article class="inc sev-${sev}${pinned ? '' : ' nopin'}" data-id="${i.id}">
      <div class="inc-top"><span class="inc-title">${S.esc(i.title || 'Untitled incident')}</span>
        <span class="inc-time">${S.fmtTime(i.started_at, days > 1 || !!day)}</span></div>
      ${i.location && !S.NO_PLACE.test(i.location) ? `<div class="where">⌖ ${S.esc(i.location)}</div>` : ''}
      ${pinned ? '' : `<div class="where"><a href="/i/${i.id}">details →</a></div>`}
    </article>`;
  }

  function select(id, pan) {
    const m = markers.get(id);
    if (!m) return;
    document.querySelectorAll('.map-list .inc.sel').forEach((e) => e.classList.remove('sel'));
    const row = document.querySelector(`.map-list .inc[data-id="${id}"]`);
    if (row) row.classList.add('sel');
    if (pan) map.setView(m.getLatLng(), Math.max(map.getZoom(), 14));
    m.openPopup();
  }

  async function load() {
    const mine = ++seq;
    let d;
    try {
      d = await S.api('/api/map', days ? { days } : { day: day || dayOf(Date.now() / 1000) });
    } catch (e) {
      if (mine === seq) $('list').innerHTML = `<div class="empty-state">Error: ${S.esc(e.message)}</div>`;
      return;
    }
    if (mine !== seq) return;
    const cats = d.categories || {};
    const all = d.incidents || [];
    const pinned = all.filter((i) => i.lat != null && i.lon != null);
    const rest = all.filter((i) => i.lat == null || i.lon == null);
    layer.clearLayers(); markers.clear();
    // draw the least significant first so the important pins sit on top
    [...pinned].sort((a, b) => (a.severity - b.severity) || (a.started_at - b.started_at)).forEach((i) => {
      const sev = Math.max(0, Math.min(3, i.severity | 0));
      const rough = i.geo_precision === 'street';
      const m = L.circleMarker([i.lat, i.lon], {
        radius: 7 + sev * 2, color: rough ? COLORS[sev] : '#0b0f14', weight: rough ? 2 : 1.5, dashArray: rough ? '4 3' : null,
        fillColor: COLORS[sev], fillOpacity: rough ? 0.25 : 0.9,
      }).bindPopup(popupHtml(i, cats), { maxWidth: 300 });
      m.on('click', () => select(i.id, false));
      m.addTo(layer);
      markers.set(i.id, m);
    });
    $('count').textContent = all.length
      ? `${pinned.length} of ${all.length} incident${all.length === 1 ? '' : 's'} on the map`
      : '';
    $('list').innerHTML = all.length
      ? pinned.map((i) => listHtml(i, cats, true)).join('') +
        (rest.length ? `<h3>No position (${rest.length})</h3>` + rest.map((i) => listHtml(i, cats, false)).join('') : '')
      : `<div class="empty-state">${days ? 'No incidents in this period.' : 'No incidents yet for this day.'}</div>`;
    if (focus && markers.has(focus)) { select(focus, true); focus = 0; }
    else if (pinned.length) map.fitBounds(L.latLngBounds(pinned.map((i) => [i.lat, i.lon])).pad(0.25), { maxZoom: 13 });
  }

  $('list').addEventListener('click', (e) => {
    if (e.target.closest('a')) return;
    const row = e.target.closest('.inc[data-id]');
    if (row && !row.classList.contains('nopin')) { select(+row.dataset.id, true); $('map').scrollIntoView({ block: 'nearest' }); }
  });
  $('range').addEventListener('click', (e) => {
    const b = e.target.closest('button[data-days]');
    if (!b) return;
    document.querySelectorAll('#range button').forEach((x) => x.classList.toggle('active', x === b));
    days = +b.dataset.days; day = '';
    history.replaceState(null, '', '/map');
    load();
  });

  if (day) {      // a link from the Today page: that one day
    const first = document.querySelector('#range button[data-days="0"]');
    if (day !== dayOf(Date.now() / 1000)) {
      const [y, m, dd] = day.split('-').map(Number);
      first.textContent = new Date(y, m - 1, dd).toLocaleDateString([], { month: 'short', day: 'numeric' });
    }
  }
  S.applyBranding();
  load();
  setInterval(() => { if (!document.hidden && !day) load(); }, 5 * 60 * 1000);
})();
