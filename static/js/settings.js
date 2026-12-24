// settings.js — Staff Management Settings page
(function () {
  'use strict';

  function $(id) { return document.getElementById(id); }

  function showMessage(text, isError) {
    $('msg').textContent = text || '';
    $('msg').className   = isError ? 'msg error' : 'msg';
  }

  function api(url, options) {
    options = options || {};
    return sfetch(url, options).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (!response.ok) throw new Error(data.detail || 'Request failed.');
        return data;
      });
    });
  }

  function renderRoleOptions(roles) {
    var labels = { manager: 'Manager', kitchen: 'Kitchen', waiter: 'Waiter' };
    var select = $('role');
    select.innerHTML = roles.map(function (role) {
      return '<option value="' + role + '">' + (labels[role] || role) + '</option>';
    }).join('');
    if (roles.length === 1 && roles[0] === 'waiter') {
      $('staffDescription').textContent = 'Create secure portal access for Waiter staff. Managers can only manage waiter accounts.';
    }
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

  function loadUsers() {
    api('/staff').then(function (data) {
      if (data.creatable_roles) renderRoleOptions(data.creatable_roles);
      $('rows').innerHTML = (data.users || []).map(function (user) {
        var actions = user.role === 'admin' ? '\u2014' :
          '<button type="button" class="action" data-status-id="' + user.id + '" data-status="' + (user.status === 'ACTIVE' ? 'DISABLED' : 'ACTIVE') + '">' + (user.status === 'ACTIVE' ? 'Disable' : 'Enable') + '</button> ' +
          (user.role === 'waiter' ? '<button type="button" class="action" data-sections-id="' + user.id + '" data-sections="' + esc((user.sections || []).join('|')) + '">Sections</button> ' : '') +
          '<button type="button" class="action" data-reset-id="' + user.id + '">Reset password</button>';
        return '<tr><td>' + user.name + '</td><td>' + user.username + '</td><td>' + String(user.role).toUpperCase() +
          '</td><td>' + user.status + '</td><td>' + (user.last_login ? new Date(user.last_login).toLocaleString() : 'Never') + '</td><td>' + actions + '</td></tr>';
      }).join('');

      document.querySelectorAll('[data-status-id]').forEach(function (button) {
        button.onclick = function () {
          api('/staff/' + button.dataset.statusId + '/status', {
            method: 'PATCH', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ status: button.dataset.status }),
          }).then(loadUsers).catch(function (e) { showMessage(e.message, true); });
        };
      });
      document.querySelectorAll('[data-sections-id]').forEach(function (button) {
        button.onclick = function () {
          var available = Array.prototype.map.call($('sections').options, function (o) { return o.value; });
          var current = (button.dataset.sections || '').split('|').filter(Boolean);
          var answer = window.prompt(
            'Sections for this waiter (comma separated). Available: ' + available.join(', '),
            current.join(', ')
          );
          if (answer === null) return;
          var sections = answer.split(',').map(function (s) { return s.trim(); }).filter(Boolean);
          api('/staff/' + button.dataset.sectionsId + '/sections', {
            method: 'PUT', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ sections: sections }),
          }).then(function () { showMessage('Sections updated.'); loadUsers(); })
            .catch(function (e) { showMessage(e.message, true); });
        };
      });
      document.querySelectorAll('[data-reset-id]').forEach(function (button) {
        button.onclick = function () {
          window.askPassword({ title: 'Reset password' }).then(function (password) {
            if (!password) return;
            return api('/staff/' + button.dataset.resetId + '/reset-password', {
              method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ password: password }),
            }).then(function () { showMessage('Password reset successfully.'); });
          }).catch(function (e) { showMessage(e.message, true); });
        };
      });
    }).catch(function (e) { showMessage(e.message, true); });
  }

  function createUser() {
    var password = $('password').value;
    if (password !== $('confirm').value) { showMessage('Passwords do not match.', true); return; }
    var role = $('role').value;
    var sections = role === 'waiter'
      ? Array.prototype.map.call($('sections').selectedOptions, function (o) { return o.value; })
      : [];
    if (role === 'waiter' && !sections.length) {
      showMessage('Select at least one section for the waiter.', true);
      return;
    }
    var button = $('createButton');
    button.disabled = true;
    showMessage('Creating user\u2026');
    api('/staff', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name:     $('name').value.trim(),
        username: $('username').value.trim(),
        email:    $('email').value.trim(),
        password: password,
        role: role,
        sections: sections,
      }),
    }).then(function () {
      $('createStaffForm').reset();
      showMessage('User created successfully.');
      loadUsers();
    }).catch(function (e) { showMessage(e.message, true); })
      .then(function () { button.disabled = false; });
  }

  $('createButton').addEventListener('click', createUser);
  $('role').addEventListener('change', toggleSectionField);
  loadSections();
  loadUsers();

}());
