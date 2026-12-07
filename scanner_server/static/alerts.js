/* Alerts page: turn notifications on for this device and choose what to be told about. */
(function () {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const KEY = 'scanner_alert_prefs';
  let info = null;      // what the server offers: signing key, kinds of incident, towns
  let reg = null;       // the notification worker
  let sub = null;       // this device's subscription, when alerts are on
  let busy = false;

  const isIos = /iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  const standalone = window.matchMedia('(display-mode: standalone)').matches || navigator.standalone === true;

  function state(text, cls) {
    $('state').className = 'alerts-state' + (cls ? ' ' + cls : '');
    $('state').textContent = text;
  }
  function msg(text, bad) {
    $('msg').textContent = text || '';
    $('msg').classList.toggle('err', !!bad);
  }

  function saved() {
    try { return JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (e) { return null; }
  }
  function remember(p) {
    try { if (p) localStorage.setItem(KEY, JSON.stringify(p)); else localStorage.removeItem(KEY); } catch (e) { /* storage blocked */ }
  }

  function checks(holder, items, chosen, name) {
    holder.innerHTML = items.map((i) => `<label><input type="checkbox" name="${name}" value="${S.esc(i.id)}"${chosen.includes(i.id) ? ' checked' : ''}><span>${S.esc(i.label)}</span></label>`).join('');
  }
  function picked(name) {
    return [...document.querySelectorAll(`input[name="${name}"]:checked`)].map((e) => e.value);
  }
  function readPrefs() {
    const towns = document.querySelector('input[name="area"]:checked').value === 'towns' ? picked('town') : [];
    return { types: picked('type'), level: Number(document.querySelector('input[name="level"]:checked').value), towns };
  }
  function showPrefs(p) {
    checks($('types'), info.types, p.types, 'type');
    checks($('towns'), info.towns.map((t) => ({ id: t, label: t })), p.towns || [], 'town');
    $('towns').closest('fieldset').hidden = !info.towns.length;      // a station that listed no towns covers one area
    document.querySelector(`input[name="level"][value="${p.level === 3 ? 3 : 2}"]`).checked = true;
    document.querySelector(`input[name="area"][value="${(p.towns || []).length ? 'towns' : 'all'}"]`).checked = true;
    $('towns').hidden = !(p.towns || []).length;
  }

  function keyBytes(b64) {
    const s = atob(b64.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (b64.length % 4)) % 4));
    return Uint8Array.from(s, (c) => c.charCodeAt(0));
  }
  async function post(path, body) {
    const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || (r.status === 429 ? 'Too many changes. Try again in a while.' : 'Something went wrong. Please try again.'));
    return d;
  }

  function render() {
    const on = !!sub;
    $('save').textContent = on ? 'Save changes' : 'Turn on alerts';
    $('test').hidden = !on;
    $('off').hidden = !on;
    if (on) state('Alerts are on for this device.', 'on');
    else if (Notification.permission === 'denied') state('Notifications are blocked for this site in your browser settings. Allow them there, then reload this page.', 'bad');
    else state('Alerts are off for this device.');
  }

  async function save(e) {
    e.preventDefault();
    if (busy) return;
    const prefs = readPrefs();
    if (!prefs.types.length) return msg('Choose at least one kind of incident.', true);
    if (document.querySelector('input[name="area"]:checked').value === 'towns' && !prefs.towns.length) return msg('Choose at least one town, or everywhere.', true);
    busy = true; $('save').disabled = true; msg('');
    try {
      let fresh = null;
      if (!sub) {
        if (await Notification.requestPermission() !== 'granted') throw new Error('Notifications were not allowed, so alerts stay off.');
        fresh = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(info.key) });
      }
      let d;
      try {
        d = await post('/api/push/subscribe', { subscription: (sub || fresh).toJSON(), prefs });
      } catch (err) {
        // the site did not accept it: do not leave this browser believing alerts are on
        if (fresh) await fresh.unsubscribe().catch(() => {});
        throw err;
      }
      if (fresh) sub = fresh;
      remember(d.prefs);
      msg(d.welcomed ? 'Alerts are on. A first notification should appear within a few seconds.' : 'Saved.');
    } catch (err) {
      msg(err.message || 'Alerts could not be turned on.', true);
    }
    busy = false; $('save').disabled = false;
    render();
  }

  async function turnOff() {
    if (busy || !sub) return;
    busy = true; msg('');
    try {
      await post('/api/push/unsubscribe', { endpoint: sub.endpoint }).catch(() => {});
      await sub.unsubscribe();
      sub = null;
      remember(null);
      msg('Alerts are turned off.');
    } catch (err) {
      msg('Alerts could not be turned off. Please try again.', true);
    }
    busy = false;
    render();
  }

  async function test() {
    if (busy || !sub) return;
    busy = true; $('test').disabled = true; msg('Sending…');
    try {
      await post('/api/push/test', { endpoint: sub.endpoint });
      msg('Test sent. It should appear within a few seconds.');
    } catch (err) {
      msg(err.message, true);
    }
    busy = false; $('test').disabled = false;
  }

  async function start() {
    S.applyBranding();
    try { info = await S.api('/api/push'); } catch (e) { info = null; }
    if (!info || !info.enabled) return state('Alerts are switched off at the moment.', 'bad');
    const supported = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
    if (!supported) {
      if (isIos && !standalone) { $('iosHelp').hidden = false; return state('One step is needed on this device before alerts can be turned on.'); }
      return state('This browser cannot show alerts. Try Chrome, Edge, Firefox or Safari, updated to a recent version.', 'bad');
    }
    try {
      reg = await navigator.serviceWorker.register('/sw.js');
      await navigator.serviceWorker.ready;
      sub = await reg.pushManager.getSubscription();
    } catch (e) {
      return state('Alerts could not be set up in this browser.', 'bad');
    }
    showPrefs(saved() || { types: info.default_types, level: 2, towns: [] });
    $('prefs').hidden = false;
    // a subscription the server no longer has (or with older choices) is put right on the next save
    if (sub && saved()) post('/api/push/subscribe', { subscription: sub.toJSON(), prefs: saved() }).catch(() => {});
    else if (sub) { await sub.unsubscribe().catch(() => {}); sub = null; }
    render();
  }

  $('prefs').addEventListener('submit', save);
  $('off').addEventListener('click', turnOff);
  $('test').addEventListener('click', test);
  $('prefs').addEventListener('change', (e) => {
    if (e.target.name === 'area') $('towns').hidden = e.target.value !== 'towns';
  });
  start();
})();
