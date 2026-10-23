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

export async function api(path, { method, body, headers, unlocked } = {}) {
  const r = await fetch(path, {
    method: method || (body !== undefined ? 'POST' : 'GET'),
    headers: { ...(body !== undefined ? { 'content-type': 'application/json' } : {}), ...(headers || {}) },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch(() => ({}));
  // Admin drill-down gate: unlock once (code prompt below), then replay this request once.
  if (r.status === 428 && data.detail === 'admin_view_locked' && unlocked !== 'late') {
    // The unlock commits just after its response, so a replay can race it: wait and try once more.
    if (unlocked) await new Promise((ok) => setTimeout(ok, 400));
    else await unlockView();
    return api(path, { method, body, headers, unlocked: unlocked ? 'late' : true });
  }
  if (r.status === 202 && data.status === 'step_up_required' && data.retry) return retryWithCode(path, { method, body, headers, unlocked }, data.challenge_id);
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
    business_name_required: "Set the company's alias on the Business tab first.",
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
// One unlock at a time: parallel requests that all hit 428 share this promise, so the admin is
// asked for a code once. POST /admin/view-unlock goes through the usual 202 retry prompt.
let unlocking = null;
export function unlockView() {
  unlocking ||= api('/admin/view-unlock', { body: {} }).finally(() => { unlocking = null; });
  return unlocking;
}
// '?a=1&b=x' from an object, leaving out empty values ('' when nothing is left).
export function qs(params) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params || {})) if (v !== '' && v != null && v !== false) p.set(k, v);
  const s = p.toString();
  return s ? `?${s}` : '';
}
// Older/newer buttons; a missing handler disables its button.
export function pager({ prev, next, info, prevText = 'Newer', nextText = 'Older' } = {}) {
  return h('div', { class: 'row pager' },
    h('button', { disabled: !prev, onclick: () => prev && prev() }, prevText),
    info ? h('span', { class: 'mut' }, info) : null,
    h('button', { disabled: !next, onclick: () => next && next() }, nextText));
}
// A CSV download. Fetched rather than followed so a locked drill-down gate (428) can be unlocked
// first and the error, if any, shows in the message line instead of a raw JSON page.
export function csvLink(path, params, label = 'Download CSV') {
  const url = path + qs(params);
  return h('a', { href: url, class: 'csv', download: '', onclick: (e) => {
    e.preventDefault();
    run(async () => {
      let r = await fetch(url);
      if (r.status === 428) { await unlockView(); r = await fetch(url); }
      if (!r.ok) {
        const d = (await r.json().catch(() => ({}))).detail;
        throw new Error(typeof d === 'string' ? d : `download failed (${r.status})`);
      }
      const name = /filename="?([^";]+)"?/.exec(r.headers.get('content-disposition') || '')?.[1] || path.split('/').pop();
      const href = URL.createObjectURL(await r.blob());
      const a = h('a', { href, download: name }); document.body.append(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(href), 10_000);
    }, 'Download started.');
  } }, label);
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
