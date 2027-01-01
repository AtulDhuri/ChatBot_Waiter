(function () {
  var legacy = document.querySelectorAll('body > header, .topbar, .navbar, .top');
  legacy.forEach(function (element) { element.classList.add('dineos-legacy-header'); });
  var style = document.createElement('style');
  style.textContent = '.dineos-legacy-header{display:none!important}.dineos-global-header{position:sticky;top:0;z-index:1000;display:flex;align-items:center;gap:18px;flex-wrap:wrap;padding:13px 24px;margin:-28px -16px 28px;background:#111827;color:#fff;box-shadow:0 3px 14px #11182726;font-family:system-ui,-apple-system,"Segoe UI",sans-serif}.dineos-global-header .brand{display:inline-flex;align-items:center;flex:0 1 auto;min-width:0;max-width:45vw}.dineos-global-header .brand img{display:block;height:clamp(28px,3.4vw,30px);width:auto;max-width:100%;object-fit:contain}.dineos-global-header .outlet{font-size:12px;color:#c7d2fe;border-left:1px solid #ffffff33;padding-left:16px;white-space:nowrap}.dineos-global-header nav{display:flex;gap:6px;flex-wrap:wrap;margin-left:auto}.dineos-global-header nav a{color:#dbeafe;text-decoration:none;border-radius:7px;padding:8px 10px;font-size:12px;font-weight:700}.dineos-global-header nav .disabled{color:#dbeafe;opacity:.35;cursor:not-allowed;border-radius:7px;padding:8px 10px;font-size:12px;font-weight:700}.dineos-global-header nav a:hover,.dineos-global-header nav a.active{background:#ffffff18;color:#fff}.dineos-global-header .logout{border:1px solid #fca5a533;background:#7f1d1d;color:#fff;border-radius:7px;padding:8px 11px;font-size:12px;font-weight:800;cursor:pointer}@media(max-width:650px){.dineos-global-header{margin:-28px -16px 20px;padding:12px 14px}.dineos-global-header nav{order:3;width:100%;margin-left:0}.dineos-global-header nav a{flex:1;text-align:center}}';
  document.head.appendChild(style);
  var slug = new URLSearchParams(location.search).get('r') || '';
  var path = location.pathname;
  var module = document.body.getAttribute('data-module') || (
    /^\/kitchen(?:\.html)?$/.test(path) ? 'kitchen' :
    (/^\/(?:manager|availability|dishes|categories|tables|qr|reports|ca-reports|subscription|settings|staff|rooms|modules)(?:-success|-failed)?(?:\.html)?$/.test(path) ? 'manager' : '')
  );
  // True when the tenant has no active plan (never bought, expired or suspended).
  // Every nav option except Subscription is then shown disabled.
  var subBlocked = false;
  var header = document.createElement('header');
  header.className = 'dineos-global-header';
  header.innerHTML = '<div class="brand"><img src="/Images/dineos-logo.png" alt="DineOS" /></div><div class="outlet" id="globalOutlet">Restaurant</div><nav id="globalNav"></nav><button class="logout" id="globalLogout" type="button">Log out</button>';
  document.body.insertBefore(header, document.body.firstChild);
  // Anything marked data-module-ui="rooms" stays hidden unless Rooms is on.
  var roomStyle = document.createElement('style');
  roomStyle.textContent = 'html:not(.has-rooms) [data-module-ui="rooms"]{display:none!important}';
  document.head.appendChild(roomStyle);
  fetch('/subscription/modules', { credentials: 'include' })
    .then(function (r) { return r.ok ? r.json() : null; })
    .then(function (m) {
      if (!m || m.enabled.indexOf('rooms') < 0) return;
      document.documentElement.classList.add('has-rooms');
      Array.prototype.forEach.call(document.querySelectorAll('option[data-module-ui="rooms"]'),
        function (o) { o.hidden = false; });
    })
    .catch(function () {});
  function fitHeader() {
    var body = getComputedStyle(document.body);
    header.style.marginTop = '-' + body.paddingTop;
    header.style.marginLeft = '-' + body.paddingLeft;
    header.style.marginRight = '-' + body.paddingRight;
  }
  fitHeader();
  window.addEventListener('resize', fitHeader);

  // Subscription badge (admins): plan, days left, and a warning colour when
  // the plan is ending soon or in its grace period.
  var subStyle = document.createElement('style');
  subStyle.textContent = '.dineos-global-header .subbadge{font-size:12px;font-weight:800;border-radius:999px;padding:6px 12px;text-decoration:none;color:#1e3a8a;background:#dbeafe;white-space:nowrap}.dineos-global-header .subbadge.warn{background:#fef3c7;color:#92400e}.dineos-global-header .subbadge.bad{background:#fee2e2;color:#991b1b}';
  document.head.appendChild(subStyle);
  function showSubscriptionBadge() {
    fetch('/subscription/status', { credentials: 'include' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (s) {
        if (!s) return;
        var badge = document.createElement('a');
        badge.id = 'globalSub';
        badge.href = '/subscription.html?r=' + encodeURIComponent(slug);
        var label = s.planName || s.plan;
        if (s.status === 'NO_PLAN') label = 'No active plan · choose a plan';
        else if (s.status === 'GRACE') label += ' · grace period, ' + s.gracePeriod.daysRemaining + ' day(s) left';
        else if (s.status === 'EXPIRED' || s.status === 'SUSPENDED') label += ' · ' + s.status.toLowerCase();
        else label += ' · ' + s.daysRemaining + ' day(s) left (ends ' + new Date(s.endDate).toLocaleDateString(undefined, { day: '2-digit', month: 'short' }) + ')';
        badge.textContent = label;
        badge.className = 'subbadge' + (s.status === 'GRACE' || (s.accessAllowed && s.daysRemaining <= 3) ? ' warn' : '') + (!s.accessAllowed ? ' bad' : '');
        var nav = document.getElementById('globalNav');
        header.insertBefore(badge, nav);
      })
      .catch(function () {});
  }

  function render(role, outletSlug, displayName) {
    slug = outletSlug || slug;
    document.getElementById('globalOutlet').textContent = displayName || slug || 'Merchant console';
    var links = [];
    if (module === 'kitchen') {
      links.push(['Kitchen', '/kitchen.html?r=' + encodeURIComponent(slug)]);
    } else if (module === 'manager') {
      links.push(
        ['Manager',           '/manager.html?r='      + encodeURIComponent(slug)],
        ['Dish availability', '/availability.html?r=' + encodeURIComponent(slug)],
        ['Menu items',        '/dishes.html?r='       + encodeURIComponent(slug)],
        ['QR Codes',          '/qr.html?r='           + encodeURIComponent(slug)],
        ['Reports',           '/reports.html?r='      + encodeURIComponent(slug)],
        ['CA Reports',        '/ca-reports.html?r='  + encodeURIComponent(slug)],
        ['Rooms',             '/rooms.html?r='        + encodeURIComponent(slug)],
        ['Modules',           '/modules.html?r='      + encodeURIComponent(slug)],
        ['Staff',             '/settings.html']
      );
      if (role === 'admin') links.push(['Subscription', '/subscription.html?r=' + encodeURIComponent(slug)]);
    } else {
      if (role === 'admin') links.push(['Admin setup', '/admin.html?r=' + encodeURIComponent(slug)]);
      if (role === 'admin' || role === 'manager') links.push(
        ['Manager',          '/manager.html?r='      + encodeURIComponent(slug)],
        ['Dish availability', '/availability.html?r=' + encodeURIComponent(slug)],
        ['Menu items',       '/dishes.html?r='       + encodeURIComponent(slug)]
      );
      if (role === 'admin' || role === 'manager' || role === 'kitchen') links.push(['Kitchen', '/kitchen.html?r=' + encodeURIComponent(slug)]);
      if (role === 'admin' || role === 'manager') links.push(['QR Codes', '/qr.html?r=' + encodeURIComponent(slug)]);
      if (role === 'admin' || role === 'manager') links.push(['Reports', '/reports.html?r=' + encodeURIComponent(slug)]);
      if (role === 'admin' || role === 'manager') links.push(['CA Reports', '/ca-reports.html?r=' + encodeURIComponent(slug)], ['Rooms', '/rooms.html?r=' + encodeURIComponent(slug)]);
      if (role === 'admin' || role === 'manager') links.push(['Modules', '/modules.html?r=' + encodeURIComponent(slug)]);
      if (role === 'admin' || role === 'manager') links.push(['Staff', '/settings.html']);
      if (role === 'admin') links.push(['Subscription', '/subscription.html?r=' + encodeURIComponent(slug)]);
      if (role === 'admin') links.push(['Departments', '/departments.html?r=' + encodeURIComponent(slug)]);
    }
    document.getElementById('globalNav').innerHTML = links.map(function (link) {
      if (subBlocked && link[0] !== 'Subscription') {
        return '<span class="disabled" title="Choose a plan to unlock" aria-disabled="true"' +
          (link[0] === 'Rooms' ? ' data-module-ui="rooms"' : '') + '>' + link[0] + '</span>';
      }
      return '<a href="' + link[1] + '"' + (link[0] === 'Rooms' ? ' data-module-ui="rooms"' : '') + '>' + link[0] + '</a>';
    }).join('');
  }

  // Logout: clear the cookie and redirect to the right login page.
  document.getElementById('globalLogout').onclick = function () {
    var role = '';
    fetch('/auth/me', {credentials:'include'})
      .then(function(r){return r.ok?r.json():null;})
      .then(function(id){ role = id && id.role; })
      .catch(function(){})
      .finally(function(){
        fetch('/auth/logout', {method:'POST', credentials:'include'}).finally(function () {
          var onKitchenPage = document.body.getAttribute('data-portal') === 'kitchen' || /\/kitchen(?:\.html)?$/.test(location.pathname);
          if (onKitchenPage || role === 'kitchen') { location.href='/kitchen-login'; }
          else if (role === 'manager') { location.href='/manager-login'; }
          else { location.href='/login.html'; }
        });
      });
  };

  // Single /auth/me call — the slug is already in the JWT so no second
  // /menu fetch is needed to populate the header.  We fire /menu in the
  // background only to upgrade the display name from slug → human name,
  // BUT only when the page itself hasn't already provided the name via the
  // 'dineos:restaurantName' event (e.g. admin.js resolves setup-data first).
  fetch('/auth/me', {credentials:'include'})
    .then(function (response) { if (!response.ok) throw Error(); return response.json(); })
    .then(function (identity) {
      var outletSlug = identity.outletSlug || identity.restaurantSlug || slug || '';
      // Broadcast identity so other scripts on the same page can skip their
      // own /auth/me call (e.g. admin.js only needs outletSlug from it).
      document.dispatchEvent(new CustomEvent('dineos:identity', { detail: identity }));
      subBlocked = identity.role === 'admin' && ['NO_PLAN', 'EXPIRED', 'SUSPENDED'].indexOf(identity.subscriptionStatus) >= 0;
      // Show the slug immediately — no waiting for a second fetch.
      render(identity.role, outletSlug, outletSlug);
      if (identity.role === 'admin' && module !== 'kitchen') showSubscriptionBadge();

      if (!outletSlug) return;

      // If the page dispatches restaurant_name (e.g. from setup-data),
      // use it directly and skip the /menu round-trip entirely.
      var menuFetchTimer = null;
      var nameResolved = false;

      function applyName(name) {
        if (nameResolved) return;
        nameResolved = true;
        if (menuFetchTimer) { clearTimeout(menuFetchTimer); menuFetchTimer = null; }
        render(identity.role, outletSlug, name);
      }

      document.addEventListener('dineos:restaurantName', function handler(e) {
        document.removeEventListener('dineos:restaurantName', handler);
        applyName(e.detail && e.detail.restaurant_name);
      });

      // If the page doesn't fire the event within 400 ms, fall back to /menu.
      menuFetchTimer = setTimeout(function() {
        if (nameResolved) return;
        fetch('/menu?restaurant=' + encodeURIComponent(outletSlug), {credentials:'include'})
          .then(function(r){ return r.ok ? r.json() : null; })
          .then(function(d){ if (d && d.restaurant_name) applyName(d.restaurant_name); })
          .catch(function(){});
      }, 400);
    })
    .catch(function () { render('', slug, ''); });
}());
