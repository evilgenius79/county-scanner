/* Private visitor counter.
 * Renders a small floating panel ONLY if a valid admin token is stored in this browser
 * (same token as the /review page). Regular visitors never see it: with no token the
 * script returns immediately, and a wrong token gets a 403 and stays hidden. */
(function () {
  'use strict';
  let token = '';
  try { token = localStorage.getItem('scanner_admin_token') || ''; } catch (e) { /* storage blocked */ }
  if (!token) return;

  const fmt = (n) => (n == null ? '–' : Number(n).toLocaleString());
  let timer = null;

  async function load() {
    let d;
    try {
      const r = await fetch('/api/admin/visitors?days=14', { headers: { 'X-Admin-Token': token } });
      if (!r.ok) return false;              // wrong/expired token → stay invisible
      d = await r.json();
    } catch (e) { return false; }
    render(d);
    return true;
  }

  function render(d) {
    let box = document.getElementById('visitorBadge');
    const fresh = !box;
    if (!box) {
      box = document.createElement('div');
      box.id = 'visitorBadge';
      box.className = 'visitor-badge';
      document.body.appendChild(box);
    }
    const spark = (d.daily || []).map((x) => x.hits || 0);
    const max = Math.max(1, ...spark);
    const bars = spark.map((h) => `<i style="height:${Math.round(3 + 21 * h / max)}px" title="${h} views"></i>`).join('');
    box.innerHTML =
      '<div class="vb-head"><b>Visitors</b>' +
        '<span class="vb-live">● ' + fmt(d.online_now) + ' online</span>' +
        '<button class="vb-x" type="button" aria-label="hide">×</button></div>' +
      '<div class="vb-grid">' +
        '<div><span>' + fmt(d.today_hits) + '</span><label>views today</label></div>' +
        '<div><span>' + fmt(d.today_visitors) + '</span><label>visitors today</label></div>' +
        '<div><span>' + fmt(d.total_hits) + '</span><label>views all&#8209;time</label></div>' +
        '<div><span>' + fmt(d.unique_total) + '</span><label>unique all&#8209;time</label></div>' +
      '</div>' +
      (bars ? '<div class="vb-spark">' + bars + '</div>' : '') +
      (d.bots ? '<div class="vb-bots">🤖 ' + fmt(d.bots.today_blocked) + ' bots blocked today' +
        ' <span>(' + fmt(d.bots.today_seen) + ' seen)</span></div>' : '') +
      '<a class="vb-open" href="/admin">Open dashboard →</a>' +
      '<div class="vb-foot">last ' + fmt(d.window_days) + ' days · only you can see this</div>';
    // The × button hides the badge; everything else opens the dashboard. Listeners are wired
    // once (on first render) because innerHTML is rewritten on every refresh.
    box.querySelector('.vb-x').addEventListener('click', (e) => {
      e.stopPropagation();                 // don't navigate when hiding
      e.preventDefault();
      box.remove();
      if (timer) clearInterval(timer);
    });
    if (fresh) {
      box.title = 'Open admin dashboard';
      box.addEventListener('click', (e) => {
        if (e.target.closest('.vb-x')) return;      // the hide button handles itself
        if (e.target.closest('.vb-open')) return;   // the link navigates natively
        window.location.href = '/admin';
      });
    }
  }

  load().then((ok) => { if (ok) timer = setInterval(load, 30000); });
})();
