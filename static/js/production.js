// production.js — Kitchen "Production View".
// Self-contained: kitchen.js (KOT) is not modified. Shows, per dish, the
// Pending qty (open orders) and Ready qty (chef-marked inventory), with a
// drill-down by table. Marking ready only updates the inventory count; there
// is no allocation against orders.
(function () {
  'use strict';

  var panel   = document.getElementById('production');
  var kotBtn  = document.getElementById('viewKot');
  var prodBtn = document.getElementById('viewProd');
  if (!panel || !kotBtn || !prodBtn) return;

  var visible = false;
  var inFlight = false;
  var queued = false;
  var deferred = null;   // data received while the chef is typing a quantity
  var errEl = document.getElementById('err');

  // UI state that must survive re-renders.
  var expanded = {};     // drill-down open (default: collapsed)
  var qtyDraft = {};     // quantity typed in each row's input

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function restaurant() {
    var u = new URLSearchParams(location.search).get('r');
    return u || (document.getElementById('restaurant').value || '').trim() || 'demo';
  }

  function itemKey(dept, name) { return dept + '\u0000' + String(name || '').toLowerCase(); }

  function minutesSince(iso) {
    var t = new Date(iso).getTime();
    return isNaN(t) ? 0 : Math.max(0, Math.floor((Date.now() - t) / 60000));
  }

  function clockTime(iso) {
    var t = new Date(iso);
    return isNaN(t.getTime()) ? '' : t.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  // Same thresholds as the KOT elapsed badge: 10 min attention, 20 min delayed.
  function ageClass(iso) {
    var m = minutesSince(iso);
    return m >= 20 ? 'age-red' : (m >= 10 ? 'age-yellow' : 'age-green');
  }

  // "12:40 · 18 min", with a data-since hook so ages tick without a refetch.
  function ageHtml(iso, cls) {
    return "<span class='" + cls + ' ' + ageClass(iso) + "' data-since='" + esc(iso) + "'>" +
      esc(clockTime(iso)) + ' \u00B7 <b>' + minutesSince(iso) + '</b> min</span>';
  }

  function tickAges() {
    Array.prototype.forEach.call(panel.querySelectorAll('[data-since]'), function (el) {
      var iso = el.getAttribute('data-since');
      var b = el.querySelector('b');
      if (b) b.textContent = minutesSince(iso);
      el.classList.remove('age-green', 'age-yellow', 'age-red');
      el.classList.add(ageClass(iso));
    });
  }
  setInterval(tickAges, 30000);

  var lastData = null;      // latest payload, so navigation re-renders without a refetch
  var selectedDept = null;  // department name open in the detail screen (null = overview)

  // "5qty • 18m": quantity of the oldest waiting order line • minutes it has waited.
  function waitHtml(qty, iso) {
    if (!iso) return "<span class='prod-c-old'>\u2013</span>";
    return "<span class='prod-c-old " + ageClass(iso) + "' data-since='" + esc(iso) + "'>" +
      esc(qty) + 'qty \u2022 <b>' + minutesSince(iso) + '</b>m</span>';
  }

  // A department belongs on the dashboard only while it has food to cook
  // (at least one line pending/accepted or preparing). Ready stock alone
  // does not count.
  function hasWork(d) { return (d.waiting_total || 0) + (d.preparing_total || 0) > 0; }

  // Screen 1 (main dashboard): one card per active department.
  //   SOUP        12   <- quantity still to cook (pending + preparing)
  //   Preparing    2
  //   Oldest     18m   <- longest wait among lines not started yet
  function renderOverview(depts) {
    panel.classList.remove('prod-detail-mode');
    var active = depts.filter(hasWork);
    if (!active.length) {
      panel.innerHTML = "<div class='empty'>No active items to produce.</div>";
      return;
    }
    panel.innerHTML = active.map(function (d) {
      var total = (d.waiting_total || 0) + (d.preparing_total || 0);
      var oldest = d.oldest_since
        ? "<span class='" + ageClass(d.oldest_since) + "' data-since='" + esc(d.oldest_since) + "' data-fmt='m'>" +
            '<b>' + minutesSince(d.oldest_since) + '</b>m</span>'
        : '\u2013';
      return "<button type='button' class='prod-tile' data-dept='" + esc(d.department) + "'>" +
        "<span class='prod-tile-row prod-tile-head'><span>" + esc(String(d.department).toUpperCase()) +
          '</span><span>' + esc(total) + '</span></span>' +
        "<span class='prod-tile-row'><span>Preparing</span><span>" + esc(d.preparing_total || 0) + '</span></span>' +
        "<span class='prod-tile-row'><span>Oldest</span><span>" + oldest + '</span></span>' +
      '</button>';
    }).join('');
  }

  // Screen 2: one department, one compact row per dish.
  function renderDetail(d) {
    panel.classList.add('prod-detail-mode');
    var rows = d.items.filter(function (it) {
      return (it.waiting_quantity || 0) + (it.preparing_quantity || 0) > 0;
    }).map(function (it) {
      var key = itemKey(d.department, it.name);
      var open = !!expanded[key];
      var pending = it.pending_quantity != null ? it.pending_quantity : it.quantity;
      var ordered = it.ordered_quantity != null ? it.ordered_quantity : pending;
      var ready = it.ready_quantity || 0;
      var detail = "<div class='prod-sum'>Ordered " + esc(ordered) + ' \u2212 Ready ' + esc(ready) +
        ' = Pending ' + esc(pending) + '</div>' +
        (it.sources.length ? it.sources.map(function (s) {
          return "<div class='prod-sub'><span class='prod-sub-where'>" + esc(s.label) +
              (s.order_no ? " <span class='prod-sub-ono'>" + esc(s.order_no) + '</span>' : '') + '</span>' +
            "<span class='prod-sub-qty'>" + esc(s.quantity) + ' Qty</span>' +
            ageHtml(s.since, 'prod-sub-age') + '</div>';
        }).join('') : "<div class='prod-sub'><span class='prod-sub-where'>No open orders</span></div>");
      var draft = qtyDraft[key] != null ? qtyDraft[key] : '1';
      // Tap a row to see which tables it is for (and adjust ready stock).
      return "<div class='prod-item'>" +
        "<button type='button' class='prod-row prod-table-row' data-key='" + esc(key) + "' aria-expanded='" + open + "'>" +
          "<span class='prod-c-item'>" + esc(it.name) + '</span>' +
          "<span class='prod-c-num prod-p'>" + esc(it.waiting_quantity || 0) + '</span>' +
          "<span class='prod-c-num prod-pr'>" + esc(it.preparing_quantity || 0) + '</span>' +
          waitHtml(it.oldest_line_quantity, it.oldest_line_since) +
        '</button>' +
        "<div class='prod-detail'" + (open ? '' : ' hidden') + '>' + detail +
          "<div class='prod-act' data-key='" + esc(key) + "' data-name='" + esc(it.name) + "'>" +
            "<span class='prod-act-label'>Ready stock: <b>" + esc(ready) + '</b></span>' +
            "<input type='number' class='prod-qty-in' min='1' max='999' value='" + esc(draft) + "' aria-label='Quantity ready' />" +
            "<button type='button' class='prod-mark' data-sign='1'>Ready</button>" +
            "<button type='button' class='prod-undo' data-sign='-1' title='Correct a mistake (subtract)'>\u2212</button>" +
          '</div>' +
        '</div></div>';
    }).join('');
    panel.innerHTML =
      "<section class='prod-dept prod-dept-detail'>" +
        "<button type='button' class='prod-back' aria-label='Back to departments'>\u2190 Departments</button>" +
        "<h2 class='prod-detail-title'>" + esc(String(d.department).toUpperCase()) + '</h2>' +
        "<div class='prod-table-head' role='row'>" +
          "<span class='prod-c-item'>Item</span>" +
          "<span class='prod-c-num' title='Pending (not started)'>P</span>" +
          "<span class='prod-c-num' title='Preparing'>PR</span>" +
          "<span class='prod-c-old' title='Oldest waiting line: quantity \u2022 minutes'>OLDEST</span>" +
        '</div>' +
        rows +
      '</section>';
  }

  function render(data) {
    lastData = data;
    var depts = (data && data.departments) || [];
    if (!depts.length) {
      selectedDept = null;
      panel.classList.remove('prod-detail-mode');
      panel.innerHTML = "<div class='empty'>No active items to produce.</div>";
      return;
    }
    if (selectedDept) {
      var sel = depts.filter(function (d) { return d.department === selectedDept && hasWork(d); })[0];
      if (sel) { renderDetail(sel); return; }
      selectedDept = null;   // department has nothing left: back to overview
    }
    renderOverview(depts);
  }

  // ── Expand / collapse (no refetch) ─────────────────────────────────────────
  panel.addEventListener('click', function (e) {
    var tile = e.target.closest('button.prod-tile');
    if (tile) {
      selectedDept = tile.getAttribute('data-dept');
      render(lastData);
      window.scrollTo(0, 0);
      return;
    }
    if (e.target.closest('button.prod-back')) {
      selectedDept = null;
      render(lastData);
      return;
    }
    var toggle = e.target.closest('button.prod-row');
    if (toggle) {
      var key = toggle.getAttribute('data-key');
      var open = !expanded[key];
      if (open) expanded[key] = true; else delete expanded[key];
      toggle.setAttribute('aria-expanded', String(open));
      var caret = toggle.querySelector('.prod-caret');
      if (caret) caret.textContent = open ? '\u25BE' : '\u25B8';
      toggle.closest('.prod-item').querySelector('.prod-detail').hidden = !open;
      return;
    }
    var act = e.target.closest('button.prod-mark, button.prod-undo');
    if (act) markReady(act);
  });

  panel.addEventListener('input', function (e) {
    if (!e.target.classList.contains('prod-qty-in')) return;
    qtyDraft[e.target.closest('.prod-act').getAttribute('data-key')] = e.target.value;
  });

  // Don't wipe a quantity the chef is typing: hold new data until focus leaves.
  panel.addEventListener('focusout', function () {
    setTimeout(function () {
      if (deferred && !(document.activeElement && panel.contains(document.activeElement) &&
          document.activeElement.tagName === 'INPUT')) {
        var d = deferred; deferred = null; render(d);
      }
    }, 0);
  });

  function markReady(btn) {
    var wrap = btn.closest('.prod-act');
    var input = wrap.querySelector('input');
    var qty = parseInt(input.value, 10);
    if (!(qty >= 1 && qty <= 999)) { errEl.textContent = 'Enter a quantity between 1 and 999.'; return; }
    var delta = qty * parseInt(btn.getAttribute('data-sign'), 10);
    var btns = wrap.querySelectorAll('button');
    Array.prototype.forEach.call(btns, function (b) { b.disabled = true; });
    errEl.textContent = '';
    sfetch('/kitchen/ready?restaurant=' + encodeURIComponent(restaurant()), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: wrap.getAttribute('data-name'), quantity: delta }),
    })
      .then(function (r) {
        if (!r.ok) throw new Error('could not update ready count (' + r.status + ')');
        return r.json();
      })
      .then(function () { delete qtyDraft[wrap.getAttribute('data-key')]; deferred = null; return load(true); })
      .catch(function (e) {
        errEl.textContent = 'Error: ' + e.message;
        Array.prototype.forEach.call(btns, function (b) { b.disabled = false; });
      });
  }

  var currentLoad = Promise.resolve();
  function load(force) {
    if (!visible) return Promise.resolve();
    // A caller that needs the data waits for the load already running.
    if (inFlight) { queued = true; return currentLoad; }
    inFlight = true;
    currentLoad = sfetch('/kitchen/production?restaurant=' + encodeURIComponent(restaurant()))
      .then(function (r) { if (!r.ok) throw new Error('could not load production view'); return r.json(); })
      .then(function (data) {
        var typing = document.activeElement && panel.contains(document.activeElement) &&
          document.activeElement.tagName === 'INPUT';
        if (typing && !force) deferred = data; else render(data);
      })
      .catch(function (e) { errEl.textContent = 'Error: ' + e.message; })
      .then(function () {
        inFlight = false;
        if (queued) { queued = false; load(); }
      });
    return currentLoad;
  }

  function setView(prod) {
    visible = prod;
    document.body.classList.toggle('view-production', prod);
    panel.style.display = prod ? 'block' : 'none';
    kotBtn.classList.toggle('active', !prod);
    prodBtn.classList.toggle('active', prod);
    kotBtn.setAttribute('aria-pressed', String(!prod));
    prodBtn.setAttribute('aria-pressed', String(prod));
    if (prod) load();
  }

  kotBtn.addEventListener('click', function () { setView(false); });
  prodBtn.addEventListener('click', function () { setView(true); });

  if (window.RealtimeManager) {
    // Wrapped so the event payload is never mistaken for load()'s `force` flag.
    ['orders', 'order_items', 'resync'].forEach(function (ev) {
      window.RealtimeManager.on(ev, function () { load(); });
    });
  }
  // A voice command just committed on this device: refresh at once.
  document.addEventListener('dineos:kot-changed', function () { load(); });
  // Ready counts are not on the realtime relay, so other devices pick them up here.
  setInterval(function () { load(); }, 10000);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) load(); });
}());
