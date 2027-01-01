// waiter-store.js — API-backed state for the production picture waiter.
// The UI keeps its local cart; all sent lines, table states and bills come
// from the shared DineOS database.
(function () {
  'use strict';

  var slug = new URLSearchParams(location.search).get('r') || '';
  var state = {
    lines: [],
    tables: {},
    tableList: [],
    parcels: [],
    bills: {},
    categories: [],
    menu: [],
    notes: [],
    taxRates: { food: 0.05, beverage: 0.18, alcohol: 0.18 },
    currency: '₹',
  };
  var listeners = [];
  var refreshing = null;
  var refreshQueued = false;
  var lastSerialized = null;
  var activeZone = null;
  var rooms = { enabled: false, bookings: [] };
  var roomDetails = {};
  var activeRoomLines = [];

  function apiUrl(path) {
    if (!slug) return path;
    return path + (path.indexOf('?') >= 0 ? '&' : '?') +
      'restaurant=' + encodeURIComponent(slug);
  }

function json(r) {
    return r.json().catch(function () { return {}; }).then(function (d) {
      if (!r.ok) {
        var err = new Error((d && d.detail) || 'Request failed.');
        err.status = r.status;
        throw err;
      }
      return d;
    });
  }

  function api(path, options) {
    options = options || {};
    options.credentials = 'include';
    return sfetch(apiUrl(path), options).then(json);
  }

  function notify() {
    listeners.forEach(function (fn) {
      try { fn(state); } catch (e) { console.error('waiter render failed', e); }
    });
  }

  function refreshRooms() {
    return api('/rooms/bootstrap').then(function (data) {
      rooms = { enabled: true, bookings: data.bookings || [] };
      activeRoomLines = (data.lines || []).map(function (line) {
        return {
          id: line.id,
          t: roomKey(line.booking_no),
          d: line.menu_item_id,
          q: Number(line.quantity) || 1,
          p: Number(line.price || 0),
          notes: String(line.instructions || '').split(',').map(function (n) {
            return n.trim();
          }).filter(Boolean),
          st: roomStatus(line.status),
          at: Date.parse(line.created_at) || Date.now(),
          booking_no: line.booking_no,
          room_number: line.room_number,
        };
      });
      return rooms;
    }).catch(function (err) {
      // A 403 means the Rooms module is off for this tenant. Keep the
      // previous section on a transient network error; the next refresh
      // will recover.
      if (err && err.status === 403) {
        rooms = { enabled: false, bookings: [] };
        activeRoomLines = [];
      }
      return rooms;
    });
  }

  function refresh() {
    if (refreshing) { refreshQueued = true; return refreshing; }
    refreshing = Promise.all([api('/waiter/bootstrap'), refreshRooms()]).then(function (results) {
      var data = results[0];
      // roomsOn: switching the module off must redraw even with no bookings.
      var serialized = JSON.stringify({ waiter: data, roomsOn: rooms.enabled, rooms: rooms.bookings, roomLines: activeRoomLines });
      if (serialized === lastSerialized) return state;
      lastSerialized = serialized;
      state = data;
      S.CATS = data.categories || [];
      S.MENU = data.menu || [];
      S.NOTES = data.notes || [];
      S.TABLE_COUNT = (data.tableList || []).length;
      S.taxRates = data.taxRates || state.taxRates;
      S.currency = data.currency || '₹';
      notify();
      return state;
    }).finally(function () {
      refreshing = null;
      if (refreshQueued) {
        refreshQueued = false;
        refresh();
      }
    });
    return refreshing;
  }

  function tableKeys() {
    return (state.tableList || []).map(function (t) { return t.key; }).sort(function (a, b) {
      return a.localeCompare(b, undefined, { numeric: true });
    });
  }

  function tableInfo(key) {
    var tables = state.tableList || [];
    for (var i = 0; i < tables.length; i++) {
      if (tables[i].key === key) return tables[i];
    }
    return null;
  }

  function sectionGroups() {
    var groups = {};
    (state.sections || []).forEach(function (section) {
      groups[section.name] = {
        name: section.name,
        assigned: !!section.assigned,
        tables: [],
      };
    });
    (state.tableList || []).forEach(function (table) {
      var name = table.section || table.zone || 'Main';
      if (!groups[name]) {
        groups[name] = { name: name, assigned: table.assigned !== false, tables: [] };
      }
      groups[name].assigned = groups[name].assigned || table.assigned !== false;
      groups[name].tables.push(table.key);
    });
    return Object.keys(groups).map(function (name) {
      var group = groups[name];
      group.tables.sort(function (a, b) { return a.localeCompare(b, undefined, { numeric: true }); });
      return group;
    }).sort(function (a, b) {
      if (a.assigned !== b.assigned) return a.assigned ? -1 : 1;
      return a.name.localeCompare(b.name);
    });
  }

  function dish(id) {
    for (var i = 0; i < S.MENU.length; i++) {
      if (S.MENU[i].id === id) {
        var item = S.MENU[i];
        if (activeZone && item.zp && item.zp[activeZone] != null) {
          var copy = {};
          for (var k in item) copy[k] = item[k];
          copy.p = Number(item.zp[activeZone]);
          return copy;
        }
        return item;
      }
    }
    return { id: id, cat: 'general', e: '🍽️', n: 'Item', p: 0, veg: true, top: false, ok: true };
  }

  function tableLabel(key) {
    return key.charAt(0) === 'P' ? '🥡' + key.slice(1) : key.slice(1);
  }

  function noteIcon(text) {
    for (var i = 0; i < S.NOTES.length; i++) {
      if (S.NOTES[i][0] === text) return S.NOTES[i][1];
    }
    return '📝';
  }

  function isAllergy(text) { return /allerg/i.test(text); }

  function billFor(key) {
    if (state.bills && state.bills[key]) return state.bills[key];
    var lines = (state.lines || []).filter(function (l) { return l.t === key; });
    var sub = 0;
    var tax = 0;
    lines.forEach(function (l) {
      var m = dish(l.d);
      var price = l.p != null ? Number(l.p) : (m ? m.p : 0);
      var line = price * l.q;
      var rate = S.taxRates[l.it || 'food'] || 0;
      sub += line;
      tax += line * rate;
    });
    return {
      sub: Math.round(sub * 100) / 100,
      cgst: Math.round(tax * 50) / 100,
      sgst: Math.round(tax * 50) / 100,
      total: Math.round((sub + tax) * 100) / 100,
    };
  }

  function roomKey(bookingNo) { return 'R:' + bookingNo; }
  function roomNo(key) { return key.slice(2); }
  function isRoomKey(key) { return typeof key === 'string' && key.indexOf('R:') === 0; }
  function roomBookings() {
    return (rooms.bookings || []).filter(function (b) {
      return b.status === 'OPEN' || Number(b.amount_due || 0) > 0;
    });
  }
  function roomBooking(no) {
    var list = rooms.bookings || [];
    for (var i = 0; i < list.length; i++) {
      if (list[i].booking_no === no) return list[i];
    }
    return null;
  }
  function roomBookingFor(key) { return roomBooking(roomNo(key)); }
  function roomStatus(status) {
    if (status === 'preparing') return 'cook';
    if (status === 'ready') return 'ready';
    if (status === 'served') return 'served';
    if (status === 'cancelled') return 'served';
    return 'new';
  }
  function mapRoomDetail(data) {
    var lines = [];
    (data.orders || []).forEach(function (order) {
      (order.line_items || []).forEach(function (item) {
        if (item.status === 'cancelled') return;
        var notes = String(item.instructions || '').split(',').map(function (n) {
          return n.trim();
        }).filter(Boolean);
        lines.push({
          id: item.id,
          t: roomKey(data.booking.booking_no),
          d: item.menu_item_id,
          q: Number(item.quantity) || 1,
          p: Number(item.price || 0),
          notes: notes,
          st: roomStatus(item.status),
          at: Date.parse(item.created_at || order.created_at) || Date.now(),
        });
      });
    });
    return { booking: data.booking, orders: data.orders || [], totals: data.totals || {}, lines: lines };
  }
  function loadRoom(key) {
    var no = roomNo(key);
    return api('/rooms/bookings/' + encodeURIComponent(no)).then(function (data) {
      roomDetails[no] = mapRoomDetail(data);
      notify();
      return roomDetails[no];
    });
  }
  function roomLines(key) {
    var detail = roomDetails[roomNo(key)];
    return detail ? detail.lines : [];
  }
  function roomTotals(key) {
    var detail = roomDetails[roomNo(key)];
    return (detail && detail.totals) || { food_total: 0, paid_total: 0, amount_due: 0 };
  }
  function sendRoomOrder(key, roomNumber, lines) {
    var no = roomNo(key);
    return postOrder('/rooms/bookings/' + encodeURIComponent(no) + '/orders', {
      room_number: roomNumber,
      items: lines.map(function (l) {
        return {
          menu_item_id: l.d,
          quantity: l.q,
          instructions: (l.notes || []).join(', '),
        };
      }),
    });
  }

  // An unconfirmed order keeps its ID, so sending it again cannot duplicate it.
  var unconfirmed = {};
  function postOrder(path, body) {
    var sig = path + JSON.stringify(body);
    unconfirmed[sig] = unconfirmed[sig] ||
      Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
    body.request_id = unconfirmed[sig];
    return post(path, body).then(function (res) {
      delete unconfirmed[sig];
      return res;
    });
  }
  function post(path, body) {
    return api(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    });
  }

  var S = {
    CATS: [],
    MENU: [],
    NOTES: [],
    TABLE_COUNT: 0,
    taxRates: state.taxRates,
    currency: '₹',
    read: function () { return state; },
    refresh: refresh,
    subscribe: function (fn) {
      if (listeners.indexOf(fn) < 0) listeners.push(fn);
    },
    tableKeys: tableKeys,
    tableInfo: tableInfo,
    sectionGroups: sectionGroups,
    roomsEnabled: function () { return rooms.enabled; },
    roomBookings: roomBookings,
    roomBooking: roomBooking,
    roomBookingFor: roomBookingFor,
    roomKey: roomKey,
    roomNo: roomNo,
    isRoomKey: isRoomKey,
    roomLines: roomLines,
    allRoomLines: function () { return activeRoomLines; },
    roomTotals: roomTotals,
    loadRoom: loadRoom,
    sendRoomOrder: sendRoomOrder,
    refreshRooms: refreshRooms,
    setActiveTable: function (key) {
      activeZone = null;
      if (!key) return;
      var tables = state.tableList || [];
      for (var i = 0; i < tables.length; i++) {
        if (tables[i].key === key) { activeZone = tables[i].zone || null; break; }
      }
    },
    dish: dish,
    tableLabel: tableLabel,
    noteIcon: noteIcon,
    isAllergy: isAllergy,
    billFor: billFor,
    newParcel: function () { return post('/waiter/parcels'); },
    sendOrder: function (tableKey, lines) {
      return postOrder('/waiter/orders', {
        table_key: tableKey,
        items: lines.map(function (l) {
          return { menu_item_id: l.d, quantity: l.q, notes: l.notes || [] };
        }),
      });
    },
    undoOrder: function (orderId) {
      return post('/waiter/orders/' + orderId + '/undo');
    },
    serve: function (itemId) {
      return post('/waiter/items/' + itemId + '/served');
    },
    unserve: function (itemId) {
      return post('/waiter/items/' + itemId + '/ready');
    },
    requestBill: function (tableKey) {
      return post('/waiter/tables/' + encodeURIComponent(tableKey) + '/bill');
    },
    markPaid: function (tableKey, method) {
      return post('/waiter/tables/' + encodeURIComponent(tableKey) + '/paid', {
        payment_method: method,
      });
    },
    markClean: function (tableKey) {
      return post('/waiter/tables/' + encodeURIComponent(tableKey) + '/clean');
    },
    startRealtime: function () {
      var lastRefresh = 0;
      var refreshSoon = function () {
        lastRefresh = Date.now();
        refresh().catch(function () {});
      };
      if (window.RealtimeManager) {
        window.RealtimeManager.init();
        window.RealtimeManager.on('resync', refreshSoon);
        window.RealtimeManager.on('orders', refreshSoon);
        window.RealtimeManager.on('order_items', refreshSoon);
        window.RealtimeManager.on('menu_items', refreshSoon);
        window.RealtimeManager.on('waiter_table_states', refreshSoon);
        window.RealtimeManager.on('live', function (live) { if (live) refreshSoon(); });
      }
      // Realtime is the fast path. Poll every 5 s while it is down, and only
      // every 30 s while it is live (for section-assignment changes).
      setInterval(function () {
        if (document.hidden) return;
        var live = window.RealtimeManager && window.RealtimeManager.isReady;
        if (live && Date.now() - lastRefresh < 30000) return;
        refreshSoon();
      }, 5000);
    },
  };

  window.WaiterStore = S;
}());