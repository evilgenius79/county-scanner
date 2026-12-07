/* Ask page: a visitor's plain-English question, answered from the archive by the server. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  let busy = false;
  let token = '';
  try { token = localStorage.getItem('scanner_admin_token') || ''; } catch (e) { /* storage blocked */ }

  // "clip 12345" in an answer becomes a link to that recording
  const linkClips = (text) => S.esc(text).replace(/\*\*([^*\n]+)\*\*/g, '<b>$1</b>').replace(/\bclips? #?(\d{1,9})\b/g, (m, id) => `<a href="/t/${id}">${m}</a>`)
    .replace(/(<a href="\/t\/\d+">[^<]*<\/a>(?:,| and) )(\d{3,9})\b/g, '$1<a href="/t/$2">$2</a>');

  async function ask(q) {
    q = q.trim();
    if (busy || q.length < 5) return;
    busy = true; $('askGo').disabled = true;
    const box = document.createElement('div');
    box.className = 'qa';
    box.innerHTML = `<div class="q">${S.esc(q)}</div><div class="a wait"><span class="spin"></span>Looking through the archive…</div>`;
    $('thread').prepend(box);
    const a = box.querySelector('.a');
    try {
      const headers = { 'Content-Type': 'application/json' };
      if (token) headers['X-Admin-Token'] = token;
      const r = await fetch('/api/ask', { method: 'POST', headers, body: JSON.stringify({ question: q }) });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || (r.status === 429 ? 'Too many requests. Try again in a minute.' : 'Something went wrong.'));
      a.className = 'a';
      a.innerHTML = linkClips(d.answer || 'No answer came back.');
      $('askQ').value = '';
    } catch (e) {
      a.className = 'a err';
      a.textContent = e.message;
    }
    busy = false; $('askGo').disabled = false;
  }

  $('askForm').addEventListener('submit', (e) => { e.preventDefault(); ask($('askQ').value); });
  $('examples').addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (b) { $('askQ').value = b.textContent; ask(b.textContent); }
  });

  S.applyBranding();
  S.api('/api/ask').then((d) => {
    if (!d.enabled) {
      $('askGo').disabled = true; $('askQ').disabled = true;
      $('askInfo').textContent = 'Questions are switched off at the moment.';
    } else {
      $('askInfo').textContent = `Up to ${d.per_hour} questions an hour.`;
    }
  }).catch(() => {});
})();
