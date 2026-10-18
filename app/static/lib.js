// Tiny DOM helper. Everything user-controlled goes in via textContent, never innerHTML.
export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'class') el.className = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, '');
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return el;
}
export const $ = (s, r = document) => r.querySelector(s);
export const fmt = (x) => Number(x).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
export const when = (t) => new Date(t).toLocaleString();

export async function api(path, { method, body, headers } = {}) {
  const r = await fetch(path, {
    method: method || (body !== undefined ? 'POST' : 'GET'),
    headers: { ...(body !== undefined ? { 'content-type': 'application/json' } : {}), ...(headers || {}) },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch(() => ({}));
  if (r.status === 202 && data.status === 'step_up_required') return stepUp(data.challenge_id);
  if (!r.ok) {
    const d = data.detail;
    throw new Error(typeof d === 'string' ? d : Array.isArray(d) ? d.map((e) => e.msg).join('; ') : `request failed (${r.status})`);
  }
  return data;
}
async function stepUp(challenge_id) {
  const code = prompt('This needs your 2FA code (6 digits):');
  if (!code) throw new Error('cancelled');
  return api('/api/step-up/confirm', { body: { challenge_id, code: code.trim() } });
}
let msgEl;
export function setMsgEl(el) { msgEl = el; }
export function say(text, good) { if (!msgEl) return; msgEl.textContent = text || ''; msgEl.className = good ? 'good' : 'err'; }
export async function run(fn, okText) {
  try { say(''); const r = await fn(); if (okText) say(okText, true); return r; }
  catch (e) { say(e.message); }
}
export function table(cols, rows) {
  return h('table', {}, h('thead', {}, h('tr', {}, cols.map((c) => h('th', { class: c.n ? 'n' : '' }, c.t)))),
    h('tbody', {}, rows.length ? rows.map((r) => h('tr', {}, cols.map((c) => h('td', { class: (c.n ? 'n ' : '') + (c.cls ? c.cls(r) : '') }, c.f(r)))))
      : h('tr', {}, h('td', { colspan: cols.length, class: 'mut' }, 'Nothing yet.'))));
}
