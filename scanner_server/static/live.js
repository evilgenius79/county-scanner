/* Live page: WebSocket feed, now-playing, live audio. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const MAX_FEED = 80;

  // ---------------- live audio ----------------
  // Two ways to play it. The stream (/live.mp3 in the phone's own audio player) keeps going with the screen
  // locked, in the background and over Bluetooth. The socket (PCM over the websocket, played by the page) is
  // the fallback when the stream is off or will not start.
  let listening = false, mode = null;                    // mode: 'stream' | 'socket' while listening
  // what the player does on real phones goes to the server's log: the only way to see why sound stopped
  const diagQ = []; let diagN = 0;
  const diagT0 = Date.now();
  function diag(what) {
    if (diagN++ > 70) return;
    diagQ.push(`+${Math.round((Date.now() - diagT0) / 1000)}s ${what}${document.hidden ? ' (hidden)' : ''}`);
    diagFlush();
  }
  function diagFlush() { while (diagQ.length && ws && ws.readyState === 1) ws.send(JSON.stringify({ diag: diagQ.shift() })); }
  let userPaused = false;                                // paused from the lock-screen button, not by the phone
  let streamOk = true;                                   // false once the stream has failed on this visit

  // --- the stream
  let player = null, sState = 'idle';                    // 'starting' | 'playing' | 'paused'
  let everPlayed = false, fails = 0, startTimer = 0, retryTimer = 0, watchTimer = 0, lastT = 0, lastMove = 0, steadySince = 0;
  function makePlayer() {
    player = new Audio(); player.preload = 'none';
    player.setAttribute('playsinline', '');
    player.addEventListener('playing', () => {
      if (!listening || mode !== 'stream') return;
      clearTimeout(startTimer);
      sState = 'playing'; everPlayed = true; userPaused = false; lastMove = steadySince = Date.now(); liveBtn();
      diag('playing');
    });
    player.addEventListener('pause', () => {            // the lock-screen button, a phone call, another app's sound
      if (!listening || mode !== 'stream' || sState !== 'playing') return;
      sState = 'paused'; liveBtn();
      diag(`pause user=${userPaused} t=${Math.round(player.currentTime)} online=${navigator.onLine}`);
    });
    player.addEventListener('play', () => {             // resumed from outside the page: what is buffered is old
      if (listening && mode === 'stream' && sState === 'paused') { diag('play after pause'); loadStream(); }
    });
    ['error', 'ended'].forEach((ev) => player.addEventListener(ev, () => {
      if (listening && mode === 'stream') diag(`${ev} code=${player.error ? player.error.code : ''} ${player.error ? player.error.message : ''} state=${sState}`);
      streamFail();
    }));
    ['stalled', 'waiting'].forEach((ev) => player.addEventListener(ev, () => { if (listening && mode === 'stream' && sState === 'playing') diag(ev); }));
    if ('mediaSession' in navigator) {
      const act = (name, fn) => { try { navigator.mediaSession.setActionHandler(name, fn); } catch (e) { /* not offered here */ } };
      act('play', () => { if (listening && mode === 'stream') loadStream(); });
      act('pause', () => { userPaused = true; if (player) player.pause(); });
      act('stop', () => { if (listening) toggleLive(); });
    }
  }
  function nowPlaying() {                                // what the lock screen shows
    if (!('mediaSession' in navigator) || !window.MediaMetadata || mode !== 'stream') return;
    const site = document.title.split(' · ')[0];
    try {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: current ? S.label(current) : 'Live radio', artist: site,
        artwork: [{ src: '/static/icon-512.png', sizes: '512x512', type: 'image/png' }],
      });
    } catch (e) { /* older browsers */ }
  }
  function loadStream() {
    clearTimeout(retryTimer); clearTimeout(startTimer);
    sState = 'starting'; liveBtn();
    player.src = '/live.mp3?t=' + Date.now();
    const p = player.play();
    if (p && p.catch) p.catch((e) => { diag('play() refused: ' + (e && e.name)); if (e && e.name === 'NotAllowedError') streamFail(); });
    startTimer = setTimeout(() => { diag('no sound after 12 s'); streamFail(); }, 12000);   // counts as a failure
    nowPlaying();
  }
  function streamFail() {
    if (!listening || mode !== 'stream' || sState === 'paused') return;
    clearTimeout(startTimer); clearTimeout(retryTimer);
    fails++;
    if (!everPlayed || fails > 6) { diag('giving up on the stream, using the socket'); useSocket(); return; }
    sState = 'starting'; liveBtn();
    retryTimer = setTimeout(loadStream, Math.min(15000, 1000 * Math.pow(2, fails - 1)));
  }
  function dropStream() {
    clearTimeout(startTimer); clearTimeout(retryTimer); clearInterval(watchTimer);
    sState = 'idle';
    if (player) { try { player.pause(); player.removeAttribute('src'); player.load(); } catch (e) { /* nothing loaded */ } }
  }
  function useStream() {
    mode = 'stream'; fails = 0; userPaused = false;
    diag('listen: stream');
    if (!player) makePlayer();
    loadStream();                                        // must start inside the tap
    send({ listening: true });
    clearInterval(watchTimer);
    watchTimer = setInterval(() => {                     // a stream that froze or fell behind is started again
      if (!listening || mode !== 'stream' || sState !== 'playing') return;
      const now = Date.now(), t = player.currentTime, buf = player.buffered;
      if (t !== lastT) { lastT = t; lastMove = now; }
      if (now - steadySince > 20000) fails = 0;
      const behind = buf.length ? buf.end(buf.length - 1) - t : 0;
      if (now - lastMove > 10000 || behind > 12) { diag(`restart: frozen ${Math.round((now - lastMove) / 1000)}s, behind ${Math.round(behind)}s`); loadStream(); }
    }, 4000);
  }

  // --- the socket (PCM int16 @ 16 kHz, played by the page)
  let actx = null, nextT = 0, sampleRate = 16000;
  const audioOk = () => actx && actx.state === 'running';
  function pcmFrame(buf) {
    if (!listening || mode !== 'socket' || !actx) return;
    if (!audioOk()) { nextT = 0; return; }               // suspended (iOS lock / call): nothing is playing, don't queue
    if (nextT - actx.currentTime > 0.5) return;          // a burst after a stall: drop what is late, never overlap
    const i16 = new Int16Array(buf.slice(0, buf.byteLength & ~1).buffer);   // copy: payload starts 1 byte in, so it is not 2-byte aligned
    const ab = actx.createBuffer(1, i16.length, sampleRate);
    const ch = ab.getChannelData(0);
    for (let i = 0; i < i16.length; i++) ch[i] = i16[i] / 32768;
    const src = actx.createBufferSource(); src.buffer = ab; src.connect(actx.destination);
    const now = actx.currentTime;
    if (nextT < now + 0.05) nextT = now + 0.12;          // (re)prime a small jitter buffer
    src.start(nextT); nextT += ab.duration;
  }
  // iPhone and iPad: sound made by the page obeys the ring/silent switch (recorded clips do not), so socket
  // audio was silent on a muted phone. Declaring it media playback, and keeping a silent clip playing, lifts that.
  const isApple = /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
  let hush = null;
  function silentWav() {
    const n = 8000, b = new DataView(new ArrayBuffer(44 + n));
    const str = (o, s) => { for (let i = 0; i < s.length; i++) b.setUint8(o + i, s.charCodeAt(i)); };
    str(0, 'RIFF'); b.setUint32(4, 36 + n, true); str(8, 'WAVEfmt '); b.setUint32(16, 16, true); b.setUint16(20, 1, true);
    b.setUint16(22, 1, true); b.setUint32(24, 8000, true); b.setUint32(28, 8000, true); b.setUint16(32, 1, true);
    b.setUint16(34, 8, true); str(36, 'data'); b.setUint32(40, n, true);
    for (let i = 0; i < n; i++) b.setUint8(44 + i, 128);
    return URL.createObjectURL(new Blob([b.buffer], { type: 'audio/wav' }));
  }
  function unmute(on) {
    if (!isApple) return;
    try { if (navigator.audioSession) navigator.audioSession.type = on ? 'playback' : 'auto'; } catch (e) { /* older iOS */ }
    if (on) {
      if (!hush) {
        hush = new Audio(silentWav()); hush.loop = true; hush.preload = 'auto';
        hush.setAttribute('playsinline', ''); hush.setAttribute('x-webkit-airplay', 'deny');
      }
      hush.play().catch(() => { });
    } else if (hush) { hush.pause(); }
  }
  function resumeAudio() { if (listening && mode === 'socket' && actx && !audioOk()) { unmute(true); actx.resume().catch(() => { }); } }
  function useSocket() {                                 // also the way out of a stream that will not play
    dropStream();
    mode = 'socket'; streamOk = false;
    if (!actx) {
      try { actx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate }); } catch { actx = new (window.AudioContext || window.webkitAudioContext)(); }
      actx.addEventListener('statechange', liveBtn);
    }
    nextT = 0;
    unmute(true);
    actx.resume().catch(() => { }).then(() => { liveBtn(); diag('listen: socket ' + actx.state); });   // stays suspended outside a tap: the button offers a retry
    liveBtn();
    send({ audio: true });
  }

  // --- the button
  const isPlaying = () => (mode === 'stream' ? sState === 'playing' : audioOk());
  function liveBtn() {
    const connecting = listening && mode === 'stream' && sState === 'starting';
    $('btnLive').textContent = !listening ? '▶ Listen live' : isPlaying() ? '■ Stop listening'
      : connecting ? '■ Connecting…' : '▶ Tap to resume audio';
    $('btnLive').className = listening ? 'live-on' : 'primary';
    // say what to expect: the radio is silent between calls, which otherwise looks like broken sound
    $('liveHint').textContent = !listening ? ''
      : connecting ? 'Connecting to the live audio…'
      : !isPlaying() ? 'The sound is paused. Tap the button to bring it back.'
      : current ? 'A call is on the air now. If you hear nothing in a few seconds, turn up the media volume.'
      : 'Listening. The radio is quiet right now; the next call will play as it happens.'
        + (mode === 'stream' ? ' It keeps playing with your screen off.' : '');
  }
  function toggleLive() {
    if (listening && mode === 'socket' && actx && !audioOk()) { resumeAudio(); return; }   // the tap wakes the audio instead of stopping it
    if (listening && mode === 'stream' && sState === 'paused') { loadStream(); return; }
    listening = !listening;
    if (listening) {
      if (streamOk) useStream(); else useSocket();
    } else {
      dropStream(); unmute(false); mode = null;
      send({ audio: false });
    }
    liveBtn();
  }
  $('btnLive').addEventListener('click', toggleLive);
  // back on the page: wake socket audio the phone suspended, restart a stream that died while the page slept
  document.addEventListener('visibilitychange', () => {
    if (listening && document.hidden) diag(`left the page: ${mode} ${mode === 'stream' ? sState : (actx && actx.state)}`);
    if (document.hidden || !listening) return;
    diag(`back on the page: ${mode} ${mode === 'stream' ? sState : (actx && actx.state)}`);
    if (mode === 'socket') resumeAudio();
    else if (sState === 'starting' || (sState === 'paused' && !userPaused)) loadStream();   // the phone stopped it, not the listener
  });
  ['pointerdown', 'keydown'].forEach((ev) => document.addEventListener(ev, (e) => {
    if (!(e.target.closest && e.target.closest('#btnLive'))) resumeAudio();
  }));

  // ---------------- now playing ----------------
  let current = null, elapsedTimer = null;
  function showNow(st) {
    const now = $('now');
    const active = st.squelch_open && st.connected;
    $('led').className = 'led' + (active ? ' on' : '');
    $('rssiVal').textContent = st.rssi_pct ?? 0;
    $('rssiBar').style.width = (st.rssi_pct ?? 0) + '%';
    if (active || st.recording) {
      now.classList.remove('idle');
      $('nowChan').textContent = S.label({ channel: st.channel, freq_mhz: st.freq_mhz, tgid: st.tgid });
      $('nowChan').style.color = S.chanColor(st.system, st.channel, 70, 70);
      $('nowSys').textContent = [st.system, st.group].filter(Boolean).join(' › ') || '';
      const m = [];
      if (st.freq_mhz != null) m.push(`<span><b>FREQ</b>${S.fmtFreq(st.freq_mhz)}</span>`);
      if (st.tgid) m.push(`<span><b>TGID</b>${S.esc(st.tgid)}</span>`);
      if (st.site) m.push(`<span><b>SITE</b>${S.esc(st.site)}</span>`);
      if (st.modulation) m.push(`<span><b>MOD</b>${S.esc(st.modulation)}</span>`);
      if (st.nac) m.push(`<span><b>NAC</b>${S.esc(st.nac)}</span>`);
      if (st.ctcss) m.push(`<span>${S.esc(st.ctcss)}</span>`);
      if (st.attenuator) m.push(`<span>ATT</span>`);
      if (st.sys_tag || st.chan_tag) m.push(`<span><b>TAG</b>${S.esc(st.sys_tag || '-')}/${S.esc(st.chan_tag || '-')}</span>`);
      $('nowMeta').innerHTML = m.join('');
    } else {
      now.classList.add('idle');
      $('nowChan').textContent = st.connected ? 'Scanning…' : (st.error ? 'Scanner offline' : 'Scanner offline');
      $('nowChan').style.color = '';
      $('nowSys').textContent = st.connected ? 'Waiting for the next call' : 'Receiver offline';
      $('nowMeta').innerHTML = '';
    }
  }
  function txStart(msg) {
    current = msg; liveBtn(); nowPlaying();
    clearInterval(elapsedTimer);
    elapsedTimer = setInterval(() => { if (current) $('elapsed').textContent = S.fmtDur((Date.now() / 1000) - current.started_at); }, 250);
  }
  function txEnd() {
    current = null; liveBtn(); nowPlaying(); clearInterval(elapsedTimer); $('elapsed').textContent = '';
  }

  // ---------------- feed ----------------
  const feed = $('feed'), feedCb = $('feedCb'), cbBadge = $('cbBadge');
  let activeFeed = 'main', cbUnseen = 0;

  // CB = Citizens Band (27 MHz). Route it to its own tab so it doesn't bury dispatch.
  function isCb(tx) {
    if (tx.channel && /^cb\b/i.test(tx.channel)) return true;
    return tx.freq_mhz != null && tx.freq_mhz >= 26.9 && tx.freq_mhz <= 27.5;
  }
  function removeCard(id) {
    [feed, feedCb].forEach((b) => { const el = b.querySelector(`[data-id="${id}"]`); if (el) el.remove(); });
  }
  function findCard(id) { return feed.querySelector(`[data-id="${id}"]`) || feedCb.querySelector(`[data-id="${id}"]`); }

  // "Show older" pagination — one pager per tab. Main keeps everything except CB; CB keeps only CB.
  // `oldest` is how far back the archive has been read for that tab; `cap` is how many cards it may
  // hold (grows only when the visitor asks for older ones, so an open tab can't grow without limit).
  const pagers = {
    main: { box: feed, more: $('feedMore'), btn: $('loadOlder'), keep: (tx) => !isCb(tx),
            oldest: null, cap: MAX_FEED, done: false, busy: false },
    cb: { box: feedCb, more: $('feedMoreCb'), btn: $('loadOlderCb'), keep: (tx) => isCb(tx),
          oldest: null, cap: MAX_FEED, done: false, busy: false },
  };
  let feedGen = 0;                                      // bumped whenever the feeds are rebuilt from scratch
  const pagerFor = (tx) => (isCb(tx) ? pagers.cb : pagers.main);
  function noteOldest(tx) { const p = pagerFor(tx); if (p.oldest == null || tx.started_at < p.oldest) p.oldest = tx.started_at; }
  function newCard(tx) { const el = S.txCard(tx); el.dataset.ts = tx.started_at; return el; }
  function lastCardTs(box) { const c = box.querySelectorAll('.tx'); return c.length ? +c[c.length - 1].dataset.ts : null; }

  function addTx(tx, prepend = true) {
    const p = pagerFor(tx), box = p.box;
    const empty = box.querySelector('.empty-state'); if (empty) empty.remove();
    removeCard(tx.id);                                  // dedupe across both feeds
    const el = newCard(tx);
    prepend ? box.prepend(el) : box.append(el);
    if (!prepend) noteOldest(tx);                       // a live (possibly back-dated) call never moves the cursor
    trim(p);
    if (prepend) { cbSeen(box); updateOlderBtns(); }
  }
  function trim(p) {
    const box = p.box;
    let trimmed = false;
    while (box.children.length > p.cap) { box.lastElementChild.remove(); trimmed = true; }
    if (trimmed) {                                      // cards fell off the bottom: page on from what is still shown
      const ts = lastCardTs(box);
      if (ts != null && !Number.isNaN(ts)) { p.oldest = ts; p.done = false; }
    }
  }
  function cbSeen(box) {
    if (box === feedCb && activeFeed !== 'cb') { cbUnseen++; cbBadge.textContent = cbUnseen; cbBadge.hidden = false; }
  }

  // First hello (or nothing on screen): build both feeds from scratch.
  function rebuild(recent) {
    feed.innerHTML = ''; feedCb.innerHTML = ''; feedGen++;
    Object.values(pagers).forEach((p) => { p.oldest = null; p.cap = MAX_FEED; p.done = false; p.busy = false; p.miss = false; });
    recent.forEach((tx) => addTx(tx, false));
    // Seed each pager so a tab with no recent cards (e.g. CB) can still walk back through the archive.
    const newestTs = recent.reduce((m, tx) => Math.max(m, tx.started_at || 0), 0) || (Date.now() / 1000);
    Object.values(pagers).forEach((p) => { if (p.oldest == null) p.oldest = newestTs; });
    emptyStates();
    updateOlderBtns();
  }
  function emptyStates() {
    if (!feed.children.length) feed.innerHTML = '<div class="empty-state">Waiting for traffic…</div>';
    if (!feedCb.children.length) feedCb.innerHTML = '<div class="empty-state">No CB traffic yet…</div>';
  }

  // Hello after a reconnect: keep what is on screen (cards, playing audio, scroll, pager state) and
  // only add the calls that were missed, drop the ones deleted meanwhile, and finish stuck transcripts.
  let syncSeq = 0, syncLive = null;                     // syncLive: calls that arrive while the gap is being fetched
  async function resync(recent) {
    const seq = ++syncSeq;
    syncLive = null;
    if (!recent.length) return;
    const shown = [...feed.querySelectorAll('.tx'), ...feedCb.querySelectorAll('.tx')];
    const newest = Math.max(...shown.map((c) => +c.dataset.ts || 0));
    const floor = Math.min(...recent.map((tx) => tx.started_at));   // the hello covers everything from here on
    const gap = floor > newest;
    let missed = recent;
    if (gap) {                                          // away for longer than the hello covers: fetch the rest
      syncLive = [];
      let d = null;
      try { d = await S.api('/api/transmissions', { since: newest, until: floor, order: 'desc', limit: 200 }); } catch { /* rebuild below */ }
      if (seq !== syncSeq) return;                      // another reconnect took over
      const live = syncLive; syncLive = null;
      if (!d || d.total > d.items.length) { rebuild(recent); live.forEach((tx) => addTx(tx)); return; }   // too much to merge
      missed = recent.concat(d.items);
    }
    const ids = new Set(recent.map((tx) => tx.id));
    keepScroll(() => {
      if (!gap) shown.forEach((c) => { if (+c.dataset.ts > floor && !ids.has(+c.dataset.id)) c.remove(); });   // deleted while away
      missed.forEach((tx) => {
        const el = findCard(tx.id);
        if (!el) return mergeTx(tx);
        if (el.querySelector('.text.pending')) S.updateTranscript(el, { transcript: tx.transcript, transcript_status: tx.transcript_status, transcript_secs: tx.transcript_secs, model: tx.transcript_model });
      });
      Object.values(pagers).forEach(trim);
      emptyStates();
    });
    updateOlderBtns();
  }
  function mergeTx(tx) {                                // insert by time, newest first
    const p = pagerFor(tx), box = p.box;
    if (p.oldest != null && tx.started_at < p.oldest) return;   // older than this tab has read: "Show older" brings it
    const empty = box.querySelector('.empty-state'); if (empty) empty.remove();
    const before = [...box.querySelectorAll('.tx')].find((c) => +c.dataset.ts < tx.started_at);
    box.insertBefore(newCard(tx), before || null);
    cbSeen(box);
  }
  function keepScroll(fn) {                             // hold the card being looked at in place while others go in above it
    const a = window.scrollY > 0 && [...pagers[activeFeed].box.querySelectorAll('.tx')].find((c) => c.getBoundingClientRect().bottom > 0);
    const top = a && a.getBoundingClientRect().top;
    fn();
    if (a && a.isConnected) { const d = a.getBoundingClientRect().top - top; if (d) window.scrollBy(0, d); }
  }
  function switchFeed(name) {
    activeFeed = name;
    document.querySelectorAll('.ftab').forEach((b) => b.classList.toggle('active', b.dataset.feed === name));
    feed.hidden = name !== 'main';
    feedCb.hidden = name !== 'cb';
    if (name === 'cb') { cbUnseen = 0; cbBadge.hidden = true; cbBadge.textContent = '0'; }
    updateOlderBtns();
  }
  document.querySelectorAll('.ftab').forEach((b) => b.addEventListener('click', () => switchFeed(b.dataset.feed)));

  function updateOlderBtns() {
    for (const [name, p] of Object.entries(pagers)) {
      if (!p.btn) continue;
      const has = !!p.box.querySelector('.tx');
      const canLoad = p.oldest != null && !p.done;      // CB may be empty now but still have older history
      if (p.more) p.more.hidden = (activeFeed !== name) || !(has || canLoad);
      p.btn.disabled = p.busy || p.done;
      p.btn.textContent = p.done ? '— beginning of archive —' : (p.busy ? 'Loading…' :
        (p.miss ? `Nothing back to ${S.fmtTime(p.oldest, true)} · look further ↓` : 'Show older ↓'));
    }
  }
  async function loadOlder(p) {
    if (p.busy || p.done || p.oldest == null) return;
    const gen = feedGen;
    p.busy = true; updateOlderBtns();
    try {
      // CB is sparse, so walk back several pages until some matching calls turn up (or we hit the floor).
      let added = 0, guard = 0;
      while (added === 0 && !p.done && guard++ < 6) {
        const cursor = p.oldest;
        const data = await S.api('/api/transmissions', { until: cursor, order: 'desc', limit: 40 });
        if (gen !== feedGen) return;                    // feed was rebuilt while this was in flight
        const items = data.items || [];
        let minTs = cursor;
        items.forEach((tx) => {
          if (tx.started_at < minTs) minTs = tx.started_at;
          if (!p.keep(tx)) return;
          if (p.box.querySelector(`[data-id="${tx.id}"]`)) return;  // already shown
          const empty = p.box.querySelector('.empty-state'); if (empty) empty.remove();
          p.box.append(newCard(tx)); added++;
        });
        p.oldest = Math.min(p.oldest, minTs);
        if (items.length < 40 || minTs >= cursor) p.done = true;    // reached the start of the archive
        if (added) p.cap = Math.max(p.cap, p.box.children.length);  // keep what the visitor asked for
      }
      p.miss = !added && !p.done;                       // walked back and found nothing for this tab (CB is sparse): say so
    } catch (e) { /* leave the button enabled to retry */ }
    if (gen !== feedGen) return;
    p.busy = false; updateOlderBtns();
  }
  Object.values(pagers).forEach((p) => { if (p.btn) p.btn.addEventListener('click', () => loadOlder(p)); });

  // ---------------- site notes (admin announcements) ----------------
  const notesBox = $('siteNotes');
  const NOTE_ICON = { info: 'ℹ', warn: '⚠', ok: '✓', maint: '🔧' };
  const noteKey = (n) => 'note_seen_' + n.id + ':' + Math.round(n.updated_at || n.created_at || 0);
  function noteDismissed(n) { try { return localStorage.getItem(noteKey(n)) === '1'; } catch { return false; } }
  function dismissNote(n) { try { localStorage.setItem(noteKey(n), '1'); } catch { /* storage blocked */ } }
  async function loadNotes() {
    if (!notesBox) return;
    let notes;
    try { notes = (await S.api('/api/notes')).notes || []; } catch { return; }
    notesBox.innerHTML = '';
    notes.filter((n) => !noteDismissed(n)).forEach((n) => {
      const lvl = NOTE_ICON[n.level] ? n.level : 'info';
      const el = document.createElement('div');
      el.className = 'notice note ' + lvl;
      el.innerHTML =
        `<span class="note-ico">${NOTE_ICON[lvl]}</span>` +
        `<span class="note-body">${n.title ? `<b>${S.esc(n.title)}</b> ` : ''}${S.esc(n.body)}` +
        `<span class="note-when">${S.fmtTime(n.created_at, true)}</span></span>` +
        `<button class="note-x" title="Dismiss" aria-label="Dismiss">×</button>`;
      el.querySelector('.note-x').addEventListener('click', () => { dismissNote(n); el.remove(); });
      notesBox.appendChild(el);
    });
  }

  // ---------------- status bar ----------------
  // One line for visitors: is the feed live, and if not, why in plain words. The details are on the admin page.
  const live = { ws: false, scanner: null, audioError: '', stt: null, listeners: 0 };
  function paintLive() {
    let cls = 'ok', text = 'Live', note = '';
    if (!live.ws) { cls = 'bad'; text = 'Reconnecting…'; }
    else if (live.scanner === null) { cls = 'warn'; text = 'Connecting…'; }
    else if (!live.scanner) { cls = 'bad'; text = 'Receiver offline'; note = 'The radio is not connected right now. New recordings will appear when it is back.'; }
    else if (live.audioError) { cls = 'bad'; text = 'No audio'; note = 'The radio is on but its audio is not reaching the site.'; }
    else if (live.stt && live.stt.enabled) {
      if (live.stt.status === 'loading') note = 'Transcripts are starting up and will catch up shortly.';
      else if (live.stt.status === 'error') { cls = 'warn'; note = 'Transcripts are unavailable right now. Audio is still being recorded.'; }
      else if (live.stt.backlog > 5) note = 'Transcripts are running a little behind.';
    }
    $('liveDot').className = 'dot ' + cls;
    $('livePill').className = 'live-pill ' + cls;
    $('liveText').textContent = text;
    $('liveNote').textContent = note;
    $('liveCount').textContent = live.ws && live.listeners ? `${live.listeners} listening now` : '';
  }
  function showStatus(s) {
    const sc = s.scanner;
    if (s.audio.stream === false && !listening) streamOk = false;   // this site has the stream turned off
    live.scanner = !!sc.connected; live.audioError = s.audio.error || ''; live.stt = s.transcription; live.listeners = s.listeners || 0;
    paintLive();
    sampleRate = s.audio.sample_rate || 16000;
    showNow(sc);
    if (sc.recording && !current && s.current) txStart(s.current);
  }

  // ---------------- websocket ----------------
  let ws = null, retry = 1000, helloSeen = false;
  function send(obj) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj)); }
  function connect() {
    ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/live');
    ws.binaryType = 'arraybuffer';
    ws.onopen = () => { retry = 1000; live.ws = true; paintLive(); diagFlush(); if (listening) send(mode === 'socket' ? { audio: true } : { listening: true }); };
    ws.onclose = () => { live.ws = false; paintLive(); setTimeout(connect, retry); retry = Math.min(retry * 1.6, 15000); };
    ws.onerror = () => ws.close();
    ws.onmessage = (ev) => {
      if (ev.data instanceof ArrayBuffer) {
        const u8 = new Uint8Array(ev.data);
        if (u8[0] === 2) pcmFrame(u8.subarray(1));        // tag 1 (spectrum frames) is no longer drawn
        return;
      }
      const msg = JSON.parse(ev.data);
      switch (msg.type) {
        case 'hello':
          showStatus({ ...msg.status, current: msg.current });
          if (helloSeen) loadNotes();                   // a reconnect may have missed a notes push
          if (helloSeen && document.querySelector('.feed .tx')) resync(msg.recent || []);
          else { syncSeq++; syncLive = null; rebuild(msg.recent || []); }
          helloSeen = true;
          break;
        case 'state': {
          const st = msg.state; showNow(st);
          if (live.scanner !== !!st.connected) { live.scanner = !!st.connected; paintLive(); }
          const pct = Math.max(0, Math.min(100, (st.level_db + 70) * (100 / 70)));
          $('lvl').style.width = pct + '%'; $('lvlDb').textContent = st.level_db + ' dB';
          if (!st.recording && current) txEnd();
          break; }
        case 'tx_start': txStart(msg); break;
        case 'tx_new': addTx(msg.tx); if (syncLive) syncLive.push(msg.tx); if (current && Math.abs(current.started_at - msg.tx.started_at) < 1) txEnd(); break;
        case 'transcript': { const el = findCard(msg.id); if (el) S.updateTranscript(el, msg); break; }
        case 'ai': { const el = findCard(msg.id); if (el) S.updateAi(el, msg); break; }
        case 'tx_deleted': { removeCard(msg.id); break; }
        case 'notes': loadNotes(); break;
      }
    };
  }

  // ---------------- busiest channels (front-page summary) ----------------
  async function refreshBusiest() {
    const tbl = $('topFront'); if (!tbl) return;
    const tb = tbl.querySelector('tbody'); if (!tb) return;
    try {
      const s = await S.api('/api/stats');
      // CB (Citizens Band) has its own tab, so keep it out of the main-page busiest list too.
      tb.innerHTML = (s.top_channels || []).filter((c) => !/^cb\b/i.test(c.channel || '')).map((c) =>
        `<tr><td><span style="color:${S.chanColor(c.system, c.channel)}">${S.esc(c.channel || '(unnamed)')}</span></td><td>${S.esc(c.system)}</td><td class="n">${c.n}</td><td class="n">${S.fmtDur(c.secs)}</td></tr>`
      ).join('') || '<tr><td colspan="4" class="hint">nothing yet</td></tr>';
    } catch { /* leave previous content */ }
  }

  S.applyBranding();
  loadNotes();
  connect();
  refreshBusiest();
  setInterval(async () => { try { showStatus(await S.api('/api/status')); } catch { } }, 10000);
  setInterval(refreshBusiest, 60000);

  // incidents going on right now, shown above everything else
  async function refreshActive() {
    let d;
    try { d = await S.api('/api/active'); } catch { return; }
    const list = d.incidents || [], cats = d.categories || {};
    const box = $('activeNow');
    box.hidden = !list.length;
    box.innerHTML = list.map((i) => `<a class="active-item sev-${Math.max(0, Math.min(3, i.severity | 0))}" href="/i/${i.id}">
      <span class="active-tag"><i></i>Happening now</span>
      <span class="active-title">${S.esc(i.title)}</span>
      <span class="active-meta">${cats[i.category] ? S.esc(cats[i.category]) + ' · ' : ''}${i.location && !S.NO_PLACE.test(i.location) ? S.esc(i.location) + ' · ' : ''}since ${S.fmtTime(i.started_at).replace(/:\d\d(?= |$)/, '')}</span>
      <span class="active-go">Listen →</span></a>`).join('');
  }
  refreshActive();
  setInterval(() => { if (!document.hidden) refreshActive(); }, 60000);
  $('alertsNudge').innerHTML = S.alertsNudge('Get a notification when something serious happens.');
})();
