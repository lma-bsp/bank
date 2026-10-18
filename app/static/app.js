import { h, $, fmt, when, api, say, run, setMsgEl, table, twofaError } from './lib.js';

const root = $('#root');
let me = null, cfg = {}, accts = [], sel = null, tab = 'accounts', msg;

const TABS = [['accounts', 'Accounts'], ['cards', 'Cards'], ['loans', 'Loans'], ['business', 'Business'],
  ['withdraw', 'Withdraw'], ['security', 'Security']];

async function boot() {
  cfg = await api('/auth/config');
  try { me = await api('/auth/me'); } catch { me = null; }
  render();
}

function shell(body) {
  msg = h('div', { class: 'err', role: 'status' }); setMsgEl(msg);
  const tabs = [...TABS, ...(me.role === 'admin' ? [['admin', 'Admin']] : [])];
  root.replaceChildren(
    h('div', { class: 'row' }, h('h1', {}, 'Bank'), h('span', { class: 'mut' }, `@${me.handle}`),
      h('span', { style: 'flex:1' }),
      h('button', { onclick: async () => { await api('/auth/logout', { body: {} }); me = null; render(); } }, 'Sign out')),
    h('nav', {}, tabs.map(([k, l]) => h('button', { class: tab === k ? 'on' : '', onclick: () => { tab = k; render(); } }, l))),
    msg, body);
}

async function render() {
  if (!me) return loginView();
  accts = await api('/api/accounts');
  if (!accts.find((a) => a.account_id === sel)) sel = accts[0]?.account_id;
  const view = { accounts: accountsView, cards: cardsView, loans: loansView, business: businessView,
    withdraw: withdrawView, security: securityView, admin: adminView }[tab] || accountsView;
  shell(h('div', {}));
  const body = await view();
  shell(body);
}

const LOGIN_ERRORS = {
  discord_denied: 'Discord sign-in was cancelled.',
  bad_state: 'That sign-in attempt expired. Please try again.',
  discord_failed: 'Discord sign-in failed. Please try again.',
  blacklisted: 'This Discord account is not allowed to use the bank.',
  twofa_dm_blocked: 'We could not DM you your login code. Allow direct messages from server members in Discord (Privacy Settings for the server you share with the TSE bot), then sign in again.',
  twofa_bot_unavailable: 'The login bot is temporarily unavailable. Please try again in a few minutes.',
};

function loginView() {
  // The Discord callback lands on /app#2fa=<challenge> or /app#login_error=<code>.
  const frag = new URLSearchParams(location.hash.slice(1));
  if (location.hash) history.replaceState(null, '', location.pathname);
  if (frag.get('2fa')) return twoFactorView(frag.get('2fa'), Number(frag.get('expires_in')) || 300);
  const le = frag.get('login_error');
  const name = h('input', { placeholder: 'pick a name', maxlength: 40 });
  const err = h('div', { class: 'err' }, le ? (LOGIN_ERRORS[le] || (le.startsWith('account_') ? `This account is ${le.slice(8)}.` : le)) : '');
  root.replaceChildren(h('h1', {}, 'Bank'), h('div', { class: 'box' },
    h('h2', {}, 'Sign in'),
    cfg.discord ? h('div', { class: 'row' }, h('a', { href: '/auth/discord/login' }, h('button', { class: 'pri' }, 'Sign in with Discord'))) : null,
    cfg.dev_login ? h('div', { class: 'row' }, name, h('button', { class: 'pri', onclick: async () => {
      try { await api('/auth/dev-login', { body: { name: name.value } }); me = await api('/auth/me'); render(); }
      catch (e) { err.textContent = e.message; } } }, 'Enter (prototype login)')) : null,
    !cfg.discord && !cfg.dev_login ? h('p', { class: 'mut' }, 'No login method is configured.') : null, err));
}

// Second step of Discord login, as on the Exchange: 6-digit code from the bot's DM, auto-submit,
// countdown, resend with a 30 s cooldown.
function twoFactorView(challengeId, expiresIn) {
  let expiresAt = Date.now() + expiresIn * 1000, resendAt = Date.now() + 30_000, busy = false;
  const code = h('input', { inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 6, placeholder: '000000', style: 'width:140px;font-size:1.4em;letter-spacing:.2em' });
  const err = h('div', { class: 'err', role: 'status' });
  const left = h('span', { class: 'mut' });
  const resend = h('button', {}, 'Resend code');
  const tick = () => {
    if (!left.isConnected) return clearInterval(timer);
    const ms = Math.max(0, expiresAt - Date.now()), s = Math.floor(ms / 1000);
    left.textContent = ms ? `Expires in ${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}` : 'Code expired.';
    const wait = Math.ceil((resendAt - Date.now()) / 1000);
    resend.disabled = wait > 0; resend.textContent = wait > 0 ? `Resend code (${wait}s)` : 'Resend code';
  };
  const timer = setInterval(tick, 500);
  const submit = async () => {
    if (busy || code.value.length !== 6) return;
    busy = true; err.textContent = '';
    try {
      await api('/auth/2fa/verify', { body: { challenge_id: challengeId, code: code.value } });
      me = await api('/auth/me'); render();
    } catch (e) { err.className = 'err'; err.textContent = twofaError(e.message); code.value = ''; code.focus(); }
    busy = false;
  };
  code.addEventListener('input', () => { code.value = code.value.replace(/\D/g, '').slice(0, 6); if (code.value.length === 6) submit(); });
  resend.addEventListener('click', async () => {
    err.textContent = '';
    try {
      const r = await api('/auth/2fa/resend', { body: { challenge_id: challengeId } });
      challengeId = r.challenge_id; expiresAt = Date.now() + r.expires_in * 1000; resendAt = Date.now() + 30_000;
      err.className = 'good'; err.textContent = 'A new code was sent.';
    } catch (e) { err.className = 'err'; err.textContent = twofaError(e.message); }
    tick();
  });
  root.replaceChildren(h('h1', {}, 'Bank'), h('div', { class: 'box' },
    h('h2', {}, 'Check your Discord DMs'),
    h('p', {}, 'The TSE bot sent you a 6-digit login code.'),
    h('div', { class: 'row' }, code, h('button', { class: 'pri', onclick: submit }, 'Verify')),
    h('div', { class: 'row' }, left, resend, h('a', { href: '/auth/discord/login' }, 'Start over')), err));
  tick(); code.focus();
}

const acctLabel = (a) => `${a.org_name ? a.org_name + ' · ' : ''}${a.nickname || a.kind} ····${a.number.slice(-4)}`;
const acctSelect = (id, filter = () => true) => h('select', { id }, accts.filter(filter).map((a) => h('option', { value: a.account_id, selected: a.account_id === sel }, `${acctLabel(a)} (${fmt(a.available)})`)));

// ------------------------------------------------------------------------------ accounts
async function accountsView() {
  const a = accts.find((x) => x.account_id === sel);
  const to = h('input', { placeholder: '@handle or account number', list: 'payees' });
  const amt = h('input', { type: 'number', min: '0', step: '0.01', placeholder: 'amount', style: 'width:120px' });
  const memo = h('input', { placeholder: 'memo (optional)', maxlength: 80 });
  const payees = await api('/api/payees');
  const hist = a ? await api(`/api/accounts/${a.account_id}/history`) : [];
  const stm = a ? await api(`/api/accounts/${a.account_id}/statements`) : [];
  const sch = await api('/api/schedules');
  const freq = h('select', {}, ['weekly', 'monthly', 'daily', 'once'].map((f) => h('option', {}, f)));
  const first = h('input', { type: 'datetime-local' });
  const label = h('input', { placeholder: 'label', style: 'width:120px' });
  const idem = () => crypto.randomUUID();

  return h('div', {},
    h('div', { class: 'box' }, h('h2', {}, 'Accounts'),
      accts.map((x) => h('div', { class: 'acct' + (x.account_id === sel ? ' sel' : ''), onclick: () => { sel = x.account_id; render(); } },
        h('span', {}, acctLabel(x), ' ', x.role !== 'owner' ? h('span', { class: 'pill' }, x.role) : null, x.status !== 'active' ? h('span', { class: 'pill' }, x.status) : null,
          h('div', { class: 'mut' }, `no. ${x.number}` + (Number(x.apy) ? ` · ${(x.apy * 100).toFixed(2)}% APY` : ''))),
        h('span', { class: 'num' }, fmt(x.balance), Number(x.held) ? h('div', { class: 'mut' }, `${fmt(x.held)} held`) : null))),
      h('div', { class: 'row' }, h('button', { onclick: () => run(async () => { await api('/api/accounts', { body: { kind: 'savings' } }); render(); }) }, '+ savings'),
        h('button', { onclick: () => run(async () => { await api('/api/accounts', { body: { kind: 'checking' } }); render(); }) }, '+ checking'),
        a ? h('button', { onclick: () => { const n = prompt('Nickname', a.nickname || ''); if (n != null) run(async () => { await api(`/api/accounts/${a.account_id}`, { method: 'PATCH', body: { nickname: n } }); render(); }); } }, 'rename') : null)),
    a ? h('div', { class: 'box' }, h('h2', {}, `Send from ${acctLabel(a)}`),
      h('datalist', { id: 'payees' }, payees.map((p) => h('option', { value: p.number }, p.label))),
      h('div', { class: 'row' }, to, amt, memo, h('button', { class: 'pri', onclick: () => run(async () => {
        const r = await api('/api/transfers', { body: { from_account: a.account_id, to: to.value, amount: amt.value, memo: memo.value || null }, headers: { 'Idempotency-Key': idem() } });
        render(); return r;
      }, 'Done.') }, 'Send')),
      h('div', { class: 'row' }, h('button', { onclick: () => run(async () => { await api('/api/payees', { body: { to: to.value, label: label.value || to.value } }); render(); }, 'Saved payee.') }, 'Save as payee'), label,
        payees.map((p) => h('span', { class: 'pill' }, p.label, ' ', h('a', { href: '#', onclick: (e) => { e.preventDefault(); run(async () => { await api(`/api/payees/${p.payee_id}`, { method: 'DELETE' }); render(); }); } }, '×')))),
      h('h2', { style: 'margin-top:14px' }, 'Schedule'),
      h('div', { class: 'row' }, freq, first, h('button', { onclick: () => run(async () => {
        if (!first.value) throw new Error('pick a first run time');
        await api('/api/schedules', { body: { from_account: a.account_id, to: to.value, amount: amt.value, memo: memo.value || null, frequency: freq.value, first_run: new Date(first.value).toISOString() } });
        render();
      }, 'Scheduled.') }, 'Schedule this transfer')),
      sch.filter((s) => s.status !== 'cancelled').length ? table([
        { t: 'Next run', f: (r) => when(r.next_run) }, { t: 'Every', f: (r) => r.frequency }, { t: 'Amount', n: 1, f: (r) => fmt(r.amount) },
        { t: 'Status', f: (r) => r.status + (r.last_error ? ` (${r.last_error})` : '') },
        { t: '', f: (r) => r.status === 'active' ? h('button', { class: 'danger', onclick: () => run(async () => { await api(`/api/schedules/${r.schedule_id}`, { method: 'DELETE' }); render(); }) }, 'cancel') : '' },
      ], sch.filter((s) => s.status !== 'cancelled')) : null) : null,
    a ? h('div', { class: 'box' }, h('h2', {}, 'History'), table([
      { t: 'When', f: (r) => when(r.ts) }, { t: 'Type', f: (r) => r.kind }, { t: 'Other side', f: (r) => r.other || '' }, { t: 'Memo', f: (r) => r.memo || '' },
      { t: 'Amount', n: 1, f: (r) => fmt(r.amount), cls: (r) => (Number(r.amount) < 0 ? 'neg' : 'pos') }], hist)) : null,
    a ? h('div', { class: 'box' }, h('h2', {}, 'Statements'),
      stm.map((s) => h('div', {}, h('a', { href: s.link, target: '_blank' }, `${s.period_start} → ${s.period_end}`), ` closing ${fmt(s.closing)}`)),
      h('div', { class: 'row' }, h('button', { onclick: () => run(async () => {
        const d = new Date(); d.setUTCMonth(d.getUTCMonth() - 1);
        const r = await api(`/api/accounts/${a.account_id}/statements`, { body: { year: d.getUTCFullYear(), month: d.getUTCMonth() + 1 } });
        render(); window.open(r.link, '_blank');
      }) }, 'Generate last month'))) : null);
}

// ------------------------------------------------------------------------------ cards
async function cardsView() {
  const cards = await api('/api/cards');
  const label = h('input', { placeholder: 'label' }), per = h('input', { type: 'number', placeholder: 'per-purchase limit', step: '0.01' }), day = h('input', { type: 'number', placeholder: 'daily limit', step: '0.01' });
  const acct = acctSelect('cardacct', (a) => !a.org_name);
  const shown = h('div', {});
  return h('div', {},
    h('div', { class: 'box' }, h('h2', {}, 'New virtual card'), h('div', { class: 'row' }, acct, label, per, day,
      h('button', { class: 'pri', onclick: () => run(async () => {
        const c = await api('/api/cards', { body: { account_id: acct.value, label: label.value, per_txn_limit: per.value || null, daily_limit: day.value || null } });
        shown.replaceChildren(h('pre', {}, `Card number  ${c.number}\nCVV          ${c.cvv}\nExpires      ${String(c.exp_month).padStart(2, '0')}/${c.exp_year}\n\nSave these now. They are not shown again.`));
      }) }, 'Issue')), shown),
    h('div', { class: 'box' }, h('h2', {}, 'Your cards'), table([
      { t: 'Card', f: (c) => `${c.label || 'card'} ····${c.last4}` }, { t: 'Expires', f: (c) => c.exp }, { t: 'Status', f: (c) => c.status },
      { t: 'Limits', f: (c) => [c.per_txn_limit && `${fmt(c.per_txn_limit)}/purchase`, c.daily_limit && `${fmt(c.daily_limit)}/day`].filter(Boolean).join(', ') },
      { t: '', f: (c) => h('span', {},
        c.status === 'active' ? h('button', { onclick: () => run(async () => { await api(`/api/cards/${c.card_id}`, { method: 'PATCH', body: { status: 'frozen' } }); render(); }) }, 'freeze')
          : h('button', { onclick: () => run(async () => { await api(`/api/cards/${c.card_id}`, { method: 'PATCH', body: { status: 'active' } }); render(); }) }, 'unfreeze'),
        ' ', h('button', { class: 'danger', onclick: () => { if (confirm('Close this card for good?')) run(async () => { await api(`/api/cards/${c.card_id}`, { method: 'PATCH', body: { status: 'closed' } }); render(); }); } }, 'close')) },
    ], cards)));
}

// ------------------------------------------------------------------------------ loans
async function loansView() {
  const [products, loans, score] = await Promise.all([api('/api/loans/products'), api('/api/loans'), api('/api/loans/score')]);
  const prod = h('select', {}, products.map((p) => h('option', { value: p.product_id }, `${p.name} · ${(p.apr * 100).toFixed(1)}% APR · ${fmt(p.min_amount)}–${fmt(p.max_amount)} · ${p.min_term}–${p.max_term} mo · fee ${(p.origination_fee_pct * 100).toFixed(1)}%`)));
  const amt = h('input', { type: 'number', placeholder: 'amount', step: '0.01' }), term = h('input', { type: 'number', placeholder: 'months', style: 'width:90px' });
  const dep = acctSelect('dep', (a) => !a.org_name), rep = acctSelect('rep', (a) => !a.org_name);
  const detail = h('div', {});
  return h('div', {},
    h('div', { class: 'box' }, h('h2', {}, 'Credit score'), h('span', { class: 'num' }, score.score), h('span', { class: 'mut' }, ' (300–850, from account history and repayments)')),
    h('div', { class: 'box' }, h('h2', {}, 'Apply'), h('div', { class: 'row' }, prod), h('div', { class: 'row' }, amt, term),
      h('div', { class: 'row' }, 'Proceeds to', dep, 'Repay from', rep),
      h('div', { class: 'row' }, h('button', { class: 'pri', onclick: () => run(async () => {
        const r = await api('/api/loans', { body: { product_id: prod.value, amount: amt.value, term_months: Number(term.value), deposit_account: dep.value, repay_account: rep.value } });
        render(); return r;
      }, 'Application submitted.') }, 'Apply'))),
    h('div', { class: 'box' }, h('h2', {}, 'Your loans'), table([
      { t: 'Product', f: (l) => l.product }, { t: 'Principal', n: 1, f: (l) => fmt(l.principal) }, { t: 'Owed', n: 1, f: (l) => fmt(l.outstanding) },
      { t: 'Term', f: (l) => `${l.term_months} mo` }, { t: 'Status', f: (l) => l.status },
      { t: '', f: (l) => h('button', { onclick: () => run(async () => {
        const d = await api(`/api/loans/${l.loan_id}`);
        detail.replaceChildren(h('h2', {}, 'Schedule'), table([{ t: '#', f: (r) => r.n }, { t: 'Due', f: (r) => r.due }, { t: 'Principal', n: 1, f: (r) => fmt(r.principal) }, { t: 'Interest', n: 1, f: (r) => fmt(r.interest) }, { t: 'Paid', f: (r) => (r.paid ? 'yes' : '') }], d.schedule),
          d.payoff ? h('div', { class: 'row' }, `Pay off today: ${fmt(d.payoff.total)}`, h('button', { class: 'pri', onclick: () => run(async () => { await api(`/api/loans/${l.loan_id}/payoff`, { body: {} }); render(); }, 'Paid off.') }, 'Pay off')) : null);
      }) }, 'schedule') }], loans), detail));
}

// ------------------------------------------------------------------------------ business
let curOrg = null;
async function businessView() {
  const orgs = await api('/api/orgs');
  if (!orgs.find((o) => o.org_id === curOrg)) curOrg = orgs[0]?.org_id;
  const org = orgs.find((o) => o.org_id === curOrg);
  const name = h('input', { placeholder: 'business name' }), handle = h('input', { placeholder: 'handle (a-z 0-9 _)' });
  const out = h('div', { class: 'box' }, h('h2', {}, 'New business'), h('div', { class: 'row' }, name, handle,
    h('button', { class: 'pri', onclick: () => run(async () => { const r = await api('/api/orgs', { body: { name: name.value, handle: handle.value } }); curOrg = r.org_id; render(); }) }, 'Create')));
  if (!org) return h('div', {}, h('p', { class: 'mut' }, 'You are not part of a business yet.'), out);

  const can = (p) => ({ owner: 1, admin: 1 }[org.role] || (p === 'pay' && org.role === 'accountant'));
  const [members, approvals, invoices] = await Promise.all([api(`/api/orgs/${org.org_id}/members`), api(`/api/orgs/${org.org_id}/approvals`), api(`/api/orgs/${org.org_id}/invoices`)]);
  const keys = can('manage') ? await api('/api/keys') : [];
  const orgAccts = accts.filter((a) => a.owner_id === org.org_id);

  const mh = h('input', { placeholder: '@handle' }), mr = h('select', {}, ['accountant', 'viewer', 'admin'].map((r) => h('option', {}, r)));
  const thr = h('input', { type: 'number', placeholder: 'approval threshold', value: org.approval_threshold || '' });
  const ia = h('input', { type: 'number', placeholder: 'amount', step: '0.01' }), idn = h('input', { placeholder: 'description' }), ito = h('input', { placeholder: 'bill to (optional)' });
  const pay = h('textarea', { rows: 4, placeholder: '@handle 250\n@other 300 bonus', style: 'width:100%' }), plabel = h('input', { placeholder: 'batch label' });
  const kscopes = ['merchant:checkout', 'payments:write', 'account:read', 'invoices:write'];
  const kchecks = kscopes.map((s) => h('label', {}, h('input', { type: 'checkbox', value: s, checked: s.startsWith('merchant') || s === 'payments:write' }), ' ', s, ' '));
  const hook = h('input', { placeholder: 'https://your-site/webhook', style: 'width:260px' });
  const shown = h('div', {});

  return h('div', {},
    h('div', { class: 'box' }, h('div', { class: 'row' }, h('h2', { style: 'margin:0' }, 'Business'),
      h('select', { onchange: (e) => { curOrg = e.target.value; render(); } }, orgs.map((o) => h('option', { value: o.org_id, selected: o.org_id === curOrg }, `${o.name} (${o.role})`))),
      h('span', { class: 'mut' }, org.approval_threshold ? `payments ≥ ${fmt(org.approval_threshold)} need a second approver` : 'no approval rule'))),
    h('div', { class: 'box' }, h('h2', {}, 'Accounts'), table([{ t: 'Account', f: (a) => acctLabel(a) }, { t: 'Balance', n: 1, f: (a) => fmt(a.balance) }], orgAccts),
      can('manage') ? h('div', { class: 'row' }, h('button', { onclick: () => { const n = prompt('Sub-account name'); if (n) run(async () => { await api(`/api/orgs/${org.org_id}/accounts`, { body: { nickname: n } }); render(); }); } }, '+ sub-account'), thr,
        h('button', { onclick: () => run(async () => { await api(`/api/orgs/${org.org_id}`, { method: 'PATCH', body: { approval_threshold: thr.value || null } }); render(); }, 'Saved.') }, 'Set approval threshold')) : null,
      h('div', { class: 'mut' }, 'Send money from a business account on the Accounts tab: select it there.')),
    h('div', { class: 'box' }, h('h2', {}, 'Pending approvals'), table([
      { t: 'By', f: (a) => a.requested_by }, { t: 'What', f: (a) => a.kind === 'transfer' ? `send ${fmt(a.payload.amount)}` : `payroll batch` }, { t: 'Status', f: (a) => a.status },
      { t: '', f: (a) => a.status === 'pending' && can('approve') ? h('span', {}, h('button', { class: 'pri', onclick: () => run(async () => { await api(`/api/approvals/${a.action_id}/approve`, { body: {} }); render(); }) }, 'approve'), ' ', h('button', { onclick: () => run(async () => { await api(`/api/approvals/${a.action_id}/reject`, { body: {} }); render(); }) }, 'reject')) : '' },
    ], approvals)),
    h('div', { class: 'box' }, h('h2', {}, 'Team'), table([{ t: 'Handle', f: (m) => '@' + m.handle }, { t: 'Name', f: (m) => m.display_name }, { t: 'Role', f: (m) => m.role },
      { t: '', f: (m) => can('manage') && m.role !== 'owner' ? h('button', { class: 'danger', onclick: () => run(async () => { await api(`/api/orgs/${org.org_id}/members/${m.handle}`, { method: 'DELETE' }); render(); }) }, 'remove') : '' }], members),
      can('manage') ? h('div', { class: 'row' }, mh, mr, h('button', { onclick: () => run(async () => { await api(`/api/orgs/${org.org_id}/members`, { body: { handle: mh.value, role: mr.value } }); render(); }) }, 'Add / change')) : null),
    h('div', { class: 'box' }, h('h2', {}, 'Invoices'), table([{ t: '#', f: (i) => i.number }, { t: 'For', f: (i) => i.description || '' }, { t: 'Amount', n: 1, f: (i) => fmt(i.amount) }, { t: 'Status', f: (i) => i.status },
      { t: 'Link', f: (i) => h('a', { href: i.link, target: '_blank' }, 'open') }], invoices),
      can('pay') ? h('div', { class: 'row' }, ia, idn, ito, h('button', { onclick: () => run(async () => { await api(`/api/orgs/${org.org_id}/invoices`, { body: { amount: ia.value, description: idn.value, bill_to: ito.value || null } }); render(); }) }, 'Create invoice')) : null),
    can('pay') ? h('div', { class: 'box' }, h('h2', {}, 'Payroll'), h('div', { class: 'mut' }, 'One line per person: destination then amount, then an optional memo.'), pay,
      h('div', { class: 'row' }, plabel, h('button', { class: 'pri', onclick: () => run(async () => {
        const lines = pay.value.split('\n').map((l) => l.trim()).filter(Boolean).map((l) => { const [to, amount, ...m] = l.split(/\s+/); return { to, amount, memo: m.join(' ') || null }; });
        const b = await api(`/api/orgs/${org.org_id}/payroll`, { body: { from_account: orgAccts[0].account_id, label: plabel.value || 'Payroll', lines } });
        if (!confirm(`Pay ${lines.length} people, total ${fmt(b.total)}?`)) return;
        const r = await api(`/api/payroll/${b.batch_id}/submit`, { body: {} });
        say(r.status === 'pending_approval' ? 'Sent for approval.' : `Paid ${r.paid} people.`, true); render();
      }) }, 'Run payroll'))) : null,
    can('manage') ? h('div', { class: 'box' }, h('h2', {}, 'Developer'),
      h('div', { class: 'row' }, kchecks), h('div', { class: 'row' }, h('button', { onclick: () => run(async () => {
        const r = await api('/api/keys', { body: { org_id: org.org_id, scopes: kchecks.map((l) => l.firstChild).filter((c) => c.checked).map((c) => c.value), label: 'dashboard' } });
        shown.replaceChildren(h('pre', {}, `API key (shown once):\n${r.api_key}`)); }) }, 'Create API key')),
      shown, table([{ t: 'Key', f: (k) => k.prefix }, { t: 'Scopes', f: (k) => k.scopes.join(', ') }, { t: 'Status', f: (k) => k.status },
        { t: '', f: (k) => k.status === 'active' ? h('button', { class: 'danger', onclick: () => run(async () => { await api(`/api/keys/${k.key_id}`, { method: 'DELETE' }); render(); }) }, 'revoke') : '' }], keys.filter((k) => k.owner_id === org.org_id)),
      h('div', { class: 'row' }, hook, h('button', { onclick: () => run(async () => { const r = await api('/api/webhooks', { body: { org_id: org.org_id, url: hook.value } }); shown.replaceChildren(h('pre', {}, `Webhook signing secret (shown once):\n${r.secret}`)); }) }, 'Add webhook')),
      h('p', { class: 'mut' }, 'Merchant API: POST /merchant/v1/checkouts, /charges (+ /capture /void /refund). Webhooks are signed: x-bank-signature = HMAC-SHA256(secret, timestamp + "." + body).')) : null,
    out);
}

// ------------------------------------------------------------------------------ withdraw
async function withdrawView() {
  const rails = await api('/api/rails'), wds = await api('/api/withdrawals');
  const link = await api('/api/minecraft/link').catch(() => ({ linked: false }));
  const rail = h('select', {}, rails.map((r) => h('option', {}, r))), dest = h('input', { placeholder: 'destination' }), amt = h('input', { type: 'number', step: '0.01', placeholder: 'amount' });
  const acct = acctSelect('wacct', (a) => !a.org_name || ['owner', 'admin'].includes(a.role));
  const linkedRail = () => rail.value === 'dc_treasury';
  const note = h('div', { class: 'mut' });
  const sync = () => {
    dest.style.display = linkedRail() ? 'none' : '';
    note.textContent = !linkedRail() ? '' : link.linked
      ? `Pays your verified Minecraft account${link.username ? ' (' + link.username + ')' : ''}.` + (link.payout_ready ? '' : ` New links can be paid out in about ${link.payout_wait_hours}h.`)
      : 'Link your Minecraft account on the Security tab first. Withdrawals only go to a verified account.';
  };
  rail.addEventListener('change', sync); sync();
  return h('div', {},
    h('div', { class: 'box' }, h('h2', {}, 'Withdraw'), rails.length ? h('div', {}, h('div', { class: 'row' }, acct, rail, dest, amt,
      h('button', { class: 'pri', onclick: () => run(async () => { await api('/api/withdrawals', { body: { account_id: acct.value, rail: rail.value, destination: dest.value, amount: amt.value } }); render(); }, 'Withdrawal started.') }, 'Withdraw')), note)
      : h('p', { class: 'mut' }, 'No withdrawal methods are connected yet.')),
    h('div', { class: 'box' }, h('h2', {}, 'Recent withdrawals'), table([{ t: 'When', f: (w) => when(w.created) }, { t: 'Rail', f: (w) => w.rail }, { t: 'To', f: (w) => w.destination }, { t: 'Amount', n: 1, f: (w) => fmt(w.amount) }, { t: 'Status', f: (w) => w.status }], wds)));
}

// ------------------------------------------------------------------------------ security
async function securityView() {
  const link = await api('/api/minecraft/link').catch(() => ({ linked: false, enabled: false }));
  const mc = link.linked
    ? h('div', {}, h('p', { class: 'good' }, `Linked to ${link.username || link.uuid}.`),
        h('div', { class: 'row' }, h('button', { class: 'danger', onclick: () => run(async () => { await api('/api/minecraft/unlink', { body: {} }); render(); }) }, 'Unlink')),
        h('p', { class: 'mut' }, 'Unlinking is confirmed with a code sent to your Discord DMs.'))
    : !link.enabled && link.enabled !== undefined ? h('p', { class: 'mut' }, 'The in-game economy is not connected yet.')
    : link.pending ? h('div', {}, h('p', {}, `Pay exactly ${link.pending.amount} from your Minecraft account to ${link.pending.pay_to}.`),
        h('p', { class: 'mut' }, `Expires ${when(link.pending.expires)}. The payment is credited to your checking account. Refresh after paying.`),
        h('button', { onclick: () => render() }, 'Check again'))
    : h('div', {}, h('p', { class: 'mut' }, 'Prove which Minecraft account is yours by paying a small exact amount. It is credited to you. Withdrawals only go to this account.'),
        h('button', { class: 'pri', onclick: () => run(async () => { await api('/api/minecraft/link', { body: {} }); render(); }) }, 'Start linking'));
  return h('div', {}, h('div', { class: 'box' }, h('h2', {}, 'Two-factor authentication'),
    me.discord ? h('p', { class: 'good' }, `On. Sign-ins, payments and withdrawals of ${fmt(cfg.step_up_threshold)} or more to other people, and unlinking Minecraft are confirmed with a code the TSE bot sends to your Discord DMs. Keep DMs from server members open.`)
      : h('p', { class: 'err' }, `You signed in with the prototype login. Sign in with Discord to move ${fmt(cfg.step_up_threshold)} or more or to link Minecraft.`)),
    h('div', { class: 'box' }, h('h2', {}, 'Minecraft account'), mc));
}

// ------------------------------------------------------------------------------ admin
async function adminView() {
  const [s, loans, held, unm, custs, audit] = await Promise.all([api('/admin/summary'), api('/admin/loans'), api('/admin/withdrawals'), api('/admin/deposits/unmatched'), api('/admin/customers'), api('/admin/audit?limit=30')]);
  const dcs = await api('/admin/dc/status').catch(() => ({ enabled: false }));
  const dd = h('input', { placeholder: '@handle or number' }), da = h('input', { type: 'number', placeholder: 'amount' });
  const rc = h('input', { placeholder: 'rail client id (e.g. exchange)' }), rw = h('input', { placeholder: 'webhook url (https)' }), out = h('div', {});
  const row = (...c) => h('div', { class: 'row' }, ...c);
  return h('div', {},
    h('div', { class: 'box' }, h('h2', {}, 'Health'), table([{ t: 'Metric', f: (r) => r[0] }, { t: 'Value', n: 1, f: (r) => r[1], cls: (r) => (r[0] === 'ledger drift' && Number(r[1]) ? 'neg' : '') }],
      [['customer balances', fmt(s.customer_balances)], ['loans outstanding', fmt(s.loans_outstanding)], ['net deposited via rails', fmt(s.net_deposited)], ['pending loans', s.pending_loans], ['held withdrawals', s.held_withdrawals], ['unmatched deposits', s.unmatched_deposits], ['ledger drift', s.drift], ['DC Treasury', dcs.enabled ? (dcs.healthy ? `ok · balance ${dcs.deposit_account_balance} · ${dcs.links} linked · ${dcs.unmatched} unmatched` : 'UNHEALTHY') : 'not connected']])),
    h('div', { class: 'box' }, h('h2', {}, 'Loan applications'), table([{ t: 'Who', f: (l) => '@' + l.customer }, { t: 'Product', f: (l) => l.product }, { t: 'Amount', n: 1, f: (l) => fmt(l.principal) }, { t: 'Score', n: 1, f: (l) => l.score },
      { t: '', f: (l) => row(h('button', { class: 'pri', onclick: () => run(async () => { await api(`/admin/loans/${l.loan_id}/approve`, { body: {} }); render(); }) }, 'approve'), h('button', { onclick: () => run(async () => { await api(`/admin/loans/${l.loan_id}/reject`, { body: {} }); render(); }) }, 'reject')) }], loans)),
    h('div', { class: 'box' }, h('h2', {}, 'Held withdrawals (outcome unknown, check the rail first)'), table([{ t: 'Amount', n: 1, f: (w) => fmt(w.amount) }, { t: 'To', f: (w) => w.destination }, { t: 'Error', f: (w) => w.error || '' },
      { t: '', f: (w) => row(h('button', { onclick: () => run(async () => { await api(`/admin/withdrawals/${w.withdrawal_id}/resolve`, { body: { outcome: 'completed' } }); render(); }) }, 'it went through'), h('button', { class: 'danger', onclick: () => run(async () => { await api(`/admin/withdrawals/${w.withdrawal_id}/resolve`, { body: { outcome: 'refund' } }); render(); }) }, 'refund')) }], held)),
    h('div', { class: 'box' }, h('h2', {}, 'Unmatched deposits'), table([{ t: 'Rail', f: (d) => d.rail }, { t: 'Reference', f: (d) => d.reference || '' }, { t: 'Amount', n: 1, f: (d) => fmt(d.amount) },
      { t: '', f: (d) => h('button', { onclick: () => { const t = prompt('Credit to (@handle or account number)'); if (t) run(async () => { await api('/admin/deposits/resolve', { body: { rail: d.rail, external_id: d.external_id, destination: t } }); render(); }); } }, 'assign') }], unm)),
    h('div', { class: 'box' }, h('h2', {}, 'Customers'), table([{ t: 'Handle', f: (c) => '@' + c.handle }, { t: 'Role', f: (c) => c.role }, { t: 'Status', f: (c) => c.status }, { t: 'Discord', f: (c) => (c.discord_id ? 'yes' : '') },
      { t: '', f: (c) => h('button', { onclick: () => run(async () => { await api(`/admin/customers/${c.customer_id}/status`, { body: { status: c.status === 'active' ? 'frozen' : 'active' } }); render(); }) }, c.status === 'active' ? 'freeze' : 'unfreeze') }], custs)),
    h('div', { class: 'box' }, h('h2', {}, 'Tools'),
      row('Mock deposit (dev only):', dd, da, h('button', { onclick: () => run(async () => { const r = await api('/admin/dev/mock-deposit', { body: { destination: dd.value, amount: da.value } }); say(r.status, true); render(); }) }, 'Deposit')),
      row('New partner rail client:', rc, rw, h('button', { onclick: () => run(async () => { const r = await api('/admin/rail-clients', { body: { client_id: rc.value, label: rc.value, webhook_url: rw.value || null } }); out.replaceChildren(h('pre', {}, JSON.stringify(r, null, 2))); }) }, 'Create')), out),
    h('div', { class: 'box' }, h('h2', {}, 'Audit log'), table([{ t: 'When', f: (a) => when(a.ts) }, { t: 'Action', f: (a) => a.action }, { t: 'Target', f: (a) => a.target || '' }], audit)));
}

boot();
