// kitchen-kot.js — Picture Kitchen Display (department tiles + 3-column KOT)
(function () {
  'use strict';

  var COL = [['new', '⏳'], ['cook', '🔥'], ['ready', '🔔']];
  var GO = { new: '🔥', cook: '🔔' };
  var depts = [];
  var openId = null;
  var tab = 'new';
  var fresh = {};
  var flashDept = {};
  var known = null;
  var alertItems = [];
  var undoList = null;
  var undoTimer = null;
  var busy = {};
  var pollInFlight = false;
  var pollQueued = false;
  var realtimeActive = false;

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function restaurant() {
    var fromUrl = new URLSearchParams(location.search).get('r');
    if (fromUrl) { $('restaurant').value = fromUrl; return fromUrl; }
    return ($('restaurant').value || '').trim() || 'demo';
  }
  function api(path) {
    var sep = path.indexOf('?') >= 0 ? '&' : '?';
    return sfetch(path + sep + 'restaurant=' + encodeURIComponent(restaurant())).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error((d && d.detail) || 'Request failed (' + r.status + ')');
        return d;
      });
    });
  }
  function mins(at) { return Math.max(0, Math.floor((Date.now() - at) / 60000)); }
  function age(at) { var m = mins(at); return m >= 12 ? 'late' : m >= 7 ? 'hurry' : ''; }
  function findDept(id) {
    for (var i = 0; i < depts.length; i++) if (depts[i].id === id) return depts[i];
    return null;
  }
  function statusCol(status) {
    if (status === 'preparing') return 'cook';
    if (status === 'ready') return 'ready';
    return 'new';
  }
  function parseNotes(value) {
    if (!value) return [];
    return [String(value)];
  }
  function noteIcon(text) {
    var icons = {
      'Spicy': '🌶', 'Extra spicy': '🌶🌶', 'Mild': '🙂', 'No onion': '🚫🧅',
      'No garlic': '🚫🧄', 'Jain': '🌿', 'Less oil': '💧',
      'Less sugar': '🚫🍬', 'Pack': '📦', 'Allergy: nuts': '⚠🥜'
    };
    return icons[text] || '📝';
  }
  function isAllergy(text) { return /allerg/i.test(text); }

  // DineNotify alerts on order-level statuses. The KOT feed is item-level, so
  // collapse each order to its most urgent active state and oldest timestamp.
  function alertRows(itemRows) {
    var byOrder = {}, rows = [];
    (itemRows || []).forEach(function (it) {
      if (it.order_id == null) return;
      var col = statusCol(it.status);
      if (col === 'ready') return;
      var id = String(it.order_id);
      var order = byOrder[id];
      if (!order) {
        order = byOrder[id] = {
          id: it.order_id,
          order_type: it.order_type,
          table_number: it.table_number,
          customer_name: it.customer_name,
          newAt: null,
          preparingAt: null,
        };
      }
      var at = Date.parse(it.created_at);
      if (isNaN(at)) at = Date.now();
      if (col === 'new' && (order.newAt === null || at < order.newAt)) order.newAt = at;
      if (col === 'cook' && (order.preparingAt === null || at < order.preparingAt)) order.preparingAt = at;
    });
    Object.keys(byOrder).forEach(function (id) {
      var order = byOrder[id];
      var status = order.newAt !== null ? 'new' : order.preparingAt !== null ? 'preparing' : null;
      var at = status === 'new' ? order.newAt : order.preparingAt;
      if (!status) return;
      rows.push({
        id: order.id,
        status: status,
        created_at: new Date(at).toISOString(),
        order_type: order.order_type,
        table_number: order.table_number,
        customer_name: order.customer_name,
      });
    });
    return rows;
  }

  function beep(freq) {
    try {
      var C = window.AudioContext || window.webkitAudioContext;
      var ctx = new C(), osc = ctx.createOscillator(), gain = ctx.createGain();
      osc.frequency.value = freq;
      gain.gain.value = 0.08;
      osc.connect(gain); gain.connect(ctx.destination);
      osc.start(); osc.stop(ctx.currentTime + 0.15);
      setTimeout(function () { ctx.close(); }, 400);
    } catch (e) { /* audio is optional */ }
  }

  function buildDepts(departmentRows, itemRows) {
    var map = {};
    (departmentRows || []).forEach(function (d) {
      map[d.name] = { id: d.name, name: d.name, e: d.icon || '🍽️', items: [] };
    });
    (itemRows || []).forEach(function (it) {
      var name = it.department || 'General';
      if (!map[name]) {
        map[name] = { id: name, name: name, e: it.department_icon || '🍽️', items: [] };
      }
      map[name].items.push({
        id: it.id,
        order_id: it.order_id,
        d: it.menu_item_id,
        n: it.name,
        q: Number(it.quantity) || 1,
        notes: parseNotes(it.instructions),
        st: statusCol(it.status),
        rawStatus: it.status,
        at: Date.parse(it.created_at) || Date.now(),
        order_no: it.order_no,
        table_number: it.table_number,
        order_type: it.order_type,
        booking_no: it.booking_no,
        room_number: it.room_number,
      });
    });
    var out = [];
    for (var key in map) out.push(map[key]);
    return out;
  }

  function trackArrivals(itemRows) {
    var arrived = [];
    if (known) {
      itemRows.forEach(function (it) { if (!known[it.id]) arrived.push(it); });
    }
    known = {};
    itemRows.forEach(function (it) { known[it.id] = 1; });
    arrived.forEach(function (it) {
      fresh[it.id] = 1;
      flashDept[it.department || 'General'] = 1;
    });
    return arrived;
  }

  function groups(dept) {
    var map = {}, out = [];
    (dept ? dept.items : []).forEach(function (item) {
      if (item.st === 'served') return;
      var key = item.n + '|' + item.st;
      var g = map[key];
      if (!g) {
        g = map[key] = {
          key: key, n: item.n, e: dept.e, st: item.st, q: 0,
          at: item.at, items: [], notes: {}, order: [],
        };
        out.push(g);
      }
      g.q += item.q;
      g.at = Math.min(g.at, item.at);
      g.items.push(item);
      item.notes.forEach(function (note) {
        var nk = note.toLowerCase();
        if (!g.notes[nk]) { g.notes[nk] = { text: note, q: 0 }; g.order.push(nk); }
        g.notes[nk].q += item.q;
      });
    });
    return out.sort(function (a, b) { return a.at - b.at; });
  }

  function noteHtml(note) {
    return '<span class="note' + (isAllergy(note.text) ? ' danger' : '') + '">' +
      '<span class="ic">' + noteIcon(note.text) + '</span>' +
      '<span class="c">' + note.q + '</span>' +
      '<span class="tx">' + esc(note.text) + '</span></span>';
  }

  function renderTiles() {
    $('home').style.display = 'none';
    $('title').innerHTML = '<span class="e">👨‍🍳</span>';
    if (!depts.length) {
      $('tiles').innerHTML = '<div class="nothing">🍽️</div>';
      return;
    }
    $('tiles').innerHTML = depts.map(function (d) {
      var g = groups(d);
      var todo = g.filter(function (x) { return x.st !== 'ready'; });
      var ready = g.length - todo.length;
      var qty = todo.reduce(function (s, x) { return s + x.q; }, 0);
      if (!g.length) {
        return '<button class="tile zero" disabled aria-label="' + esc(d.name) + ': nothing">' +
          '<span class="e">' + d.e + '</span><span class="n">😴</span>' +
          '<span class="nm">' + esc(d.name) + '</span></button>';
      }
      var oldest = todo.length ? Math.min.apply(null, todo.map(function (x) { return x.at; })) : Date.now();
      return '<button class="tile ' + age(oldest) + (flashDept[d.id] ? ' flash' : '') + '" data-d="' + esc(d.id) + '" aria-label="' + esc(d.name) + ', ' + qty + ' to cook">' +
        (ready ? '<span class="bell">🔔 ' + ready + '</span>' : '') +
        '<span class="e">' + d.e + '</span><span class="n">' + (qty || '✅') + '</span>' +
        '<span class="nm">' + esc(d.name) + '</span></button>';
    }).join('');
    flashDept = {};
  }

  function renderBoard() {
    var d = findDept(openId);
    if (!d) { show(1); return; }
    var g = groups(d);
    $('home').style.display = '';
    $('title').innerHTML = '<span class="e">' + d.e + '</span><small>' + esc(d.name) + '</small>';
    $('tabs').innerHTML = COL.map(function (c) {
      var count = g.filter(function (x) { return x.st === c[0]; }).length;
      var canAdd = c[0] === 'cook' && g.some(function (x) {
        return x.st === 'cook' && pendingOf(g, x.n);
      });
      return '<button class="tab ' + c[0] + (tab === c[0] ? ' on' : '') + '" data-tab="' + c[0] + '">' +
        c[1] + ' ' + count + (canAdd ? ' <span style="color:#111827;background:#facc15;border-radius:10px;padding:0 6px">➕</span>' : '') +
        '</button>';
    }).join('');

    $('board').innerHTML = COL.map(function (c) {
      var list = g.filter(function (x) { return x.st === c[0]; });
      var cards = list.map(function (x) {
        var isFresh = x.items.some(function (i) { return fresh[i.id]; });
        var pend = pendingOf(g, x.n);
        var pans = pansOf(g, x.n);
        var cooking = pans.reduce(function (s, p) { return s + p.q; }, 0);
        var also = (x.st === 'new' && cooking)
          ? '<span class="also" title="Already cooking">🔥 ' + cooking + '</span>' : '';
        var add = '';
        if (pend && x.st === 'cook' && pans[pans.length - 1].key === x.key) {
          var pendingFresh = pend.items.some(function (i) { return fresh[i.id]; });
          add = '<button class="add' + (pendingFresh ? ' pop' : '') + '" data-add="' + esc(x.key) + '" aria-label="Add ' + pend.q + ' more to this pan">⏳ ' + pend.q + ' <small>▶</small> ➕🔥</button>';
        }
        var tag = x.st === 'ready' ? 'div' : 'button';
        var roomLabels = x.items.filter(function (i) { return i.order_type === 'room_service'; }).map(function (i) {
          return '🛏 ' + esc(i.booking_no || '') + (i.room_number ? ' · Room ' + esc(i.room_number) : '');
        }).join(', ');
        return '<div class="slot"><' + tag + ' class="card ' + (x.st === 'ready' ? '' : age(x.at)) + (isFresh ? ' pop' : '') + '" data-g="' + esc(x.key) + '" aria-label="' + x.q + ' ' + esc(x.n) + (x.st === 'ready' ? ', waiting for waiter' : '') + '">' +
          '<div class="row1"><span class="e">' + x.e + '</span><span class="q">' + x.q + '<small>×</small></span><span class="tm">⏱ ' + mins(x.at) + '</span></div>' +
          '<div class="nm">' + esc(x.n) + '</div>' + (roomLabels ? '<div class="also">' + roomLabels + '</div>' : '') + also +
          (x.order.length ? '<div class="notes">' + x.order.map(function (k) { return noteHtml(x.notes[k]); }).join('') + '</div>' : '') +
          (x.st === 'ready' ? '<div class="go wait">⏳<i>🧑‍🍳</i></div>' : '<div class="go">▶<i>' + GO[x.st] + '</i></div>') +
          '</' + tag + '>' + add + '</div>';
      }).join('') || '<div class="nothing">' + c[1] + '</div>';
      return '<div class="col ' + c[0] + (tab === c[0] ? ' on' : '') + '">' +
        '<div class="colhead">' + c[1] + '<b>' + list.length + '</b></div>' + cards + '</div>';
    }).join('');
    fresh = {};
  }

  function render() { if (openId) renderBoard(); else renderTiles(); }
  function show(v) {
    $('v1').classList.toggle('on', v === 1);
    $('v2').classList.toggle('on', v === 2);
    if (v === 1) openId = null;
    render();
    $('app').scrollTop = 0;
    window.scrollTo(0, 0);
  }

  function pendingOf(g, name) {
    return g.filter(function (x) { return x.st === 'new' && x.n === name; })[0];
  }
  function pansOf(g, name) {
    return g.filter(function (x) { return x.st === 'cook' && x.n === name; });
  }

  function checkResponse(r) {
    return r.json().catch(function () { return {}; }).then(function (d) {
      if (!r.ok) throw new Error((d && d.detail) || 'Update failed (' + r.status + ')');
      return d;
    });
  }

  function patchItem(item, status) {
    return sfetch('/order/' + item.order_id + '/items/' + item.id, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status: status, reason: '' }),
    }).then(checkResponse);
  }

  function setStatuses(items, status) {
    if (!items.length) return Promise.resolve();
    if (status === 'pending') {
      return Promise.all(items.map(function (item) { return patchItem(item, status); }));
    }
    var ids = items.map(function (item) { return item.id; });
    var chunks = [];
    for (var i = 0; i < ids.length; i += 200) chunks.push(ids.slice(i, i + 200));
    return Promise.all(chunks.map(function (chunk) {
      return sfetch('/kitchen/items/status', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ item_ids: chunk, status: status }),
      }).then(checkResponse);
    }));
  }

  function remember(items) {
    undoList = items.map(function (item) {
      return { id: item.id, order_id: item.order_id, status: item.rawStatus || 'pending' };
    });
  }
  function showUndo(message) {
    $('undoMsg').textContent = message;
    $('undo').classList.add('show');
    clearTimeout(undoTimer);
    undoTimer = setTimeout(function () { $('undo').classList.remove('show'); undoList = null; }, 6000);
  }
  function restore(list) {
    var byStatus = {};
    list.forEach(function (item) {
      (byStatus[item.status] = byStatus[item.status] || []).push(item);
    });
    var jobs = Object.keys(byStatus).map(function (status) {
      return setStatuses(byStatus[status], status);
    });
    return Promise.all(jobs).then(poll);
  }

  function move(group) {
    if (busy[group.key]) return;
    var to = group.st === 'new' ? 'preparing' : group.st === 'cook' ? 'ready' : null;
    if (!to) return;
    busy[group.key] = true;
    remember(group.items);
    beep(to === 'preparing' ? 660 : 1040);
    showUndo(group.e + ' ' + group.q + ' ▶ ' + (group.st === 'new' ? '🔥' : '🔔'));
    setStatuses(group.items, to).then(function () {
      if (window.DineNotify && to === 'ready') {
        try {
          group.items.forEach(function (item) {
            window.DineNotify.onItemReady({
              id: item.order_id,
              order_no: item.order_no,
              table_number: item.table_number,
              order_type: item.order_type,
            }, item);
          });
        } catch (e) { /* notifications must not block KOT updates */ }
      }
      return poll();
    }).catch(function (e) { showErr(e); })
      .then(function () { delete busy[group.key]; });
  }

  function addToPan(key) {
    if (busy[key]) return;
    var g = groups(findDept(openId));
    var pan = g.filter(function (x) { return x.key === key; })[0];
    var pend = pan && pendingOf(g, pan.n);
    if (!pend) return;
    busy[key] = true;
    remember(pend.items);
    beep(660);
    showUndo(pan.e + ' ➕' + pend.q + ' = ' + (pan.q + pend.q) + ' 🔥');
    setStatuses(pend.items, 'preparing').then(poll).catch(function (e) { showErr(e); })
      .then(function () { delete busy[key]; });
  }

  function showErr(e) { $('err').textContent = 'Error: ' + (e && e.message ? e.message : e); }

  function checkAlerts() {
    if (!window.DineNotify) return;
    try { window.DineNotify.checkReminders(alertRows(alertItems)); } catch (e) { /* audio is optional */ }
  }

  document.addEventListener('click', function (e) {
    var t;
    if ((t = e.target.closest('.tile')) && !t.disabled) {
      openId = t.dataset.d; tab = 'new'; show(2); return;
    }
    if (e.target.closest('#home')) { show(1); return; }
    if ((t = e.target.closest('[data-tab]'))) { tab = t.dataset.tab; renderBoard(); return; }
    if ((t = e.target.closest('[data-add]'))) { addToPan(t.dataset.add); return; }
    if ((t = e.target.closest('button.card'))) {
      if (t.disabled) return;
      var group = groups(findDept(openId)).filter(function (x) { return x.key === t.dataset.g; })[0];
      if (!group || busy[group.key]) return;
      t.classList.add('out');
      setTimeout(function () { move(group); }, 180);
    }
  });

  $('undoBtn').addEventListener('click', function () {
    if (!undoList) return;
    var list = undoList;
    undoList = null;
    $('undo').classList.remove('show');
    restore(list).catch(function (e) { showErr(e); });
  });

  $('logoutBtn').addEventListener('click', function () {
    sfetch('/auth/logout', { method: 'POST' }).finally(function () {
      location.href = '/kitchen-login';
    });
  });

  function poll() {
    if (document.hidden) return Promise.resolve();
    if (pollInFlight) { pollQueued = true; return Promise.resolve(); }
    pollInFlight = true;
    var first = known === null;
    Promise.all([api('/kitchen/departments'), api('/kitchen/items')]).then(function (res) {
      var itemRows = res[1] || [];
      depts = buildDepts(res[0].departments || [], itemRows);
      var arrived = trackArrivals(itemRows);
      if (!first && arrived.some(function (it) { return statusCol(it.status) === 'new'; })) {
        beep(880); setTimeout(function () { beep(1175); }, 200);
      }
      alertItems = itemRows;
      render();
      checkAlerts();
    }).catch(function (e) { showErr(e); }).then(function () {
      pollInFlight = false;
      if (pollQueued) { pollQueued = false; poll(); }
    });
    return Promise.resolve();
  }

  function setupRealtime() {
    if (!window.RealtimeManager) return;
    var rm = window.RealtimeManager;
    rm.on('orders', poll);
    rm.on('order_items', poll);
    rm.on('resync', poll);
    rm.on('live', function (live) { realtimeActive = live; });
    rm.init().then(function (ok) { realtimeActive = ok; }).catch(function () { realtimeActive = false; });
  }

  setInterval(function () { if (!realtimeActive) poll(); }, 8000);
  setInterval(function () { render(); checkAlerts(); }, 30000);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(); });
  document.addEventListener('dineos:kot-changed', function () { poll(); });

  fetch('/auth/me', { credentials: 'include' })
    .then(function (r) { if (!r.ok) throw new Error('auth'); return r.json(); })
    .then(function (me) {
      var slug = me.outletSlug || me.restaurantSlug || '';
      if (slug && !new URLSearchParams(location.search).get('r')) {
        $('restaurant').value = slug;
      }
      if (window.DineNotify) window.DineNotify.init('kitchen');
      setupRealtime();
      poll();
    })
    .catch(function () { location.href = '/kitchen-login'; });
}());