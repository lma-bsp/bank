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
// The one 2FA code box, used for every code: the sign-in step, payment step-ups and admin
// confirmations. 6 digits, auto-submit on the 6th, resend with a 30 s cooldown. verify(code)
// throws to show its error in the box; resend() may return a new expires_in (seconds).
export function codeBox({ title, text, verify, resend, expiresIn, actions = [], foot = null }) {
  let expiresAt = expiresIn ? Date.now() + expiresIn * 1000 : 0, resendAt = Date.now() + 30_000, busy = false, seen = false;
  const code = h('input', { class: 'code', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 6, placeholder: '000000', 'aria-label': '6-digit code' });
  const err = h('div', { class: 'err', role: 'status' });
  const left = h('span', { class: 'timer' });
  const again = resend ? h('button', {}, 'Resend code') : null;
  const tick = () => {
    if (expiresAt) {
      const ms = Math.max(0, expiresAt - Date.now()), s = Math.floor(ms / 1000);
      left.textContent = ms ? `Expires in ${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}` : 'Code expired.';
    }
    if (again) {
      const wait = Math.ceil((resendAt - Date.now()) / 1000);
      again.disabled = wait > 0; again.textContent = wait > 0 ? `Resend code (${wait}s)` : 'Resend code';
    }
  };
  const timer = setInterval(() => { if (code.isConnected) seen = true; else if (seen) clearInterval(timer); tick(); }, 500);
  const submit = async () => {
    if (busy || code.value.length !== 6) return;
    busy = true; err.className = 'err'; err.textContent = '';
    try { await verify(code.value); }
    catch (e) { err.className = 'err'; err.textContent = twofaError(e.message); code.value = ''; code.focus(); }
    busy = false;
  };
  code.addEventListener('input', () => { code.value = code.value.replace(/\D/g, '').slice(0, 6); if (code.value.length === 6) submit(); });
  again?.addEventListener('click', async () => {
    err.textContent = '';
    try {
      const exp = await resend();
      if (exp) expiresAt = Date.now() + exp * 1000;
      resendAt = Date.now() + 30_000;
      err.className = 'good'; err.textContent = 'A new code was sent.';
    } catch (e) { err.className = 'err'; err.textContent = twofaError(e.message); }
    tick(); code.focus();
  });
  tick();
  const box = h('div', { class: 'box' },
    h('h2', {}, title),
    h('p', {}, text),
    h('div', { class: 'row' }, code),
    h('div', { class: 'row' }, h('button', { class: 'pri', onclick: submit }, 'Verify'), ...actions),
    h('div', { class: 'row', style: 'justify-content:space-between' }, left, again), err, foot);
  box.focusCode = () => code.focus();
  return box;
}
// codeBox as a modal over the page. Resolves with verify()'s result; errors in `keep` stay in the
// box for another try, anything else closes it and rejects (so run() shows it in the message line).
function codeModal({ title, text, verify, resend, keep }) {
  return new Promise((resolve, reject) => {
    const done = (fn, v) => { back.remove(); document.removeEventListener('keydown', esc); fn(v); };
    const esc = (e) => { if (e.key === 'Escape') done(reject, new Error('cancelled')); };
    const box = codeBox({
      title, text, resend,
      verify: async (c) => {
        let r;
        try { r = await verify(c); }
        catch (e) { if (keep.has(e.message)) throw e; return done(reject, new Error(twofaError(e.message))); }
        done(resolve, r);
      },
      actions: [h('button', { onclick: () => done(reject, new Error('cancelled')) }, 'Cancel')],
    });
    const back = h('div', { class: 'modal', role: 'dialog', 'aria-modal': 'true', 'aria-label': title }, box);
    document.body.append(back);
    document.addEventListener('keydown', esc);
    box.focusCode();
  });
}
// Step-ups (large payments, withdrawals, links, consents...): confirm with the DM'd code.
function stepUp(challenge_id) {
  return codeModal({
    title: 'Check your Discord DMs',
    text: 'The TSE bot sent you a 6-digit code to confirm this.',
    keep: new Set(['bad_code', 'expired', 'too_many_attempts', 'already_used']),
    verify: (code) => api('/api/step-up/confirm', { body: { challenge_id, code } }),
    resend: async () => { const r = await api('/api/step-up/resend', { body: { challenge_id } }); challenge_id = r.challenge_id; return r.expires_in; },
  });
}
// Admin actions: the code travels as headers on a repeat of the very same request.
function retryWithCode(path, opts, challenge_id) {
  return codeModal({
    title: 'Check your Discord DMs',
    text: 'This action needs confirmation. The TSE bot sent you a 6-digit code.',
    keep: new Set(['bad_code']),
    verify: (code) => api(path, { ...opts, headers: { ...(opts.headers || {}), 'x-step-up-challenge': challenge_id, 'x-step-up-code': code } }),
  });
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
