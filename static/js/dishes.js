// dishes.js — Menu item create / edit (admin + manager)
(function () {
  'use strict';

  var slug = '';
  var editingId = null;
  var cache = [];

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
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
    $('rows').innerHTML = cache.length ? cache.map(function (m) {
      return '<tr><td>' + esc(m.name) + '</td><td>' + esc(m.category) + '</td><td>' +
        esc(m.department) + '</td><td>' + (m.price != null ? Number(m.price).toFixed(2) : '') +
        '</td><td><button class="small" data-edit="' + m.id + '">Edit</button></td></tr>';
    }).join('') : '<tr><td colspan="5">No menu items yet.</td></tr>';

    var seen = {};
    cache.forEach(function (m) { if (m.department) seen[m.department] = 1; });
    $('deptList').innerHTML = Object.keys(seen).sort().map(function (d) {
      return '<option value="' + esc(d) + '"></option>';
    }).join('');
  }

  function load() {
    return api('/menu?restaurant=' + encodeURIComponent(slug)).then(function (d) {
      cache = d.items || [];
      render();
    }).catch(function (e) { cache = []; render(); say(e.message); });
  }

  function resetForm() {
    editingId = null;
    $('itemForm').reset();
    $('formTitle').textContent = 'Add menu item';
    $('saveBtn').textContent = 'Add item';
    $('cancelBtn').hidden = true;
  }

  $('rows').addEventListener('click', function (e) {
    var btn = e.target.closest('button[data-edit]');
    if (!btn) return;
    var id = Number(btn.dataset.edit);
    var m = cache.filter(function (x) { return x.id === id; })[0];
    if (!m) return;
    say('');
    editingId = id;
    $('name').value = m.name || '';
    $('price').value = m.price != null ? m.price : '';
    $('category').value = m.category || '';
    $('department').value = m.department || '';
    $('description').value = m.description || '';
    $('formTitle').textContent = 'Edit menu item';
    $('saveBtn').textContent = 'Save changes';
    $('cancelBtn').hidden = false;
    $('name').focus();
  });

  $('cancelBtn').onclick = function () { resetForm(); say(''); };

  // Typing a category pre-fills an empty department with the same value.
  $('category').addEventListener('blur', function () {
    if (!$('department').value.trim()) $('department').value = $('category').value.trim();
  });

  $('itemForm').onsubmit = function (e) {
    e.preventDefault();
    say('');
    var body = {
      name: $('name').value.trim(),
      category: $('category').value.trim(),
      department: $('department').value.trim(),
      description: $('description').value.trim() || null,
      price: parseFloat($('price').value) || 0,
    };
    var q = '?restaurant=' + encodeURIComponent(slug);
    var req = editingId
      ? api('/manager/menu/' + editingId + q, 'PUT', body)
      : api('/manager/menu' + q, 'POST', body);
    req.then(function () { resetForm(); return load(); })
      .catch(function (err) { say(err.message); });
  };

  api('/auth/me').then(function (me) {
    slug = me.outletSlug || me.restaurantSlug || new URLSearchParams(location.search).get('r') || '';
    return load();
  }).catch(function (e) { say(e.message); });
}());
