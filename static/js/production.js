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

  function render(data) {
    var depts = (data && data.departments) || [];
    if (!depts.length) {
      panel.innerHTML = "<div class='empty'>No active items to produce.</div>";
      return;
    }
    panel.innerHTML = depts.map(function (d) {
      var rows = d.items.map(function (it) {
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
        return "<div class='prod-item'>" +
          "<div class='prod-line'>" +
            "<button type='button' class='prod-row' data-key='" + esc(key) + "' aria-expanded='" + open + "'>" +
              "<span class='prod-caret'>" + (open ? '\u25BE' : '\u25B8') + '</span>' +
              "<span class='prod-name'>" + esc(it.name) +
                (it.oldest_at ? "<span class='prod-oldest'>Oldest " + ageHtml(it.oldest_at, 'prod-age') + '</span>' : '') +
              '</span></button>' +
            "<span class='prod-counts'>" +
              "<span class='prod-count pend'>Pending: <b>" + esc(pending) + '</b></span>' +
              "<span class='prod-count ready'>Ready: <b>" + esc(it.ready_quantity || 0) + '</b></span>' +
            '</span>' +
            "<span class='prod-act' data-key='" + esc(key) + "' data-name='" + esc(it.name) + "'>" +
              "<input type='number' class='prod-qty-in' min='1' max='999' value='" + esc(draft) + "' aria-label='Quantity ready' />" +
              "<button type='button' class='prod-mark' data-sign='1'>Ready</button>" +
              "<button type='button' class='prod-undo' data-sign='-1' title='Correct a mistake (subtract)'>\u2212</button>" +
            '</span>' +
          '</div>' +
          "<div class='prod-detail'" + (open ? '' : ' hidden') + '>' + detail + '</div></div>';
      }).join('');
      return "<section class='prod-dept'>" +
        "<div class='prod-head'><h2>" + esc(d.department) + "</h2><span class='count'>" +
        'Pending ' + esc(d.total_quantity) + ' \u00B7 Ready ' + esc(d.ready_total_quantity || 0) +
        '</span></div>' + rows + '</section>';
    }).join('');
  }

  // ── Expand / collapse (no refetch) ─────────────────────────────────────────
  panel.addEventListener('click', function (e) {
    var toggle = e.target.closest('button.prod-row');
    if (toggle) {
      var key = toggle.getAttribute('data-key');
      var open = !expanded[key];
      if (open) expanded[key] = true; else delete expanded[key];
      toggle.setAttribute('aria-expanded', String(open));
      toggle.querySelector('.prod-caret').textContent = open ? '\u25BE' : '\u25B8';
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

  function load(force) {
    if (!visible) return Promise.resolve();
    if (inFlight) { queued = true; return Promise.resolve(); }
    inFlight = true;
    return sfetch('/kitchen/production?restaurant=' + encodeURIComponent(restaurant()))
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
  // Ready counts are not on the realtime relay, so other devices pick them up here.
  setInterval(function () { load(); }, 10000);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) load(); });
}());
