// Admin and manager screens open only on desktops and laptops. Phones and
// tablets are recognised by a touch-first pointer or a narrow screen. The screen
// size is checked, not the window, so a resized or zoomed window still works.
// This is a usability rule, not security: the server still checks every request.
(function () {
  'use strict';
  var desktop = window.matchMedia('(pointer: fine)').matches && window.screen.width >= 900;
  if (desktop) return;
  var style = document.createElement('style');
  style.textContent =
    'body{display:none!important}' +
    'html{background:#111827!important}' +
    'html::after{content:"This page opens only on a desktop or laptop.";display:block;' +
    'padding:40vh 24px 0;text-align:center;color:#fff;font:600 18px/1.5 system-ui,sans-serif}';
  document.head.appendChild(style);
}());
