// departments.js — Department master (admin only)
(function () {
  'use strict';

  var slug = '';
  var editingId = null;
  var cache = [];

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function api(url, method, body) {
    var opts = { method: method || 'GET', credentials: 'include', headers: {} };
    if (body) { opts.headers['content-type'] = 'application/json'; opts.body = JSON.stringify(body); }
    return fetch(url, opts).then(function (r) {
      if (r.status === 401) { location.href = '/login.html'; throw new Error('Login required'); }
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : 'Request failed');
        return d;
      });
    });
  }

  function say(text) { $('msg').textContent = text || ''; }

  function render() {
    $('rows').innerHTML = cache.length ? cache.map(function (d) {
      return '<tr><td>' + d.display_order + '</td><td style="font-size:24px">' + esc(d.icon || '🍽️') + '</td><td>' + esc(d.name) + '</td><td>' +
        (d.is_active ? 'Active' : 'Disabled') + '</td><td>' +
        '<button class="small" data-edit="' + d.id + '">Edit</button> ' +
        '<button class="small" data-toggle="' + d.id + '">' + (d.is_active ? 'Disable' : 'Enable') + '</button>' +
        '</td></tr>';
    }).join('') : '<tr><td colspan="5">No departments yet.</td></tr>';
  }

  function load() {
    return api('/departments?restaurant=' + encodeURIComponent(slug)).then(function (rows) {
      cache = rows;
      render();
    }).catch(function (e) { say(e.message); });
  }

  function resetForm() {
    editingId = null;
    $('deptForm').reset();
    $('formTitle').textContent = 'Add department';
    $('saveBtn').textContent = 'Add department';
    $('cancelBtn').hidden = true;
  }

  $('rows').addEventListener('click', function (e) {
    var btn = e.target.closest('button');
    if (!btn) return;
    say('');
    var id = Number(btn.dataset.edit || btn.dataset.toggle);
    var dept = cache.filter(function (d) { return d.id === id; })[0];
    if (!dept) return;
    if (btn.dataset.edit) {
      editingId = id;
      $('name').value = dept.name;
      $('order').value = dept.display_order;
      $('icon').value = dept.icon || '';
      $('formTitle').textContent = 'Edit department';
      $('saveBtn').textContent = 'Save changes';
      $('cancelBtn').hidden = false;
      $('name').focus();
    } else {
      api('/departments/' + id + '/status', 'PATCH', { restaurant: slug, is_active: !dept.is_active })
        .then(load).catch(function (err) { say(err.message); });
    }
  });

  $('cancelBtn').onclick = function () { resetForm(); say(''); };

  $('deptForm').onsubmit = function (e) {
    e.preventDefault();
    say('');
    var body = {
      restaurant: slug,
      name: $('name').value.trim(),
      display_order: parseInt($('order').value, 10) || 0,
      icon: $('icon').value.trim(),
    };
    var req = editingId
      ? api('/departments/' + editingId, 'PUT', body)
      : api('/departments', 'POST', body);
    req.then(function () { resetForm(); return load(); })
      .catch(function (err) { say(err.message); });
  };

  api('/auth/me').then(function (me) {
    if (me.role !== 'admin') { location.href = '/login.html'; return; }
    slug = me.outletSlug || me.restaurantSlug || new URLSearchParams(location.search).get('r') || '';
    return load();
  }).catch(function (e) { say(e.message); });
}());
