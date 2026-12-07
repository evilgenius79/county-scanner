(async () => {
  S.applyBranding();
  const id = location.pathname.split('/').pop();
  let token = '';
  try { token = localStorage.getItem('scanner_admin_token') || ''; } catch (e) { /* storage blocked */ }
  const adminApi = async (path, body) => {
    const r = await fetch(path, { method: body ? 'POST' : 'GET', headers: { 'X-Admin-Token': token, 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
    if (!r.ok) throw new Error('not allowed');
    return r.json();
  };
  try {
    let tx = null, owner = false;
    if (token) { try { tx = await adminApi('/api/admin/transmission/' + id); owner = true; } catch (e) { tx = null; } }
    if (!tx) tx = await S.api('/api/transmissions/' + id);
    const holder = document.getElementById('tx'); holder.innerHTML = '';
    holder.append(S.txCard(tx, { withDate: true }));
    const seg = document.getElementById('segments');
    if (tx.segments && tx.segments.length) {
      seg.innerHTML = '<h2 style="margin-top:16px">Segments</h2>' + tx.segments.map((s) =>
        `<div><span class="t">${s.start.toFixed(1)}s – ${s.end.toFixed(1)}s</span>${S.esc(s.text)}</div>`).join('');
    }
    const d = new Date(tx.started_at * 1000);
    document.getElementById('links').innerHTML =
      `<a href="/audio/${tx.id}" download>Download audio (${S.esc(tx.audio_format || '')})</a> · ` +
      `<a href="/archive?channel=${encodeURIComponent(tx.channel || '')}&system=${encodeURIComponent(tx.system || '')}">More from this channel</a> · ` +
      `<a href="/archive?since=${tx.started_at - 1800}&until=${tx.started_at + 1800}&order=asc#t${tx.id}">±30 minutes of traffic</a> · ` +
      `recorded ${d.toLocaleString()}` + S.reportBox('call', tx.id);
    if (owner) {                 // only the site owner sees this
      const box = document.createElement('div');
      box.className = 'owner-note owner-call';
      box.innerHTML = (tx.hidden ? 'Hidden: visitors cannot see or play this call. ' : 'Only you see this. ') +
        `<button type="button" id="ownerHide">${tx.hidden ? 'Show it to visitors again' : 'Hide this call from visitors'}</button>`;
      document.getElementById('tx').before(box);
      box.querySelector('button').addEventListener('click', async () => {
        try { await adminApi('/api/admin/transmission/' + tx.id, { hidden: !tx.hidden }); location.reload(); } catch (e) { box.append(' Could not save.'); }
      });
    }
  } catch (e) {
    document.getElementById('tx').innerHTML = `<div class="empty-state">Not found (${S.esc(e.message)})</div>`;
  }
})();
