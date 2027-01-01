// modules.js — tenant module on/off management
(function () {
  'use strict';

  var ICONS = { kitchen: '🍳', waiter: '🧑‍🍳', manager: '📊', customer: '📱', rooms: '🛏' };
  var catalog = [];
  var enabled = {};
  var canEdit = false;
  var locked = [];

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function setStatus(message, ok) {
    $('status').textContent = message || '';
    $('status').style.color = ok ? '#15803d' : '#b91c1c';
  }
  function api(path, options) {
    options = options || {};
    options.credentials = 'include';
    return sfetch(path, options).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error((d && d.detail) || 'Request failed.');
        return d;
      });
    });
  }

  function render() {
    $('grid').innerHTML = catalog.filter(function (m) {
      return enabled[m.code] || locked.indexOf(m.code) < 0;
    }).map(function (m) {
      var on = !!enabled[m.code];
      var fixed = locked.indexOf(m.code) >= 0;
      var deps = (m.code === 'waiter' || m.code === 'customer' || m.code === 'rooms')
        ? '<span class="dep">Requires Kitchen</span>' : '';
      return '<div class="card' + (on ? '' : ' off') + '">' +
        '<div class="card-head"><span class="icon">' + (ICONS[m.code] || '🧩') + '</span>' +
        '<span class="name">' + esc(m.name) + '</span>' +
        '<label class="switch"><input type="checkbox" data-module="' + esc(m.code) + '"' +
        (on ? ' checked' : '') + (canEdit && !fixed ? '' : ' disabled') + ' />' +
        '<span class="slider"></span></label></div>' +
        '<div class="desc">' + esc(m.description || '') + '</div>' + deps +
        (fixed ? '<span class="dep">Managed by your provider</span>' : '') +
        '</div>';
    }).join('');
    $('save').disabled = !canEdit;
  }

  function load() {
    setStatus('');
    return Promise.all([
      api('/auth/me'),
      api('/subscription/modules'),
    ]).then(function (results) {
      canEdit = results[0].role === 'admin';
      catalog = results[1].modules || [];
      locked = results[1].locked || [];
      enabled = {};
      (results[1].enabled || []).forEach(function (code) { enabled[code] = true; });
      render();
      if (!canEdit) setStatus('Only the restaurant admin can change modules.', false);
    }).catch(function (e) { setStatus(e.message, false); });
  }

  function save() {
    if (!canEdit) return;
    var selected = [];
    Array.prototype.forEach.call(document.querySelectorAll('[data-module]'), function (input) {
      if (input.checked) selected.push(input.getAttribute('data-module'));
    });
    if (selected.indexOf('kitchen') < 0) {
      var dependents = selected.filter(function (code) {
        return code === 'waiter' || code === 'customer' || code === 'rooms';
      });
      if (dependents.length && !window.confirm(
        'Kitchen is off. ' + dependents.join(', ') + ' will stop working until Kitchen is enabled again. Continue?'
      )) return;
    }
    setStatus('Saving…', true);
    api('/subscription/modules', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: selected }),
    }).then(function (data) {
      enabled = {};
      (data.enabled || []).forEach(function (code) { enabled[code] = true; });
      catalog = data.modules || catalog;
      locked = data.locked || [];
      render();
      setStatus('Modules updated.', true);
    }).catch(function (e) { setStatus(e.message, false); });
  }

  document.addEventListener('change', function (e) {
    if (e.target && e.target.getAttribute('data-module')) {
      enabled[e.target.getAttribute('data-module')] = e.target.checked;
      render();
    }
  });
  $('save').addEventListener('click', save);
  load();
}());
