// Generates tablet + mobile KOT design SVGs (department list + department details).
// Run: node design/build-kot-responsive.js
// Output: design/kot-tablet.svg, design/kot-mobile.svg
const fs = require('fs');
const path = require('path');

const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const T = (x, y, size, weight, fill, txt, anchor, extra = '') =>
  `<text x="${x}" y="${y}" font-size="${size}" font-weight="${weight}" fill="${fill}"${anchor ? ` text-anchor="${anchor}"` : ''}${extra}>${esc(txt)}</text>`;
const R = (x, y, w, h, r, fill, extra = '') =>
  `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="${r}" fill="${fill}" ${extra}/>`;
const P = (x, y, w, h, bg, fg, txt, size = 16, r = h / 2, wt = 800) =>
  R(x, y, w, h, r, bg) + T(x + w / 2, y + h / 2 + size * 0.35, size, wt, fg, txt, 'middle');

const BLUE = '#2563EB', ORG = '#EA580C', GRN = '#16A34A', INK = '#1F2937', GREY = '#6B7280';
const ST = {
  new:   { c: BLUE, bg: '#DBEAFE', tint: '#FFFFFF', label: 'WAITING', icon: '▶', verb: 'Start', step: 1 },
  cook:  { c: ORG,  bg: '#FFEDD5', tint: '#FFF7ED', label: 'COOKING', icon: '✔', verb: 'Ready', step: 2 },
  ready: { c: GRN,  bg: '#DCFCE7', tint: '#F0FDF4', label: 'DONE ✓',  icon: '🍽', verb: 'Serve', step: 3 },
};
const urg = (m) => m >= 12 ? { b: '#DC2626', bg: '#FEE2E2', fg: '#DC2626' }
  : m >= 7 ? { b: '#F59E0B', bg: '#FEF9C3', fg: '#A16207' }
  : { b: GRN, bg: '#DCFCE7', fg: GRN };

// ---------- sample data (replace with real departments / order items) ----------
const depts = [
  { n: 'Tandoor', e: '🔥', nw: 2, ck: 3, rd: 1, min: 12 },
  { n: 'Curry', e: '🍲', nw: 3, ck: 2, rd: 0, min: 4 },
  { n: 'Chinese', e: '🥡', nw: 1, ck: 2, rd: 1, min: 8 },
  { n: 'Beverages', e: '🥤', nw: 0, ck: 0, rd: 3, min: 2 },
  { n: 'Rice & Biryani', e: '🍛', nw: 1, ck: 2, rd: 0, min: 9 },
  { n: 'Fry Station', e: '🍟', nw: 0, ck: 1, rd: 1, min: 5 },
  { n: 'Desserts', e: '🍨', nw: 2, ck: 0, rd: 0, min: 1 },
  { n: 'Salad & Cold', e: '🥗', nw: 0, ck: 0, rd: 0, min: 0 },
];
const PLAIN = [['✨ Plain – no changes', 'none']];
const items = [
  { e: '🍗', q: 2, n: 'Chicken Tikka',    w: '🪑 Table 5 · #101', ch: [['🌶 Spicy']], st: 'new', m: 12 },
  { e: '🫓', q: 4, n: 'Butter Naan',      w: '🪑 Table 5 · #101', ch: PLAIN, st: 'cook', m: 12 },
  { e: '🥩', q: 1, n: 'Seekh Kebab',      w: '🪑 Table 2 · #102', ch: [['🥜 Allergy: nuts ⚠', 'danger']], st: 'cook', m: 7 },
  { e: '🍗', q: 1, n: 'Tandoori Chicken', w: '🥡 Parcel · #103',  ch: [['📦 Pack separately']], st: 'cook', m: 6 },
  { e: '🧀', q: 2, n: 'Paneer Tikka',     w: '🪑 Table 9 · #104', ch: [['🧅 No onion']], st: 'new', m: 3 },
  { e: '🫓', q: 3, n: 'Garlic Naan',      w: '🪑 Table 2 · #102', ch: PLAIN, st: 'ready', m: 2 },
];
const total = (d) => d.nw + d.ck + d.rd;
const sum = (k) => depts.reduce((a, d) => a + d[k], 0);
const count = (st) => items.filter((i) => i.st === st).length;

// ---------- shared pieces ----------
function chips(x, y, list) {
  let out = '', cx = x;
  list.forEach(([txt, kind]) => {
    const w = Math.round(txt.length * 8.2 + 26);
    const danger = kind === 'danger', none = kind === 'none';
    out += R(cx, y, w, 28, 14, danger ? '#FEE2E2' : none ? '#F3F4F6' : '#EEF2FF')
      + T(cx + 12, y + 19, 14, danger ? 800 : 600, danger ? '#DC2626' : none ? GREY : '#3730A3', txt);
    cx += w + 8;
  });
  return out;
}
function bars(x, y, segW, step) {
  const cols = [BLUE, ORG, GRN];
  return [0, 1, 2].map((i) => R(x + i * (segW + 4), y, segW, 6, 3, i < step ? cols[i] : '#E5E7EB')).join('');
}
const qty = (x, y, q) => R(x, y, q > 9 ? 44 : 40, 28, 8, '#111827') + T(x + (q > 9 ? 22 : 20), y + 20, 16, 700, '#FFF', q + '×', 'middle');
const bg = (w, h) => R(0, 0, w, h, 0, '#F3F4F6');

// ---------- tablet (834 x 1112) ----------
const TW = 834, TH = 1112;
function tileTablet(x, y, d) {
  const w = 387, h = 200;
  if (!total(d)) {
    return R(x, y, w, h, 20, '#F3F4F6', 'stroke="#D1D5DB" stroke-width="4" stroke-dasharray="10 8"')
      + T(x + 20, y + 70, 48, 400, '#000', d.e, null, ' opacity="0.45"')
      + T(x + 84, y + 46, 22, 800, '#9CA3AF', d.n) + T(x + 84, y + 72, 15, 400, '#9CA3AF', 'nothing to do')
      + T(x + w / 2, y + 140, 26, 700, '#9CA3AF', '😴 No orders', 'middle');
  }
  const u = urg(d.min), allReady = d.nw === 0 && d.ck === 0;
  let s = R(x, y, w, h, 20, allReady ? '#F0FDF4' : '#FFFFFF', `stroke="${u.b}" stroke-width="4"`);
  s += T(x + 20, y + 70, 48, 400, '#000', d.e) + T(x + 84, y + 46, 22, 800, INK, d.n)
    + T(x + 84, y + 72, 15, 400, GREY, 'dishes to do') + T(x + w - 20, y + 74, 48, 800, '#111827', total(d), 'end');
  [['🆕', d.nw, ST.new], ['🔥', d.ck, ST.cook], ['✅', d.rd, ST.ready]].forEach(([em, v, st], i) => {
    s += P(x + 20 + i * 117, y + 94, 109, 34, v ? st.bg : '#F3F4F6', v ? st.c : '#9CA3AF', `${em} ${v}`, 17);
  });
  s += P(x + 20, y + 144, 170, 40, u.bg, u.fg, `⏱ ${d.min} min oldest`, 16, 12);
  s += P(x + w - 120, y + 142, 100, 44, '#111827', '#FFF', 'Open ›', 16, 12);
  return s;
}
function headerTablet(title, back) {
  let s = R(0, 0, TW, 72, 0, '#111827');
  if (back) {
    s += P(24, 14, 200, 44, '#374151', '#FFF', '‹ All departments', 17, 12, 700) + T(250, 47, 26, 800, '#FFF', title);
  } else s += T(24, 46, 26, 700, '#FFF', title);
  return s + T(810, 44, 15, 700, '#D1D5DB', '▶ Start → ✔ Ready → 🍽 Serve', 'end');
}
function tabletList() {
  let s = bg(TW, TH) + headerTablet('👨‍🍳 Departments', false);
  s += P(24, 88, 150, 48, ST.new.bg, BLUE, `🆕 ${sum('nw')} New`, 19)
    + P(186, 88, 190, 48, ST.cook.bg, ORG, `🔥 ${sum('ck')} Cooking`, 19)
    + P(388, 88, 160, 48, ST.ready.bg, GRN, `✅ ${sum('rd')} Ready`, 19)
    + T(810, 118, 15, 400, GREY, '👆 Tap a department', 'end');
  depts.forEach((d, i) => { s += tileTablet(24 + (i % 2) * 399, 152 + Math.floor(i / 2) * 216, d); });
  return s + T(24, 1040, 15, 400, GREY, 'Border: green = fresh, yellow = hurry, red = late.   Grey dotted = nothing to cook.');
}
function cardTablet(x, y, it) {
  const s = ST[it.st], u = urg(it.m), w = 786;
  return R(x, y, w, 124, 16, s.tint) + R(x, y, 12, 124, 6, s.c)
    + T(x + 30, y + 72, 44, 400, '#000', it.e) + qty(x + 92, y + 16, it.q) + T(x + 142, y + 38, 22, 800, INK, it.n)
    + T(x + 92, y + 66, 15, 400, GREY, it.w) + chips(x + 92, y + 76, it.ch) + bars(x + 92, y + 112, 100, s.step)
    + P(x + 520, y + 16, 100, 32, u.bg, u.fg, `⏱ ${it.m} min`, 16, 10)
    + P(x + 520, y + 60, 100, 28, s.bg, s.c, s.label, 14)
    + R(x + 662, y + 18, 104, 88, 16, s.c) + T(x + 714, y + 58, 28, 400, '#FFF', s.icon, 'middle')
    + T(x + 714, y + 88, 18, 800, '#FFF', s.verb, 'middle');
}
function tabletDetail() {
  let s = bg(TW, TH) + headerTablet('🔥 Tandoor', true);
  s += P(24, 88, 110, 44, '#111827', '#FFF', `All ${items.length}`, 18)
    + P(144, 88, 140, 44, ST.new.bg, BLUE, `🆕 New ${count('new')}`, 18)
    + P(294, 88, 170, 44, ST.cook.bg, ORG, `🔥 Cooking ${count('cook')}`, 18)
    + P(474, 88, 150, 44, ST.ready.bg, GRN, `✅ Ready ${count('ready')}`, 18)
    + T(810, 117, 15, 400, GREY, 'Oldest order first', 'end');
  items.forEach((it, i) => { s += cardTablet(24, 152 + i * 140, it); });
  s += P(24, 1000, 254, 56, BLUE, '#FFF', `▶ Start all new (${count('new')})`, 17, 16)
    + P(290, 1000, 254, 56, ORG, '#FFF', `✔ Ready all (${count('cook')})`, 17, 16)
    + P(556, 1000, 254, 56, GRN, '#FFF', `🍽 Serve all (${count('ready')})`, 17, 16);
  return s + T(24, 1090, 15, 400, GREY, 'Tap the big button on a dish to move it forward. Tap "All departments" to go back.');
}

// ---------- mobile (390 x 844) ----------
const MW = 390, MH = 844;
function tileMobile(x, y, d) {
  const w = 171, h = 150;
  if (!total(d)) {
    return R(x, y, w, h, 18, '#F3F4F6', 'stroke="#D1D5DB" stroke-width="3" stroke-dasharray="8 6"')
      + T(x + 14, y + 48, 34, 400, '#000', d.e, null, ' opacity="0.45"')
      + T(x + 14, y + 80, 16, 800, '#9CA3AF', d.n) + T(x + 14, y + 124, 15, 700, '#9CA3AF', '😴 None');
  }
  const u = urg(d.min), allReady = d.nw === 0 && d.ck === 0;
  let s = R(x, y, w, h, 18, allReady ? '#F0FDF4' : '#FFF', `stroke="${u.b}" stroke-width="3"`);
  s += T(x + 14, y + 48, 34, 400, '#000', d.e) + T(x + w - 14, y + 48, 34, 800, '#111827', total(d), 'end')
    + T(x + 14, y + 78, 16, 800, INK, d.n);
  [['🆕', d.nw, ST.new], ['🔥', d.ck, ST.cook], ['✅', d.rd, ST.ready]].forEach(([em, v, st], i) => {
    s += P(x + 11 + i * 50, y + 88, 48, 26, v ? st.bg : '#F3F4F6', v ? st.c : '#9CA3AF', `${em}${v}`, 13);
  });
  s += P(x + 11, y + 120, 84, 26, u.bg, u.fg, `⏱ ${d.min} min`, 13, 8);
  s += `<circle cx="${x + w - 26}" cy="${y + 133}" r="15" fill="#111827"/>` + T(x + w - 26, y + 140, 22, 700, '#FFF', '›', 'middle');
  return s;
}
function mobileList() {
  let s = bg(MW, MH) + R(0, 0, MW, 60, 0, '#111827') + T(16, 38, 20, 700, '#FFF', '👨‍🍳 Departments');
  s += P(16, 72, 100, 40, ST.new.bg, BLUE, `🆕 ${sum('nw')} New`, 15)
    + P(124, 72, 140, 40, ST.cook.bg, ORG, `🔥 ${sum('ck')} Cooking`, 15)
    + P(272, 72, 102, 40, ST.ready.bg, GRN, `✅ ${sum('rd')} Ready`, 15);
  depts.forEach((d, i) => { s += tileMobile(16 + (i % 2) * 187, 124 + Math.floor(i / 2) * 166, d); });
  return s + T(195, 810, 12, 400, GREY, 'Tap a department to open it', 'middle');
}
function cardMobile(x, y, it) {
  const s = ST[it.st], u = urg(it.m), w = 358, h = 150;
  return R(x, y, w, h, 16, s.tint) + R(x, y, 10, h, 5, s.c)
    + T(x + 22, y + 58, 34, 400, '#000', it.e) + qty(x + 60, y + 12, it.q)
    + T(x + 108, y + 32, 17, 800, INK, it.n)
    + T(x + 60, y + 58, 13, 400, GREY, it.w) + T(x + 344, y + 58, 12, 800, s.c, s.label, 'end')
    + chips(x + 60, y + 64, it.ch.slice(0, 2)) + bars(x + 60, y + 100, 90, s.step)
    + P(x + 272, y + 10, 76, 28, u.bg, u.fg, `⏱ ${it.m} min`, 13, 10)
    + R(x + 14, y + 108, 330, 34, 12, s.c) + T(x + 179, y + 131, 18, 800, '#FFF', `${s.icon} ${s.verb}`, 'middle');
}
function mobileDetail() {
  let s = bg(MW, MH) + R(0, 0, MW, 60, 0, '#111827')
    + R(12, 10, 44, 40, 12, '#374151') + T(34, 40, 26, 700, '#FFF', '‹', 'middle') + T(68, 40, 22, 800, '#FFF', '🔥 Tandoor');
  s += P(16, 68, 64, 40, '#111827', '#FFF', `All ${items.length}`, 15)
    + P(88, 68, 64, 40, ST.new.bg, BLUE, `🆕 ${count('new')}`, 15)
    + P(160, 68, 64, 40, ST.cook.bg, ORG, `🔥 ${count('cook')}`, 15)
    + P(232, 68, 64, 40, ST.ready.bg, GRN, `✅ ${count('ready')}`, 15)
    + T(374, 93, 12, 400, GREY, 'oldest first', 'end');
  items.slice(0, 4).forEach((it, i) => { s += cardMobile(16, 120 + i * 160, it); });
  s += T(195, 764, 12, 400, GREY, `⬇ scroll for ${items.length - 4} more`, 'middle');
  s += R(0, 772, MW, 72, 0, '#FFF')
    + P(16, 782, 112, 52, BLUE, '#FFF', `▶ Start ${count('new')}`, 15, 14)
    + P(139, 782, 112, 52, ORG, '#FFF', `✔ Ready ${count('cook')}`, 15, 14)
    + P(262, 782, 112, 52, GRN, '#FFF', `🍽 Serve ${count('ready')}`, 15, 14);
  return s;
}

// ---------- write files ----------
function doc(w, h, label, a, b) {
  const W = w * 2 + 80, H = h + 50;
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" font-family="Inter, 'Segoe UI', Arial, sans-serif">
<rect width="${W}" height="${H}" fill="#E5E7EB"/>
${T(0, 22, 18, 700, '#374151', label)}${T(0, 42, 14, 400, GREY, 'Page 1: All departments')}
${T(w + 80, 22, 18, 700, '#374151', label)}${T(w + 80, 42, 14, 400, GREY, 'Page 2: Department details (Tandoor)')}
${T(w + 40, 50 + h / 2, 40, 400, GREY, '➜', 'middle')}
<g id="${label} – All departments" transform="translate(0,50)">${a}</g>
<g id="${label} – Department details" transform="translate(${w + 80},50)">${b}</g>
</svg>
`;
}
const dir = __dirname;
fs.writeFileSync(path.join(dir, 'kot-tablet.svg'), doc(TW, TH, 'Tablet 834×1112', tabletList(), tabletDetail()));
fs.writeFileSync(path.join(dir, 'kot-mobile.svg'), doc(MW, MH, 'Mobile 390×844', mobileList(), mobileDetail()));
console.log('written kot-tablet.svg, kot-mobile.svg');
