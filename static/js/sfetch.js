/**
 * sfetch.js — Shared authenticated fetch wrapper.
 * Loaded before every page-specific script on authenticated pages.
 * JWT lives in an HttpOnly cookie — JS never reads or stores it.
 */
(function (g) {
  'use strict';

  g.esc = function (s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  };

  g.sfetch = function (url, opts) {
    opts = opts || {};
    opts.credentials = 'include';
    function loginUrl() {
      var p = location.pathname;
      if (/^\/kitchen(?:\.html)?$/.test(p)) return '/kitchen-login';
      if (/^\/waiter(?:\.html)?$/.test(p)) return '/waiter-login';
      if (/^\/(?:manager|availability|dishes|categories|tables|qr|reports|ca-reports|subscription|settings|staff)(?:-success|-failed)?(?:\.html)?$/.test(p)) return '/manager-login';
      return '/login.html';
    }
    return fetch(url, opts).then(function (r) {
      if (r.status === 401) {
        window.location.href = loginUrl();
        throw new Error('Authentication required');
      }
      if (r.status === 402) {
        // Managers and admins can renew from the manager module. Other
        // portals return to their own login with an explanatory reason.
        var managerPage = /^\/(?:manager|availability|dishes|categories|tables|qr|reports|ca-reports|subscription|settings|staff)(?:-success|-failed)?(?:\.html)?$/.test(location.pathname);
        window.location.href = managerPage ? '/subscription.html' : loginUrl() + '?reason=subscription_expired';
        throw new Error('Subscription required');
      }
      return r;
    });
  };

  // Legacy stubs — token lives in HttpOnly cookie, never in JS.
  g.getToken    = function () { return ''; };
  g.promptToken = function (force) { if (force) window.location.href = '/login.html'; };

}(window));
