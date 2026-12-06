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
    return fetch(url, opts).then(function (r) {
      if (r.status === 401) {
        window.location.href = '/login.html';
        throw new Error('Authentication required');
      }
      if (r.status === 402) {
        // No active plan / expired. The admin can fix it on the plans page;
        // other roles are bounced to login by the page guard.
        window.location.href = '/subscription.html';
        throw new Error('Subscription required');
      }
      return r;
    });
  };

  // Legacy stubs — token lives in HttpOnly cookie, never in JS.
  g.getToken    = function () { return ''; };
  g.promptToken = function (force) { if (force) window.location.href = '/login.html'; };

}(window));
