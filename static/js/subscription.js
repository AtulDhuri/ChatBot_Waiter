// subscription.js — tenant admin view of the current plan, plans and history.
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }
  function day(iso) {
    return iso ? new Date(iso).toLocaleDateString(undefined, { day: '2-digit', month: 'short', year: 'numeric' }) : '—';
  }
  function money(p) {
    return p.price > 0 ? esc(p.currency) + ' ' + p.price.toLocaleString() : 'Contact us';
  }
  function months(n) { return n === 1 ? '1 month' : n === 12 ? '1 year' : n + ' months'; }

  var noPlan = false;
  // Plan chosen on the marketing site (/login.html?plan=MONTHLY carries it here).
  var wantedPlan = (new URLSearchParams(location.search).get('plan') || '').trim().toUpperCase();

  function render(d) {
    noPlan = d.status === 'NO_PLAN';
    var label = noPlan ? 'No active plan' : (d.planName || d.plan);
    $('planName').innerHTML = esc(label) + ' <span class="pill ' + esc(d.status) + '">' + esc(noPlan ? 'NO PLAN' : d.status) + '</span>';

    var alertEl = $('alert');
    alertEl.innerHTML = '';
    if (d.message) {
      alertEl.innerHTML = '<div class="sub-alert' + (d.accessAllowed ? '' : ' bad') + '">' + esc(d.message) + '</div>';
    }

    var grace = d.gracePeriod || {};
    var graceText = grace.active
      ? 'Active — ' + grace.daysRemaining + ' day(s) left (until ' + day(grace.endsOn) + ')'
      : 'Not active (' + grace.days + '-day grace after end date)';
    var stats = [
      ['Current plan', label],
      ['Status', noPlan ? 'No plan' : d.status],
      ['Start date', day(d.startDate)],
      ['End date', day(d.endDate)],
      ['Days remaining', noPlan ? '—' : String(d.daysRemaining)],
      ['Grace period', noPlan ? 'Not applicable' : graceText],
    ];
    $('stats').innerHTML = stats.map(function (s) {
      return '<div class="sub-stat"><div class="k">' + esc(s[0]) + '</div><div class="v">' + esc(s[1]) + '</div></div>';
    }).join('');

    $('plans').innerHTML = (d.availablePlans || []).map(function (p) {
      var current = p.code === d.plan && d.status !== 'EXPIRED';
      return '<tr class="plan' + (current ? ' current' : '') + (p.code === wantedPlan ? ' selected' : '') + '"><td><strong>' + esc(p.name) + '</strong></td><td>' +
        esc(months(p.durationMonths)) + '</td><td>' + money(p) + '</td><td>' + (current ? '<span class="muted">Current plan</span> ' : '') + (p.price > 0 ? '<button class="primary" data-buy="' + esc(p.code) + '">' + (d.status === 'EXPIRED' ? 'Pay & renew' : (noPlan ? 'Choose plan' : (current ? 'Extend' : 'Buy'))) + '</button>' : '') + '</td></tr>';
    }).join('') || '<tr><td colspan="4" class="muted">No plans available.</td></tr>';
    var chosen = (d.availablePlans || []).filter(function (p) { return p.code === wantedPlan && p.price > 0; })[0];
    $('selected').innerHTML = chosen
      ? '<div class="sub-alert info"><strong>You selected the ' + esc(chosen.name) + ' plan</strong> (' + esc(money(chosen)) + ' for ' + esc(months(chosen.durationMonths)) + '). ' +
        'Nothing is charged until you complete payment. <button class="primary" id="continuePay" style="margin-left:8px">Continue to payment</button></div>'
      : '';
    if (chosen) $('continuePay').onclick = function () { buy(chosen.code, this); };
    Array.prototype.forEach.call(document.querySelectorAll('[data-buy]'), function (b) {
      b.onclick = function () { buy(b.getAttribute('data-buy'), b); };
    });

    $('history').innerHTML = (d.history || []).map(function (h) {
      var period = h.period_start && h.period_end ? day(h.period_start) + ' → ' + day(h.period_end) : '—';
      return '<tr><td>' + esc(day(h.created_at)) + '</td><td>' + esc(h.event_type.replace('_', ' ')) + '</td><td>' +
        esc(h.plan_code || '—') + '</td><td>' + esc(period) + '</td></tr>';
    }).join('') || '<tr><td colspan="4" class="muted">No history yet.</td></tr>';
  }

  function showError(msg) {
    alert.innerHTML = '<div class="sub-alert bad">' + esc(msg) + '</div>';
  }

  function loadCheckout() {
    return new Promise(function (resolve, reject) {
      if (window.Razorpay) return resolve();
      var s = document.createElement('script');
      s.src = 'https://checkout.razorpay.com/v1/checkout.js';
      s.onload = resolve;
      s.onerror = function () { reject(new Error('Could not load the payment window. Check your connection.')); };
      document.head.appendChild(s);
    });
  }

  function json(r) {
    return r.json().catch(function () { return {}; }).then(function (d) {
      if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Request failed.');
      return d;
    });
  }

  // The server prices the plan and creates the order; the browser only opens
  // Checkout. Access is granted by the webhook (or the signed verify call),
  // never by this page redirecting.
  function buy(planCode, button) {
    button.disabled = true;
    if (window.WAITER_CONFIG && window.WAITER_CONFIG.onlinePayments === false) {
      showError('Online payment is disabled in this offline deployment. Please contact DineOS support to renew.');
      button.disabled = false;
      return;
    }
    var params = new URLSearchParams(location.search);
    var r = params.get('r') ? '&r=' + encodeURIComponent(params.get('r')) : '';
    Promise.all([
      sfetch('/subscription/checkout', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ planCode: planCode }) }).then(json),
      loadCheckout(),
    ]).then(function (res) {
      var order = res[0];
      var failedUrl = function (reason) { return '/subscription-failed.html?order=' + encodeURIComponent(order.orderId) + '&reason=' + encodeURIComponent(reason || '') + r; };
      var rzp = new Razorpay({
        key: order.keyId, order_id: order.orderId, amount: order.amount, currency: order.currency,
        name: order.name, description: order.planName + ' plan',
        theme: { color: '#111827' },
        handler: function (resp) {
          sfetch('/subscription/verify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(resp) })
            .then(json)
            .then(function () { location.href = '/subscription-success.html?order=' + encodeURIComponent(order.orderId) + r; })
            .catch(function () {
              // Paid but verify failed: the webhook may still apply it, so show
              // the pending state instead of a scary failure.
              location.href = '/subscription-success.html?order=' + encodeURIComponent(order.orderId) + r;
            });
        },
        modal: { ondismiss: function () { button.disabled = false; } },
      });
      rzp.on('payment.failed', function (resp) {
        var err = (resp && resp.error) || {};
        location.href = failedUrl(err.description || err.reason);
      });
      rzp.open();
    }).catch(function (e) { showError(e.message); button.disabled = false; });
  }

  sfetch('/subscription/status')
    .then(function (r) { return r.json().then(function (d) { if (!r.ok) throw new Error(d.detail || 'Could not load subscription.'); return d; }); })
    .then(render)
    .catch(function (e) { $('planName').textContent = e.message; });
}());
