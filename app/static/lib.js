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
  if (r.status === 202 && data.status === 'step_up_required' && data.retry) return retryWithCode(path, { method, body, headers }, data.challenge_id);
  if (r.status === 202 && data.status === 'step_up_required') return stepUp(data.challenge_id);
  if (!r.ok) {
    const d = data.detail;
    throw new Error(typeof d === 'string' ? d : Array.isArray(d) ? d.map((e) => e.msg).join('; ') : `request failed (${r.status})`);
  }
  return data;
}
// Same wording as the Exchange's 2FA page.
export function twofaError(detail) {
  return {
    bad_code: 'Incorrect code. Please try again.',
    expired: 'This code has expired. Request a new one.',
    too_many_attempts: 'Too many incorrect attempts. Request a new code.',
    already_used: 'This code was already used. Request a new one.',
    unknown: 'This login session is no longer valid. Please start over.',
    resend_rate_limit: 'Too many resend requests. Wait a few minutes and try again.',
    twofa_dm_blocked: 'Could not deliver the code. Make sure the TSE bot can DM you.',
    twofa_bot_unavailable: 'The code could not be sent right now. Please try again in a few minutes.',
  }[detail] || detail || 'Verification failed.';
}
// Large payments: a code is DM'd on Discord. Empty input asks for a new code.
async function stepUp(challenge_id) {
  let note = '';
  for (;;) {
    const code = prompt(`${note}We sent a confirmation code to your Discord DMs. Enter the 6 digits (leave empty to get a new code):`);
    if (code === null) throw new Error('cancelled');
    if (!code.trim()) {
      try { challenge_id = (await api('/api/step-up/resend', { body: { challenge_id } })).challenge_id; note = 'New code sent. '; }
      catch (e) { note = twofaError(e.message) + ' '; }
      continue;
    }
    try { return await api('/api/step-up/confirm', { body: { challenge_id, code: code.replace(/\D/g, '') } }); }
    catch (e) {
      if (e.message !== 'bad_code') throw new Error(twofaError(e.message));
      note = twofaError(e.message) + ' ';
    }
  }
}
// Admin actions: the code travels as headers on a repeat of the very same request.
async function retryWithCode(path, opts, challenge_id) {
  let note = '';
  for (;;) {
    const code = prompt(`${note}This action needs confirmation. We sent a code to your Discord DMs. Enter the 6 digits:`);
    if (code === null) throw new Error('cancelled');
    try {
      return await api(path, { ...opts, headers: { ...(opts.headers || {}), 'x-step-up-challenge': challenge_id, 'x-step-up-code': code.replace(/\D/g, '') } });
    } catch (e) {
      if (e.message !== 'bad_code') throw new Error(twofaError(e.message));
      note = twofaError(e.message) + ' ';
    }
  }
}
let msgEl;
export function setMsgEl(el) { msgEl = el; }
export function say(text, good) { if (!msgEl) return; msgEl.textContent = text || ''; msgEl.className = good ? 'good' : 'err'; }
export async function run(fn, okText) {
  try { say(''); const r = await fn(); if (okText) say(okText, true); return r; }
  catch (e) { say(twofaError(e.message)); }
}
export function table(cols, rows) {
  return h('table', {}, h('thead', {}, h('tr', {}, cols.map((c) => h('th', { class: c.n ? 'n' : '' }, c.t)))),
    h('tbody', {}, rows.length ? rows.map((r) => h('tr', {}, cols.map((c) => h('td', { class: (c.n ? 'n ' : '') + (c.cls ? c.cls(r) : '') }, c.f(r)))))
      : h('tr', {}, h('td', { colspan: cols.length, class: 'mut' }, 'Nothing yet.'))));
}
