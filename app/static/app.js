import { h, $, fmt, when, api, say, run, setMsgEl, table, twofaError } from './lib.js';
import { windows, belt, spark } from './console.js';
import { adminView } from './admin.js';
import { supportView } from './tickets.js';

const root = $('#root');
let me = null, cfg = {}, accts = [], sel = null, tab = 'accounts', msg;
// The TSE collateral consent page (consentView): null, 'new', or the consent just given.
let consentOpen = null;

const TABS = [['accounts', 'Accounts'], ['cards', 'Cards'], ['loans', 'Loans'], ['business', 'Business'],
  ['withdraw', 'Deposit / Withdraw'], ['exchange', 'Exchange'], ['support', 'Support'], ['security', 'Security']];
// Pages an admin switched off (Admin tab) are hidden from customers; admins still see them.
// The Exchange tab also waits for its feature flag (Admin > Settings > Exchange).
const pageOff = (k) => (cfg.disabled_pages || []).includes(k) || (k === 'exchange' && !cfg.exchange?.enabled);
const visibleTabs = () => [...TABS.filter(([k]) => me.role === 'admin' || !pageOff(k)), ...(me.role === 'admin' ? [['admin', 'Admin']] : [])];

async function boot() {
  cfg = await api('/auth/config');
  try { me = await api('/auth/me'); } catch { me = null; }
  render();
}

function shell(body) {
  msg = h('div', { class: 'err', role: 'status' }); setMsgEl(msg);
  const tabs = visibleTabs();
  body.classList.add('grid');
  root.replaceChildren(
    h('header', { class: 'top' },
      h('div', { class: 'bar' }, h('h1', {}, 'Bank'), h('span', { class: 'who' }, `··· welcome back, @${me.handle} ···`),
        me.discord ? h('span', { class: 'badge' }, '2FA ON') : null, bankTheme.button(),
        h('button', { onclick: async () => { await api('/auth/logout', { body: {} }); me = null; render(); } }, 'Sign out')),
      h('nav', {}, tabs.map(([k, l]) => h('button', { class: tab === k ? 'on' : '', onclick: () => { tab = k; render(); } }, l, pageOff(k) ? ' (off)' : '')))),
    h('main', { class: 'desk' }, msg, body,
      spark('right:4px;top:10px;width:22px;height:22px'), spark('left:4px;top:60%;width:16px;height:16px;animation-delay:1.3s', 'var(--ink)')),
    belt());
  windows(body);
}

async function render() {
  if (!me) return loginView();
  if (!me.advised) return advisementView();
  if (consentOpen) return consentView();
  accts = await api('/api/accounts');
  if (!accts.find((a) => a.account_id === sel)) sel = accts[0]?.account_id;
  if (!visibleTabs().some(([k]) => k === tab)) tab = 'accounts';
  const view = { accounts: accountsView, cards: cardsView, loans: loansView, business: businessView,
    withdraw: withdrawView, exchange: exchangeView, support: () => supportView({ render, me }), security: securityView, admin: () => adminView({ render, cfg, me, say }) }[tab] || accountsView;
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
  // The Discord callback lands on /accounts#2fa=<challenge> or /accounts#login_error=<code>.
  const frag = new URLSearchParams(location.hash.slice(1));
  if (location.hash) history.replaceState(null, '', location.pathname);
  if (frag.get('2fa')) return twoFactorView(frag.get('2fa'), Number(frag.get('expires_in')) || 300);
  const le = frag.get('login_error');
  const name = h('input', { placeholder: 'pick a name', maxlength: 40 });
  const err = h('div', { class: 'err' }, le ? (LOGIN_ERRORS[le] || (le.startsWith('account_') ? `This account is ${le.slice(8)}.` : le)) : '');
  gate(h('div', { class: 'box' },
    h('h2', {}, 'Sign in'),
    cfg.discord ? h('div', {}, h('p', {}, 'Sign in with your Discord account. The TSE bot will DM you a login code.'),
      h('div', { class: 'row' }, h('button', { class: 'pri', onclick: () => { location.href = '/auth/discord/login'; } }, 'Sign in with Discord'))) : null,
    cfg.dev_login ? h('div', { class: 'row' }, name, h('button', { onclick: async () => {
      try { await api('/auth/dev-login', { body: { name: name.value } }); me = await api('/auth/me'); render(); }
      catch (e) { err.textContent = e.message; } } }, 'Prototype login')) : null,
    !cfg.discord && !cfg.dev_login ? h('p', { class: 'mut' }, 'No login method is configured.') : null, err));
}

// Signed-out screens: one centered window under the logo, same chrome as the landing page.
function gate(box) {
  root.replaceChildren(h('div', { class: 'gate' }, h('h1', {}, 'Bank'), box,
    h('div', { class: 'foot' }, '··· Dollars are an in-game currency. Not a real bank. ···'), h('div', { class: 'themefoot' }, bankTheme.button())), belt());
}

// Second step of Discord login, as on the Exchange: 6-digit code from the bot's DM, auto-submit,
// countdown, resend with a 30 s cooldown.
function twoFactorView(challengeId, expiresIn) {
  let expiresAt = Date.now() + expiresIn * 1000, resendAt = Date.now() + 30_000, busy = false;
  const code = h('input', { class: 'code', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: 6, placeholder: '000000', 'aria-label': '6-digit login code' });
  const err = h('div', { class: 'err', role: 'status' });
  const left = h('span', { class: 'timer' });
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
  gate(h('div', { class: 'box' },
    h('h2', {}, 'Check your Discord DMs'),
    h('p', {}, 'The TSE bot sent you a 6-digit login code.'),
    h('div', { class: 'row' }, code),
    h('div', { class: 'row' }, h('button', { class: 'pri', onclick: submit }, 'Verify')),
    h('div', { class: 'row', style: 'justify-content:space-between' }, left, resend), err,
    h('p', { class: 'mut', style: 'margin:8px 0 0' }, 'No DM? ', h('a', { href: '/auth/discord/login' }, 'Start over'), '.')));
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
  // Closing: the remaining balance goes to another of your accounts or anyone else's; the
  // account is then marked closed and leaves this list (nothing is deleted).
  const closeBox = h('div', {});
  const openClose = () => {
    const others = accts.filter((x) => x.account_id !== a.account_id && x.status === 'active');
    const pick = h('select', {}, others.map((x) => h('option', { value: x.account_id }, `${acctLabel(x)} (${fmt(x.balance)})`)), h('option', { value: '' }, 'someone else…'));
    const ext = h('input', { placeholder: '@handle or account number', style: 'display:none' });
    pick.addEventListener('change', () => { ext.style.display = pick.value ? 'none' : ''; });
    if (!others.length) ext.style.display = '';
    const hasMoney = Number(a.balance) > 0;
    closeBox.replaceChildren(h('div', { class: 'row' },
      hasMoney ? h('span', {}, `Send the remaining ${fmt(a.balance)} to`) : h('span', { class: 'mut' }, 'This account is empty.'),
      hasMoney ? pick : null, hasMoney ? ext : null,
      h('button', { class: 'danger', onclick: () => {
        if (!confirm(`Close ${acctLabel(a)}? It will no longer appear here or accept payments.`)) return;
        run(async () => {
          const r = await api(`/api/accounts/${a.account_id}/close`, { body: { sweep_to: hasMoney ? (pick.value || ext.value.trim() || null) : null } });
          sel = null; await render();
          say(Number(r.swept) ? `Account closed. ${fmt(r.swept)} moved.` : 'Account closed.', true);
        });
      } }, 'Close account'),
      h('button', { onclick: () => closeBox.replaceChildren() }, 'Keep it')));
  };

  // Moving money between your own personal accounts: off unless an admin turns it on.
  const mine = accts.filter((x) => x.owner_kind === 'customer' && x.status === 'active');
  const moveBox = () => {
    const others = mine.filter((x) => x.account_id !== a.account_id);
    const dest = h('select', {}, others.map((x) => h('option', { value: x.account_id }, `${acctLabel(x)} (${fmt(x.balance)})`)));
    const mAmt = h('input', { type: 'number', min: '0', step: '0.01', placeholder: 'amount', style: 'width:120px' });
    const mMemo = h('input', { placeholder: 'memo (optional)', maxlength: 80 });
    return h('div', { class: 'box' }, h('h2', {}, `Move from ${acctLabel(a)}`, !cfg.own_transfers ? h('span', { class: 'aux' }, '(off for customers)') : null),
      h('div', { class: 'row' }, 'to', dest, mAmt, mMemo, h('button', { class: 'pri', onclick: () => run(async () => {
        await api('/api/transfers/own', { body: { from_account: a.account_id, to_account: dest.value, amount: mAmt.value, memo: mMemo.value || null }, headers: { 'Idempotency-Key': idem() } });
        await render(); say('Moved.', true);
      }) }, 'Move')));
  };
  const canMove = a && a.owner_kind === 'customer' && a.status === 'active' && mine.length > 1 && (cfg.own_transfers || me.role === 'admin');

  return h('div', {},
    h('div', { class: 'box' }, h('h2', {}, 'My accounts', h('span', { class: 'aux' }, 'total ' + fmt(accts.reduce((t, x) => t + Number(x.balance), 0)))),
      accts.map((x) => h('div', { class: 'acct' + (x.account_id === sel ? ' sel' : ''), onclick: () => { sel = x.account_id; render(); } },
        h('span', {}, acctLabel(x), ' ', x.role !== 'owner' ? h('span', { class: 'pill' }, x.role) : null, x.status !== 'active' ? h('span', { class: 'pill' }, x.status) : null,
          h('div', { class: 'mut' }, `no. ${x.number}` + (Number(x.apy) ? ` · ${(x.apy * 100).toFixed(2)}% APY` : ''))),
        h('span', { class: 'num' }, fmt(x.balance), Number(x.held) ? h('div', { class: 'mut' }, `${fmt(x.held)} held`) : null))),
      h('div', { class: 'row' }, h('button', { onclick: () => run(async () => { await api('/api/accounts', { body: { kind: 'savings' } }); render(); }) }, '+ savings'),
        h('button', { onclick: () => run(async () => { await api('/api/accounts', { body: { kind: 'checking' } }); render(); }) }, '+ checking'),
        a ? h('button', { onclick: () => { const n = prompt('Nickname', a.nickname || ''); if (n != null) run(async () => { await api(`/api/accounts/${a.account_id}`, { method: 'PATCH', body: { nickname: n } }); render(); }); } }, 'rename') : null,
        a && ['owner', 'admin'].includes(a.role) ? h('button', { onclick: openClose }, 'close account') : null), closeBox),
    a ? h('div', { class: 'box pri' }, h('h2', {}, `Send from ${acctLabel(a)}`),
      h('datalist', { id: 'payees' }, payees.map((p) => h('option', { value: p.number }, p.label))),
      h('div', { class: 'row' }, to, amt, memo, h('button', { class: 'pri', onclick: () => run(async () => {
        const r = await api('/api/transfers', { body: { from_account: a.account_id, to: to.value, amount: amt.value, memo: memo.value || null }, headers: { 'Idempotency-Key': idem() } });
        await render();
        if (r.status === 'pending_approval') say('Sent for approval.', true);
        else say(Number(r.fee) ? `Done. Transfer fee ${fmt(r.fee)}.` : 'Done.', true);
      }) }, 'Send')),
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
    canMove ? moveBox() : null,
    a ? h('div', { class: 'box' }, h('h2', {}, `History — ${acctLabel(a)}`), table([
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
  const prod = h('select', {}, products.map((p) => h('option', { value: p.product_id }, `${p.name} · ${(p.apr * 100).toFixed(1)}% APR · ${fmt(p.min_amount)}–${fmt(p.max_amount)} · ${p.min_term}–${p.max_term} mo · fee ${(p.origination_fee_pct * 100).toFixed(1)}%` + (p.collateral_kind === 'tse' ? ` · secured by TSE holdings, max LTV ${pct(p.max_ltv)}` : ''))));
  const amt = h('input', { type: 'number', placeholder: 'amount', step: '0.01' }), term = h('input', { type: 'number', placeholder: 'months', style: 'width:90px' });
  const dep = acctSelect('dep', (a) => !a.org_name), rep = acctSelect('rep', (a) => !a.org_name);
  const detail = h('div', {});
  // TSE-secured products: an affirmed collateral consent, with the Exchange's valuation as an LTV preview.
  const xs = products.some((p) => p.collateral_kind === 'tse') ? await api('/api/exchange').catch(() => null) : null;
  const usable = (xs?.consents || []).filter((c) => c.status === 'exchange_affirmed' && !c.loan_id);
  const consent = h('select', {}, usable.map((c) => h('option', { value: c.consent_id }, `consent up to ${fmt(c.max_obligation)} · given ${when(c.assented)}`)));
  const waiting = (xs?.consents || []).filter((c) => c.status === 'bank_assented');
  const preview = h('div', { class: 'mut' });
  const product = () => products.find((p) => p.product_id === prod.value);
  let val = null;
  const showLtv = () => {
    if (!val) return;
    const e = Number(val.eligible_collateral), a = Number(amt.value || 0), max = Number(product()?.max_ltv || 0);
    const ltv = e > 0 ? a / e : Infinity;
    preview.className = ltv > max ? 'err' : 'mut';
    preview.textContent = `Eligible collateral on the Exchange: ${fmt(e)}.` + (a ? ` Loan-to-value ${(ltv * 100).toFixed(1)}% (at most ${pct(max)}).` : ` You can borrow up to ${fmt(e * max)}.`);
  };
  const loadVal = () => {
    val = null; preview.className = 'mut'; preview.textContent = consent.value ? 'Checking your holdings on the Exchange…' : '';
    if (consent.value) api(`/api/exchange/consent/${consent.value}/valuation`).then((v) => { val = v; showLtv(); }, (e) => { preview.className = 'err'; preview.textContent = e.message; });
  };
  const secured = h('div', {});
  const syncSecured = () => {
    const tse = product()?.collateral_kind === 'tse';
    secured.replaceChildren(...(!tse ? [] : [
      !xs?.link || xs.link.status !== 'active' ? h('p', { class: 'err' }, 'Link your Exchange account on the Exchange tab first.') : null,
      h('div', { class: 'row' }, 'Collateral consent', usable.length ? consent : h('span', { class: 'mut' }, 'none affirmed yet'),
        h('button', { onclick: () => { consentOpen = 'new'; render(); } }, 'Give a new consent')),
      waiting.length ? h('p', { class: 'mut' }, `${waiting.length} consent(s) waiting for you to affirm them on the Exchange: `, ...waiting.map((c) => h('a', { href: c.affirm_url, target: '_blank', rel: 'noopener' }, 'affirm '))) : null,
      preview,
      h('p', { class: 'mut' }, 'Secured loans are reviewed by staff; nothing is frozen on the Exchange. If your Exchange account gets a margin call you do not cure, the Exchange may sell your holdings and send the cash here to repay the loan.')].filter(Boolean)));
    if (tse && usable.length) loadVal();
  };
  prod.addEventListener('change', syncSecured); consent.addEventListener('change', loadVal); amt.addEventListener('input', showLtv);
  syncSecured();
  const calls = loans.filter((l) => l.margin && (l.margin.margin_call || l.margin.call));
  return h('div', {},
    calls.map((l) => h('div', { class: 'box' }, h('p', { class: 'err' }, `Margin call on the Exchange account that secures your ${l.product} loan. Add cash or holdings on the Exchange, or repay the loan, before the deadline there; otherwise the Exchange may sell your holdings to repay it.`))),
    h('div', { class: 'box' }, h('h2', {}, 'Credit score'), h('span', { class: 'num' }, score.score), h('span', { class: 'mut' }, ' (300–850, from account history and repayments)')),
    h('div', { class: 'box' }, h('h2', {}, 'Apply'), h('div', { class: 'row' }, prod), h('div', { class: 'row' }, amt, term),
      h('div', { class: 'row' }, 'Proceeds to', dep, 'Repay from', rep), secured,
      h('div', { class: 'row' }, h('button', { class: 'pri', onclick: () => run(async () => {
        const tse = product()?.collateral_kind === 'tse';
        const r = await api('/api/loans', { body: { product_id: prod.value, amount: amt.value, term_months: Number(term.value), deposit_account: dep.value, repay_account: rep.value, ...(tse ? { consent_id: consent.value || null } : {}) } });
        render(); return r;
      }, 'Application submitted.') }, 'Apply'))),
    h('div', { class: 'box' }, h('h2', {}, 'Your loans'), table([
      { t: 'Product', f: (l) => l.product }, { t: 'Principal', n: 1, f: (l) => fmt(l.principal) }, { t: 'Owed', n: 1, f: (l) => fmt(l.outstanding) },
      { t: 'Term', f: (l) => `${l.term_months} mo` }, { t: 'Status', f: (l) => l.status },
      { t: 'Collateral', f: (l) => l.collateral_kind !== 'tse' ? '' : [`TSE${l.ltv_at_origination ? ` · LTV ${pct(l.ltv_at_origination)} at start` : ''}`,
        l.margin?.margin_ratio != null ? ` · margin ratio ${pct(l.margin.margin_ratio)}` : '', l.margin?.margin_call ? ' · MARGIN CALL' : ''].join(''), cls: (l) => (l.margin?.margin_call ? 'neg' : '') },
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
  const alias = h('input', { placeholder: 'company alias, e.g. TSEInvestmentBank', maxlength: 64, required: true });
  const out = h('div', { class: 'box' }, h('h2', {}, 'New business'), h('div', { class: 'row' }, name, handle, alias,
    h('button', { class: 'pri', onclick: () => run(async () => {
      if (alias.value.trim().length < 2) throw new Error("Enter the company's in-game alias.");
      const r = await api('/api/orgs', { body: { name: name.value, handle: handle.value, business_name: alias.value } }); curOrg = r.org_id; render();
    }) }, 'Create')),
    h('p', { class: 'mut' }, "The company alias is your company's name in the game economy. It is required and must be unique."));
  if (!org) return h('div', {}, h('p', { class: 'mut' }, 'You are not part of a business yet.'), out);
  const picker = h('select', { onchange: (e) => { curOrg = e.target.value; render(); } }, orgs.map((o) => h('option', { value: o.org_id, selected: o.org_id === curOrg }, `${o.name}${o.business_name ? ' · ' + o.business_name : ''} (${o.role})`)));
  const firm = (await api('/api/minecraft/link').catch(() => ({}))).pay_to || "the bank's firm";
  const can = (p) => ({ owner: 1, admin: 1 }[org.role] || (p === 'pay' && org.role === 'accountant'));
  const bname = h('input', { placeholder: 'e.g. TSEInvestmentBank', maxlength: 64, value: org.business_name || '' });
  const saveAlias = h('button', { class: org.business_name ? '' : 'pri', onclick: () => run(async () => {
    await api(`/api/orgs/${org.org_id}/business-name`, { method: 'PUT', body: { business_name: bname.value } });
    await render(); say('Company alias saved.', true);
  }) }, 'Save company alias');
  // A business without its company alias can do nothing that moves money: ask for it first.
  if (!org.business_name) return h('div', {},
    h('div', { class: 'box' }, h('div', { class: 'row' }, h('h2', { style: 'margin:0' }, 'Business'), picker),
      h('h3', {}, 'Add your company alias to use this business'),
      can('manage') ? h('div', {}, h('div', { class: 'row' }, 'Company alias', bname, saveAlias),
        h('p', { class: 'mut' }, `The name ${org.name} uses in the game economy, exactly as it appears in-game. Payments, invoices, payroll and withdrawals stay blocked until it is set.`))
        : h('p', { class: 'mut' }, "Ask an owner or admin of this business to set the company's alias. Until then, money cannot leave its accounts.")),
    out);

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
      picker,
      h('span', { class: 'mut' }, org.approval_threshold ? `payments ≥ ${fmt(org.approval_threshold)} need a second approver` : 'no approval rule')),
      // The company's in-game alias, as on the Exchange: routes its payments in and its withdrawals out.
      can('manage') ? h('div', { class: 'row' }, 'Company alias', bname, saveAlias) : h('p', {}, `Company alias: ${org.business_name}`),
      h('p', { class: 'mut' }, `In-game payments from ${org.business_name} to ${firm} ("Business payment: ${org.business_name} -> ${firm}") land in this business's first account. DC withdrawals from its accounts pay the firm ${org.business_name}.`)),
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
  const methods = await api('/api/rails'), wds = await api('/api/withdrawals');
  const link = await api('/api/minecraft/link').catch(() => ({ linked: false }));
  const rail = h('select', {}, methods.map((m) => h('option', { value: m.key }, m.label || m.key))), dest = h('input', { placeholder: 'destination' }), amt = h('input', { type: 'number', step: '0.01', placeholder: 'amount' });
  const acct = acctSelect('wacct', (a) => !a.org_name || ['owner', 'admin'].includes(a.role));
  const method = () => methods.find((m) => m.key === rail.value);
  const terms = h('div', { class: 'mut' }), note = h('div', { class: 'mut' });
  const sync = () => {
    const m = method();
    if (!m) return;
    const biz = accts.find((a) => a.account_id === acct.value && a.owner_kind === 'org');
    dest.style.display = m.linked_minecraft ? 'none' : '';
    terms.textContent = [m.note, m.min_amount && `min ${fmt(m.min_amount)}`, m.max_amount && `max ${fmt(m.max_amount)}`, `fee ${feeText(m.fee_flat, m.fee_pct)}`].filter(Boolean).join(' · ');
    // Business money goes back to the company's in-game firm, never to a member.
    note.textContent = !m.linked_minecraft ? '' : biz
      ? (biz.business_name ? `Pays your company's in-game firm (${biz.business_name}).` : "Set the company's alias on the Business tab first.")
      : link.linked
        ? `Pays your verified Minecraft account${link.username ? ' (' + link.username + ')' : ''}.` + (link.notes ? ' The memo is a coded note of your balances (read it on the Security tab). If it does not fit one memo, it comes as extra 0.01 payouts that you pay.' : '')
        : 'Link your Minecraft account on the Security tab first. Withdrawals only go to a verified account.';
  };
  rail.addEventListener('change', sync); acct.addEventListener('change', sync); sync();
  return h('div', {}, depositBox(link),
    h('div', { class: 'box' }, h('h2', {}, 'Withdraw'), methods.length ? h('div', {}, h('div', { class: 'row' }, acct, rail, dest, amt,
      h('button', { class: 'pri', onclick: () => run(async () => {
        const r = await api('/api/withdrawals', { body: { account_id: acct.value, rail: rail.value, destination: dest.value, amount: amt.value } });
        await render(); say(Number(r.fee) ? `Withdrawal started. Fee ${fmt(r.fee)}.` : 'Withdrawal started.', true);
      }) }, 'Withdraw')), terms, note)
      : h('p', { class: 'mut' }, 'No withdrawal methods are available right now.')),
    h('div', { class: 'box' }, h('h2', {}, 'Recent withdrawals'), table([{ t: 'When', f: (w) => when(w.created) }, { t: 'Method', f: (w) => methods.find((m) => m.key === w.rail)?.label || w.rail }, { t: 'To', f: (w) => w.destination },
      { t: 'Amount', n: 1, f: (w) => fmt(w.amount) }, { t: 'Fee', n: 1, f: (w) => (Number(w.fee) ? fmt(w.fee) : '') }, { t: 'Status', f: (w) => w.status }], wds)));
}
// "1.00 + 0.5%", or "none".
const pct = (x) => `${+(Number(x) * 100).toFixed(4)}%`;
const feeText = (flat, rate) => [Number(flat) && fmt(flat), Number(rate) && pct(rate)].filter(Boolean).join(' + ') || 'none';

// ------------------------------------------------------------------------------ exchange
// Moving money between BANK. and the Exchange (TSE). Linking, unlinking and every pull are
// confirmed with a code DM'd on Discord (lib.js api() asks for it).
const MOVE_STATUS = { sent: 'sent', requested: 'requested', pending: 'pending Exchange approval', settled: 'arrived', failed: 'failed' };
const CONSENT_STATUS = { bank_assented: 'waiting for you on the Exchange', exchange_affirmed: 'affirmed', bound: 'securing a loan', released: 'released', revoked: 'revoked', expired: 'expired' };

async function exchangeView() {
  const st = await api('/api/exchange');
  const f = st.flags, link = st.link, live = link && link.status === 'active';
  if (!f.enabled) return h('div', {}, h('div', { class: 'box' }, h('h2', {}, 'Exchange'), h('p', { class: 'mut' }, 'Moving money to and from The Stock Exchange is not switched on yet.')));
  const idem = () => crypto.randomUUID();
  let linkBody;
  if (!st.discord) linkBody = h('p', { class: 'err' }, 'Sign in with Discord to link your Exchange account. The link is matched on your Discord account.');
  else if (!link) {
    const pick = acctSelect('xacct', (a) => a.owner_kind === 'customer' && ['checking', 'savings'].includes(a.kind) && a.status === 'active');
    linkBody = h('div', {},
      h('p', {}, 'Link the Exchange account that uses your Discord account. Pick the BANK. account it sends to and receives from; we DM you a code to confirm.'),
      h('div', { class: 'row' }, pick, h('button', { class: 'pri', onclick: () => run(async () => {
        const r = await api('/api/exchange/link', { body: { account_id: pick.value } });
        await render(); say(r.status === 'active' ? 'Linked.' : 'Link requested. It completes as soon as the Exchange confirms.', true);
      }) }, 'Link')),
      h('p', { class: 'mut' }, 'You can also start the link on the Exchange, from the BANK. tile in its Treasury.'));
  } else linkBody = h('div', {},
    h('p', { class: live ? 'good' : 'err' }, live ? `Linked to BANK. account no. ${link.account_number} since ${when(link.since)}.`
      : link.status === 'pending' ? 'Waiting for the Exchange to confirm the link.' : `Suspended${link.reason ? ` (${link.reason.replace('_', ' ')})` : ''}. Unlink and link again.`),
    h('div', { class: 'row' }, h('button', { class: 'danger', onclick: () => run(async () => { await api('/api/exchange/unlink', { body: {} }); render(); }, 'Unlinked.') }, 'Unlink')),
    h('p', { class: 'mut' }, 'Unlinking is confirmed with a code. It is not possible while a loan secured by your TSE holdings is open.'));

  const sAmt = h('input', { type: 'number', min: '0', step: '0.01', placeholder: 'amount', style: 'width:140px' });
  const pAmt = h('input', { type: 'number', min: '0', step: '0.01', placeholder: 'amount', style: 'width:140px' });
  const send = live && f.deposits ? h('div', { class: 'box pri' }, h('h2', {}, 'Send to the Exchange'),
    h('div', { class: 'row' }, sAmt, h('button', { class: 'pri', onclick: () => run(async () => {
      const r = await api('/api/exchange/send', { body: { amount: sAmt.value }, headers: { 'Idempotency-Key': idem() } });
      await render(); say(Number(r.fee) ? `Sent. Transfer fee ${fmt(r.fee)}.` : 'Sent.', true);
    }) }, 'Send')),
    h('p', { class: 'mut' }, `From no. ${link.account_number}, with the memo ${link.deposit_memo}. It shows on the Exchange once its deposit hold ends. The usual transfer fee applies, and a code for ${fmt(cfg.step_up_threshold)} or more.`)) : null;
  const pull = live && f.pulls ? h('div', { class: 'box' }, h('h2', {}, 'Withdraw from the Exchange'),
    h('div', { class: 'row' }, pAmt, h('button', { onclick: () => run(async () => {
      const r = await api('/api/exchange/pull', { body: { amount: pAmt.value } });
      await render(); say(r.status === 'pending' || r.status === 'requested' ? 'Requested. It is pending Exchange approval.' : 'Done.', true);
    }) }, 'Request withdrawal')),
    h('p', { class: 'mut' }, `Asks the Exchange to pay ${pAmt.value ? fmt(pAmt.value) : 'the amount'} into no. ${link.account_number}. Every request is confirmed with a code, the Exchange DMs you, and its staff approve it (pending Exchange approval) before the money arrives here.`)) : null;
  const moves = h('div', { class: 'box' }, h('h2', {}, 'Recent moves'), table([
    { t: 'When', f: (m) => when(m.created) }, { t: 'Direction', f: (m) => (m.direction === 'send' ? 'to the Exchange' : 'from the Exchange') },
    { t: 'Amount', n: 1, f: (m) => fmt(m.amount) }, { t: 'Fee', n: 1, f: (m) => (Number(m.fee) ? fmt(m.fee) : '') },
    { t: 'Status', f: (m) => (MOVE_STATUS[m.status] || m.status) + (m.settled_amount && m.settled_amount !== m.amount ? ` (${fmt(m.settled_amount)} arrived)` : '') + (m.error ? ` · ${m.error}` : '') }], st.moves));
  const consents = f.secured_loans && live ? h('div', { class: 'box' }, h('h2', {}, 'TSE collateral consents'),
    h('p', { class: 'mut' }, 'A consent lets BANK. lend against your TSE holdings. You give it here, then affirm it on the Exchange.'),
    table([{ t: 'Given', f: (c) => when(c.assented) }, { t: 'Cap', n: 1, f: (c) => fmt(c.max_obligation) }, { t: 'Status', f: (c) => CONSENT_STATUS[c.status] || c.status },
      { t: '', f: (c) => h('span', {},
        c.status === 'bank_assented' ? h('a', { href: c.affirm_url, target: '_blank', rel: 'noopener' }, 'Affirm on the Exchange') : null, ' ',
        ['bank_assented', 'exchange_affirmed'].includes(c.status) ? h('button', { class: 'danger', onclick: () => run(async () => { await api('/api/exchange/consent/revoke', { body: { consent_id: c.consent_id } }); render(); }, 'Consent revoked.') }, 'revoke') : null) }], st.consents),
    h('div', { class: 'row' }, h('button', { onclick: () => { consentOpen = 'new'; render(); } }, 'Give a new consent'))) : null;
  return h('div', {}, h('div', { class: 'box' }, h('h2', {}, 'Exchange account'), linkBody), send, pull, consents, moves);
}

// The consent behind a TSE-secured loan, modelled on the advisement: the full text, two boxes, a
// code, then the second step on the Exchange's own page, with this page following its status.
async function consentView() {
  let t;
  try { t = await api('/api/exchange/consent-text'); } catch (e) { consentOpen = null; await render(); return say(e.message); }
  const back = () => { consentOpen = null; tab = 'loans'; render(); };
  const err = h('div', { class: 'err', role: 'status' });
  const frame = (...kids) => root.replaceChildren(h('div', { class: 'gate wide advis' }, h('h1', {}, 'Bank'),
    h('div', { class: 'box' }, ...kids, err), h('div', { class: 'foot' }, '··· Dollars are an in-game currency. Not a real bank. ···')), belt());
  if (consentOpen !== 'new') {
    const c = consentOpen;
    const status = h('p', {});
    const show = (x) => {
      status.className = x.status === 'exchange_affirmed' ? 'good' : x.status === 'bank_assented' ? 'mut' : 'err';
      status.textContent = x.status === 'exchange_affirmed' ? 'Affirmed on the Exchange. You can now apply for a secured loan on the Loans tab.'
        : x.status === 'bank_assented' ? 'Waiting for you to affirm it on the Exchange…' : `This consent is ${CONSENT_STATUS[x.status] || x.status}.`;
    };
    show(c);
    const timer = setInterval(async () => {
      if (!status.isConnected) return clearInterval(timer);
      try { const x = await api(`/api/exchange/consent/${c.consent_id}`); show(x); if (x.status !== 'bank_assented') clearInterval(timer); } catch (e) { err.textContent = e.message; }
    }, 5000);
    return frame(h('h2', {}, 'Step 2: affirm on the Exchange'),
      h('p', {}, `Your consent (cap ${fmt(c.max_obligation)}) is recorded here. It only takes effect once you affirm it on the Exchange, with a code from the Exchange.`),
      h('div', { class: 'row' }, h('button', { class: 'pri', onclick: () => window.open(c.affirm_url, '_blank', 'noopener') }, 'Affirm on the Exchange')),
      status, h('p', { class: 'mut' }, `It expires unused on ${when(c.expires)}.`),
      h('div', { class: 'row' }, h('button', { onclick: back }, 'Back to loans')));
  }
  const cap = h('input', { type: 'number', min: '1', step: '0.01', placeholder: 'most you may owe', style: 'width:160px' });
  const data = h('input', { type: 'checkbox' }), liq = h('input', { type: 'checkbox' });
  const go = h('button', { class: 'pri', disabled: true, onclick: async () => {
    err.textContent = '';
    try { consentOpen = await api('/api/exchange/consent', { body: { max_obligation: cap.value, data_access: data.checked, liquidation: liq.checked, text_sha256: t.sha256 } }); render(); }
    catch (e) { err.textContent = twofaError(e.message); }
  } }, 'Give consent');
  const sync = () => { go.disabled = !(data.checked && liq.checked && Number(cap.value) > 0); };
  [data, liq].forEach((x) => x.addEventListener('change', sync)); cap.addEventListener('input', sync);
  return frame(h('h2', {}, 'Consent: your TSE holdings and a BANK. loan'),
    h('pre', { class: 'consent', style: 'white-space:pre-wrap' }, t.text),
    h('p', { class: 'mut' }, `Version ${t.version} · sha256 ${t.sha256.slice(0, 16)}…`),
    h('div', { class: 'row' }, 'Cap: the most I may owe BANK. under this consent', cap),
    h('label', { class: 'ack' }, data, ' I allow the Exchange to show BANK. my holdings, prices, haircuts and margin state (section 1).'),
    h('label', { class: 'ack' }, liq, ' I accept that the Exchange\'s margin engine may sell my holdings on an uncured margin call and send ALL remaining cash in my Exchange account to BANK. (section 2).'),
    h('div', { class: 'row' }, go, h('button', { onclick: back }, 'Cancel')),
    h('p', { class: 'mut' }, 'We DM you a code to confirm. Then you affirm it on the Exchange.'));
}

// ------------------------------------------------------------------------------ advisement
// Shown once, after the first sign-in, before the console. Everything a new customer should know
// before holding money here, including the weekly 0.01 balance-note payouts and who can read them.
const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
const noteWhen = () => { const n = cfg.notes || {}; return `${DAYS[n.weekday] || 'Monday'} at ${String(n.hour || 0).padStart(2, '0')}:00 UTC`; };
const h3 = (t) => h('h3', {}, t);

function advisementView() {
  const ack = h('input', { type: 'checkbox', id: 'ack' });
  const err = h('div', { class: 'err', role: 'status' });
  const go = h('button', { class: 'pri', disabled: true, onclick: async () => {
    try { me = await api('/auth/me/advised', { body: {} }); render(); } catch (e) { err.textContent = e.message; }
  } }, 'Continue to my accounts');
  ack.addEventListener('change', () => { go.disabled = !ack.checked; });
  const n = cfg.notes || {};
  root.replaceChildren(h('div', { class: 'gate wide advis' }, h('h1', {}, 'Bank'),
    h('div', { class: 'box' }, h('h2', {}, `Advisement · please read, @${me.handle}`),
      h('p', {}, 'Before you hold money here, this is what the bank is, what it does with your money, and what it tells other people about it. You only see this page once. It stays available on the Security tab.'),

      h3('1. What this is'),
      h('p', {}, 'Dollars are an in-game currency of the server economy. This is not a real bank, nothing here is insured, and no real-world money is involved. Balances are a ledger the bank operators keep; the in-game economy (DC) is a separate system that the bank sends to and receives from.'),

      h3('2. Signing in and confirming things'),
      h('p', {}, `You sign in with Discord and a 6-digit code the TSE bot DMs you. The same code confirms payments and withdrawals of ${fmt(cfg.step_up_threshold)} or more to other people, and unlinking your Minecraft account. Keep DMs from server members open, and never share a code: staff will never ask for one.`),

      h3('3. Your Minecraft account'),
      h('p', {}, 'Deposits and withdrawals go through your linked Minecraft account only. You link it by paying a small exact amount in-game, which is credited to you. Payments from any other account are not credited automatically. Withdrawals never go anywhere but the linked account.'),

      h3('4. Weekly balance notes: the 0.01 payments'),
      h('p', {}, h('b', {}, 'Once a week, if your own accounts hold more than 0, the bank pays your Minecraft account 0.01, taken from your checking.'), ' The memo of that payment is an encrypted snapshot of every account you can use and its balance at that moment. Every withdrawal you make carries the same kind of note in its memo.'),
      h('p', {}, h('b', {}, 'Why: '), 'the bank can be dissolved, seized or closed, its server can be lost, or its database can be wrong. The in-game economy keeps its own transaction history, independent of the bank. Because each note sits in that history, the Government can reconstruct exactly what every customer held, as of the last note, without needing the bank, its staff or its database. It is your proof of balance, held somewhere the bank cannot edit.'),
      h('p', {}, h('b', {}, 'What is visible and what is not: '), 'in-game, anyone who sees the payment sees that the bank paid you 0.01, when, and a memo of random-looking letters. The balances inside are encrypted and authenticated with a key only the bank holds; the key is escrowed for release to the Government on dissolution, seizure or closure. Nobody else can read or alter a note.'),
      h('p', {}, h('b', {}, 'What it costs: '), '0.01 per note. If a note does not fit one memo (you hold many accounts), it is split and each extra part is another 0.01 payment, also from your checking. The 0.01 lands in your Minecraft balance, so it is moved, not lost. ',
        n.on ? `Notes are ${n.enabled ? `on, every ${noteWhen()}` : 'set up on this server but the weekly schedule is currently off'}.` : 'Notes are not switched on on this server yet; this page tells you what happens when they are.'),
      h('p', {}, h('b', {}, 'Reading your own: '), 'paste the memo of any bank payout on the Security tab and the bank decodes it for you. Notes addressed to anyone else will not open.'),
      h('p', {}, 'The full technical description, including the format, is on the Security tab under "Balance notes: full disclosure".'),

      h3('5. Privacy'),
      h('p', {}, 'Other users can pay you by @handle and see your handle in their history. You can hide it on the Security tab, in which case people can only pay you by account number. Staff can see all accounts, balances and transactions, and every staff action is logged.'),

      h3('6. Terms and limits'),
      h('p', {}, 'Account fees, interest and deposit limits are set by the bank and shown on each account. Loans and cards, where offered, have their own terms shown before you take them. The bank may freeze or close an account for abuse, and a Discord blacklist signs you out everywhere.'),

      h('label', { class: 'ack' }, ack, ' I have read this. I understand that a weekly 0.01 payment carrying my encrypted balances is sent to my Minecraft account and can be read by the bank, and by the Government if the bank is dissolved, seized or closed.'),
      h('div', { class: 'row' }, go), err),
    h('div', { class: 'foot' }, '··· Dollars are an in-game currency. Not a real bank. ···'), h('div', { class: 'themefoot' }, bankTheme.button())), belt());
}

// Security tab: the long-form explanation of the balance notes, for anyone who wants the detail.
function noteDisclosureBox(link) {
  const n = cfg.notes || {};
  const status = !n.on ? 'Not active on this server: no key is configured, so no notes are sent and no 0.01 payments happen.'
    : !n.enabled ? 'Key configured. The weekly schedule is currently off; withdrawal memos still carry notes.'
    : `Active. Weekly notes go out every ${noteWhen()}.`;
  const dt = (k, v) => [h('dt', {}, k), h('dd', {}, v)];
  return h('div', { class: 'box disclosure' }, h('h2', {}, 'Balance notes: full disclosure'),
    h('p', { class: n.on && n.enabled ? 'good' : 'mut' }, status),
    h('p', {}, 'The bank writes an encrypted record of your balances into the in-game economy on a schedule, so that if the bank is dissolved, seized or closed, the Government has an accurate, independent record of what you held. This is what is sent, when, what it costs, who can read it and how.'),

    h3('What is sent'),
    h('dl', {},
      ...dt('The payment', 'A payout of exactly 0.01 from your checking account to your linked Minecraft account, sent by the bank’s treasury firm. Every withdrawal you make also carries a note; the weekly 0.01 is only so that a note exists even in weeks you do not withdraw.'),
      ...dt('The memo', 'An encrypted snapshot of every account you can use, own and business: account number, kind (checking, savings, business), and the balance to four decimal places, plus the time of the snapshot and the first part of your Minecraft UUID so the note can be matched to you.'),
      ...dt('When', `Once per ISO week, every ${noteWhen()}, only if your own accounts together hold more than 0. If the bank’s worker was down at that moment, the note goes out later the same week. A second run in the same week replays the same payment rather than sending another.`),
      ...dt('Split notes', 'A memo holds a fixed number of characters. With many accounts the note is split into parts; each extra part is its own 0.01 payment with its own memo, also paid from your checking. Any part that fails is reversed on its own.'),
      ...dt('Cost', 'Each 0.01 is moved from your checking to your Minecraft balance. It is not a fee kept by the bank. If your checking cannot cover it, that week’s note is skipped for you and nothing is sent.')),

    h3('How it is protected'),
    h('dl', {},
      ...dt('Encryption', 'The snapshot is encrypted with a key held only by the bank (HMAC-SHA256 keystream, encrypt-then-MAC with an 8-byte authentication tag). Each note has a fresh random nonce, so two notes with the same balances look nothing alike.'),
      ...dt('Tampering', 'A note that is altered by even one character fails authentication and will not decode. The in-game history cannot be edited by the bank after the fact, so the two records check each other.'),
      ...dt('What anyone can see in-game', 'That the bank paid you 0.01, the time, and a memo of letters and digits. Not your balances, not your account numbers.'),
      ...dt('Who can decode', 'The bank, using its key, which is how the "Bank notes" box on this tab reads your own notes back to you. Notes addressed to another player will not open for you. The decoder is a single standard-library Python file the bank publishes with the key id, so anyone holding the key can read notes without the bank’s software.')),

    h3('On dissolution, seizure or closure'),
    h('p', {}, 'The note key is escrowed for the Government. If the bank is dissolved, seized or closed, or its operators become unreachable, the Government receives the key and runs the decoder over the in-game payout history. That yields, for every customer, the latest known balance of every account and the moment it was recorded, with no need for the bank’s database, backups or staff. Keep your Minecraft account: the notes are addressed to it, and it is how the record is matched to you.'),
    h('p', {}, 'Between notes, your balance can change; the record is accurate as of the last note. The bank also reads its own notes back from the in-game history every day and compares them with its ledger. Any disagreement is logged and shown to staff, so a damaged or restored database is found before it matters.'),

    h3('What you can do'),
    h('ul', {},
      h('li', {}, 'Read any note you received: paste its memo (all parts, one per line) in "Bank notes" on this tab.'),
      h('li', {}, 'Keep your Minecraft account linked. Unlinking stops the notes, and withdrawals, until you link again.'),
      h('li', {}, 'You cannot opt out of the weekly note while you hold a balance; it is a condition of holding money here. An empty bank account gets no note and pays nothing.'),
      h('li', {}, 'Questions or a note that will not decode: contact staff with the payment’s time and memo.')),
    !link.linked ? h('p', { class: 'mut' }, 'You have no Minecraft account linked, so no notes are sent to you yet.') : null,
    h('p', { class: 'mut' }, 'The onboarding advisement you accepted when you first signed in covers this in short. ',
      h('a', { href: '#', onclick: (e) => { e.preventDefault(); me = { ...me, advised: false }; render(); } }, 'Read the advisement again'), '.'));
}

// ------------------------------------------------------------------------------ security
// In-game deposits (DC Treasury): the sender's linked Minecraft account decides whose checking is credited.
function depositBox(link) {
  const checking = accts.find((a) => a.kind === 'checking' && !a.org_name && a.status === 'active');
  let body;
  if (!link.linked && link.enabled === false) body = h('p', { class: 'mut' }, 'In-game deposits are not connected yet.');
  else if (!link.linked) body = h('div', {},
    h('p', {}, 'Link your Minecraft account first. Deposits are matched to you by the Minecraft account they come from, so a payment from an unlinked account cannot be credited automatically and waits for staff.'),
    h('div', { class: 'row' }, h('button', { class: 'pri', onclick: () => { tab = 'security'; render(); } }, link.pending ? 'Finish linking' : 'Link Minecraft')));
  else {
    const amt = h('input', { type: 'number', min: '0.01', step: '0.01', placeholder: 'amount', style: 'width:140px' });
    const cmd = (v) => `/db pay into ${link.pay_to} ${v || '<amount>'}`;
    const box = command(cmd());
    amt.addEventListener('input', () => box.set(cmd(amt.value)));
    body = h('div', {},
      h('ol', { class: 'steps' },
        h('li', {}, 'Type the amount, then in Minecraft, logged in as ', h('b', {}, link.username || 'your linked account'), ', run the command:',
          h('div', { class: 'row' }, amt), box),
        h('li', {}, 'It lands in ', checking ? h('b', {}, acctLabel(checking)) : 'your checking account', ', usually within a minute, and shows in its History.')),
      h('p', { class: 'mut' }, 'Payments from any other Minecraft account are not credited to you.'));
  }
  return h('div', { class: 'box pri' }, h('h2', {}, 'Deposit from Minecraft'), body);
}

// A game command shown as a console line with a Copy button. .set() changes the text.
function command(text) {
  const line = h('code', {}, text);
  const el = h('div', { class: 'cmd' }, h('span', { class: 'prompt' }, '>'), line,
    h('button', { onclick: () => navigator.clipboard.writeText(line.textContent).then(() => say('Copied. Paste it into Minecraft chat.', true), () => say('Copy failed. Select the command and copy it.')) }, 'Copy'));
  el.set = (t) => { line.textContent = t; };
  return el;
}

// Every payout to Minecraft carries an encrypted note of your balances in its memo; this reads one
// back. Several memos (a note split over extra 0.01 payouts) go one per line.
function notesBox() {
  const memos = h('textarea', { rows: 3, placeholder: 'paste the memo of a bank payout (one per line if it came in parts)', style: 'width:100%' });
  const out = h('div', {});
  return h('div', { class: 'box' }, h('h2', {}, 'Bank notes'),
    h('p', { class: 'mut' }, 'Every bank payout to your Minecraft account has a coded note of your balances as its memo. Once a week, if you have money in the bank, we send you 0.01 (taken from your checking) carrying a fresh note, so your in-game history is a record of what you held. Paste a memo to read it.'),
    memos, h('div', { class: 'row' }, h('button', { class: 'pri', onclick: () => run(async () => {
      const r = await api('/api/notes/decode', { body: { memos: memos.value.split(/\s+/).filter(Boolean) } });
      out.replaceChildren(h('p', {}, `Balances as of ${when(r.ts)}:`), table([
        { t: 'Account', f: (a) => accts.find((x) => x.number === a.number) ? acctLabel(accts.find((x) => x.number === a.number)) : `no. ${a.number}` },
        { t: 'Kind', f: (a) => (a.org ? 'business ' : '') + (a.savings ? 'savings' : 'checking') },
        { t: 'Balance', n: 1, f: (a) => fmt(a.balance) }], r.accounts));
    }) }, 'Read note')), out);
}

async function securityView() {
  const link = await api('/api/minecraft/link').catch(() => ({ linked: false, enabled: false }));
  const mc = link.linked
    ? h('div', {}, h('p', { class: 'good' }, `Linked to ${link.username || link.uuid}.`),
        h('div', { class: 'row' }, h('button', { class: 'danger', onclick: () => run(async () => { await api('/api/minecraft/unlink', { body: {} }); render(); }) }, 'Unlink')),
        h('p', { class: 'mut' }, 'To deposit, see the Deposit / Withdraw tab. Unlinking is confirmed with a code sent to your Discord DMs.'))
    : !link.enabled && link.enabled !== undefined ? h('p', { class: 'mut' }, 'The in-game economy is not connected yet.')
    : link.pending ? h('div', {}, h('p', {}, `In Minecraft, logged in as ${link.pending.username || 'the account you named'}, run:`),
        command(`/db pay into ${link.pending.pay_to} ${link.pending.amount}`),
        h('ol', { class: 'steps' },
          h('li', {}, `Pay exactly ${link.pending.amount}, from ${link.pending.username || 'the Minecraft account you named'}. Not a rounded amount, and not from any other account: a payment from anyone else is not matched.`),
          h('li', {}, 'The payment is credited to your checking account, so it costs you nothing. It is usually recognised within a minute.'),
          h('li', {}, 'Then press Check again. Once linked you can deposit any amount the same way.')),
        h('p', { class: 'mut' }, `This amount expires ${when(link.pending.expires)}.`),
        h('div', { class: 'row' }, h('button', { onclick: () => render() }, 'Check again'),
          h('button', { onclick: () => run(async () => { await api('/api/minecraft/link', { body: { username: prompt('Minecraft username to link instead:') || '' } }); render(); }) }, 'Change account')))
    : (() => {
        const name = h('input', { placeholder: 'Minecraft username', maxlength: 16, style: 'width:200px' });
        return h('div', {}, h('p', { class: 'mut' }, 'Enter your Minecraft username, then prove the account is yours by paying a small exact amount from it. It is credited to you. Withdrawals only go to this account.'),
          h('div', { class: 'row' }, name, h('button', { class: 'pri', onclick: () => run(async () => { await api('/api/minecraft/link', { body: { username: name.value.trim() } }); render(); }) }, 'Start linking')));
      })();
  return h('div', {}, h('div', { class: 'box' }, h('h2', {}, 'Two-factor authentication'),
    me.discord ? h('p', { class: 'good' }, `On. Sign-ins, payments and withdrawals of ${fmt(cfg.step_up_threshold)} or more to other people, and unlinking Minecraft are confirmed with a code the TSE bot sends to your Discord DMs. Keep DMs from server members open.`)
      : h('p', { class: 'err' }, `You signed in with the prototype login. Sign in with Discord to move ${fmt(cfg.step_up_threshold)} or more or to link Minecraft.`)),
    h('div', { class: 'box' }, h('h2', {}, 'Minecraft account'), mc),
    link.linked && link.notes ? notesBox() : null,
    noteDisclosureBox(link),
    h('div', { class: 'box' }, h('h2', {}, 'Privacy'),
      h('label', {}, h('input', { type: 'checkbox', checked: me.visible, onchange: (e) => run(async () => { me = await api('/auth/me', { method: 'PATCH', body: { visible: e.target.checked } }); render(); }, 'Saved.') }),
        ` Visible to other users as @${me.handle}`),
      h('p', { class: 'mut' }, me.visible ? 'Anyone can pay you by @handle and sees your handle in their history.'
        : 'Hidden. Nobody can pay you by @handle, only by account number, and others see "private" instead of your handle.')));
}

boot();
