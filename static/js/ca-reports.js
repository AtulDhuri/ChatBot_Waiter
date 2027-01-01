(function () {
  'use strict';
  var $ = function (id) { return document.getElementById(id); };
  var KINDS = [['food', 'Food'], ['beverage', 'Beverages'], ['alcohol', 'Alcohol']];
  var modes = ['cash', 'upi', 'card', 'other'];
  var requestKey = null; // reused on retry so one bill is never issued twice

  function newKey() {
    return (window.crypto && crypto.randomUUID) ? crypto.randomUUID()
      : Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
  }

  function say(text, isError) {
    $('msg').textContent = text || '';
    $('msg').className = 'msg' + (isError ? ' error' : '');
  }

  function api(path, method, body) {
    var opts = { method: method || 'GET' };
    if (body) { opts.headers = { 'Content-Type': 'application/json' }; opts.body = JSON.stringify(body); }
    return sfetch('/invoicing' + path, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (r.ok) return data;
        var d = data.detail;
        if (Array.isArray(d)) d = d.map(function (e) { return e.msg; }).join('; ');
        throw new Error(d || 'Request failed (' + r.status + ')');
      });
    });
  }
  function fail(e) { say(e.message, true); }

  function table(headers, rows, numeric) {
    var head = '<tr>' + headers.map(function (h) { return '<th>' + esc(h) + '</th>'; }).join('') + '</tr>';
    return head + rows.map(function (row) {
      return '<tr>' + row.map(function (v, i) {
        return '<td' + (numeric && numeric[i] ? " class='num'" : '') + '>' + esc(v == null ? '' : v) + '</td>';
      }).join('') + '</tr>';
    }).join('');
  }

  // ── Tabs ────────────────────────────────────────────────────────────────
  $('tabs').addEventListener('click', function (e) {
    var tab = e.target.getAttribute('data-tab');
    if (!tab) return;
    Array.prototype.forEach.call($('tabs').children, function (b) {
      b.classList.toggle('active', b === e.target);
      $('tab-' + b.getAttribute('data-tab')).hidden = b !== e.target;
    });
    say('');
    if (tab === 'billing') loadUnbilled();
    if (tab === 'invoices') loadInvoices();
    if (tab === 'settings') loadSettings();
  });

  // ── Reports ─────────────────────────────────────────────────────────────
  function reportQuery() {
    var p = $('period').value;
    var q = '?period=' + p;
    if (p === 'fy' && $('fy').value) q += '&fy=' + encodeURIComponent($('fy').value.trim());
    if (p === 'custom') q += '&date_from=' + $('from').value + '&date_to=' + $('to').value;
    return q;
  }
  $('period').addEventListener('change', function () {
    $('fyField').hidden = this.value !== 'fy';
    Array.prototype.forEach.call(document.querySelectorAll('.ca .custom'), function (el) {
      el.hidden = $('period').value !== 'custom';
    });
  });
  $('show').addEventListener('click', function () {
    say('Loading…');
    api('/reports/' + $('report').value + reportQuery()).then(function (report) {
      $('result').innerHTML = '<p class="note">' + esc(report.title) + ' — ' + esc(report.period) + '</p>' +
        report.sheets.map(function (s) {
          var headers = s.columns.map(function (c) { return c[0]; });
          var numeric = s.columns.map(function (c) { return c[1] === 'money' || c[1] === 'int'; });
          var shown = s.rows.slice(0, 500);
          var rows = (s.totals ? shown.concat([s.totals]) : shown).map(function (row) {
            return row.map(function (v, i) {
              return s.columns[i][1] === 'money' && v != null ? Number(v).toFixed(2) : v;
            });
          });
          return '<h3>' + esc(s.name) + '</h3><p class="note">' + esc(s.note) +
            (s.rows.length > 500 ? ' Showing 500 of ' + s.rows.length + ' rows; export for all.' : '') +
            '</p><div class="scroll"><table>' + table(headers, rows, numeric) + '</table></div>';
        }).join('');
      say('');
    }).catch(fail);
  });
  ['xlsx', 'csv'].forEach(function (format) {
    $(format).addEventListener('click', function () {
      window.open('/invoicing/reports/' + $('report').value + reportQuery() + '&format=' + format, '_blank');
    });
  });

  // ── New invoice ─────────────────────────────────────────────────────────
  function loadUnbilled() {
    requestKey = null;
    api('/unbilled').then(function (data) {
      $('unbilled').innerHTML = '<tr><th></th><th>Order</th><th>Date</th><th>Type</th><th>Table / room</th>' +
        '<th>Customer</th><th>Total</th><th>Payment flag</th></tr>' +
        data.orders.map(function (o) {
          return '<tr><td><input type="checkbox" class="pick" value="' + o.id + '"></td><td>' + esc(o.order_no) +
            '</td><td>' + esc(new Date(o.created_at).toLocaleString()) + '</td><td>' + esc(o.order_type) +
            '</td><td>' + esc(o.room_number || o.table_number) + '</td><td>' +
            esc(o.guest_name || o.customer_name || '') + '</td><td class="num">' + esc(o.total) +
            '</td><td>' + esc(o.payment_status) + '</td></tr>';
        }).join('');
    }).catch(fail);
  }
  function picked() {
    return Array.prototype.map.call(document.querySelectorAll('.pick:checked'), function (c) { return +c.value; });
  }
  $('invoiceForm').addEventListener('input', function () { requestKey = null; });
  $('unbilled').addEventListener('change', function () { requestKey = null; });
  $('preview').addEventListener('click', function () {
    api('/draft', 'POST', { order_ids: picked() }).then(function (d) {
      $('draft').innerHTML = '<h3>Provisional Bill (not a tax invoice)</h3><table>' +
        table(['Item', 'Qty', 'Rate', 'Taxable', 'Total'], d.lines.map(function (l) {
          return [l.description, l.quantity, l.unit_price, l.taxable, l.total];
        })) + '</table><p><b>CGST ' + esc(d.cgst) + ' · SGST ' + esc(d.sgst) + ' · Other tax ' + esc(d.other) +
        ' · Round off ' + esc(d.rounding) + ' · Total ' + esc(d.total) + '</b></p>';
      say('');
    }).catch(fail);
  });
  $('invoiceForm').addEventListener('submit', function (e) {
    e.preventDefault();
    if (!picked().length) return say('Select at least one order.', true);
    if (!window.confirm('Issue the final invoice? It cannot be edited afterwards.')) return;
    requestKey = requestKey || newKey();
    var body = {
      order_ids: picked(), idempotency_key: requestKey,
      release_table: $('release').checked, payments: []
    };
    ['customer_type', 'customer_name', 'customer_gstin', 'customer_address', 'contact_number',
      'room_number', 'booking_reference', 'notes'].forEach(function (f) {
      var v = $(f).value.trim();
      if (v) body[f] = v;
    });
    if (+$('paidNow').value > 0) {
      body.payments.push({ amount: $('paidNow').value, mode: $('paidMode').value, reference: $('paidRef').value || null });
    }
    api('/invoices', 'POST', body).then(function (inv) {
      say('Issued ' + inv.invoice_number);
      $('draft').innerHTML = '<p><button type="button" data-print="' + inv.id + '">Print ' +
        esc(inv.invoice_number) + '</button></p>';
      $('invoiceForm').reset();
      loadUnbilled();
    }).catch(fail);
  });

  // ── Invoices ────────────────────────────────────────────────────────────
  function loadInvoices() {
    api('/invoices?q=' + encodeURIComponent($('search').value)).then(function (data) {
      $('invoices').innerHTML = '<tr><th>Number</th><th>Date</th><th>Customer</th><th>Room</th><th>Total</th>' +
        '<th>Outstanding</th><th>Payment</th><th>Status</th><th></th></tr>' +
        data.invoices.map(function (i) {
          return '<tr><td>' + esc(i.invoice_number) + '</td><td>' + esc(i.issue_date) + '</td><td>' +
            esc(i.customer_name || '') + '</td><td>' + esc(i.room_number || '') + '</td><td class="num">' +
            esc(i.total_amount) + '</td><td class="num">' + esc(i.outstanding) + '</td><td>' +
            esc(i.payment_status) + '</td><td>' + esc(i.status) + '</td><td><button type="button" data-open="' +
            i.id + '">Open</button></td></tr>';
        }).join('');
    }).catch(fail);
  }
  $('find').addEventListener('click', loadInvoices);
  $('invoices').addEventListener('click', function (e) {
    var id = e.target.getAttribute('data-open');
    if (id) openInvoice(id);
  });

  function openInvoice(id) {
    api('/invoices/' + id).then(function (inv) {
      var reversed = {};
      inv.payments.forEach(function (p) { if (p.reverses_payment_id) reversed[p.reverses_payment_id] = true; });
      var live = inv.status === 'issued';
      $('detail').innerHTML = '<h3>' + esc(inv.invoice_number) + '</h3><p>Total ' + esc(inv.total_amount) +
        ' · Received ' + esc(inv.amount_received) + ' · Outstanding ' + esc(inv.outstanding) +
        ' · Credit notes ' + esc(inv.credit_total) + '</p>' +
        '<table><tr><th>Date</th><th>Entry</th><th>Mode</th><th>Amount</th><th>Reference / reason</th><th></th></tr>' +
        inv.payments.map(function (p) {
          return '<tr><td>' + esc(p.payment_date) + '</td><td>' + esc(p.kind) + '</td><td>' + esc(p.mode) +
            '</td><td class="num">' + esc(p.amount) + '</td><td>' + esc(p.reference || p.reason || '') + '</td><td>' +
            (p.kind === 'payment' && !reversed[p.id] ? '<button type="button" data-reverse="' + p.id + '">Reverse</button>' : '') +
            '</td></tr>';
        }).join('') + '</table>' +
        inv.credit_notes.map(function (c) {
          return '<p>Credit note ' + esc(c.credit_note_number) + ': ' + esc(c.total_amount) + ' (' + esc(c.reason) + ')</p>';
        }).join('') +
        '<div class="bar"><button type="button" data-print="' + inv.id + '">Print / reprint</button>' +
        (live ? '<label>Amount <input id="actAmount" type="number" step="0.01" min="0.01" value="' + esc(inv.outstanding) + '"></label>' +
          '<label>Mode <select id="actMode">' + modeOptions() + '</select></label>' +
          '<label>Reference <input id="actRef" maxlength="80"></label>' +
          '<label>Reason (refund, cancel, credit) <input id="actReason" maxlength="300"></label>' +
          '<button type="button" data-act="payments">Record payment</button>' +
          '<button type="button" data-act="refunds">Record refund</button>' +
          '<button type="button" data-act="credit-notes">Issue credit note for amount</button>' +
          '<button type="button" data-act="cancel">Cancel invoice</button>' : '') + '</div>';
      $('detail').setAttribute('data-id', id);
      $('detail').setAttribute('data-key', newKey());
    }).catch(fail);
  }
  $('detail').addEventListener('click', function (e) {
    var id = $('detail').getAttribute('data-id');
    var act = e.target.getAttribute('data-act');
    var reverse = e.target.getAttribute('data-reverse');
    var path = '/invoices/' + id;
    var body;
    if (reverse) {
      var why = window.prompt('Reason for reversing this payment');
      if (!why) return;
      path += '/payments/' + reverse + '/reverse';
      body = { reason: why };
    } else if (act) {
      var reason = $('actReason').value.trim();
      var key = $('detail').getAttribute('data-key') + ':' + act;
      path += '/' + act;
      if (act === 'cancel') body = { reason: reason };
      else if (act === 'credit-notes') body = { reason: reason, amount: $('actAmount').value || null, idempotency_key: key };
      else {
        body = { amount: $('actAmount').value, mode: $('actMode').value, reference: $('actRef').value || null, idempotency_key: key };
        if (act === 'refunds') body.reason = reason;
      }
      if (act !== 'payments' && !window.confirm('This cannot be undone. Continue?')) return;
    } else return;
    api(path, 'POST', body).then(function () { say('Saved.'); openInvoice(id); loadInvoices(); }).catch(fail);
  });

  ['draft', 'detail'].forEach(function (box) {
    $(box).addEventListener('click', function (e) {
      var id = e.target.getAttribute('data-print');
      if (!id) return;
      thermalPrint('/invoicing/invoices/' + id + '/print', null, function () {
        window.open('/invoicing/invoices/' + id + '/receipt', '_blank');
      });
    });
  });

  // ── Tax settings ────────────────────────────────────────────────────────
  var TEXT_FIELDS = ['registration', 'legal_name', 'address', 'gstin', 'timezone', 'invoice_prefix',
    'credit_note_prefix', 'number_width'];
  KINDS.forEach(function (k) {
    var row = $('classes').insertRow();
    row.innerHTML = '<td>' + k[1] + '</td><td><select id="t_' + k[0] + '" required><option value="">Choose…</option>' +
      '<option value="taxable">GST taxable</option><option value="nil">Nil rated</option>' +
      '<option value="exempt">Exempt</option><option value="non_gst">Outside GST (e.g. liquor)</option></select></td>' +
      '<td><input id="r_' + k[0] + '" type="number" min="0" max="100" step="0.001"></td>' +
      '<td><input id="h_' + k[0] + '" maxlength="8"></td>';
  });
  function modeOptions() {
    return modes.map(function (m) { return '<option value="' + esc(m) + '">' + esc(m) + '</option>'; }).join('');
  }
  function loadSettings() {
    return api('/config').then(function (data) {
      var p = data.profile;
      $('fy').placeholder = $('seqFy').placeholder = data.financial_year;
      $('sequences').innerHTML = data.sequences.length ? '<table>' + table(
        ['Document', 'Prefix', 'Financial year', 'Next number'], data.sequences.map(function (s) {
          return [s.doc_type, s.prefix, s.financial_year, s.next_number];
        })) + '</table>' : '';
      if (!p) return;
      TEXT_FIELDS.forEach(function (f) { $(f).value = p[f]; });
      $('enabled').checked = p.enabled;
      $('round_off').checked = p.round_off;
      modes = p.payment_modes;
      $('payment_modes').value = modes.join(', ');
      KINDS.forEach(function (k) {
        var c = p.classes[k[0]];
        $('t_' + k[0]).value = c.treatment;
        $('r_' + k[0]).value = c.rate;
        $('h_' + k[0]).value = c.hsn_sac;
      });
    }).catch(fail);
  }
  $('settingsForm').addEventListener('submit', function (e) {
    e.preventDefault();
    var body = { enabled: $('enabled').checked, round_off: $('round_off').checked, classes: {},
      payment_modes: $('payment_modes').value.split(',') };
    TEXT_FIELDS.forEach(function (f) { body[f] = $(f).value.trim(); });
    KINDS.forEach(function (k) {
      body.classes[k[0]] = { treatment: $('t_' + k[0]).value, rate: $('r_' + k[0]).value || 0, hsn_sac: $('h_' + k[0]).value.trim() };
    });
    api('/config', 'PUT', body).then(function () { say('Tax settings saved.'); return loadSettings(); })
      .then(fillModes).catch(fail);
  });
  $('sequenceForm').addEventListener('submit', function (e) {
    e.preventDefault();
    api('/config/sequence', 'POST', {
      doc_type: $('seqDoc').value, financial_year: $('seqFy').value.trim(), next_number: +$('seqNext').value
    }).then(function (r) { say('Next document: ' + r.next); loadSettings(); }).catch(fail);
  });
  function fillModes() { $('paidMode').innerHTML = modeOptions(); }

  loadSettings().then(fillModes);
}());
