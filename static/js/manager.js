// manager.js — Manager Dashboard logic
(function () {
  'use strict';

  var cardsEl   = document.getElementById('cards');
  var emptyEl   = document.getElementById('empty');
  var errEl     = document.getElementById('err');
  var summaryEl = document.getElementById('summary');
  var receiptEl = document.getElementById('receipt');
  var ORDERS    = {};
  var RECEIPT_CFG = {};
  var UPI_CFG   = {};
  var knownCheckoutAlerts = {};
  var checkoutAlertsSeeded = false;
  var _lastSig    = null;

  // Realtime state
  var realtimeActive    = false;
  var _fallbackTimer    = null;
  var FALLBACK_POLL_MS  = 8000;

  // ── Elapsed-time helpers ──────────────────────────────────────────────────
  var ACTIVE_STATUSES = { 'new': true, accepted: true, preparing: true, ready: true, partially_served: true };

  // Track status per order to detect preparing→ready transitions.
  var _prevStatus  = {};
  var _prevItemStatus = {};
  var _firstRender = true;

  function elapsedMinutes(isoTimestamp) {
    var t = new Date(isoTimestamp);
    if (isNaN(t.getTime())) return 0;
    return Math.max(0, Math.floor((Date.now() - t.getTime()) / 60000));
  }

  function elapsedInfo(mins) {
    if (mins >= 20) return { cls: 'red',    label: mins + 'm', urgency: 'Delayed'   };
    if (mins >= 10) return { cls: 'yellow', label: mins + 'm', urgency: 'Attention' };
    return             { cls: 'green',  label: mins + 'm', urgency: 'On Time'  };
  }

  function elapsedBadgeHtml(mins) {
    var info = elapsedInfo(mins);
    return "<span class='elapsed-badge elapsed-" + info.cls + "'>" + info.label + ' ' + info.urgency + '</span>';
  }

  // Tick elapsed badges in-place — no network call.
  function tickElapsedBadges() {
    var badges = cardsEl.querySelectorAll('[data-placed-at]');
    Array.prototype.forEach.call(badges, function (el) {
      var mins = elapsedMinutes(el.getAttribute('data-placed-at'));
      var info = elapsedInfo(mins);
      el.className = 'elapsed-badge elapsed-' + info.cls;
      el.textContent = info.label + ' ' + info.urgency;
    });
    var delayedPanel = document.getElementById('delayedPanel');
    if (delayedPanel && Object.keys(ORDERS).length) {
      renderDelayedPanel(Object.values(ORDERS));
    }
  }

  // Cosmetic badge timer — runs unconditionally, no network.
  setInterval(tickElapsedBadges, 60000);
  // Checkout-time alerts do not generate a database event, so poll them even
  // when realtime is healthy.
  setInterval(function () {
    if (!document.hidden) fetchRoomCheckoutAlerts();
  }, 30000);

  function restaurant() {
    return document.getElementById('restaurant').value.trim() || 'demo';
  }
  function money(cur, n) { return esc(cur) + Number(n || 0).toFixed(2); }
  function num(n)         { return Number(n || 0).toFixed(2); }

  // Food / Beverages / Alcohol are billed and taxed separately.
  var KINDS = [['food', 'Food'], ['beverage', 'Beverages'], ['alcohol', 'Alcohol']];

  function kindOf(it) {
    return it && (it.item_type === 'beverage' || it.item_type === 'alcohol') ? it.item_type : 'food';
  }

  function pct(rate) {
    return Number(rate) ? (Math.round(Number(rate) * 10000) / 100) + '%' : 'exempt';
  }

  // True when the per-category split exists and adds up to the order's stored
  // subtotal and tax. Orders that predate the split fail this check, so
  // callers fall back to the single subtotal / tax lines.
  function splitUsable(b) {
    var sub = 0, tax = 0, any = false;
    KINDS.forEach(function (k) {
      var s = b[k[0]];
      if (!s || !(Number(s.subtotal) > 0)) return;
      any = true;
      sub += Number(s.subtotal); tax += Number(s.tax || 0);
    });
    return any && Math.abs(sub - Number(b.subtotal || 0)) <= 0.02 && Math.abs(tax - Number(b.tax || 0)) <= 0.02;
  }

  // Rows closing one category: Subtotal, Tax, and for food the CGST / SGST
  // breakup. [{label, amount, sub}] where sub marks an indented breakup row.
  function kindRows(b, key, label) {
    var s = b[key];
    var rows = [
      { label: label + ' Subtotal', amount: s.subtotal },
      { label: label + ' Tax (' + pct(s.tax_rate) + ')', amount: s.tax },
    ];
    if (Number(s.tax_rate)) {
      if (s.cgst != null) {
        rows.push({ label: 'CGST (' + pct(s.cgst_rate) + ')', amount: s.cgst, sub: true });
        rows.push({ label: 'SGST (' + pct(s.sgst_rate) + ')', amount: s.sgst, sub: true });
      } else if (key === 'food') {
        // Stored before the breakup existed: split the tax in half.
        var c = Math.round(Number(s.tax) * 100 / 2) / 100;
        rows.push({ label: 'CGST (' + pct(s.tax_rate / 2) + ')', amount: c, sub: true });
        rows.push({ label: 'SGST (' + pct(s.tax_rate / 2) + ')', amount: Math.round((Number(s.tax) - c) * 100) / 100, sub: true });
      }
    }
    return rows;
  }

  // Categories that have items, in bill order: [{key, label, items, rows}].
  function billGroups(b, items) {
    var out = [];
    KINDS.forEach(function (k) {
      var group = (items || []).filter(function (it) { return kindOf(it) === k[0]; });
      if (group.length && b[k[0]]) out.push({ key: k[0], label: k[1], items: group, rows: kindRows(b, k[0], k[1]) });
    });
    return out;
  }

  function query() {
    var p  = new URLSearchParams();
    p.set('restaurant', restaurant());
    var s  = document.getElementById('status').value;
    var df = document.getElementById('dateFrom').value;
    var dt = document.getElementById('dateTo').value;
    if (s)  p.set('status',    s);
    if (df) p.set('date_from', df);
    if (dt) p.set('date_to',   dt);
    return p.toString();
  }

  // ── Receipt config ────────────────────────────────────────────────────────
  function fetchReceiptCfg() {
    return sfetch('/manager/receipt-profile?restaurant=' + encodeURIComponent(restaurant()))
      .then(function (r) { return r.ok ? r.json() : {}; })
      .then(function (cfg) { RECEIPT_CFG = cfg || {}; return RECEIPT_CFG; })
      .catch(function () { RECEIPT_CFG = {}; return RECEIPT_CFG; });
  }

  function fetchUpiCfg() {
    return sfetch('/manager/payment-config?restaurant=' + encodeURIComponent(restaurant()))
      .then(function (r) { return r.ok ? r.json() : {}; })
      .then(function (cfg) { UPI_CFG = cfg || {}; return UPI_CFG; })
      .catch(function () { UPI_CFG = {}; return UPI_CFG; });
  }

  function renderQr(el, uri, target) {
    if (!el || !window.QRCode) return;
    var level = window.QRCode.CorrectLevel.M;
    var modules = 41;
    try {
      var probe = new window.QRCode(document.createElement('div'), {
        text: uri,
        width: 64,
        height: 64,
        correctLevel: level,
      });
      modules = probe._oQRCode.getModuleCount();
    } catch (e) {}
    var scale = Math.max(3, Math.floor(target / modules));
    var size = modules * scale;
    var margin = scale * 4;
    var holder = document.createElement('div');
    new window.QRCode(holder, {
      text: uri,
      width: size,
      height: size,
      correctLevel: level,
    });
    var source = holder.querySelector('canvas');
    if (!source) return;
    var canvas = document.createElement('canvas');
    canvas.width = size + margin * 2;
    canvas.height = size + margin * 2;
    var ctx = canvas.getContext('2d');
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(source, margin, margin);
    el.innerHTML = '';
    el.appendChild(canvas);
  }

  function upiUri(amount) {
    if (!UPI_CFG.configured || !(Number(amount) > 0)) return '';
    var enc = function (value) { return encodeURIComponent(String(value || '')); };
    var vpa = enc(UPI_CFG.upi_vpa).replace(/%40/g, '@');
    var name = enc(UPI_CFG.upi_name);
    return 'upi://pay?pa=' + vpa + '&pn=' + name +
      '&am=' + Number(amount).toFixed(2) + '&cu=INR';
  }

  function openReceiptSettings() {
    fetchReceiptCfg().then(function (c) {
      document.getElementById('rsName').value     = c.name     || '';
      document.getElementById('rsSubtitle').value = c.subtitle || '';
      document.getElementById('rsAddress').value  = c.address  || '';
      document.getElementById('rsFssai').value    = c.fssai    || '';
      document.getElementById('rsPhone').value    = c.phone    || '';
      document.getElementById('rsGstin').value    = c.gstin    || '';
      document.getElementById('rsFooter').value   = c.footer   || '';
      document.getElementById('modalBg').classList.add('open');
    });
  }

  function closeReceiptSettings() {
    document.getElementById('modalBg').classList.remove('open');
  }

  function confirmSettle() {
    var bg = document.getElementById('settleModalBg');
    var cancel = document.getElementById('settleCancel');
    var confirmBtn = document.getElementById('settleConfirm');
    bg.classList.add('open');
    confirmBtn.focus();
    return new Promise(function (resolve) {
      var settled = false;
      function finish(value) {
        if (settled) return;
        settled = true;
        bg.classList.remove('open');
        cancel.removeEventListener('click', onCancel);
        confirmBtn.removeEventListener('click', onConfirm);
        bg.removeEventListener('click', onBackdrop);
        document.removeEventListener('keydown', onKeydown);
        resolve(value);
      }
      function onCancel() { finish(false); }
      function onConfirm() { finish(true); }
      function onBackdrop(e) { if (e.target === bg) finish(false); }
      function onKeydown(e) { if (e.key === 'Escape') finish(false); }
      cancel.addEventListener('click', onCancel);
      confirmBtn.addEventListener('click', onConfirm);
      bg.addEventListener('click', onBackdrop);
      document.addEventListener('keydown', onKeydown);
    });
  }

  // ── Render helpers ────────────────────────────────────────────────────────
  function itemStatusPill(it) {
    var st = it.status || 'pending';
    var cls = 'pill item-st-' + String(st).toLowerCase();
    var label = {
      pending: 'Pending', accepted: 'Accepted', preparing: 'Preparing',
      ready: 'Ready', served: 'Served', cancelled: 'Cancelled'
    }[st] || st;
    return "<span class='" + esc(cls) + "'>" + esc(label) + '</span>';
  }

  function itemsBlock(items, cur) {
    if (!items || !items.length)
      return "<div class='line'><span class='nm' style='color:#98a2b3'>No items</span></div>";
    return items.map(function (it) {
      var note = it.instructions
        ? "<div class='note'>\uD83D\uDCDD " + esc(it.instructions) + '</div>'
        : '';
      var status = itemStatusPill(it);
      var cancelled = it.status === 'cancelled';
      var seq = it.serve_order && items.length > 1 ? '#' + esc(it.serve_order) + ' ' : '';
      return "<div class='line" + (cancelled ? ' cancelled' : '') + "'><span class='nm'>" + seq + esc(it.quantity) + '\xD7 ' + esc(it.name) +
        " " + status + "</span><span class='amt'>" + money(cur, it.line_total) + '</span></div>' + note;
    }).join('');
  }

  // Items and totals for an order card. With the split: each category lists
  // its items, then its subtotal and tax, and the card ends with Grand Total.
  function cardBody(o, cur) {
    if (!splitUsable(o)) {
      return {
        items: itemsBlock(o.items, cur),
        totals: "<div class='row'><span>Subtotal</span><span>" + money(cur, o.subtotal) + '</span></div>' +
          (Number(o.tax) ? "<div class='row'><span>Tax</span><span>" + money(cur, o.tax) + '</span></div>' : '') +
          "<div class='row grand'><span>Total</span><span>" + money(cur, o.total) + '</span></div>',
      };
    }
    var items = billGroups(o, o.items).map(function (g) {
      return "<div class='line'><span class='nm'><b>" + esc(g.label) + '</b></span></div>' +
        itemsBlock(g.items, cur) +
        g.rows.map(function (r) {
          var style = r.sub ? " style='padding-left:14px;opacity:.8'" : '';
          return "<div class='line'><span class='nm'" + style + '>' + (r.sub ? esc(r.label) : '<b>' + esc(r.label) + '</b>') +
            "</span><span class='amt'" + (r.sub ? " style='opacity:.8'" : '') + '>' + (r.sub ? '' : '<b>') + money(cur, r.amount) + (r.sub ? '' : '</b>') + '</span></div>';
        }).join('');
    }).join('');
    return {
      items: items,
      totals: "<div class='row grand'><span>Grand Total</span><span>" + money(cur, o.total) + '</span></div>',
    };
  }

  var SUMMARY = null;        // sales, collections and outstanding from the server
  var SHOWN_ORDERS = [];
  // Money figures come from the server: they include payments for orders that
  // are not on screen.
  function fetchSummary() {
    sfetch('/manager/summary?' + query())
      .then(function (r) { if (!r.ok) throw Error(); return r.json(); })
      .then(function (s) { SUMMARY = s; renderSummary(SHOWN_ORDERS); })
      .catch(function () {});
  }
  function renderSummary(orders) {
    SHOWN_ORDERS = orders;
    var cur = orders.length ? orders[0].currency : '';
    var dated = orders.filter(function (o) { return o.in_range !== false; });
    var amount = function (key) { return SUMMARY ? money(cur, SUMMARY[key]) : '…'; };
    var picked = document.getElementById('dateFrom').value || document.getElementById('dateTo').value;

    var activeOrders  = orders.filter(function (o) { return ACTIVE_STATUSES[o.status]; });
    var delayedOrders = activeOrders.filter(function (o) { return elapsedMinutes(o.created_at) >= 20; });

    var nonCancelled = dated.filter(function (o) { return o.status !== 'cancelled'; });
    var prepTimes    = nonCancelled.map(function (o) { return elapsedMinutes(o.created_at); });
    var avgPrep      = prepTimes.length ? Math.round(prepTimes.reduce(function (s, v) { return s + v; }, 0) / prepTimes.length) : 0;
    var maxPrep      = prepTimes.length ? Math.max.apply(null, prepTimes) : 0;
    var over20       = nonCancelled.length ? Math.round(delayedOrders.filter(function (o) { return o.in_range !== false; }).length / nonCancelled.length * 100) : 0;

    summaryEl.innerHTML =
      "<div class='kpi'><div class='n'>" + orders.length + "</div><div class='l'>Orders shown</div></div>" +
      (SUMMARY && !picked ? "<div class='kpi'><div class='n'>" + esc(SUMMARY.business_day) + "</div><div class='l'>Business day</div></div>" : '') +
      "<div class='kpi'><div class='n'>" + amount('sales') + "</div><div class='l'>Sales</div></div>" +
      "<div class='kpi'><div class='n'>" + amount('collections') + "</div><div class='l'>Collected</div></div>" +
      "<div class='kpi'><div class='n'>" + amount('outstanding') + "</div><div class='l'>Outstanding (all)</div></div>" +
      "<div class='kpi delayed-kpi'><div class='n'>" + delayedOrders.length + "</div><div class='l'>Delayed (&gt;20 min)</div></div>" +
      "<div class='kpi'><div class='n'>" + avgPrep + " min</div><div class='l'>Avg prep time</div></div>" +
      "<div class='kpi'><div class='n'>" + maxPrep + " min</div><div class='l'>Longest order today</div></div>" +
      "<div class='kpi'><div class='n'>" + over20 + "%</div><div class='l'>Orders over 20 min</div></div>";
  }

  // Includes per-item statuses: a single dish becoming ready often leaves the
  // order-level status unchanged, and we must still re-render so the
  // item-ready alert fires.
  function signature(orders) {
    return (orders || []).map(function (o) {
      var items = (o.items || []).map(function (it) {
        return (it.id || it.name) + '=' + (it.status || '');
      }).join(',');
      return o.id + ':' + o.status + ':' + o.payment_status + ':' + o.total + ':' + items;
    }).join('|');
  }

  // ── Delayed Orders panel ──────────────────────────────────────────────────
  function renderDelayedPanel(orders) {
    var panel = document.getElementById('delayedPanel');
    if (!panel) return;
    var activeOrders = orders.filter(function (o) { return ACTIVE_STATUSES[o.status]; });
    var delayed = activeOrders
      .map(function (o) { return { o: o, mins: elapsedMinutes(o.created_at) }; })
      .filter(function (x) { return x.mins >= 20; })
      .sort(function (a, b) { return b.mins - a.mins; });

    if (!delayed.length) { panel.style.display = 'none'; return; }
    panel.style.display = 'block';
    var rows = delayed.map(function (x) {
      var o   = x.o;
      var who = o.order_type === 'room_service'
        ? '🛏 ' + esc(o.booking_no || '') + (o.room_number ? ' · Room ' + esc(o.room_number) : '')
        : o.order_type === 'takeaway'
          ? '\uD83E\uDD61 ' + (o.customer_name ? esc(o.customer_name) : 'Takeaway')
          : 'Table ' + esc(o.table_number);
      return "<div class='delayed-row'>" +
        "<span class='delayed-dot'>\uD83D\uDD34</span>" +
        "<span class='delayed-who'>" + who + '</span>' +
        "<span class='elapsed-badge elapsed-red'>" + x.mins + "m Delayed</span>" +
        (o.zone ? "<span class='delayed-zone'>" + esc(o.zone) + '</span>' : '') +
      '</div>';
    }).join('');

    panel.innerHTML =
      "<div class='delayed-header'>" +
        "<span>\u26A0\uFE0F Delayed Orders</span>" +
        "<span class='delayed-count'>" + delayed.length + ' order' + (delayed.length === 1 ? '' : 's') + '</span>' +
      '</div>' +
      "<div class='delayed-list'>" + rows + '</div>';
  }

  function fetchRoomCheckoutAlerts() {
    return sfetch('/manager/rooms/checkout-alerts?restaurant=' + encodeURIComponent(restaurant()))
      .then(function (r) { return r.ok ? r.json() : { alerts: [] }; })
      .then(function (data) {
        var alerts = data.alerts || [];
        renderRoomCheckoutAlerts(alerts);
        return alerts;
      })
      .catch(function () { return []; });
  }

  function renderRoomCheckoutAlerts(alerts) {
    var panel = document.getElementById('roomCheckoutPanel');
    if (!panel) return;
    var nowKnown = {};
    alerts.forEach(function (a) { nowKnown[a.booking_no] = true; });
    if (checkoutAlertsSeeded) {
      alerts.forEach(function (a) {
        if (!knownCheckoutAlerts[a.booking_no] && window.DineNotify) {
          try {
            window.DineNotify.showBanner(
              '<strong>🛏 Checkout time passed</strong> &mdash; Booking ' +
              esc(a.booking_no) + ' &mdash; check food bill status.',
              'danger'
            );
          } catch (e) {}
        }
      });
    }
    knownCheckoutAlerts = nowKnown;
    checkoutAlertsSeeded = true;

    if (!alerts.length) { panel.style.display = 'none'; return; }
    panel.style.display = 'block';
    var rows = alerts.map(function (a) {
      var when = new Date(a.check_out_at);
      var whenTxt = isNaN(when.getTime()) ? '' : when.toLocaleString();
      var due = Number(a.amount_due || 0);
      return "<div class='delayed-row'>" +
        "<span class='delayed-dot'>🛏</span>" +
        "<span class='delayed-who'>Booking <b>" + esc(a.booking_no) + '</b>' +
          (a.guest_name ? ' · ' + esc(a.guest_name) : '') +
          (a.rooms && a.rooms.length ? ' · Room ' + esc(a.rooms.join(', ')) : '') +
          '<small style="margin-left:8px">checkout ' + esc(whenTxt) + '</small></span>' +
        "<span class='elapsed-badge " + (due > 0 ? 'elapsed-red' : 'elapsed-green') + "'>" +
          (due > 0 ? money('₹', due) + ' due' : 'No food due') + '</span>' +
        "<a class='room-alert-link' href='/rooms/bookings/" + encodeURIComponent(a.booking_no) +
          "/receipt' target='_blank' rel='noopener'>Food bill</a>" +
      '</div>';
    }).join('');
    panel.innerHTML =
      "<div class='delayed-header'>" +
        "<span>🛏 Checkout passed — check food bill before reusing room</span>" +
        "<span class='delayed-count'>" + alerts.length + ' booking' + (alerts.length === 1 ? '' : 's') + '</span>' +
      '</div>' +
      "<div class='delayed-list'>" + rows + '</div>';
  }

  function orderGroupKey(o) {
    if (o.booking_id) return 'booking:' + o.booking_id;
    return o.session_id || '';
  }

  function sessionGroups(orders) {
    var bySession = {};
    (orders || []).forEach(function (o) {
      var key = orderGroupKey(o);
      if (!key) return;
      if (!bySession[key]) bySession[key] = [];
      bySession[key].push(o);
    });
    Object.keys(bySession).forEach(function (key) {
      var members = bySession[key];
      var billable = members.filter(function (o) { return o.status !== 'cancelled'; });
      var unpaid = billable.some(function (o) { return o.payment_status !== 'verified'; });
      // A booking is always one bill, even with a single or paid order.
      if (key.indexOf('booking:') === 0 && billable.length) return;
      if (billable.length < 2 || !unpaid) delete bySession[key];
    });
    return bySession;
  }

  function combinedBill(orders) {
    var active = (orders || []).filter(function (o) { return o.status !== 'cancelled'; });
    var first = active[0] || orders[0];
    var items = [];
    active.forEach(function (o) {
      (o.items || []).forEach(function (item) {
        items.push({
          name: o.order_no + ' · ' + item.name,
          quantity: item.quantity,
          price: item.price,
          line_total: item.line_total,
          item_type: item.item_type,
          status: item.status,
        });
      });
    });
    // Sum each kind across the orders (the rate is the same for all of them).
    var kinds = {};
    KINDS.forEach(function (k) {
      var agg = { subtotal: 0, tax_rate: 0, tax: 0, total: 0 };
      active.forEach(function (o) {
        var s = o[k[0]];
        if (!s) return;
        agg.subtotal += Number(s.subtotal || 0);
        agg.tax += Number(s.tax || 0);
        agg.total += Number(s.total || 0);
        if (Number(s.tax_rate)) agg.tax_rate = Number(s.tax_rate);
        if (s.cgst != null) {
          // CGST/SGST breakup: add up the orders' own figures so they match.
          agg.cgst = (agg.cgst || 0) + Number(s.cgst);
          agg.sgst = (agg.sgst || 0) + Number(s.sgst || 0);
          agg.cgst_rate = Number(s.cgst_rate);
          agg.sgst_rate = Number(s.sgst_rate);
        }
      });
      kinds[k[0]] = agg;
    });
    return {
      food: kinds.food, beverage: kinds.beverage, alcohol: kinds.alcohol,
      order_no: active.map(function (o) { return o.order_no; }).join(', '),
      order_ids: active.map(function (o) { return o.id; }),
      invoice_number: active.map(function (o) { return o.invoice_number; }).filter(Boolean)[0] || null,
      order_type: first.order_type,
      table_number: first.table_number,
      customer_name: first.customer_name,
      zone: first.zone,
      booking_id: first.booking_id,
      booking_no: first.booking_no,
      room_number: first.room_number,
      items: items,
      subtotal: active.reduce(function (sum, o) { return sum + Number(o.subtotal || 0); }, 0),
      tax: active.reduce(function (sum, o) { return sum + Number(o.tax || 0); }, 0),
      total: active.reduce(function (sum, o) { return sum + Number(o.total || 0); }, 0),
      currency: first.currency,
      created_at: active.reduce(function (oldest, o) {
        return !oldest || new Date(o.created_at) < new Date(oldest) ? o.created_at : oldest;
      }, ''),
    };
  }

  function renderSessionHeader(sessionId, members) {
    var bill = combinedBill(members);
    var unpaid = members.some(function (o) { return o.status !== 'cancelled' && o.payment_status !== 'verified'; });
    var isBooking = members.some(function (o) { return o.booking_id; });
    var first = members[0] || {};
    // One invoice can cover several orders: count its balance once.
    var due = 0, seen = {}, invoiced = false;
    members.forEach(function (o) {
      if (o.status === 'cancelled' || o.payment_status === 'verified') return;
      if (o.invoice_due == null) { due += Number(o.total || 0); return; }
      invoiced = true;
      if (!seen[o.invoice_number]) { seen[o.invoice_number] = true; due += o.invoice_due; }
    });
    var title = isBooking
      ? '🛏 Booking ' + esc(first.booking_no || first.booking_id)
      : 'Open table bill';
    var sub = isBooking
      ? 'Room ' + esc(first.room_number || first.table_number || '') + ' · ' + members.length + ' orders · ' +
        members.map(function (o) { return esc(o.order_no); }).join(', ')
      : 'Table ' + esc(bill.table_number) + ' · ' + members.length + ' orders · ' +
        members.map(function (o) { return esc(o.order_no); }).join(', ');
    if (isBooking) {
      sub = members.map(function (o) {
        var wait = '';
        if (ACTIVE_STATUSES[o.status]) {
          var info = elapsedInfo(elapsedMinutes(o.created_at));
          wait = " <span class='elapsed-badge elapsed-" + info.cls + "' data-placed-at='" + esc(o.created_at) + "'>" +
            info.label + ' ' + info.urgency + '</span>';
        }
        return '<span>' + esc(o.order_no) + " <span class='pill " + esc(o.status) + "'>" + esc(o.status) + '</span>' + wait + '</span>';
      }).join(' \u00B7 ');
    }
    var actions = isBooking
      ? (unpaid ? "<button class='pay-booking' data-booking-no='" + esc(first.booking_no) + "'>\u2713 Mark booking PAID</button>" : '') +
        members.filter(function (o) { return ACTIVE_STATUSES[o.status]; }).map(function (o) {
          return "<button class='cancel-order' data-id='" + esc(o.id) + "' data-order-no='" + esc(o.order_no) + "'>\u274C Cancel " + esc(o.order_no) + '</button>';
        }).join('') +
        "<button class='print-session' data-session-id='" + esc(sessionId) + "'>🖨 Print food bill</button>"
      : "<button class='print-session' data-session-id='" + esc(sessionId) + "'>🖨 Print combined receipt</button>" +
        (unpaid ? "<button class='settle-session' data-session-id='" + esc(sessionId) + "'>✓ Mark session PAID</button>" : '');
    var wrapper = document.createElement('div');
    wrapper.className = 'session-bill' + (isBooking ? ' booking' : '');
    wrapper.innerHTML =
      "<div class='session-bill-head'>" +
        "<div><div class='session-bill-title'>" + title + '</div>' +
        "<div class='session-bill-sub'>" + sub + '</div></div>' +
        "<div class='session-bill-total'>" + money(bill.currency, bill.total) +
          (invoiced ? '<div>Due ' + money(bill.currency, due) + '</div>' : '') + '</div>' +
      '</div>' +
      "<div class='session-bill-actions'>" + actions + '</div>' +
      "<div class='session-bill-orders'></div>";
    return wrapper;
  }

  // One bill for the whole stay, fetched from the server so that dates, tax and
  // balance match the printed bill. The last copy is shown while refreshing.
  var folioCache = {};

  function folioHtml(f) {
    var cur = f.currency;
    function row(label, value, cls) {
      return "<div class='" + (cls || 'row') + "'><span>" + esc(label) + '</span><span>' + value + '</span></div>';
    }
    return "<div class='bill'>" +
      f.days.map(function (d) {
        return "<div class='items'><div class='line'><span class='nm'><b>" + esc(d.label) + '</b></span></div>' +
          d.lines.map(function (l) {
            return "<div class='line'><span class='nm'>" + esc(l.quantity) + '\u00D7 ' + esc(l.name) + ' ' + (l.status ? itemStatusPill(l) : '') +
              "</span><span class='amt'>" + money(cur, l.amount) + '</span></div>';
          }).join('') + '</div>';
      }).join('') +
      "<div class='totals'>" + row('Subtotal', money(cur, f.subtotal)) +
        f.taxes.map(function (t) { return row(t.label, money(cur, t.amount)); }).join('') +
        (f.rounding ? row('Round off', money(cur, f.rounding)) : '') +
        row('Total', money(cur, f.total), 'row grand') +
        (f.paid ? row('Already paid', money(cur, f.paid)) + row('Due', money(cur, f.due), 'row grand') : '') +
      '</div></div>';
  }

  function fillFolio(wrapper, no) {
    function show(f) {
      wrapper.querySelector('.session-bill-orders').innerHTML = folioHtml(f);
      wrapper.querySelector('.session-bill-total').textContent = money(f.currency, f.total);
    }
    if (folioCache[no]) show(folioCache[no]);
    sfetch('/rooms/bookings/' + encodeURIComponent(no) + '/folio')
      .then(function (r) {
        if (!r.ok) throw new Error('Could not load the booking bill');
        return r.json();
      })
      .then(function (f) { folioCache[no] = f; show(f); })
      .catch(function (e) { errEl.textContent = e.message; });
  }

  function render(orders) {
    errEl.textContent = '';
    cardsEl.innerHTML = '';

    var notify = window.DineNotify;

    if (_firstRender) {
      if (notify) notify.seedKnown((orders || []).map(function (o) { return o.id; }));
      _firstRender = false;
    }

    if (notify) {
      orders.forEach(function (o) {
        if (o.status === 'ready' && _prevStatus[o.id] && _prevStatus[o.id] !== 'ready') {
          notify.onOrderReady(o);
        }
        (o.items || []).forEach(function (item) {
          var key = String(o.id) + ':' + String(item.id || item.name);
          if (item.status === 'ready' && _prevItemStatus[key] && _prevItemStatus[key] !== 'ready') {
            notify.onItemReady(o, item);
          }
        });
      });
    }

    orders.forEach(function (o) {
      _prevStatus[o.id] = o.status;
      (o.items || []).forEach(function (item) {
        _prevItemStatus[String(o.id) + ':' + String(item.id || item.name)] = item.status;
      });
    });

    ORDERS = {};
    orders = (orders || []).slice().sort(function (a, b) {
      return new Date(b.created_at) - new Date(a.created_at);
    });
    renderSummary(orders);
    renderDelayedPanel(orders);
    if (!orders.length) { emptyEl.style.display = 'block'; return; }
    emptyEl.style.display = 'none';

    var groupedSessions = sessionGroups(orders);
    var sessionContainers = {};
    orders.forEach(function (o) {
      ORDERS[o.id] = o;
      var bookingKey = orderGroupKey(o);
      if (bookingKey && bookingKey.indexOf('booking:') === 0 && groupedSessions[bookingKey]) {
        if (!sessionContainers[bookingKey]) {
          sessionContainers[bookingKey] = renderSessionHeader(bookingKey, groupedSessions[bookingKey]);
          cardsEl.appendChild(sessionContainers[bookingKey]);
          fillFolio(sessionContainers[bookingKey], o.booking_no);
        }
        return;
      }
      var cur  = o.currency;
      var who  = o.order_type === 'room_service'
        ? '🛏 ' + esc(o.booking_no || ('#' + o.booking_id)) +
          (o.room_number ? ' · Room ' + esc(o.room_number) : '')
        : o.order_type === 'takeaway'
          ? '🥡 ' + (o.customer_name ? esc(o.customer_name) : 'Takeaway')
          : 'Table ' + esc(o.table_number);
      var zone = o.zone ? "<div class='zone'>Zone: " + esc(o.zone) + '</div>' : '';
      var when = new Date(o.created_at);
      var whenTxt = isNaN(when.getTime()) ? esc(o.created_at) : when.toLocaleString();

      var isActive = ACTIVE_STATUSES[o.status];
      var elapsedBadge = '';
      if (isActive) {
        var mins = elapsedMinutes(o.created_at);
        var info = elapsedInfo(mins);
        elapsedBadge =
          "<span class='elapsed-badge elapsed-" + info.cls + "' " +
            "data-placed-at='" + esc(o.created_at) + "'>" +
            info.label + ' ' + info.urgency +
          '</span>';
      }

      var body = cardBody(o, cur);
      if (o.invoice_due != null) {
        body.totals += "<div class='row grand'><span>Due on " + esc(o.invoice_number) + '</span><span>' +
          money(cur, o.invoice_due) + '</span></div>';
      }
      var card = document.createElement('div');
      card.className = 'bill';
      card.innerHTML =
        "<div class='bill-top'>" +
          '<div>' +
            "<div class='bill-no'>"   + esc(o.order_no)  + '</div>' +
            "<div class='bill-who'>"  + who               + '</div>' + zone +
            "<div class='bill-when'>" + whenTxt            + '</div>' +
          '</div>' +
          "<div class='badges'>" +
            "<span class='pill " + esc(o.status) + "'>" + esc(o.status) + '</span>' +
            (elapsedBadge ? elapsedBadge : '') +
            "<span class='pay "  + (o.payment_status === 'verified' ? 'paid' : 'unpaid') + "'>" +
              (o.payment_status === 'verified' ? 'PAID' : 'UNPAID') +
            '</span>' +
          '</div>' +
        '</div>' +
        "<div class='items'>"   + body.items + '</div>' +
        "<div class='totals'>" + body.totals + '</div>' +
        "<div class='bill-actions'>" +
          "<button class='print' data-id='" + esc(o.id) + "'>\uD83D\uDDB8 Print receipt</button>" +
          (o.payment_status !== 'verified'
            ? "<button class='mark-paid'   data-id='" + esc(o.id) + "' data-payment='paid'>\u2713 Mark bill PAID</button>"
            : "<button class='mark-unpaid' data-id='" + esc(o.id) + "' data-payment='unpaid'>\u21A9 Mark bill UNPAID</button>") +
          (isActive
            ? "<button class='cancel-order' data-id='" + esc(o.id) + "' data-order-no='" + esc(o.order_no) + "'>\u274C Cancel order</button>"
            : '') +
        '</div>';
      var groupKey = orderGroupKey(o);
      var session = groupKey && groupedSessions[groupKey];
      if (session) {
        if (!sessionContainers[groupKey]) {
          sessionContainers[groupKey] = renderSessionHeader(groupKey, session);
          cardsEl.appendChild(sessionContainers[groupKey]);
        }
        sessionContainers[groupKey].querySelector('.session-bill-orders').appendChild(card);
      } else {
        cardsEl.appendChild(card);
      }
    });

    // Print buttons
    Array.prototype.forEach.call(cardsEl.querySelectorAll('button.print'), function (btn) {
      btn.addEventListener('click', function () { printReceipt(ORDERS[btn.getAttribute('data-id')]); });
    });

    // Combined session bill actions. Individual order cards remain available
    // inside the group for kitchen status and audit history.
    Array.prototype.forEach.call(cardsEl.querySelectorAll('button.print-session'), function (btn) {
      btn.addEventListener('click', function () {
        var members = groupedSessions[btn.getAttribute('data-session-id')];
        if (!members) return;
        if (members[0].booking_id) {
          var booking = '/rooms/bookings/' + encodeURIComponent(members[0].booking_no);
          thermalPrint(booking + '/print', null, function () { window.open(booking + '/receipt', '_blank'); });
          return;
        }
        printReceipt(combinedBill(members));
      });
    });

    Array.prototype.forEach.call(cardsEl.querySelectorAll('button.pay-booking'), function (btn) {
      btn.addEventListener('click', function () {
        var mode = askPaymentMode();
        if (!mode) return;
        btn.disabled = true;
        sfetch('/rooms/bookings/' + encodeURIComponent(btn.getAttribute('data-booking-no')) + '/paid', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ payment_method: mode }),
        })
          .then(function (r) {
            if (!r.ok) return r.json().then(function (d) { throw new Error(d.detail || 'Could not settle the booking'); });
            load();
          })
          .catch(function (e) { btn.disabled = false; errEl.textContent = e.message; });
      });
    });
    Array.prototype.forEach.call(cardsEl.querySelectorAll('button.settle-session'), function (btn) {
      btn.addEventListener('click', function () {
        var sessionId = btn.getAttribute('data-session-id');
        confirmSettle().then(function (confirmed) {
          if (!confirmed) return;
          var mode = askPaymentMode();
          if (!mode) return;
          btn.disabled = true;
          sfetch('/manager/session/settle', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ restaurant: restaurant(), session_id: sessionId, payment_method: mode }),
          })
            .then(function (r) {
              if (!r.ok) throw new Error('Could not settle table bill');
              return r.json();
            })
            .then(function () { load(); })
            .catch(function (e) { btn.disabled = false; errEl.textContent = e.message; });
        });
      });
    });

    // Payment toggle
    Array.prototype.forEach.call(cardsEl.querySelectorAll('button.mark-paid, button.mark-unpaid'), function (btn) {
      btn.addEventListener('click', function () {
        btn.disabled = true;
        var isPaid   = btn.getAttribute('data-payment') === 'paid';
        var mode     = isPaid ? askPaymentMode() : null;
        if (isPaid && !mode) { btn.disabled = false; return; }
        var orderId  = btn.getAttribute('data-id');
        var card     = btn.closest('.bill');
        if (card) {
          var other = card.querySelector(isPaid ? '.mark-paid' : '.mark-unpaid');
          if (other) {
            other.className   = isPaid ? 'mark-unpaid' : 'mark-paid';
            other.setAttribute('data-payment', isPaid ? 'unpaid' : 'paid');
            other.textContent = isPaid ? '\u21A9 Mark bill UNPAID' : '\u2713 Mark bill PAID';
            other.disabled    = false;
          }
          if (ORDERS[orderId]) ORDERS[orderId].payment_status = isPaid ? 'verified' : 'unpaid';
        }
        sfetch('/manager/orders/' + encodeURIComponent(orderId) + '/payment', {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ payment_status: isPaid ? 'verified' : 'unpaid', payment_method: mode }),
        })
          .then(function (r) {
            if (!r.ok) throw new Error('Could not change payment status');
            return r.json();
          })
          .then(function () {
            // With realtime the channel fires immediately; without it do a quick reload.
            if (!realtimeActive) quietLoad();
          })
          .catch(function (e) { btn.disabled = false; errEl.textContent = e.message; load(); });
      });
    });

    // Cancel order — cancels every active item in the order (server cascade).
    // The DB write triggers a realtime push to the kitchen screen which
    // removes the card via poll() (active_only excludes fully terminal orders).
    Array.prototype.forEach.call(cardsEl.querySelectorAll('button.cancel-order'), function (btn) {
      btn.addEventListener('click', function () {
        var orderId  = btn.getAttribute('data-id');
        var orderNo  = btn.getAttribute('data-order-no');
        askConfirm({ title: 'Cancel order', message: 'Cancel order ' + orderNo + '? It will not be billed, including food already being prepared.', okText: 'Yes, cancel', cancelText: 'Keep' }).then(function (ok) {
        if (!ok) return;
        btn.disabled = true;
        sfetch('/manager/orders/' + encodeURIComponent(orderId) + '/cancel', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        })
          .then(function (r) {
            if (!r.ok) throw new Error('Could not cancel order');
            return r.json();
          })
          .then(function () {
            var card = btn.closest('.bill');
            if (card) card.parentNode && card.parentNode.removeChild(card);
            delete ORDERS[orderId];
            renderSummary(Object.values(ORDERS));
            renderDelayedPanel(Object.values(ORDERS));
            if (!Object.keys(ORDERS).length) emptyEl.style.display = 'block';
          })
          .catch(function (e) { btn.disabled = false; errEl.textContent = e.message; });
        });
      });
    });
  }

  // ── Thermal receipt ───────────────────────────────────────────────────────
  function askPaymentMode() {
    return window.prompt('Payment mode: cash, upi, card or other', 'cash');
  }

  function printReceipt(o) {
    if (!o) return;
    thermalPrint('/invoicing/print', { order_ids: o.order_ids || [o.id] },
      function () { browserReceipt(o); });
  }

  // On-screen receipt, used only while no thermal printer is set up.
  function browserReceipt(o) {
    // Official invoices are rendered by the server from the stored record.
    var ids = o.order_ids || [o.id];
    if (o.invoice_number) {
      window.open('/invoicing/receipt?order_ids=' + ids.join(','), '_blank');
      return;
    }
    var cfg  = RECEIPT_CFG || {};
    var name = cfg.name || (window.__restName || restaurant());
    var when = new Date(o.created_at);
    var dateStr, timeStr;
    if (isNaN(when.getTime())) { dateStr = esc(o.created_at); timeStr = ''; }
    else {
      dateStr = when.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: '2-digit', weekday: 'short' });
      timeStr = when.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
    }
    var header =
      "<div class='r-center'>" +
      "<div class='r-name'>" + esc(name) + '</div>' +
      (cfg.subtitle ? '<div>' + esc(cfg.subtitle) + '</div>' : '') +
      (cfg.address  ? "<div class='r-small'>" + esc(cfg.address)  + '</div>' : '') +
      (cfg.fssai    ? "<div class='r-small'>FSSAI No. " + esc(cfg.fssai) + '</div>' : '') +
      (cfg.phone    ? "<div class='r-small'>Tel. "      + esc(cfg.phone) + '</div>' : '') +
      '</div>';
    var split = splitUsable(o);
    var liveItems = (o.items || []).filter(function (it) { return it.status !== 'cancelled'; });
    function itemRow(it) {
      var q  = Number(it.quantity  || 0);
      var lt = Number(it.line_total != null ? it.line_total : (Number(it.price || 0) * q));
      var rt = Number(it.price     != null ? it.price      : (q ? lt / q : 0));
      return '<tr><td>' + esc(it.name) + "</td><td class='n'>" + q + "</td><td class='n'>" + num(rt) + "</td><td class='n'>" + num(lt) + '</td></tr>';
    }
    // Per category: heading, items, then its subtotal and tax (food: with the
    // CGST / SGST breakup). Orders without a usable split keep the old layout.
    var items = split
      ? billGroups(o, liveItems).map(function (g) {
          return "<tr><td colspan='4'><b>" + esc(g.label) + '</b></td></tr>' +
            g.items.map(itemRow).join('') +
            g.rows.map(function (r) {
              return "<tr><td colspan='3'" + (r.sub ? " style='padding-left:10px'" : '') + '>' + (r.sub ? '' : '<b>') + esc(r.label) + (r.sub ? '' : '</b>') +
                "</td><td class='n'>" + num(r.amount) + '</td></tr>';
            }).join('');
        }).join('')
      : liveItems.map(itemRow).join('');
    var totalsHtml = split
      ? ''
      : "<div class='r-row'><span></span><span>Sub Total: " + num(o.subtotal) + '</span></div>' +
        (Number(o.tax) ? "<div class='r-row'><span></span><span>Tax: " + num(o.tax) + '</span></div>' : '') +
        "<div class='r-row'><span></span><span>Food Total: " + num(o.total) + '</span></div>';
    var who = o.order_type === 'takeaway'
      ? ('Takeaway' + (o.customer_name ? ' · ' + esc(o.customer_name) : ''))
      : o.order_type === 'room_service'
        ? ('🛏 Booking ' + esc(o.booking_no || o.booking_id || '') +
           (o.room_number ? ' · Room ' + esc(o.room_number) : ''))
        : ('Tbl: ' + esc(o.table_number));
    var qrUri = upiUri(o.total);
    receiptEl.innerHTML =
      header +
      "<hr class='r-sep'/><div class='r-center'>*** PROVISIONAL BILL ***</div><hr class='r-sep'/>" +
      "<div class='r-row r-small'><span>" + dateStr + ' ' + timeStr + "</span><span>Order: " + esc(o.order_no) + '</span></div>' +
      "<div class='r-row r-small'><span>" + who + '</span>' + (o.zone ? '<span>' + esc(o.zone) + '</span>' : '<span></span>') + '</div>' +
      "<hr class='r-sep'/>" +
      "<table><thead><tr><th>Name Of Item</th><th class='n'>Qty</th><th class='n'>Rate</th><th class='n'>Amount</th></tr></thead>" +
      '<tbody>' + items + '</tbody></table>' +
      "<hr class='r-sep'/>" +
      totalsHtml +
      "<hr class='r-sep'/>" +
      "<div class='r-total'>" + (split ? 'GRAND TOTAL' : 'TOTAL') + " =&gt; RS. " + num(o.total) + '</div>' +
      (qrUri
        ? "<div class='r-qr'><div id='receiptQr'></div><div class='r-qr-label'>Scan to pay RS. " + num(o.total) + '</div></div>'
        : '') +
      (cfg.gstin ? "<div class='r-small'>GSTIN: " + esc(cfg.gstin) + '</div>' : '') +
      "<div class='r-center' style='margin-top:6px'>***** " + esc(cfg.footer || 'Thank You') + ' *****</div>';
    if (qrUri && window.QRCode) {
      try {
        renderQr(document.getElementById('receiptQr'), qrUri, 180);
      } catch (e) { /* print the receipt even if the QR cannot render */ }
    }
    setTimeout(function () { window.print(); }, 150);
  }

  // ── Load & quiet refresh ──────────────────────────────────────────────────
  function load() {
    fetchReceiptCfg();
    fetchUpiCfg();
    fetchRoomCheckoutAlerts();
    fetchSummary();
    sfetch('/manager/orders?' + query())
      .then(function (r) { if (!r.ok) throw new Error('Load failed (' + r.status + ')'); return r.json(); })
      .then(function (data) {
        if (data.length && data[0].restaurant_name) window.__restName = data[0].restaurant_name;
        _lastSig = signature(data);
        render(data);
      })
      .catch(function (e) { errEl.textContent = e.message; });
  }

  // Like load() but skips render when nothing changed.
  function quietLoad() {
    if (document.hidden) return;
    if (document.getElementById('modalBg').classList.contains('open')) return;
    fetchRoomCheckoutAlerts();
    fetchSummary();
    sfetch('/manager/orders?' + query())
      .then(function (r) { if (!r.ok) throw Error(); return r.json(); })
      .then(function (data) {
        if (data.length && data[0].restaurant_name) window.__restName = data[0].restaurant_name;
        var sig = signature(data);
        if (sig !== _lastSig) { _lastSig = sig; render(data); }
      })
      .catch(function () {});
  }

  // Blank dates mean the current business day, so an open screen rolls over at
  // the cutoff by itself.
  function setToday() {
    document.getElementById('dateFrom').value = '';
    document.getElementById('dateTo').value   = '';
  }

  // ── Realtime setup ────────────────────────────────────────────────────────
  // Server-relayed realtime pings (see realtime.js).
  function setupRealtime(identity) {
    if (!window.RealtimeManager || !identity) return Promise.resolve(false);
    var rm = window.RealtimeManager;
    // quietLoad() skips re-render when the signature hasn't changed,
    // so rapid successive pings do not flicker the UI.
    rm.on('orders', quietLoad);
    rm.on('order_items', quietLoad);
    rm.on('resync', quietLoad);
    rm.on('live', function (live) { realtimeActive = live; });
    return rm.init()
      .then(function (ok) { realtimeActive = ok; return ok; })
      .catch(function () { return false; });
  }

  // ── Degraded polling: only fires while the realtime relay is down ─────────
  function startFallbackPolling() {
    if (_fallbackTimer) return;
    _fallbackTimer = setInterval(function () {
      if (!realtimeActive) quietLoad();
    }, FALLBACK_POLL_MS);
  }

  // Page focus recovery — pull a fresh snapshot when tab becomes visible.
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) quietLoad();
  });
  window.addEventListener('focus', quietLoad);

  // ── Auth + init ───────────────────────────────────────────────────────────
  function loadIdentity() {
    return fetch('/auth/me', { credentials: 'include' })
      .then(function (r) {
        if (r.status === 401 || r.status === 402) { location.href = '/login.html'; throw new Error('auth'); }
        return r.json();
      })
      .then(function (me) {
        if (window.DineNotify) window.DineNotify.init('manager');
        startFallbackPolling();
        return setupRealtime(me);
      })
      .catch(function () {});
  }

  // ── Event wiring ──────────────────────────────────────────────────────────
  document.getElementById('applyBtn').onclick           = load;
  document.getElementById('todayBtn').onclick           = function () { setToday(); load(); };
  document.getElementById('tokenBtn').onclick           = function () { promptToken(true); };
  document.getElementById('receiptSettingsBtn').onclick = openReceiptSettings;
  document.getElementById('rsCancel').onclick           = closeReceiptSettings;
  document.getElementById('modalBg').addEventListener('click', function (e) {
    if (e.target === this) closeReceiptSettings();
  });

  document.getElementById('rsSave').onclick = function () {
    var btn  = this;
    var body = {
      restaurant: restaurant(),
      name:       document.getElementById('rsName').value.trim(),
      subtitle:   document.getElementById('rsSubtitle').value.trim(),
      address:    document.getElementById('rsAddress').value.trim(),
      fssai:      document.getElementById('rsFssai').value.trim(),
      phone:      document.getElementById('rsPhone').value.trim(),
      gstin:      document.getElementById('rsGstin').value.trim(),
      footer:     document.getElementById('rsFooter').value.trim(),
    };
    btn.disabled = true;
    sfetch('/manager/receipt-profile', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
      .then(function (r) { if (!r.ok) throw new Error('Save failed (' + r.status + ')'); return r.json(); })
      .then(function (cfg) { RECEIPT_CFG = cfg || {}; closeReceiptSettings(); })
      .catch(function (e) { errEl.textContent = e.message; })
      .then(function () { btn.disabled = false; });
  };

  // ── Thermal printer settings ──────────────────────────────────────────────
  function el(id) { return document.getElementById(id); }

  function showPrinterFields() {
    var conn = el('prConnection').value;
    Array.prototype.forEach.call(document.querySelectorAll('#printerModalBg [data-conn]'), function (n) {
      n.style.display = n.getAttribute('data-conn') === conn ? '' : 'none';
    });
  }

  function printerForm() {
    return {
      connection:   el('prConnection').value,
      host:         el('prConnection').value === 'network' ? el('prHost').value.trim() : '',
      port:         Number(el('prPort').value) || 9100,
      printer_name: el('prName').value,
      paper_width:  Number(el('prWidth').value),
      copies:       Number(el('prCopies').value) || 1,
      auto_cut:     el('prCut').checked,
      print_qr:     el('prQr').checked,
    };
  }

  function closePrinterSettings() { el('printerModalBg').classList.remove('open'); }

  el('printerSettingsBtn').onclick = function () {
    printerApi('/invoicing/printer', null, 'GET').then(function (data) {
      var s = data.settings || {};
      var names = data.windows_printers || [];
      if (s.printer_name && names.indexOf(s.printer_name) < 0) names = names.concat(s.printer_name);
      el('prName').innerHTML = "<option value=''>Choose a printer</option>" + names.map(function (n) {
        return "<option value='" + esc(n) + "'>" + esc(n) + '</option>';
      }).join('');
      el('prConnection').value = s.connection || 'network';
      el('prHost').value       = s.host || '';
      el('prPort').value       = s.port || 9100;
      el('prName').value       = s.printer_name || '';
      el('prWidth').value      = String(s.paper_width || 80);
      el('prCopies').value     = s.copies || 1;
      el('prCut').checked      = s.auto_cut !== false;
      el('prQr').checked       = s.print_qr !== false;
      el('prMsg').textContent  = '';
      showPrinterFields();
      el('printerModalBg').classList.add('open');
    }).catch(function (e) { errEl.textContent = e.message; });
  };

  function printerAction(button, url, method, done) {
    button.disabled = true;
    el('prMsg').textContent = '';
    printerApi(url, printerForm(), method)
      .then(done)
      .catch(function (e) { el('prMsg').textContent = e.message; })
      .then(function () { button.disabled = false; });
  }

  el('prConnection').onchange = showPrinterFields;
  el('prCancel').onclick = closePrinterSettings;
  el('printerModalBg').addEventListener('click', function (e) {
    if (e.target === this) closePrinterSettings();
  });
  el('prPreview').onclick = function () {
    printerApi('/invoicing/printer/preview?paper_width=' + el('prWidth').value, null, 'GET')
      .then(function (data) { showReceiptPreview(data); })
      .catch(function (e) { el('prMsg').textContent = e.message; });
  };
  el('prTest').onclick = function () {
    printerAction(this, '/invoicing/printer/test', 'POST', function () {
      el('prMsg').textContent = 'Test receipt sent to the printer.';
    });
  };
  el('prSave').onclick = function () {
    printerAction(this, '/invoicing/printer', 'PUT', function () {
      closePrinterSettings();
      printerToast('Printer settings saved');
    });
  };

  document.getElementById('csvBtn').onclick = function () {
    window.open('/manager/orders.csv?' + query(), '_blank');
  };
  document.getElementById('jsonBtn').onclick = function () {
    sfetch('/manager/orders?' + query())
      .then(function (r) { return r.json(); })
      .then(function (data) {
        var a = document.createElement('a');
        a.href = URL.createObjectURL(new Blob([JSON.stringify(data.filter(function (o) { return o.in_range !== false; }), null, 2)], { type: 'application/json' }));
        a.download = 'orders-' + restaurant() + '.json';
        a.click();
      })
      .catch(function (e) { errEl.textContent = e.message; });
  };

  document.getElementById('restaurant').addEventListener('change', function () {
    document.getElementById('availLink').href = 'availability.html?r=' + encodeURIComponent(restaurant());
    // When switching restaurant, re-init realtime for the new outlet.
    // Re-fetch identity first so we get the updated outletId.
    if (window.RealtimeManager) window.RealtimeManager.destroy();
    realtimeActive = false;
    if (_fallbackTimer) { clearInterval(_fallbackTimer); _fallbackTimer = null; }
    load();
    loadIdentity();
  });

  // ── Init ──────────────────────────────────────────────────────────────────
  (function () {
    var r = new URLSearchParams(location.search).get('r');
    if (r) {
      document.getElementById('restaurant').value = r;
      document.getElementById('availLink').href   = 'availability.html?r=' + encodeURIComponent(r);
    }
    setToday();
    load();
    loadIdentity();
  }());

}());
