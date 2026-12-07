/* Shared helpers: formatting, transmission cards, API access. */
(function (global) {
  'use strict';

  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function fmtTime(ts, withDate) {
    if (!ts) return '';
    const d = new Date(ts * 1000);
    const t = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    if (!withDate) return t;
    return d.toLocaleDateString([], { month: 'short', day: 'numeric' }) + ' ' + t;
  }
  function fmtDur(s) {
    if (s == null) return '';
    s = Math.round(s);
    return s >= 60 ? `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s` : `${s}s`;
  }
  function fmtFreq(mhz) { return mhz == null ? '' : mhz.toFixed(4) + ' MHz'; }
  function hash(s) { let h = 0; for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0; return Math.abs(h); }
  function chanColor(system, channel, s = 70, l = 60) {
    const key = (system || '') + '|' + (channel || '');
    if (!key.replace('|', '')) return 'hsl(200 10% 55%)';
    return `hsl(${hash(key) % 360} ${s}% ${l}%)`;
  }
  function label(tx) {
    return tx.channel || (tx.freq_mhz != null ? fmtFreq(tx.freq_mhz) : (tx.tgid ? 'TGID ' + tx.tgid : 'Unknown'));
  }

  // Which receiver caught this call, shown only for the extra receivers (the main scanner needs no label).
  // plu = SAFE-T P25 receiver, air = airband, dmr = DMR/NXDN. Returns {code, title} or null.
  const DEVICES = {
    'sdr-p25': { code: 'plu', title: 'PlutoSDR — SAFE-T P25' },
    'sdr-bus': { code: 'bus', title: 'School buses — Pluto DMR' },
    'sdr-air': { code: 'air', title: 'Airband SDR' },
    'sdr-dmr': { code: 'dmr', title: 'DMR/NXDN SDR' },
  };
  function device(source) { return DEVICES[source] || null; }

  // Call types the Claude pass assigns; the quiet ones get no chip.
  const CATEGORIES = { traffic_stop: 'Traffic stop', crash: 'Crash', fire: 'Fire', medical: 'Medical',
    law_enforcement: 'Law enforcement', welfare_check: 'Welfare check', alarm: 'Alarm', hazard: 'Hazard',
    weather: 'Weather' };
  const NO_PLACE = /\b(not given|unknown|unclear|no location)\b/i;
  function aiTagsHtml(tx) {
    const out = [];
    if (CATEGORIES[tx.ai_category]) out.push(`<span class="tag cat cat-${esc(tx.ai_category)}">${esc(CATEGORIES[tx.ai_category])}</span>`);
    if (tx.ai_location && !NO_PLACE.test(tx.ai_location)) out.push(`<span class="tag loc" title="Location heard in the call (AI-extracted, may be wrong)">⌖ ${esc(tx.ai_location)}</span>`);
    if (tx.ai_flag) out.push('<span class="tag flag" title="The AI check thinks this transcript may not match the audio">unclear audio</span>');
    return out.join('');
  }

  function transcriptHtml(tx, snippet) {
    const st = tx.transcript_status;
    if (tx.transcript && tx.ai_text && !snippet) {
      // the corrected text is shown; the speech-to-text original stays one tap away
      return `<div class="text">${esc(tx.ai_text)}</div>` +
        `<details class="orig"><summary>AI-corrected · show original</summary><div class="text raw">${esc(tx.transcript)}</div></details>`;
    }
    if (tx.transcript) return `<div class="text">${snippet ? snippet : esc(tx.transcript)}</div>`;
    if (st === 'queued' || st === 'pending' || st === 'running') return `<div class="text pending"><span class="spin"></span>transcribing…</div>`;
    if (st === 'error') return `<div class="text empty">transcription failed</div>`;
    if (st === 'disabled') return ``;
    return `<div class="text empty">no transcript</div>`;
  }

  // ---- sharing: a "Share" button on every call and incident ----
  const SHARE_ICON = '<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" d="M12 15V3m0 0L7.5 7.5M12 3l4.5 4.5M5 12v7a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-7"/></svg>';
  function shareBtn(path, title) {
    return `<button type="button" class="share-btn" data-share="${esc(path)}" data-title="${esc(title || '')}">${SHARE_ICON}<span>Share</span></button>`;
  }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch (e) { /* older browser or no permission */ }
    const t = document.createElement('textarea');
    t.value = text; t.style.position = 'fixed'; t.style.opacity = '0';
    document.body.append(t); t.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
    t.remove();
    return ok;
  }
  function closeShare() {
    const m = document.querySelector('.share-menu');
    if (m) m.remove();
  }
  function flash(btn, text) {
    const s = btn.querySelector('span');
    if (!s) return;
    s.textContent = text;
    clearTimeout(btn._t);
    btn._t = setTimeout(() => { s.textContent = 'Share'; }, 2200);
  }
  async function share(btn) {
    const url = new URL(btn.dataset.share, location.origin).href;
    const title = btn.dataset.title || document.title;
    // phones and tablets have their own share sheet (messages, Facebook, and so on)
    if (navigator.share && window.matchMedia('(pointer: coarse)').matches) {
      try { await navigator.share({ title, url }); return; } catch (e) { if (e && e.name === 'AbortError') return; }
    }
    const open = document.querySelector('.share-menu');
    closeShare();
    if (open && open._for === btn) return;
    const menu = document.createElement('div');
    menu.className = 'share-menu'; menu._for = btn;
    menu.innerHTML = '<button type="button" data-act="copy">Copy link</button>' +
      `<a target="_blank" rel="noopener" href="https://www.facebook.com/sharer/sharer.php?u=${encodeURIComponent(url)}">Share on Facebook</a>` +
      `<a target="_blank" rel="noopener" href="https://twitter.com/intent/tweet?url=${encodeURIComponent(url)}&text=${encodeURIComponent(title)}">Share on X</a>` +
      `<a href="mailto:?subject=${encodeURIComponent(title)}&body=${encodeURIComponent(url)}">Send by email</a>`;
    menu.addEventListener('click', async (e) => {
      if (e.target.dataset.act === 'copy') flash(btn, (await copyText(url)) ? 'Link copied' : 'Could not copy');
      closeShare();
    });
    document.body.append(menu);
    const r = btn.getBoundingClientRect();
    const left = Math.max(8, Math.min(r.left + window.scrollX, window.scrollX + document.documentElement.clientWidth - menu.offsetWidth - 8));
    const below = r.bottom + menu.offsetHeight + 8 < window.innerHeight;
    menu.style.left = left + 'px';
    menu.style.top = (below ? r.bottom + window.scrollY + 4 : r.top + window.scrollY - menu.offsetHeight - 4) + 'px';
  }
  document.addEventListener('click', (e) => {
    const btn = e.target.closest ? e.target.closest('.share-btn') : null;
    if (btn) { e.preventDefault(); e.stopPropagation(); share(btn); return; }
    if (!(e.target.closest && e.target.closest('.share-menu'))) closeShare();
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeShare(); });

  // ---- a nudge to turn alerts on, shown only where this browser has not already done so ----
  function alertsOn() {
    try { return !!localStorage.getItem('scanner_alert_prefs'); } catch (e) { return false; }
  }
  function alertsNudge(text) {
    if (alertsOn() || !('PushManager' in window || /iPhone|iPad|iPod/.test(navigator.userAgent))) return '';
    return `<a class="alerts-nudge" href="/alerts"><svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" d="M6 9a6 6 0 1 1 12 0c0 6 2.5 7 2.5 7h-17S6 15 6 9m4 10a2 2 0 0 0 4 0"/></svg><span>${esc(text)}</span><b>Turn on alerts</b></a>`;
  }

  // ---- "Report a problem with this page": a small form that sends the report to the site owner ----
  function reportBox(kind, id) {
    return `<div class="report" data-kind="${esc(kind)}" data-id="${Number(id)}">
      <button type="button" class="report-open">Report a problem with this page</button>
      <form class="report-form" hidden>
        <label>What is the problem?
          <select name="reason"><option value="wrong">Something here is wrong</option><option value="remove">I am named here and want it removed</option><option value="location">The location is wrong</option><option value="other">Something else</option></select></label>
        <label>Tell us more
          <textarea name="message" rows="3" maxlength="2000" required placeholder="What is wrong, and what would be right?"></textarea></label>
        <label>Email or phone, if you want a reply (optional)
          <input name="contact" maxlength="200" autocomplete="off"></label>
        <div class="report-actions"><button type="submit" class="primary">Send report</button><button type="button" class="report-cancel">Cancel</button></div>
        <p class="hint report-msg" role="status"></p>
      </form></div>`;
  }
  document.addEventListener('click', (e) => {
    const t = e.target;
    if (!t.closest) return;
    const box = t.closest('.report');
    if (!box) return;
    if (t.closest('.report-open')) { box.querySelector('form').hidden = false; t.closest('.report-open').hidden = true; box.querySelector('textarea').focus(); }
    if (t.closest('.report-cancel')) { box.querySelector('form').hidden = true; box.querySelector('.report-open').hidden = false; }
  });
  document.addEventListener('submit', async (e) => {
    const form = e.target.closest ? e.target.closest('.report-form') : null;
    if (!form) return;
    e.preventDefault();
    const box = form.closest('.report'), msg = form.querySelector('.report-msg'), btn = form.querySelector('[type=submit]');
    btn.disabled = true; msg.classList.remove('err'); msg.textContent = 'Sending…';
    try {
      const r = await fetch('/api/report', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind: box.dataset.kind, id: Number(box.dataset.id), reason: form.reason.value, message: form.message.value, contact: form.contact.value }) });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'The report could not be sent. Please try again.');
      box.innerHTML = '<p class="hint report-done">Thank you. The report has been sent to the person who runs this site.</p>';
    } catch (err) {
      msg.classList.add('err'); msg.textContent = err.message; btn.disabled = false;
    }
  });

  function txCard(tx, opts = {}) {
    const el = document.createElement('article');
    el.className = 'tx';
    el.dataset.id = tx.id;
    el.style.borderLeftColor = chanColor(tx.system, tx.channel);
    el._tx = { transcript: tx.transcript, transcript_status: tx.transcript_status, ai_text: tx.ai_text,
      ai_category: tx.ai_category, ai_location: tx.ai_location, ai_flag: tx.ai_flag };
    const dev = device(tx.source);
    const tags = [];
    if (tx.freq_mhz != null) tags.push(fmtFreq(tx.freq_mhz));
    if (tx.tgid) tags.push('TGID ' + tx.tgid);
    if (tx.site) tags.push('Site ' + tx.site);
    if (tx.modulation) tags.push(tx.modulation);
    if (tx.nac) tags.push('NAC ' + tx.nac);
    if (tx.ctcss) tags.push(tx.ctcss);
    if (tx.rssi_max) tags.push('RSSI ' + Math.round(tx.rssi_max * 100 / 1023) + '%');
    if (tx.source === 'vad') tags.push('audio-detected');
    // audio_path may be left out of public payloads; only an explicit "no audio" hides the player
    const hasAudio = tx.has_audio ?? (tx.audio_path === undefined || !!tx.audio_path);
    el.innerHTML = `
      <div class="head">
        <div class="title">${esc(label(tx))}<span class="sys">${esc([tx.system, tx.grp].filter(Boolean).join(' › '))}</span></div>
        <div class="time"><a href="/t/${tx.id}" title="permalink">${fmtTime(tx.started_at, opts.withDate)}</a> · ${fmtDur(tx.duration)}</div>
      </div>
      <div class="tags">${dev ? `<span class="tag dev dev-${dev.code}" title="${esc(dev.title)}">${dev.code}</span>` : ''}${tags.map((t) => `<span class="tag">${esc(t)}</span>`).join('')}<span class="ai-tags">${aiTagsHtml(tx)}</span></div>
      ${hasAudio ? `<audio controls preload="none" src="/audio/${tx.id}"></audio>` : ''}
      <div class="transcript">${transcriptHtml(tx, opts.snippet)}</div>
      <div class="foot"><span>#${tx.id}</span>${shareBtn('/t/' + tx.id, label(tx) + ' · ' + fmtTime(tx.started_at, true))}</div>`;
    return el;
  }

  function updateTranscript(el, msg) {
    const holder = el.querySelector('.transcript');
    if (!holder) return;
    // new speech-to-text: any earlier AI result belonged to the old text
    el._tx = { transcript: msg.transcript, transcript_status: msg.transcript_status };
    holder.innerHTML = transcriptHtml(el._tx);
    const ai = el.querySelector('.ai-tags'); if (ai) ai.innerHTML = '';
  }

  // The Claude pass finished for a clip already on screen: show the corrected text and its chips.
  function updateAi(el, msg) {
    const tx = Object.assign(el._tx || {}, { ai_text: msg.ai_text, ai_category: msg.ai_category,
      ai_location: msg.ai_location, ai_flag: msg.ai_flag });
    el._tx = tx;
    const open = !!el.querySelector('details.orig[open]');
    const holder = el.querySelector('.transcript');
    if (holder && tx.transcript) {
      holder.innerHTML = transcriptHtml(tx);
      if (open) { const d = holder.querySelector('details.orig'); if (d) d.open = true; }
    }
    const ai = el.querySelector('.ai-tags'); if (ai) ai.innerHTML = aiTagsHtml(tx);
  }

  async function api(path, params) {
    const url = new URL(path, location.origin);
    if (params) Object.entries(params).forEach(([k, v]) => { if (v !== '' && v != null) url.searchParams.set(k, v); });
    const r = await fetch(url);
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
    return r.json();
  }

  async function applyBranding() {
    try {
      const s = await api('/api/status');
      document.querySelectorAll('[data-site-name]').forEach((e) => (e.textContent = s.site_name));
      document.querySelectorAll('[data-site-subtitle]').forEach((e) => (e.textContent = s.site_subtitle));
      // a shared call or incident keeps the title the server gave it
      if (!('keepTitle' in document.body.dataset)) document.title = s.site_name + (document.body.dataset.page ? ' · ' + document.body.dataset.page : '');
      return s;
    } catch (e) { return null; }
  }

  global.S = { NO_PLACE, esc, fmtTime, fmtDur, fmtFreq, chanColor, label, device, txCard, shareBtn, alertsNudge, reportBox, updateTranscript, updateAi, api, applyBranding };
})(window);
