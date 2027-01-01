// rooms.js — booking-level room-service food ordering and separate food bills
(function () {
  'use strict';

  var state = { bookings: [], menu: [], selected: null, detail: null };
  var orderRows = [];
  var canManage = false;

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function money(n) { return '₹' + Number(n || 0).toFixed(2); }
  function showErr(e) { $('err').textContent = e && e.message ? e.message : String(e || ''); }
  function api(path, options) {
    options = options || {};
    options.credentials = 'include';
    return sfetch(path, options).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error((d && d.detail) || ('Request failed (' + r.status + ')'));
        return d;
      });
    });
  }

  function renderBookings() {
    $('bookings').innerHTML = state.bookings.map(function (b) {
      return '<button class="booking' + (state.selected === b.booking_no ? ' active' : '') + '" data-booking="' + esc(b.booking_no) + '">' +
        '<b>' + esc(b.booking_no) + '</b> · ' + esc(b.guest_name) +
        '<div class="muted">' + esc((b.rooms || []).join(', ') || 'No room') + ' · ' + esc(b.status) + '</div>' +
        '<div class="muted">Food ' + money(b.food_total) + ' · Due ' + money(b.amount_due) + '</div>' +
        (b.checkout_overdue ? '<div style="color:#f87171;font-weight:800">Checkout passed</div>' : '') +
        '</button>';
    }).join('') || '<p class="muted">No bookings yet.</p>';
  }

  function orderRowHtml(row) {
    var opts = state.menu.map(function (m) {
      return '<option value="' + m.id + '"' + (String(row.id) === String(m.id) ? ' selected' : '') + '>' +
        esc(m.name) + ' — ' + money(m.price) + '</option>';
    }).join('');
    return '<div class="item" data-row="' + row.key + '">' +
      '<select data-item aria-label="Dish">' + opts + '</select>' +
      '<input data-qty aria-label="Quantity" type="number" min="1" max="99" value="' + (row.qty || 1) + '" />' +
      '<input data-note aria-label="Special request" placeholder="Special request" value="' + esc(row.note || '') + '" />' +
      '</div>';
  }

  // datetime-local wants local time as YYYY-MM-DDTHH:mm.
  function toLocalInput(iso) {
    if (!iso) return '';
    var d = new Date(iso);
    return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  }

  function stayFormHtml(b) {
    if (!canManage || b.status !== 'OPEN') return '';
    return '<h3>Change stay dates</h3>' +
      '<div class="row">' +
      '<label>Check-in <input id="editCheckIn" type="datetime-local" value="' + toLocalInput(b.check_in_at) + '" /></label>' +
      '<label>Checkout <input id="editCheckOut" type="datetime-local" value="' + toLocalInput(b.check_out_at) + '" /></label>' +
      '<button class="secondary" id="saveDates">Update dates</button>' +
      '</div>';
  }

  function saveDates() {
    var b = state.detail.booking;
    var body = {};
    // Send only what changed; an emptied field keeps the saved value.
    [['editCheckIn', 'check_in_at'], ['editCheckOut', 'check_out_at']].forEach(function (f) {
      var value = $(f[0]).value;
      if (value && value !== toLocalInput(b[f[1]])) body[f[1]] = new Date(value).toISOString();
    });
    if (!Object.keys(body).length) { showErr(new Error('Change a date first.')); return; }
    showErr('');
    api('/rooms/bookings/' + encodeURIComponent(state.selected), {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(function () { return load(); }).catch(showErr);
  }

  function renderDetail() {
    var d = state.detail;
    if (!d) { $('detail').innerHTML = '<h2>Select a booking</h2>'; return; }
    var b = d.booking, t = d.totals;
    var orders = (d.orders || []).map(function (o) {
      return '<tr><td>' + esc(o.order_no) + '</td><td>' + esc(o.room_number || '') + '</td>' +
        '<td>' + esc(o.status) + '</td><td>' + esc(o.payment_status) + '</td>' +
        '<td>' + money(o.total) + '</td></tr>';
    }).join('') || '<tr><td colspan="5" class="muted">No food orders.</td></tr>';
    var dailyRows = (d.daily || []).map(function (day) {
      return '<tr><td>' + esc(day.date) + '</td><td>' + day.order_count + '</td>' +
        '<td>' + money(day.food_total) + '</td><td>' + money(day.paid_total) + '</td>' +
        '<td>' + money(day.amount_due) + '</td></tr>';
    }).join('') || '<tr><td colspan="5" class="muted">No food orders.</td></tr>';
    $('detail').innerHTML =
      '<h2>' + esc(b.booking_no) + ' · ' + esc(b.guest_name) + '</h2>' +
      '<p class="muted">Rooms: ' + esc((b.rooms || []).join(', ') || 'none') + ' · ' + esc(b.status) +
        (b.check_out_at ? ' · Checkout ' + esc(new Date(b.check_out_at).toLocaleString()) : '') + '</p>' +
      (b.checkout_overdue ? '<p style="color:#f87171;font-weight:800">Checkout time has passed. ' +
        (canManage ? 'Change the checkout date to add new items.' : 'Ask a manager to extend the stay to add new items.') + '</p>' : '') +
      stayFormHtml(b) +
      '<h3>New food order</h3>' +
      '<div class="row"><input id="orderRoom" aria-label="Room" placeholder="Room" value="' + esc((b.rooms || [])[0] || '') + '" /></div>' +
      '<div id="orderRows">' + orderRows.map(orderRowHtml).join('') + '</div>' +
      '<div class="row"><button class="secondary" id="addRow">Add dish</button>' +
      '<button id="sendOrder">Send to kitchen</button></div>' +
      '<h3>Food by date</h3>' +
      '<table class="orders"><thead><tr><th>Date</th><th>Orders</th><th>Food</th><th>Paid</th><th>Due</th></tr></thead>' +
      '<tbody>' + dailyRows + '</tbody></table>' +
      '<div class="total">Stay total: ' + money(t.food_total) + ' · Paid: ' + money(t.paid_total) + ' · Due: ' + money(t.amount_due) + '</div>' +
      '<h3>Food orders</h3>' +
      '<table class="orders"><thead><tr><th>Order</th><th>Room</th><th>Status</th><th>Payment</th><th>Total</th></tr></thead>' +
      '<tbody>' + orders + '</tbody></table>' +
      '<div class="row">' +
      '<button class="secondary" id="printBill">Print food bill</button>' +
      '<button id="markPaid">Mark booking paid</button>' +
      (canManage ? '<button class="danger" id="closeBooking">Close booking</button>' : '') +
      '</div>';
  }

  function load() {
    return api('/rooms/bootstrap').then(function (data) {
      state.bookings = data.bookings || [];
      state.menu = data.menu || [];
      canManage = !!data.canManage;
      var panel = $('newBookingPanel');
      if (panel) panel.style.display = canManage ? '' : 'none';
      renderBookings();
      if (state.selected) return selectBooking(state.selected);
    }).catch(showErr);
  }

  function selectBooking(no) {
    state.selected = no;
    return api('/rooms/bookings/' + encodeURIComponent(no)).then(function (data) {
      state.detail = data;
      orderRows = [{ key: 1, id: state.menu[0] ? state.menu[0].id : '', qty: 1, note: '' }];
      renderBookings();
      renderDetail();
    }).catch(showErr);
  }

  function createBooking() {
    if (!canManage) { showErr(new Error('Only a manager can add room bookings.')); return; }
    var checkIn = $('checkInAt').value;
    var checkOut = $('checkOutAt').value;
    var body = {
      booking_no: $('bookingNo').value.trim(),
      guest_name: $('guestName').value.trim(),
      phone: $('phone').value.trim(),
      check_in_at: checkIn ? new Date(checkIn).toISOString() : null,
      check_out_at: checkOut ? new Date(checkOut).toISOString() : null,
      rooms: $('rooms').value.split(',').map(function (r) { return r.trim(); }).filter(Boolean),
    };
    api('/rooms/bookings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(function (b) {
      $('bookingNo').value = ''; $('guestName').value = ''; $('phone').value = ''; $('rooms').value = '';
      $('checkInAt').value = ''; $('checkOutAt').value = '';
      return load().then(function () { return selectBooking(b.booking_no); });
    }).catch(showErr);
  }

  // An unconfirmed order keeps its ID, so sending it again cannot duplicate it.
  var unconfirmed = {};
  function sendOrder() {
    var items = Array.prototype.map.call(document.querySelectorAll('#orderRows .item'), function (row) {
      return {
        menu_item_id: Number(row.querySelector('[data-item]').value),
        quantity: Number(row.querySelector('[data-qty]').value) || 1,
        instructions: row.querySelector('[data-note]').value.trim(),
      };
    });
    if (!items.length) return;
    var body = { room_number: $('orderRoom').value.trim(), items: items };
    var sig = state.selected + JSON.stringify(body);
    unconfirmed[sig] = unconfirmed[sig] ||
      Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
    body.request_id = unconfirmed[sig];
    api('/rooms/bookings/' + encodeURIComponent(state.selected) + '/orders', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(function () {
      delete unconfirmed[sig];
      return selectBooking(state.selected);
    }).catch(showErr);
  }

  function askMode() {
    return window.prompt('Payment mode: cash, upi, card or other', 'cash');
  }

  function markDayPaid(day) {
    var mode = askMode();
    if (!mode) return;
    api('/rooms/bookings/' + encodeURIComponent(state.selected) + '/paid', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ payment_method: mode, date: day }),
    }).then(function () { return load(); }).catch(showErr);
  }

  function markPaid() {
    var mode = askMode();
    if (!mode) return;
    api('/rooms/bookings/' + encodeURIComponent(state.selected) + '/paid', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ payment_method: mode }),
    }).then(function () { return load(); }).catch(showErr);
  }

  function closeBooking() {
    api('/rooms/bookings/' + encodeURIComponent(state.selected) + '/close', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    }).then(function () { return load(); }).catch(showErr);
  }

  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-booking]');
    if (b) { selectBooking(b.getAttribute('data-booking')); return; }
    if (e.target.id === 'addRow') {
      orderRows.push({ key: Date.now(), id: state.menu[0] ? state.menu[0].id : '', qty: 1, note: '' });
      renderDetail(); return;
    }
    if (e.target.id === 'sendOrder') { sendOrder(); return; }
    if (e.target.id === 'saveDates') { saveDates(); return; }
    if (e.target.id === 'markPaid') { markPaid(); return; }
    if (e.target.id === 'closeBooking') { closeBooking(); return; }
    if (e.target.getAttribute('data-day-paid')) { markDayPaid(e.target.getAttribute('data-day-paid')); return; }
    if (e.target.id === 'printBill') {
      var booking = '/rooms/bookings/' + encodeURIComponent(state.selected);
      thermalPrint(booking + '/print', null, function () { window.open(booking + '/receipt', '_blank'); });
    }
  });

  $('createBooking').addEventListener('click', createBooking);
  load();
}());
