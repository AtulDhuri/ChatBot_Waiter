// subscription-result.js — success page. Shows "paid" only once the server says
// the order is paid, i.e. after the webhook (or signed verify) renewed the plan.
(function () {
  'use strict';
  function $(id) { return document.getElementById(id); }
  var q = new URLSearchParams(location.search);
  var order = q.get('order');
  var slug = q.get('r') || '';
  var tries = 0, MAX_TRIES = 30; // ~60s at 2s intervals

  function day(iso) { return new Date(iso).toLocaleDateString(undefined, { day: '2-digit', month: 'short', year: 'numeric' }); }
  function set(kind, icon, title, msg) {
    $('icon').className = 'icon ' + kind; $('icon').textContent = icon;
    $('title').textContent = title; $('msg').textContent = msg;
  }

  function done() {
    sfetch('/subscription/status').then(function (r) { return r.json(); }).then(function (s) {
      set('ok', '✓', 'Payment successful', 'Your ' + (s.planName || s.plan) + ' plan is active.');
      $('details').innerHTML = '<dt>Plan</dt><dd>' + esc(s.planName || s.plan) + '</dd><dt>Valid until</dt><dd>' + esc(day(s.endDate)) +
        '</dd><dt>Days remaining</dt><dd>' + esc(s.daysRemaining) + '</dd>';
      $('cta').href = '/admin.html' + (slug ? '?r=' + encodeURIComponent(slug) : '');
      $('cta').style.display = 'inline-block';
    });
  }

  function poll() {
    sfetch('/subscription/orders/' + encodeURIComponent(order)).then(function (r) { return r.json(); }).then(function (o) {
      if (o.status === 'paid') return done();
      if (o.status === 'failed' && o.failureReason === 'amount_mismatch') {
        location.href = '/subscription-failed.html?order=' + encodeURIComponent(order) + '&reason=' + encodeURIComponent('Payment amount did not match') + (slug ? '&r=' + encodeURIComponent(slug) : '');
        return;
      }
      if (++tries >= MAX_TRIES) {
        set('wait', '…', 'Payment is still being confirmed',
          'We have not received confirmation yet. If you were charged, your plan will activate automatically once the bank confirms it. You can safely leave this page and check the Subscription page later.');
        $('cta').textContent = 'Go to Subscription'; $('cta').href = '/subscription.html' + (slug ? '?r=' + encodeURIComponent(slug) : ''); $('cta').style.display = 'inline-block';
        return;
      }
      setTimeout(poll, 2000);
    }).catch(function () {
      set('bad', '!', 'Could not check your payment', 'Please open the Subscription page to see your current plan.');
      $('cta').textContent = 'Go to Subscription'; $('cta').href = '/subscription.html'; $('cta').style.display = 'inline-block';
    });
  }

  if (!order) { set('bad', '!', 'Missing order', 'No payment reference was provided.'); return; }
  poll();
}());
