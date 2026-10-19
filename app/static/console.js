// The "console" chrome from the account mockup (app/private/account.dc.html): windows you can drag
// by their title bar, and the packing line with its status readout along the bottom of the screen.
// All of it is decoration; nothing here touches the API.
import { h } from './lib.js';

// ------------------------------------------------------------------------------ windows
// Every .box whose first child is an h2 is a window: the h2 is its title bar (see app.css).
export function windows(scope) {
  for (const t of scope.querySelectorAll('.box>h2:first-child')) {
    t.dataset.handle = '';
    t.append(h('span', { class: 'lights' }, h('i'), h('i')));
  }
}

let z = 10, drag = null;
document.addEventListener('pointerdown', (ev) => {
  const t = ev.target.closest('[data-handle]');
  if (!t || ev.button > 0 || ev.target.closest('a,button,input,select,textarea')) return;
  const w = t.parentElement; ev.preventDefault();
  w.style.zIndex = ++z;
  drag = { w, sx: ev.clientX, sy: ev.clientY, ox: +(w.dataset.dx || 0), oy: +(w.dataset.dy || 0) };
  document.body.classList.add('dragging');
});
document.addEventListener('pointermove', (ev) => {
  if (!drag) return;
  const dx = drag.ox + ev.clientX - drag.sx, dy = drag.oy + ev.clientY - drag.sy;
  drag.w.dataset.dx = dx; drag.w.dataset.dy = dy; drag.w.style.translate = `${dx}px ${dy}px`;
});
document.addEventListener('pointerup', () => { drag = null; document.body.classList.remove('dragging'); });
// Double-click a title bar to put the window back.
document.addEventListener('dblclick', (ev) => {
  const t = ev.target.closest('[data-handle]'); if (!t) return;
  const w = t.parentElement; delete w.dataset.dx; delete w.dataset.dy; w.style.translate = '';
});

// ------------------------------------------------------------------------------ packing line
// Boxes advance one slot (P px) per cycle; each slot index always looks the same (open, taped,
// stamped), so the line reads as moving while only the strip's transform animates. Every few
// seconds something goes wrong: a box is rejected at QC, or the line jams until RETRY.
const P = 72, BT = 50;
const JAMS = [['27-B', 'Box jammed at SEAL.'], ['0x0F', 'Tape roll empty. Requisition pending.'], ['403', 'Box lacks Form 27-B signature.'],
  ['QC-9', 'Scanner: box too square.'], ['INK', 'Stamp ink low. Approval required.'], ['OT-1', 'Overtime not approved.'], ['418', 'Box refuses to be packed.']];
const st = { packed: 4213, rejects: 0, incidents: 0, jam: null, kick: false, pendingReject: false, gaps: [] };
const still = matchMedia('(prefers-reduced-motion: reduce)');
const el = h('div', { class: 'belt', 'aria-hidden': 'true' });
let built = 0, station = 0, boxes = [], fx, hud, popup, jamTimer;

const at = (cls, x, extra = '') => h('div', { class: cls, style: `left:${x}px;${extra}` });

function build() {
  const width = Math.max(innerWidth, 400), n = Math.ceil(width / P) + 4, sl = -2 * P;
  const p = station = Math.max(3, Math.round(width / P / 2) - 3);
  const x = (k) => sl + k * P, fits = (v) => v > -40 && v < width - 40;
  built = width;
  boxes = Array.from({ length: n }, (_, i) => h('div', { class: 'cbox', style: `left:${i * P}px` },
    i <= p ? [h('i', { class: 'flap l' }), h('i', { class: 'flap r' })] : null,
    i >= p ? h('i', { class: 'tape' + (i === p ? ' late' : '') }) : null,
    i >= p + 4 ? h('i', { class: 'stk' + (i === p + 4 ? ' late' : '') }) : null,
    h('b', {}, '$')));
  const head = (v, w, label) => h('div', { class: 'head', style: `left:${v - (w - 40) / 2}px;width:${w}px` }, label);
  const ram = (v, color) => [at('rod', v + 18), at('ram', v - 4, `background:${color}`)];
  const [fill, seal, qc, stamp] = [x(p), x(p + 1), x(p + 3), x(p + 5)];
  fx = h('div', { class: 'fx', style: `--qc:${qc}px` });
  hud = h('div', { class: 'hud' });
  popup = h('div', { class: 'pop' });
  el.replaceChildren(
    h('div', { class: 'line' }, h('div', { class: 'rail' }),
      fits(fill) ? [head(fill, 48, 'FILL'), at('drop', fill + 14)] : null,
      fits(seal) ? [head(seal, 56, 'SEAL'), ...ram(seal, 'var(--acc)')] : null,
      fits(qc) ? [head(qc, 48, 'QC'), at('scan', qc + 6)] : null,
      fits(stamp) ? [head(stamp, 56, 'STAMP'), ...ram(stamp, 'var(--ink)')] : null,
      h('div', { class: 'track', style: `left:${sl}px;width:${n * P}px`, onanimationiteration: cycle }, boxes),
      fx, h('div', { class: 'tread', style: `top:${BT + 32}px` }),
      Array.from({ length: Math.ceil(width / 144) + 1 }, (_, k) => at('gear' + (k % 2 ? ' rev' : ''), k * 144 + 40)),
      h('div', { class: 'floor' })),
    hud, popup);
  paint();
}

function paint() {
  boxes.forEach((b, i) => { b.style.opacity = st.gaps.includes(i) ? 0 : ''; b.classList.toggle('gone', st.kick && i === station + 2); });
  fx.replaceChildren(...(st.kick ? [h('div', { class: 'kicker' }), h('div', { class: 'cbox fall' }, h('i', { class: 'tape' }), h('b', {}, '$')),
    h('div', { class: 'flag' }, 'REJECTED')] : []));
  el.classList.toggle('jam', !!st.jam); el.classList.toggle('kick', st.kick);
  hud.replaceChildren(h('span', { class: 'lamp' }), h('span', { class: 'px' }, 'LINE 7 · ' + (st.jam ? `HALTED · ${st.jam.code}` : 'RUNNING')),
    h('span', {}, 'PACKED ' + String(st.packed).padStart(6, '0')), h('span', { class: 'mut' }, 'REJECTED ' + st.rejects),
    h('span', { class: 'mut' }, 'INCIDENTS ' + st.incidents));
  popup.replaceChildren(...(st.jam ? [h('div', { class: 'bar' }, 'ERROR ' + st.jam.code),
    h('div', { class: 'body' }, h('span', {}, st.jam.msg), h('button', { tabindex: -1, onclick: clearJam }, 'RETRY'))] : []));
}

function cycle(ev) {
  if (ev.target !== ev.currentTarget) return;
  if (!st.kick) st.packed++;
  st.gaps = [...st.gaps.map((g) => g + 1), ...(st.kick ? [station + 3] : [])].filter((g) => g < boxes.length);
  if (st.pendingReject) st.rejects++;
  st.kick = st.pendingReject; st.pendingReject = false;
  paint();
}

function clearJam() { clearTimeout(jamTimer); st.jam = null; paint(); }

function trouble() {
  setTimeout(() => {
    const r = Math.random();
    if (still.matches || document.hidden || st.jam || st.kick || st.pendingReject) {}
    else if (r < 0.45) st.pendingReject = true;
    else if (r < 0.8) {
      const [code, msg] = JAMS[Math.floor(Math.random() * JAMS.length)];
      st.jam = { code, msg }; st.incidents++; paint();
      jamTimer = setTimeout(clearJam, 6000);
    }
    trouble();
  }, 4000 + Math.random() * 7000);
}

let rt;
addEventListener('resize', () => { clearTimeout(rt); rt = setTimeout(() => { if (Math.max(innerWidth, 400) !== built) build(); }, 150); });

// The same element is mounted again by every render, so counters and timers carry across tabs.
export function belt() {
  if (!built) { build(); trouble(); }
  return el;
}

// Decorative sparkles, as on the mockup.
export function spark(style, color = 'var(--acc)') {
  const s = h('div', { class: 'spark', style, 'aria-hidden': 'true' });
  s.innerHTML = `<svg viewBox="0 0 20 20"><polygon points="10,0 12,8 20,10 12,12 10,20 8,12 0,10 8,8" style="fill:${color};stroke:var(--ink)" stroke-width="1"/></svg>`;
  return s;
}
