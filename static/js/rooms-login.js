// rooms-login.js — rooms portal sign-in
(function () {
  'use strict';
  var form = document.getElementById('form');
  form.onsubmit = function (e) {
    e.preventDefault();
    var error = document.getElementById('error');
    var button = form.querySelector('button');
    error.textContent = '';
    button.disabled = true;
    fetch('/auth/waiter-login', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      credentials: 'include',
      body: JSON.stringify({
        username: document.getElementById('username').value.trim(),
        password: document.getElementById('password').value,
        portal: 'rooms',
      }),
    })
      .then(function (r) {
        return r.json().then(function (d) {
          if (!r.ok) throw new Error(d.detail || 'Login failed');
          return d;
        });
      })
      .then(function () { location.href = '/rooms.html'; })
      .catch(function (x) { error.textContent = x.message; button.disabled = false; });
  };
}());
