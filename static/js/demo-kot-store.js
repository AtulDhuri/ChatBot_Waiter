// demo-kot-store.js: shared, browser-only store for the picture Waiter and
// Kitchen prototypes (waiter-simple.html, kot-simple.html, kot-demo.html).
// Demo only, not used by the real app: orders live in localStorage, so every
// tab and iframe of the same origin sees the same orders. Changes arrive via
// the `storage` event, with a short poll as a fallback (file:// pages, iframes).
(function () {
  'use strict';

  var KEY = 'dineos-picture-kot-demo-v2';
  var VERSION = 2;
  var GST_HALF = 0.025;   // restaurant GST 5% = CGST 2.5% + SGST 2.5%

  var CATS = [
    { id: 'top',   e: '⭐', n: 'Popular' },
    { id: 'start', e: '🍢', n: 'Starters' },
    { id: 'bread', e: '🫓', n: 'Breads' },
    { id: 'curry', e: '🍲', n: 'Curry' },
    { id: 'rice',  e: '🍛', n: 'Rice' },
    { id: 'chin',  e: '🥡', n: 'Chinese' },
    { id: 'drink', e: '🥤', n: 'Drinks' },
    { id: 'sweet', e: '🍨', n: 'Sweets' }
  ];

  // Kitchen sections and the menu categories each one cooks.
  var DEPTS = [
    { id: 'tandoor', name: 'Tandoor', e: '🔥', cats: ['start', 'bread'] },
    { id: 'curry',   name: 'Curry',   e: '🍲', cats: ['curry'] },
    { id: 'rice',    name: 'Biryani', e: '🍛', cats: ['rice'] },
    { id: 'chinese', name: 'Chinese', e: '🥡', cats: ['chin'] },
    { id: 'drinks',  name: 'Drinks',  e: '🥤', cats: ['drink'] },
    { id: 'sweet',   name: 'Sweets',  e: '🍨', cats: ['sweet'] }
  ];

  // [id, category, emoji, name, price, veg, popular, available]
  var MENU = [
    [1, 'start', '🍗', 'Chicken Tikka', 280, 0, 1, 1], [2, 'start', '🧀', 'Paneer Tikka', 240, 1, 1, 1],
    [3, 'start', '🥩', 'Seekh Kebab', 300, 0, 0, 1], [4, 'start', '🍗', 'Tandoori Chicken', 420, 0, 0, 1],
    [5, 'start', '🍄', 'Mushroom Tikka', 220, 1, 0, 0],
    [6, 'bread', '🫓', 'Butter Naan', 50, 1, 1, 1], [7, 'bread', '🫓', 'Garlic Naan', 60, 1, 0, 1],
    [8, 'bread', '🫓', 'Tandoori Roti', 25, 1, 1, 1],
    [9, 'curry', '🍲', 'Dal Makhani', 220, 1, 1, 1], [10, 'curry', '🍲', 'Paneer Masala', 260, 1, 0, 1],
    [11, 'curry', '🍗', 'Chicken Curry', 320, 0, 1, 1], [12, 'curry', '🥬', 'Palak Paneer', 240, 1, 0, 1],
    [13, 'rice', '🍛', 'Chicken Biryani', 320, 0, 1, 1], [14, 'rice', '🍚', 'Veg Pulao', 200, 1, 0, 1],
    [15, 'rice', '🍚', 'Jeera Rice', 160, 1, 0, 1],
    [16, 'chin', '🍝', 'Hakka Noodles', 200, 1, 0, 1], [17, 'chin', '🍚', 'Fried Rice', 190, 1, 0, 1],
    [18, 'chin', '🌯', 'Spring Rolls', 180, 1, 0, 1],
    [19, 'drink', '🥤', 'Mango Lassi', 120, 1, 1, 1], [20, 'drink', '☕', 'Masala Chai', 40, 1, 1, 1],
    [21, 'drink', '🧋', 'Cold Coffee', 140, 1, 0, 1], [22, 'drink', '💧', 'Water Bottle', 20, 1, 0, 1],
    [23, 'sweet', '🍡', 'Gulab Jamun', 90, 1, 0, 1], [24, 'sweet', '🍨', 'Ice Cream', 110, 1, 0, 1]
  ].map(function (r) {
    return { id: r[0], cat: r[1], e: r[2], n: r[3], p: r[4], veg: !!r[5], top: !!r[6], ok: !!r[7] };
  });

  // [text, picture, isAllergy]
  var NOTES = [
    ['Spicy', '🌶'], ['Extra spicy', '🌶🌶'], ['Mild', '🙂'], ['No onion', '🚫🧅'], ['No garlic', '🚫🧄'],
    ['Jain', '🌿'], ['Less oil', '💧'], ['Less sugar', '🚫🍬'], ['Pack', '📦'], ['Allergy: nuts', '⚠🥜', 1]
  ];

  var TABLE_COUNT = 12;

  function dish(id) { for (var i = 0; i < MENU.length; i++) if (MENU[i].id === id) return MENU[i]; return null; }
  function deptOf(dishId) {
    var d = dish(dishId);
    for (var i = 0; i < DEPTS.length; i++) if (DEPTS[i].cats.indexOf(d.cat) > -1) return DEPTS[i].id;
    return DEPTS[0].id;
  }
  function noteIcon(text) { for (var i = 0; i < NOTES.length; i++) if (NOTES[i][0] === text) return NOTES[i][1]; return '📝'; }
  function isAllergy(text) { return /allerg/i.test(text); }
  function tableLabel(key) { return key.charAt(0) === 'P' ? '🥡' + key.slice(1) : key.slice(1); }

  // Bill for a list of lines: subtotal, CGST, SGST, total (whole rupees).
  function billOf(lines) {
    var sub = 0;
    lines.forEach(function (l) { sub += l.q * dish(l.d).p; });
    var half = Math.round(sub * GST_HALF);
    return { sub: sub, cgst: half, sgst: half, total: sub + 2 * half };
  }

  // One line = one dish for one table/parcel, as sent by the waiter.
  //   st: new (waiting in kitchen) -> cook (in a pan) -> ready -> served
  //   batch: the kitchen "pan" a cooking line belongs to.
  // tables[key]: end-of-meal state of a table
  //   {bill: time}  bill asked / printed, waiting for payment
  //   {clean: true} paid, guests left, table needs cleaning
  // bills: paid bills (kept for the demo, like a day's sales record)
  function seedState() {
    var now = Date.now(), s = { v: VERSION, rev: 0, seq: 100, batchSeq: 0, parcelSeq: 2, billSeq: 1000, lines: [], tables: {}, bills: [] };
    function L(t, d, q, notes, st, minsAgo) {
      s.lines.push({ id: ++s.seq, t: t, d: d, q: q, notes: notes || [], st: st,
        batch: st === 'cook' ? ++s.batchSeq : null, at: now - minsAgo * 60000 });
    }
    L('T5', 1, 2, ['Spicy'], 'new', 12);       L('T5', 6, 4, [], 'cook', 12);
    L('T2', 3, 1, ['Allergy: nuts'], 'cook', 7); L('T2', 7, 3, [], 'ready', 7); L('T2', 19, 2, ['Less sugar'], 'served', 8);
    L('P1', 4, 1, ['Pack'], 'cook', 6);
    L('T3', 16, 2, ['Less oil'], 'cook', 8);   L('T3', 18, 3, [], 'ready', 5);
    L('T8', 13, 2, ['Extra spicy'], 'cook', 9); L('T8', 15, 2, [], 'new', 2);
    L('T4', 11, 2, ['Extra spicy'], 'cook', 2); L('T4', 12, 1, ['Jain'], 'new', 3);
    L('T9', 2, 2, ['No onion'], 'new', 3);     L('T9', 9, 2, [], 'new', 3);
    L('T7', 1, 2, ['Extra spicy'], 'new', 1);
    // Table 11: everything served, guests eating. Table 10: asked for the bill.
    L('T11', 9, 1, [], 'served', 25); L('T11', 6, 3, [], 'served', 25); L('T11', 20, 2, [], 'served', 20);
    L('T10', 13, 2, [], 'served', 40); L('T10', 19, 2, [], 'served', 40);
    s.tables.T10 = { bill: now - 3 * 60000 };
    // Table 1: paid, waiting to be cleaned.
    s.tables.T1 = { clean: true };
    return s;
  }

  var lastRaw = null, listeners = [];

  function read() {
    var raw = null;
    try { raw = localStorage.getItem(KEY); } catch (e) {}
    if (raw) {
      try { var s = JSON.parse(raw); if (s && s.v === VERSION) { lastRaw = raw; return s; } } catch (e) {}
    }
    var fresh = seedState();
    write(fresh);
    return fresh;
  }
  function write(s) {
    s.rev = (s.rev || 0) + 1;
    var raw = JSON.stringify(s);
    lastRaw = raw;
    try { localStorage.setItem(KEY, raw); } catch (e) {}
  }
  function emit() { var s = read(); listeners.forEach(function (cb) { cb(s); }); }

  // Read-modify-write. fn may return a value, which update() returns.
  function update(fn) { var s = read(), out = fn(s); write(s); emit(); return out; }
  function reset() { write(seedState()); emit(); }
  function subscribe(cb) { listeners.push(cb); }

  function check() {
    var raw = null;
    try { raw = localStorage.getItem(KEY); } catch (e) {}
    if (raw !== lastRaw) emit();
  }
  window.addEventListener('storage', function (e) { if (e.key === KEY || e.key === null) check(); });
  setInterval(check, 700);

  window.DemoStore = {
    CATS: CATS, DEPTS: DEPTS, MENU: MENU, NOTES: NOTES, TABLE_COUNT: TABLE_COUNT,
    dish: dish, deptOf: deptOf, billOf: billOf, noteIcon: noteIcon, isAllergy: isAllergy, tableLabel: tableLabel,
    read: read, update: update, reset: reset, subscribe: subscribe
  };
}());
