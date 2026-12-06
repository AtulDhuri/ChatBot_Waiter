// dialog.js — in-page replacements for window.prompt / confirm / alert.
//   askPassword({title, message, minLength}) -> Promise<string|null>
//   askConfirm({title, message, okText, cancelText}) -> Promise<boolean>
//   showAlert(message, title) -> Promise<void>
(function () {
  'use strict';

  function injectStyles() {
    if (document.getElementById('dos-dialog-css')) return;
    var s = document.createElement('style');
    s.id = 'dos-dialog-css';
    s.textContent =
      '.dos-dlg-bg{position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;z-index:100000;padding:16px}' +
      '.dos-dlg-bg .dos-dlg{display:block !important;grid-template-columns:none !important;text-align:left;background:#1c1a21;color:#eee;border:1px solid #3a3642;border-radius:14px;padding:22px;width:100%;max-width:400px;box-shadow:0 20px 50px rgba(0,0,0,.5);font-family:inherit}' +
      '.dos-dlg-bg .dos-dlg>*{width:auto;float:none;position:static}' +
      '.dos-dlg h3{margin:0 0 6px;font-size:1.1rem}' +
      '.dos-dlg p{margin:0 0 14px;font-size:.9rem;opacity:.85;white-space:pre-line}' +
      '.dos-dlg-bg .dos-dlg input{display:block;width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid #5a5368;background:#121014;color:#fff;font-size:1rem}' +
      '.dos-dlg input:focus{outline:2px solid #b69cf0;border-color:#b69cf0}' +
      '.dos-dlg .dos-err{color:#ff8a8a;font-size:.85rem;min-height:1.2em;margin-top:6px}' +
      '.dos-dlg-bg .dos-dlg .dos-row{display:flex !important;justify-content:flex-end;gap:10px;margin-top:12px}' +
      '.dos-dlg button{border:0;border-radius:999px;padding:9px 20px;font-size:.95rem;cursor:pointer}' +
      '.dos-dlg .dos-ok{background:#d4bcff;color:#2a1b4d}' +
      '.dos-dlg .dos-cancel{background:#4b3a74;color:#fff}';
    document.head.appendChild(s);
  }

  // cfg: {title, message, withInput, minLength, okText, cancelText, noCancel}
  // resolves with {ok:boolean, value:string}
  function open(cfg) {
    injectStyles();
    return new Promise(function (resolve) {
      var bg = document.createElement('div');
      bg.className = 'dos-dlg-bg';
      var box = document.createElement('div');
      box.className = 'dos-dlg';
      box.setAttribute('role', 'dialog');
      box.setAttribute('aria-modal', 'true');

      var h = document.createElement('h3');
      h.textContent = cfg.title || '';
      var p = document.createElement('p');
      p.textContent = cfg.message || '';
      box.appendChild(h);
      box.appendChild(p);

      var input = null;
      var err = document.createElement('div');
      err.className = 'dos-err';
      if (cfg.withInput) {
        input = document.createElement('input');
        input.type = 'password';
        input.autocomplete = 'new-password';
        box.appendChild(input);
        box.appendChild(err);
      }

      var row = document.createElement('div');
      row.className = 'dos-row';
      var cancel = null;
      if (!cfg.noCancel) {
        cancel = document.createElement('button');
        cancel.type = 'button';
        cancel.className = 'dos-cancel';
        cancel.textContent = cfg.cancelText || 'Cancel';
        row.appendChild(cancel);
      }
      var ok = document.createElement('button');
      ok.type = 'button';
      ok.className = 'dos-ok';
      ok.textContent = cfg.okText || 'OK';
      row.appendChild(ok);
      box.appendChild(row);
      bg.appendChild(box);
      document.body.appendChild(bg);
      (input || ok).focus();

      function done(isOk) {
        document.removeEventListener('keydown', onKey);
        bg.remove();
        resolve({ ok: isOk, value: input ? input.value : '' });
      }
      function onKey(e) { if (e.key === 'Escape') done(false); }
      document.addEventListener('keydown', onKey);
      if (cancel) cancel.onclick = function () { done(false); };
      bg.addEventListener('mousedown', function (e) { if (e.target === bg) done(false); });
      function submit() {
        if (input && input.value.length < (cfg.minLength || 1)) {
          err.textContent = 'Password must be at least ' + cfg.minLength + ' characters.';
          input.focus();
          return;
        }
        done(true);
      }
      ok.onclick = submit;
      box.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); submit(); } });
    });
  }

  window.askPassword = function (opts) {
    opts = opts || {};
    var min = opts.minLength || 10;
    return open({
      title: opts.title || 'Reset password',
      message: opts.message || ('New password, at least ' + min + ' characters:'),
      withInput: true,
      minLength: min,
    }).then(function (r) { return r.ok ? r.value : null; });
  };

  window.askConfirm = function (opts) {
    if (typeof opts === 'string') opts = { message: opts };
    opts = opts || {};
    return open({
      title: opts.title || 'Please confirm',
      message: opts.message || '',
      okText: opts.okText || 'OK',
      cancelText: opts.cancelText,
    }).then(function (r) { return r.ok; });
  };

  window.showAlert = function (message, title) {
    return open({ title: title || 'Notice', message: String(message || ''), noCancel: true })
      .then(function () {});
  };
})();
