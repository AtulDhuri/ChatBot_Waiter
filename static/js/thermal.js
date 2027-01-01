/**
 * thermal.js — sends a print job to the outlet's thermal printer.
 * Needs sfetch.js. Used by the manager, waiter, rooms and CA report pages.
 */
(function (g) {
  'use strict';

  var busy = {};

  function toast(message) {
    var el = document.createElement('div');
    el.textContent = message;
    el.setAttribute('role', 'status');
    el.style.cssText = 'position:fixed;left:50%;bottom:24px;transform:translateX(-50%);' +
      'background:#14532d;color:#fff;padding:10px 18px;border-radius:10px;z-index:100001;' +
      'font:600 14px system-ui,sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.35)';
    document.body.appendChild(el);
    setTimeout(function () { el.remove(); }, 2500);
  }

  function errorText(detail, status) {
    if (detail && detail.message) return detail.message;
    if (Array.isArray(detail) && detail.length) return String(detail[0].msg).replace(/^Value error, /, '');
    return typeof detail === 'string' ? detail : 'Request failed (' + status + ')';
  }

  // POST/PUT returning the JSON body; rejects with a readable Error.
  g.printerApi = function (url, body, method) {
    var opts = { method: method || 'POST' };
    if (body) {
      opts.headers = { 'Content-Type': 'application/json' };
      opts.body = JSON.stringify(body);
    }
    return g.sfetch(url, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (data) {
        if (r.ok) return data;
        var error = new Error(errorText(data.detail, r.status));
        error.code = data.detail && data.detail.code;
        throw error;
      });
    });
  };

  function button(label, primary) {
    var b = document.createElement('button');
    b.type = 'button';
    b.textContent = label;
    b.style.cssText = 'flex:1;border:1px solid #cbd5e1;border-radius:10px;padding:11px;cursor:pointer;' +
      'font:600 15px system-ui,sans-serif;' +
      (primary ? 'background:#15803d;border-color:#15803d;color:#fff' : 'background:#fff;color:#111');
    return b;
  }

  // Shows the receipt text as the printer will lay it out. onPrint is optional.
  g.showReceiptPreview = function (data, onPrint) {
    var back = document.createElement('div');
    back.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.6);display:flex;' +
      'align-items:center;justify-content:center;z-index:100000;padding:16px';
    var box = document.createElement('div');
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    box.setAttribute('aria-label', 'Receipt preview');
    box.style.cssText = 'background:#fff;color:#111;border-radius:14px;padding:16px;max-height:92vh;' +
      'max-width:100%;display:flex;flex-direction:column;gap:12px';
    var title = document.createElement('div');
    title.textContent = 'Receipt preview (' + data.paper_width + ' mm)';
    title.style.cssText = 'font:700 16px system-ui,sans-serif';
    var paper = document.createElement('div');
    paper.style.cssText = 'overflow:auto;min-height:0';
    data.receipts.forEach(function (rows) {
      var sheet = document.createElement('pre');
      sheet.style.cssText = 'margin:0 auto 10px;padding:12px;border:1px solid #cbd5e1;width:' + data.columns +
        'ch;box-sizing:content-box;white-space:pre;color:#000;background:#fff;text-align:left;' +
        'font:13px/1.4 "Courier New",monospace';
      rows.forEach(function (row) {
        var line = document.createElement('div');
        line.textContent = row.text || ' ';
        if (row.bold) line.style.fontWeight = '700';
        sheet.appendChild(line);
      });
      paper.appendChild(sheet);
    });
    var actions = document.createElement('div');
    actions.style.cssText = 'display:flex;gap:10px';
    function close() {
      document.removeEventListener('keydown', onKey);
      back.remove();
    }
    function onKey(e) { if (e.key === 'Escape') close(); }
    var cancel = button('Close');
    cancel.onclick = close;
    actions.appendChild(cancel);
    var print = null;
    if (onPrint) {
      print = button('Print receipt', true);
      print.onclick = function () { close(); onPrint(); };
      actions.appendChild(print);
    }
    box.appendChild(title);
    box.appendChild(paper);
    box.appendChild(actions);
    back.appendChild(box);
    back.addEventListener('click', function (e) { if (e.target === back) close(); });
    document.addEventListener('keydown', onKey);
    document.body.appendChild(back);
    (print || cancel).focus();
  };

  // Previews the receipt, then prints on request. onScreen opens the old browser
  // receipt, offered only while no printer is set up.
  g.thermalPrint = function (url, body, onScreen) {
    var key = url + JSON.stringify(body || {});
    if (busy[key]) return;

    function run(target, done) {
      busy[key] = true;
      g.printerApi(target, body)
        .then(done)
        .catch(function (e) {
          if (e.code === 'printer_not_configured' && onScreen) {
            if (g.confirm('No thermal printer is set up yet (Manager dashboard > Printer settings).\n\n' +
                'Open the on-screen receipt instead?')) onScreen();
            return;
          }
          g.alert('Not printed: ' + e.message);
        })
        .then(function () { delete busy[key]; });
    }

    run(url + '?preview=true', function (data) {
      g.showReceiptPreview(data, function () {
        run(url, function () { toast('Sent to printer'); });
      });
    });
  };

  g.printerToast = toast;
}(window));
