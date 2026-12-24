// staff.js — Staff management (legacy standalone page)
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  function api(url, opts) {
    opts = opts || {};
    return sfetch(url, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error(d.detail || 'Request failed');
        return d;
      });
    });
  }

  function renderRoleOptions(roles) {
    var labels = { manager: 'Manager', kitchen: 'Kitchen', waiter: 'Waiter' };
    var select = $('role');
    select.innerHTML = roles.map(function (role) {
      return '<option value="' + role + '">' + (labels[role] || role) + '</option>';
    }).join('');
    toggleSectionField();
  }

  function toggleSectionField() {
    var field = $('sectionsField');
    if (field) field.hidden = $('role').value !== 'waiter';
  }

  function loadSections() {
    return api('/staff/sections').then(function (data) {
      var select = $('sections');
      select.innerHTML = (data.sections || []).map(function (section) {
        return '<option value="' + esc(section) + '">' + esc(section) + '</option>';
      }).join('');
      toggleSectionField();
    });
  }

  function load() {
    api('/staff').then(function (d) {
      if (d.creatable_roles) renderRoleOptions(d.creatable_roles);
      $('rows').innerHTML = (d.users || []).map(function (u) {
        var actions = u.role === 'admin' ? '\u2014' :
          '<button class="small" data-id="' + u.id + '" data-status="' + (u.status === 'ACTIVE' ? 'DISABLED' : 'ACTIVE') + '">' + (u.status === 'ACTIVE' ? 'Disable' : 'Enable') + '</button> ' +
          (u.role === 'waiter' ? '<button class="small" data-sections-id="' + u.id + '" data-sections="' + esc((u.sections || []).join('|')) + '">Sections</button> ' : '') +
          '<button class="small" data-reset="' + u.id + '">Reset</button>';
        return '<tr><td>' + u.name + '</td><td>' + u.username + '</td><td>' + u.role.toUpperCase() + '</td><td>' + u.status + '</td><td>' + (u.last_login ? new Date(u.last_login).toLocaleString() : 'Never') + '</td><td>' + actions + '</td></tr>';
      }).join('');

      document.querySelectorAll('[data-id]').forEach(function (b) {
        b.onclick = function () {
          api('/staff/' + b.dataset.id + '/status', {
            method: 'PATCH', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ status: b.dataset.status }),
          }).then(load).catch(function (e) { $('msg').textContent = e.message; });
        };
      });
      document.querySelectorAll('[data-sections-id]').forEach(function (b) {
        b.onclick = function () {
          var available = Array.prototype.map.call($('sections').options, function (o) { return o.value; });
          var current = (b.dataset.sections || '').split('|').filter(Boolean);
          var answer = window.prompt(
            'Sections for this waiter (comma separated). Available: ' + available.join(', '),
            current.join(', ')
          );
          if (answer === null) return;
          var sections = answer.split(',').map(function (s) { return s.trim(); }).filter(Boolean);
          api('/staff/' + b.dataset.sectionsId + '/sections', {
            method: 'PUT', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ sections: sections }),
          }).then(function () { $('msg').textContent = 'Sections updated.'; load(); })
            .catch(function (e) { $('msg').textContent = e.message; });
        };
      });
      document.querySelectorAll('[data-reset]').forEach(function (b) {
        b.onclick = function () {
          window.askPassword({ title: 'Reset password' }).then(function (p) {
            if (!p) return;
            return api('/staff/' + b.dataset.reset + '/reset-password', {
              method: 'POST', headers: { 'content-type': 'application/json' },
              body: JSON.stringify({ password: p }),
            }).then(function () { $('msg').textContent = 'Password reset.'; });
          }).catch(function (e) { $('msg').textContent = e.message; });
        };
      });
    }).catch(function (e) { $('msg').textContent = e.message; });
  }

  $('create').onsubmit = function (e) {
    e.preventDefault();
    $('msg').textContent = '';
    if ($('password').value !== $('confirm').value) { $('msg').textContent = 'Passwords do not match'; return; }
    var role = $('role').value;
    var sections = role === 'waiter'
      ? Array.prototype.map.call($('sections').selectedOptions, function (o) { return o.value; })
      : [];
    if (role === 'waiter' && !sections.length) {
      $('msg').textContent = 'Select at least one section for the waiter.';
      return;
    }
    api('/staff', {
      method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({
        name: $('name').value.trim(), username: $('username').value.trim(),
        email: $('email').value.trim(), password: $('password').value,
        role: role, sections: sections,
      }),
    }).then(function () { e.target.reset(); load(); })
      .catch(function (x) { $('msg').textContent = x.message; });
  };

  $('role').addEventListener('change', toggleSectionField);
  loadSections();
  load();

}());
