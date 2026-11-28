// Admin tab: sub-tabs for the bank-wide view, customer drill-down, ledger, treasury and logs.
// Drill-down GETs are gated server-side (428 admin_view_locked); lib.js api() unlocks once with
// a Discord code and replays. Everything from the server goes in via h() (textContent).
import { h, fmt, when, api, say, run, table, qs, pager, csvLink, unlockView } from './lib.js';
import { ticketsSub } from './tickets.js';
import { invoicesSub } from './invoices.js';

// ------------------------------------------------------------------------------ state
// Module-level, so it survives render() (which rebuilds the whole page).
let sub = 'overview';
let ctx; // { render, cfg, me, say } from app.js
const st = {
  accounts: { f: { q: '', owner_kind: '', kind: '', status: '', sort: '' }, offset: 0 },
  customers: { q: '', status: '', drill: null, acct: null, hist: [], wd: [] },
  ledger: { f: { kind: '', account: '', customer: '', min: '', max: '', since: '', until: '' }, cur: [] },
  audit: { f: { actor: '', action: '', target: '', ip: '', since: '', until: '' }, cur: [] },
  rail: { f: { rail: '', kind: '', ok: '' }, cur: [] },
  hooks: { status: '', cur: [] },
};

const SUBS = [['overview', 'Overview'], ['accounts', 'Accounts'], ['customers', 'Customers'], ['ledger', 'Ledger'],
  ['tickets', 'Tickets'], ['invoices', 'Invoices'], ['treasury', 'Treasury'], ['logs', 'Logs'], ['settings', 'Settings']];

const render = () => ctx.render();
const go = (k, then) => { sub = k; if (then) then(); render(); };

export async function adminView(c) {
  ctx = c;
  const view = { overview: overviewSub, accounts: accountsSub, customers: customersSub, ledger: ledgerSub,
    tickets: () => ticketsSub({ render, me: ctx.me, openCustomer, filterRow, opts }), invoices: () => invoicesSub({ render }), treasury: treasurySub, logs: logsSub, settings: settingsSub }[sub] || overviewSub;
  let boxes;
  try { boxes = await view(); } catch (e) { boxes = [box('Admin', h('p', { class: 'err' }, e.message), row(h('button', { onclick: render }, 'Try again')))]; }
  return h('div', {},
    h('nav', { class: 'sub' }, SUBS.map(([k, l]) => h('button', { class: sub === k ? 'on' : '', onclick: () => go(k) }, l))),
    ...boxes);
}

// ------------------------------------------------------------------------------ helpers
const row = (...c) => h('div', { class: 'row' }, ...c);
const box = (title, ...kids) => h('div', { class: 'box' }, h('h2', {}, title), ...kids);
// A box whose content may fail on its own (endpoint missing, gate cancelled) without blanking the tab.
async function guard(title, fn) {
  try { return await fn(); } catch (e) { return box(title, h('p', { class: 'err' }, e.message)); }
}
const list = (r, ...keys) => (Array.isArray(r) ? r : (keys.map((k) => r?.[k]).find(Array.isArray) || []));
const neg = (v) => (v != null && v !== '' && Number(v) < 0 ? 'neg' : '');
const money = (v) => (v == null || v === '' ? '' : Number.isFinite(Number(v)) ? fmt(v) : String(v));
// A right-aligned money column; negative amounts in red.
const mcol = (t, get) => ({ t, n: 1, f: (r) => money(get(r)), cls: (r) => neg(get(r)) });
const ts = (v) => (v ? when(v) : '');
const json = (v) => h('details', {}, h('summary', {}, 'detail'), h('pre', {}, JSON.stringify(v, null, 2)));
const hasDetail = (v) => v != null && !(typeof v === 'object' && !Array.isArray(v) && !Object.keys(v).length);
const mono = (v) => h('span', { class: 'mono' }, v == null ? '' : String(v));
const handle = (v) => (v ? '@' + String(v).replace(/^@/, '') : '');
// Key/value table for one object (summary-style boxes).
const kv = (pairs) => table([{ t: 'Field', f: (r) => r[0] }, { t: 'Value', f: (r) => r[1] }], pairs);
// Text/select inputs bound to a filter object; Enter in any field applies.
function filterRow(f, fields, apply) {
  const els = fields.map(([k, ph, opts]) => {
    const el = opts
      ? h('select', { 'aria-label': ph }, opts.map(([v, l]) => h('option', { value: v, selected: String(f[k] ?? '') === v }, l)))
      : h('input', { placeholder: ph, value: f[k] || '', type: /since|until/.test(k) ? 'date' : /^(min|max)$/.test(k) ? 'number' : 'text', 'aria-label': ph, title: ph });
    el.addEventListener(opts ? 'change' : 'input', () => { f[k] = el.value.trim(); });
    if (!opts) el.addEventListener('keydown', (e) => { if (e.key === 'Enter') { f[k] = el.value.trim(); apply(); } });
    return el.type === 'date' ? h('label', {}, ph, ' ', el) : el;
  });
  return h('div', { class: 'filters' }, els, h('button', { class: 'pri', onclick: apply }, 'Apply'),
    h('button', { onclick: () => { for (const [k] of fields) f[k] = ''; apply(); } }, 'Clear'));
}
const opts = (vals, any = 'any') => [['', any], ...vals.map((v) => (Array.isArray(v) ? v : [v, v]))];

// ------------------------------------------------------------------------------ overview
async function overviewSub() {
  return Promise.all([
    guard('Drill-down access', unlockBox),
    guard('Health', healthBox),
    guard('Treasury', treasuryMiniBox),
    guard('Security, last 24 hours', securityBox),
    guard('Loan applications', loansBox),
    guard('Held withdrawals', heldBox),
    guard('Unmatched deposits', unmatchedBox),
  ]);
}

async function unlockBox() {
  const u = await api('/admin/view-unlock');
  const open = u.until && new Date(u.until) > new Date();
  return box('Drill-down access',
    h('p', { class: open ? 'good' : 'mut' }, open ? `Unlocked until ${when(u.until)}.` : 'Locked. Opening a customer asks for a Discord code and unlocks every customer for a while in this session.'),
    row(open
      ? h('button', { onclick: () => run(async () => { await api('/admin/view-lock', { body: {} }); await render(); }, 'Locked.') }, 'Lock now')
      : h('button', { class: 'pri', onclick: () => run(async () => { await unlockView(); render(); }) }, 'Unlock')));
}

async function healthBox() {
  const [s, dcs] = await Promise.all([api('/admin/summary'), api('/admin/dc/status').catch(() => ({ enabled: false }))]);
  return box('Health', table([{ t: 'Metric', f: (r) => r[0] }, { t: 'Value', n: 1, f: (r) => r[1], cls: (r) => (['ledger drift', 'balance note mismatches'].includes(r[0]) && Number(r[1]) ? 'neg' : '') }],
    [['customer balances', fmt(s.customer_balances)], ['loans outstanding', fmt(s.loans_outstanding)], ['net deposited via rails', fmt(s.net_deposited)], ['pending loans', s.pending_loans], ['held withdrawals', s.held_withdrawals], ['unmatched deposits', s.unmatched_deposits], ['ledger drift', s.drift], ['balance notes checked', s.notes_checked], ['balance note mismatches', s.note_mismatches], ['DC Treasury', dcs.enabled ? (dcs.healthy ? `ok · balance ${dcs.deposit_account_balance} · ${dcs.links} linked · ${dcs.unmatched} unmatched` : 'UNHEALTHY') : 'not connected']]));
}

async function treasuryMiniBox() {
  const t = await api('/admin/treasury');
  const dc = t.dc || {};
  const li = t.liabilities || {};
  return box('Treasury',
    table([{ t: 'Metric', f: (r) => r[0] }, mcol('Amount', (r) => r[1])], [
      ['owed to customers and others', li.total], ['loans outstanding', li.loans_outstanding ?? t.loans_outstanding],
      ['DC deposit float', dc.deposit_balance ?? dc.deposit_float], ['DC payout float', dc.payout_balance ?? dc.payout_float],
      ['owed through DC (backing)', dc.backing], ['DC float minus backing', dc.float_minus_backing]].filter((r) => r[1] != null)),
    row(h('button', { onclick: () => go('treasury') }, 'Open treasury')));
}

async function securityBox() {
  const s = await api('/admin/security-summary');
  const c0 = s.by_action ?? s.counts ?? {};
  const counts = Array.isArray(c0) ? c0 : Object.entries(c0).map(([action, n]) => ({ action, n }));
  const ips = list(s.top_ips || s.ips || []);
  return box('Security, last 24 hours',
    s.total != null ? h('p', { class: s.total ? '' : 'mut' }, `${s.total} security event(s).`) : null,
    table([{ t: 'Event', f: (r) => r.action }, { t: 'Count', n: 1, f: (r) => r.n ?? r.count }], counts),
    ips.length ? h('div', {}, h('p', { class: 'mut' }, 'Top addresses'), table([{ t: 'IP', f: (r) => mono(r.ip) }, { t: 'Events', n: 1, f: (r) => r.n ?? r.count }], ips)) : null,
    row(h('button', { onclick: () => go('logs', () => { st.audit.f = { ...st.audit.f, action: 'sec.' }; st.audit.cur = []; }) }, 'Security log')));
}

async function loansBox() {
  const loans = await api('/admin/loans');
  return box('Loan applications', table([{ t: 'Who', f: (l) => '@' + l.customer }, { t: 'Product', f: (l) => l.product }, { t: 'Amount', n: 1, f: (l) => fmt(l.principal) }, { t: 'Score', n: 1, f: (l) => l.score },
    // TSE-secured: approving re-values the holdings and binds the loan on the Exchange first.
    { t: 'TSE', f: (l) => (l.collateral_kind === 'tse' ? `LTV ${pctOf(l.ltv)} of ${money(l.collateral_value)}` : '') },
    { t: '', f: (l) => row(h('button', { class: 'pri', onclick: () => run(async () => { await api(`/admin/loans/${l.loan_id}/approve`, { body: {} }); render(); }) }, 'approve'), h('button', { onclick: () => run(async () => { await api(`/admin/loans/${l.loan_id}/reject`, { body: {} }); render(); }) }, 'reject')) }], loans));
}

async function heldBox() {
  const held = await api('/admin/withdrawals');
  return box('Held withdrawals (outcome unknown, check the rail first)', table([{ t: 'Amount', n: 1, f: (w) => fmt(w.amount) }, { t: 'To', f: (w) => w.destination }, { t: 'Error', f: (w) => w.error || '' },
    { t: '', f: (w) => row(h('button', { onclick: () => run(async () => { await api(`/admin/withdrawals/${w.withdrawal_id}/resolve`, { body: { outcome: 'completed' } }); render(); }) }, 'it went through'), h('button', { class: 'danger', onclick: () => run(async () => { await api(`/admin/withdrawals/${w.withdrawal_id}/resolve`, { body: { outcome: 'refund' } }); render(); }) }, 'refund')) }], held));
}

async function unmatchedBox() {
  const unm = await api('/admin/deposits/unmatched');
  return box('Unmatched deposits', table([{ t: 'Rail', f: (d) => d.rail }, { t: 'When', f: (d) => when(d.created) },
    { t: 'From', f: (d) => d.payer_handle ? `@${d.payer_handle}` + (d.payer_name ? ` (${d.payer_name})` : '') : (d.payer_name || d.payer || '') },
    { t: 'Memo', f: (d) => d.memo || d.reference || '' }, { t: 'Amount', n: 1, f: (d) => fmt(d.amount) }, { t: 'Parked because', cls: () => 'mut', f: (d) => d.reason || '' },
    { t: '', f: (d) => h('button', { onclick: () => { const t = prompt('Credit to (@handle or 10-digit account number)', d.payer_handle ? `@${d.payer_handle}` : ''); if (t) run(async () => { await api('/admin/deposits/resolve', { body: { rail: d.rail, external_id: d.external_id, destination: t } }); render(); }, 'Deposit credited.'); } }, 'assign') }], unm));
}

// ------------------------------------------------------------------------------ accounts
const OWNER_KINDS = ['customer', 'org', 'partner', 'system', 'loan'];
const ACCT_STATUS = ['active', 'frozen', 'closed'];
const PAGE = 100;

async function accountsSub() {
  const s = st.accounts;
  const apply = () => { s.offset = 0; render(); };
  const r = await api('/admin/accounts' + qs({ ...s.f, offset: s.offset, limit: PAGE }));
  const rows = list(r, 'rows', 'accounts', 'items');
  const totals = Array.isArray(r.totals) ? r.totals : Object.entries(r.totals || {}).map(([owner_kind, v]) => ({ owner_kind, ...(typeof v === 'object' ? v : { balance: v }) }));
  const total = r.total ?? r.count;
  const more = total != null ? s.offset + rows.length < total : rows.length >= PAGE;
  return [
    box('Totals by owner',
      table([{ t: 'Owner kind', f: (t) => t.owner_kind }, { t: 'Accounts', n: 1, f: (t) => t.count ?? t.n ?? '' },
        mcol('Balance', (t) => t.balance), mcol('Held', (t) => t.held), mcol('Available', (t) => t.available)], totals)),
    box('All accounts',
      filterRow(s.f, [['q', 'search owner / number'], ['owner_kind', 'owner', opts(OWNER_KINDS, 'any owner')], ['kind', 'kind (checking…)'],
        ['status', 'status', opts(ACCT_STATUS, 'any status')],
        ['sort', 'sort', [['', 'balance, high first'], ['balance', 'balance, low first'], ['-available', 'available, high first'], ['-held', 'held, high first'], ['label', 'owner'], ['number', 'number'], ['-created', 'newest'], ['created', 'oldest']]]], apply),
      table([
        { t: 'Owner', f: (a) => (a.owner_kind === 'customer' && (a.customer_id || a.owner_id)
          ? h('a', { href: '#', onclick: (e) => { e.preventDefault(); openCustomer(a.customer_id || a.owner_id, a.account_id); } }, a.owner_label || a.owner_id)
          : (a.owner_label || a.owner_id || '')) },
        { t: 'Number', f: (a) => mono(a.number) }, { t: 'Kind', f: (a) => `${a.owner_kind} · ${a.kind}` + (a.nickname ? ` · ${a.nickname}` : '') },
        { t: 'Status', f: (a) => a.status, cls: (a) => (a.status !== 'active' ? 'neg' : '') },
        mcol('Balance', (a) => a.balance), mcol('Held', (a) => a.held), mcol('Overdraft', (a) => a.overdraft_limit ?? a.overdraft), mcol('Available', (a) => a.available)], rows),
      pager({ prev: s.offset > 0 ? () => { s.offset = Math.max(0, s.offset - PAGE); render(); } : null,
        next: more ? () => { s.offset += PAGE; render(); } : null,
        info: rows.length ? `${s.offset + 1}–${s.offset + rows.length}${total != null ? ` of ${total}` : ''}` : '',
        prevText: 'Previous', nextText: 'Next' })),
  ];
}

function openCustomer(id, acct) {
  const c = st.customers;
  c.drill = id; c.acct = acct || null; c.hist = []; c.wd = [];
  go('customers');
}

// ------------------------------------------------------------------------------ customers
async function customersSub() {
  return st.customers.drill ? drillDown(st.customers.drill) : [await guard('Customers', customersBox)];
}

const statusBtn = (c) => h('button', { onclick: () => run(async () => { await api(`/admin/customers/${c.customer_id}/status`, { body: { status: c.status === 'active' ? 'frozen' : 'active' } }); render(); }) }, c.status === 'active' ? 'freeze' : 'unfreeze');

async function customersBox() {
  const s = st.customers;
  const custs = await api('/admin/customers' + qs({ q: s.q, status: s.status }));
  const f = { q: s.q, status: s.status };
  return box('Customers',
    filterRow(f, [['q', 'search handle or name'], ['status', 'status', opts(ACCT_STATUS, 'any status')]], () => { s.q = f.q; s.status = f.status; render(); }),
    table([
      { t: 'Handle', f: (c) => h('a', { href: '#', onclick: (e) => { e.preventDefault(); openCustomer(c.customer_id); } }, '@' + c.handle) },
      { t: 'Name', f: (c) => c.display_name || '' }, { t: 'Role', f: (c) => c.role },
      { t: 'Status', f: (c) => c.status, cls: (c) => (c.status !== 'active' ? 'neg' : '') },
      { t: 'Discord', f: (c) => (c.discord_id ? 'yes' : '') }, { t: 'Minecraft', f: (c) => c.mc_username || '' },
      { t: 'Accounts', n: 1, f: (c) => c.n_accounts ?? c.account_count ?? (typeof c.accounts === 'number' ? c.accounts : '') },
      mcol('Total', (c) => c.total_balance), { t: 'Last login', f: (c) => ts(c.last_login) },
      { t: '', f: (c) => row(h('button', { onclick: () => openCustomer(c.customer_id) }, 'open'), statusBtn(c)) }], custs));
}

async function drillDown(id) {
  const s = st.customers;
  const back = h('button', { onclick: () => { s.drill = null; render(); } }, 'All customers');
  let d;
  try { d = await api(`/admin/customers/${id}`); }
  catch (e) { return [box('Customer', h('p', { class: 'err' }, e.message), row(back, h('button', { onclick: () => render() }, 'Try again')))]; }
  const p = d.profile || d.customer || {};
  p.customer_id ||= id;
  const accts = list(d.accounts);
  if (!accts.some((a) => a.account_id === s.acct)) { s.acct = accts[0]?.account_id || null; s.hist = []; }
  const mc = d.minecraft || d.mc || d.link || {};
  return [
    box(`Customer @${p.handle || ''}`,
      kv([['handle', handle(p.handle)], ['name', p.display_name || ''], ['role', p.role || ''], ['status', p.status || ''], ['visible', p.visible == null ? '' : p.visible ? 'yes' : 'no'],
        ['created', ts(p.created)], ['advisement accepted', p.advised ? ts(p.advised) : 'not yet'], ['id', mono(p.customer_id)]]),
      row(back, p.status ? statusBtn(p) : null)),
    accountsBox(accts),
    await guard('History', () => historyBox(accts.find((a) => a.account_id === s.acct))),
    loansDrillBox(list(d.loans)),
    box('Cards', table([{ t: 'Card', f: (c) => `····${c.last4 || ''}` }, { t: 'Label', f: (c) => c.label || '' }, { t: 'Account', f: (c) => mono(c.number || '') },
      { t: 'Status', f: (c) => c.status || '', cls: (c) => (c.status && c.status !== 'active' ? 'neg' : '') }, { t: 'Expires', f: (c) => (c.exp_month ? `${String(c.exp_month).padStart(2, '0')}/${c.exp_year}` : '') },
      mcol('Per payment', (c) => c.per_txn_limit), mcol('Daily', (c) => c.daily_limit), { t: 'CVV fails', n: 1, f: (c) => c.cvv_failures ?? '' }, { t: 'Issued', f: (c) => ts(c.created) }], list(d.cards))),
    await guard('Withdrawals', () => withdrawalsBox(id, d.withdrawals)),
    box('Minecraft & Discord', kv([['Discord id', mono(p.discord_id || 'not linked (prototype login)')], ['2FA app', p.totp_enabled ? 'on' : 'off'],
      ['Minecraft', mc.mc_username || mc.username || 'not linked'], ['Minecraft UUID', mono(mc.mc_uuid || mc.uuid || '')], ['verified', ts(mc.verified)]]),
      list(d.orgs).length ? h('div', {}, h('p', { class: 'mut' }, 'Businesses'), table([{ t: 'Org', f: (o) => o.name + (o.handle ? ` (@${o.handle})` : '') },
        { t: 'Company alias', f: (o) => h('span', {}, o.business_name || 'missing ', h('button', { onclick: () => { const n = prompt(`Company alias for ${o.name} (its in-game business name)`, o.business_name || ''); if (n) run(async () => { await api(`/api/orgs/${o.org_id}/business-name`, { method: 'PUT', body: { business_name: n } }); await render(); }, 'Company alias saved.'); } }, o.business_name ? 'change' : 'set')),
          cls: (o) => (o.business_name ? '' : 'neg') }, { t: 'Role', f: (o) => o.role || '' },
        { t: 'Status', f: (o) => o.status || '' }, { t: 'Added', f: (o) => ts(o.added) }], list(d.orgs))) : null),
    box('Sessions', table([{ t: 'Started', f: (x) => ts(x.created) }, { t: 'Expires', f: (x) => ts(x.expires) }, { t: 'IP', f: (x) => mono(x.ip || x.ip_address || '') },
      { t: 'Device', cls: () => 'mut', f: (x) => x.user_agent || '' }, { t: '2FA', f: (x) => (x.twofa_verified ? 'yes' : '') },
      { t: 'Drill-down until', f: (x) => ts(x.admin_view_until) }], list(d.sessions))),
    box('Recent audit', auditTable(list(d.audit, 'audit_rows'))),
  ];
}

function accountsBox(accts) {
  const s = st.customers;
  const form = h('div', {});
  return box('Accounts',
    table([
      { t: 'Account', f: (a) => h('a', { href: '#', onclick: (e) => { e.preventDefault(); s.acct = a.account_id; s.hist = []; render(); } },
        `${a.org_name ? a.org_name + ' · ' : ''}${a.nickname || a.kind} ····${String(a.number || '').slice(-4)}`, a.account_id === s.acct ? ' ◂' : '') },
      { t: 'Number', f: (a) => mono(a.number) }, { t: 'Status', f: (a) => a.status, cls: (a) => (a.status !== 'active' ? 'neg' : '') },
      mcol('Balance', (a) => a.balance), mcol('Held', (a) => a.held), mcol('Available', (a) => a.available),
      { t: 'Terms', f: (a) => (a.custom_terms ? 'own' : 'product') },
      { t: '', f: (a) => row(
        a.status === 'closed' ? null : h('button', { onclick: () => run(async () => { await api(`/admin/accounts/${a.account_id}/status`, { body: { status: a.status === 'active' ? 'frozen' : 'active' } }); await render(); }, 'Saved.') }, a.status === 'active' ? 'freeze' : 'unfreeze'),
        h('button', { onclick: () => form.replaceChildren(limitsForm(a, form)) }, 'limits'),
        h('button', { onclick: () => { if (confirm('Put this account back on its product terms?')) run(async () => { await api(`/admin/accounts/${a.account_id}/reset-terms`, { body: {} }); await render(); }, 'Terms reset.'); } }, 'reset terms')) }], accts),
    form);
}

// Own limits for one account. Rates are shown in percent and sent as fractions; only changed
// fields are sent. An empty daily limit means none.
const LIMITS = [['daily_out_limit', 'Daily out limit', { nullable: true }], ['overdraft_limit', 'Overdraft limit', {}],
  ['overdraft_apr', 'Overdraft APR %', { rate: true }], ['interest_rate_apy', 'APY %', { rate: true }]];
function limitsForm(a, holder) {
  const ins = LIMITS.map(([k, , o]) => [k, o, numIn(a[k], { ...o, ph: o.nullable ? 'none' : '' })]);
  return h('div', { class: 'filters' }, h('b', {}, `Limits for ····${String(a.number || '').slice(-4)}`),
    ins.map(([, , el], i) => h('label', {}, LIMITS[i][1], ' ', el)),
    h('button', { class: 'pri', onclick: () => run(async () => {
      const body = {};
      for (const [k, o, el] of ins) {
        const was = a[k] === undefined ? undefined : a[k] == null ? null : String(o.rate ? +(Number(a[k]) * 100).toFixed(4) : +Number(a[k]));
        const now = el.value === '' ? null : el.value;
        if (was === undefined ? el.value !== '' : String(now) !== String(was)) body[k] = numOut(el, o);
      }
      if (!Object.keys(body).length) throw new Error('nothing to change');
      await api(`/admin/accounts/${a.account_id}/limits`, { body });
      await render();
    }, 'Limits saved.') }, 'Save'),
    h('button', { onclick: () => holder.replaceChildren() }, 'Cancel'));
}

async function historyBox(a) {
  const s = st.customers;
  if (!a) return box('History', h('p', { class: 'mut' }, 'No accounts.'));
  const before = s.hist[s.hist.length - 1];
  const r = await api(`/admin/accounts/${a.account_id}/history` + qs({ before, limit: 50 }));
  const rows = list(r, 'items', 'rows', 'history');
  const next = r.next !== undefined ? r.next : rows.length >= 50 ? rows[rows.length - 1].id : null;
  return box(`History ····${String(a.number || '').slice(-4)}`,
    table([{ t: 'When', f: (x) => ts(x.ts) }, { t: 'Kind', f: (x) => x.kind }, { t: 'Other side', f: (x) => x.other || '' }, { t: 'Memo', f: (x) => x.memo || '' },
      mcol('Amount', (x) => x.amount),
      { t: '', f: (x) => (x.journal_id ? h('button', { class: 'danger', onclick: () => { if (confirm(`Reverse this ${x.kind} journal (every leg, not just this account)?`)) run(async () => { const r = await api(`/admin/journals/${x.journal_id}/reverse`, { body: {} }); await render(); return r; }, 'Reversed.'); } }, 'reverse') : '') }], rows),
    pager({ prev: s.hist.length ? () => { s.hist.pop(); render(); } : null,
      next: next != null ? () => { s.hist.push(next); render(); } : null }));
}

function loansDrillBox(loans) {
  return box('Loans', table([{ t: 'Product', f: (l) => l.product || l.kind || '' }, { t: 'Status', f: (l) => l.status },
    mcol('Principal', (l) => l.principal), mcol('Outstanding', (l) => l.outstanding), { t: 'APR', n: 1, f: (l) => (l.apr != null ? `${+(Number(l.apr) * 100).toFixed(2)}%` : '') }, { t: 'Applied', f: (l) => ts(l.created) },
    { t: '', f: (l) => (['active', 'delinquent'].includes(l.status)
      ? h('button', { class: 'danger', onclick: () => { if (confirm('Write this loan off? The outstanding balance becomes a loss.')) run(async () => { await api(`/admin/loans/${l.loan_id}/writeoff`, { body: {} }); await render(); }, 'Written off.'); } }, 'write off') : '') }], loans));
}

// The first page comes with the drill-down; later pages from the paged endpoint (keyset cursor).
async function withdrawalsBox(id, first) {
  const s = st.customers;
  const r = s.wd.length ? await api(`/admin/customers/${id}/withdrawals` + qs({ before: s.wd[s.wd.length - 1], limit: 50 })) : first;
  const rows = list(r, 'items', 'rows');
  const next = r?.next;
  return box('Withdrawals', table([{ t: 'When', f: (w) => ts(w.created) }, { t: 'From', f: (w) => mono(w.number || '') }, { t: 'Rail', f: (w) => w.rail || '' }, { t: 'To', f: (w) => w.destination || '' },
    mcol('Amount', (w) => w.amount), mcol('Fee', (w) => w.fee), { t: 'Status', f: (w) => w.status, cls: (w) => (['failed', 'held'].includes(w.status) ? 'neg' : '') },
    { t: 'Error', cls: () => 'mut', f: (w) => w.error || '' }], rows),
  pager({ prev: s.wd.length ? () => { s.wd.pop(); render(); } : null,
    next: next ? () => { s.wd.push(next); render(); } : null }));
}

// ------------------------------------------------------------------------------ ledger
async function ledgerSub() {
  const s = st.ledger;
  const apply = () => { s.cur = []; render(); };
  const kinds = await api('/admin/journal-kinds').then((r) => list(r, 'kinds')).catch(() => []);
  const r = await api('/admin/ledger' + qs({ ...s.f, before: s.cur[s.cur.length - 1] }));
  const rows = list(r, 'rows', 'journals', 'items');
  const lastRow = rows[rows.length - 1];
  const next = r.next ?? r.next_before ?? (lastRow && rows.length >= (r.limit || 50) ? `${lastRow.ts || lastRow.created_ts || lastRow.created}|${lastRow.journal_id}` : null);
  return [box('Ledger',
    filterRow(s.f, [['kind', 'kind', opts(kinds.map((k) => (typeof k === 'string' ? k : k.kind)), 'any kind')], ['account', 'account (number or id)'], ['customer', '@handle'],
      ['min', 'min amount'], ['max', 'max amount'], ['since', 'since'], ['until', 'until']], apply),
    row(csvLink('/admin/ledger.csv', s.f, 'Download CSV'), h('span', { class: 'mut' }, 'Up to 100,000 rows with these filters. Needs drill-down access.')),
    table([{ t: 'When', f: (j) => ts(j.ts || j.created_ts || j.created) }, { t: 'Kind', f: (j) => [j.kind, j.reversed ? h('span', { class: 'pill' }, 'reversed') : null] },
      { t: 'Memo', f: (j) => j.memo || '' },
      { t: 'Legs', f: (j) => h('div', { class: 'legs' }, list(j.legs).map((l) => h('div', {}, h('span', {}, l.label || l.account || l.number || ''), ' ', h('span', { class: 'mono ' + neg(l.amount) }, money(l.amount))))) },
      mcol('Amount', (j) => j.amount ?? j.gross), { t: 'Journal', f: (j) => mono(String(j.journal_id || '').slice(0, 8)) }], rows),
    pager({ prev: s.cur.length ? () => { s.cur.pop(); render(); } : null, next: next ? () => { s.cur.push(next); render(); } : null }))];
}

// ------------------------------------------------------------------------------ treasury
async function treasurySub() {
  let t;
  try { t = await api('/admin/treasury'); } catch (e) { t = { error: e.message }; }
  const acctCols = [{ t: 'Account', f: (a) => a.nickname || a.label || a.kind || '' }, { t: 'Owner', f: (a) => a.owner_label || a.client_id || a.owner_id || '' },
    { t: 'Number', f: (a) => mono(a.number) }, mcol('Balance', (a) => a.balance)];
  const err = t.error ? h('p', { class: 'err' }, t.error) : null;
  const dc = t.dc || {};
  const li = t.liabilities || {};
  const liab = Object.entries(li.by_owner_kind || {}).map(([owner_kind, v]) => ({ owner_kind, ...(typeof v === 'object' ? v : { balance: v }) }));
  const out = h('div', {}), hook = h('input', { placeholder: 'Exchange webhook url (https, optional)', style: 'width:320px' });
  return [
    box('System accounts', err, table(acctCols, list(t.system, 'accounts'))),
    box('Partner settlement accounts', err, table(acctCols, list(t.partners, 'accounts')),
      row(hook, h('button', { class: 'pri', onclick: () => run(async () => {
        const r = await api('/admin/exchange/ensure', { body: hook.value.trim() ? { webhook_url: hook.value.trim() } : {} });
        const once = { ...(r.secret ? { client_id: r.client_id, secret: r.secret, account_id: r.account_id, number: r.number } : {}),
          ...(r.webhook ? { webhook: r.webhook } : {}) };
        out.replaceChildren(
          r.created ? null : h('p', { class: 'good' }, `Exchange account already exists: ${r.client_id} · no. ${r.number || r.account_id}. No new client secret was made.`),
          Object.keys(once).length ? h('div', {}, h('p', { class: 'err' }, 'Copy the secret(s) below now and give them to the Exchange. They are shown once and cannot be shown again.'),
            h('pre', {}, JSON.stringify(once, null, 2))) : null);
        say(r.created ? 'Exchange account created. Reload the tab to see it in the table.' : 'Exchange account checked.', true);
      }) }, 'Ensure Exchange account')), out),
    box('Liabilities', err, h('p', { class: 'mut' }, 'What the bank owes: balances of every account not owned by the bank itself, by owner.'),
      table([{ t: 'Owner kind', f: (l) => l.owner_kind }, mcol('Balance', (l) => l.balance)], liab),
      table([{ t: 'Metric', f: (r) => r[0] }, mcol('Amount', (r) => r[1])], [['total owed', li.total], ['loans outstanding (owed to the bank)', li.loans_outstanding]].filter((r) => r[1] != null))),
    box('DC floats and backing', err,
      dc.enabled === false ? h('p', { class: 'mut' }, 'DC Treasury is not connected.') : null,
      table([{ t: 'Metric', f: (r) => r[0] }, mcol('Amount', (r) => r[1])], [
        ['deposit firm balance (in-game)', dc.deposit_balance], ['payout firm balance (in-game)', dc.payout_balance],
        ['backing (owed through the DC rail)', dc.backing], ['float minus backing', dc.float_minus_backing]].filter((r) => r[1] != null)),
      dc.error ? h('p', { class: 'err' }, dc.error) : null),
    watchedBox(t.watched),
    reconcileBox(t.last_reconcile || t.reconcile),
    await guard('DC status', dcStatusBox),
    await guard('Exchange link', exchangeBox),
  ];
}

const pctOf = (v) => (v == null || v === '' ? '' : `${+(Number(v) * 100).toFixed(2)}%`);

// BANK. <-> Exchange: links, calls to the Exchange that failed (4xx: look at them) or keep failing,
// and TSE-secured loans with the margin state the Exchange reported on the last sync.
async function exchangeBox() {
  const x = await api('/admin/exchange');
  return box('Exchange link',
    h('h3', {}, 'Secured (TSE) loans'),
    table([{ t: 'Who', f: (l) => handle(l.customer) }, mcol('Principal', (l) => l.principal), mcol('Owed', (l) => l.outstanding), { t: 'Status', f: (l) => l.status },
      { t: 'LTV at start', f: (l) => pctOf(l.ltv_at_origination) }, { t: 'Consent', f: (l) => l.consent || '' },
      { t: 'Margin', cls: (l) => (l.margin?.margin_call ? 'neg' : ''), f: (l) => (l.margin ? [l.margin.margin_ratio != null ? `ratio ${pctOf(l.margin.margin_ratio)}` : '', l.margin.margin_call ? 'MARGIN CALL' : ''].filter(Boolean).join(' · ') || json(l.margin) : '') },
      { t: 'Synced', f: (l) => (l.synced ? `${ts(l.synced)} (#${l.obligation_seq}, ${money(l.synced_amount)})` : '') }], x.loans),
    h('h3', {}, 'Calls to the Exchange needing attention'),
    table([{ t: 'Kind', f: (o) => o.kind }, { t: 'Key', f: (o) => mono(o.key) }, { t: 'Status', f: (o) => o.status, cls: (o) => (o.status === 'failed' ? 'neg' : '') },
      { t: 'Tries', n: 1, f: (o) => o.attempts }, { t: 'Error', f: (o) => o.error || '' }, { t: 'Next try', f: (o) => (o.status === 'pending' ? ts(o.next_attempt) : '') }], x.outbox),
    h('h3', {}, 'Links'),
    table([{ t: 'Who', f: (l) => handle(l.customer) }, { t: 'Account', f: (l) => mono(l.account) }, { t: 'Ref', f: (l) => mono(l.link_ref) }, { t: 'Status', f: (l) => l.status + (l.reason ? ` (${l.reason})` : '') },
      { t: 'Started on', f: (l) => (l.initiated_by === 'bank' ? 'BANK.' : 'Exchange') }, { t: 'When', f: (l) => ts(l.created) }], x.links));
}

function watchedBox(w) {
  if (!w || w.configured === false) return box('Watched firms', h('p', { class: 'mut' }, 'Not configured — set BANK_DC_WATCH_FIRMS.'));
  const firms = list(w, 'firms', 'balances');
  return box('Watched firms', table([{ t: 'Firm', f: (f) => f.name || f.label || '' }, { t: 'DC account', f: (f) => mono(f.account_id || '') },
    mcol('Balance', (f) => f.balance), { t: 'As of', f: (f) => ts(f.ts || f.as_of) }, { t: '', cls: () => 'neg', f: (f) => f.error || '' }], firms),
    h('p', { class: 'mut' }, 'Read-only balances, cached for a minute.'));
}

function reconcileBox(last) {
  const out = h('div', {});
  const show = (r) => {
    const drift = list(r, 'accounts', 'drift');
    out.replaceChildren(
      h('p', { class: r.ok ? 'good' : 'neg' }, r.ok ? 'No drift: every cached balance matches its postings, and postings sum to zero.'
        : `${r.drifted ?? drift.length} account(s) drifted; all postings sum to ${money(r.postings_total)}.`),
      drift.length ? table([{ t: 'Account', f: (d) => mono(d.number || d.account_id) }, mcol('Cached balance', (d) => d.balance), mcol('Sum of postings', (d) => d.postings_sum),
        mcol('Drift', (d) => (d.balance != null && d.postings_sum != null ? Number(d.balance) - Number(d.postings_sum) : null))], drift) : null);
  };
  return box('Reconciliation',
    last ? h('p', { class: 'mut' }, `Last scheduled run: ${ts(last.finished_ts || last.ts || last.run_date)}`, last.detail ? ` · ${JSON.stringify(last.detail)}` : '') : h('p', { class: 'mut' }, 'No scheduled run recorded yet.'),
    row(h('button', { class: 'pri', onclick: () => run(async () => show(await api('/admin/treasury/reconcile')), 'Reconciliation done.') }, 'Run reconciliation')), out);
}

async function dcStatusBox() {
  const d = await api('/admin/dc/status');
  return box('DC status', kv(Object.entries(d).map(([k, v]) => [k, typeof v === 'object' && v !== null ? JSON.stringify(v) : String(v)])));
}

// ------------------------------------------------------------------------------ logs
const PRESETS = [['Security', 'sec.'], ['Admin views', 'admin.viewed'], ['Money', 'withdrawal.']];

function auditTable(rows) {
  return table([{ t: 'When', f: (a) => ts(a.ts) }, { t: 'Actor', f: (a) => (a.actor_handle ? handle(a.actor_handle) : [a.actor_kind, a.actor_id ? ' ' + String(a.actor_id).slice(0, 8) : ''].join('')) },
    { t: 'Action', f: (a) => a.action, cls: (a) => (String(a.action).startsWith('sec.') ? 'neg' : '') }, { t: 'Target', f: (a) => mono(a.target || '') },
    { t: 'IP', f: (a) => mono(a.ip || '') }, { t: '', f: (a) => (hasDetail(a.detail) || a.user_agent ? json({ ...(hasDetail(a.detail) ? { detail: a.detail } : {}), ...(a.user_agent ? { user_agent: a.user_agent } : {}) }) : '') }], rows);
}

async function logsSub() {
  return Promise.all([guard('Audit log', auditBox), guard('Rail events', railBox), guard('Webhook deliveries', webhookBox)]);
}

async function auditBox() {
  const s = st.audit;
  const apply = () => { s.cur = []; render(); };
  const rows = list(await api('/admin/audit' + qs({ ...s.f, before: s.cur[s.cur.length - 1], limit: 100 })), 'rows');
  const last = rows[rows.length - 1];
  return box('Audit log',
    row('Presets:', PRESETS.map(([l, a]) => h('button', { class: s.f.action === a ? 'pri' : '', onclick: () => { s.f.action = s.f.action === a ? '' : a; apply(); } }, l))),
    filterRow(s.f, [['actor', '@handle or id'], ['action', 'action prefix'], ['target', 'target'], ['ip', 'ip'], ['since', 'since'], ['until', 'until']], apply),
    row(csvLink('/admin/audit.csv', s.f, 'Download CSV')),
    auditTable(rows),
    pager({ prev: s.cur.length ? () => { s.cur.pop(); render(); } : null,
      next: rows.length >= 100 && last?.audit_id != null ? () => { s.cur.push(last.audit_id); render(); } : null }));
}

async function railBox() {
  const s = st.rail;
  const apply = () => { s.cur = []; render(); };
  const rows = list(await api('/admin/rail-events' + qs({ ...s.f, before: s.cur[s.cur.length - 1], limit: 50 })), 'rows', 'events');
  const last = rows[rows.length - 1];
  return box('Rail events',
    filterRow(s.f, [['rail', 'rail (dc_treasury…)'], ['kind', 'kind', opts(['poll', 'payout', 'poll_error'], 'any kind')], ['ok', 'result', [['', 'any result'], ['true', 'ok'], ['false', 'failed']]]], apply),
    table([{ t: 'When', f: (e) => ts(e.ts) }, { t: 'Rail', f: (e) => e.rail }, { t: 'Kind', f: (e) => e.kind },
      { t: 'OK', f: (e) => (e.ok ? 'ok' : 'failed'), cls: (e) => (e.ok ? 'good' : 'neg') }, { t: 'Ref', f: (e) => mono(e.ref || '') },
      mcol('Amount', (e) => e.amount), { t: '', f: (e) => (hasDetail(e.detail) ? json(e.detail) : '') }], rows),
    pager({ prev: s.cur.length ? () => { s.cur.pop(); render(); } : null,
      next: rows.length >= 50 && last?.event_id != null ? () => { s.cur.push(last.event_id); render(); } : null }));
}

async function webhookBox() {
  const s = st.hooks;
  const rows = list(await api('/admin/webhook-events' + qs({ status: s.status, before_ts: s.cur[s.cur.length - 1], limit: 50 })), 'rows', 'events');
  const last = rows[rows.length - 1];
  const f = { status: s.status };
  return box('Webhook deliveries',
    filterRow(f, [['status', 'status', opts(['pending', 'delivered', 'failed'], 'any status')]], () => { s.status = f.status; s.cur = []; render(); }),
    table([{ t: 'Created', f: (w) => ts(w.created) }, { t: 'Type', f: (w) => w.type },
      { t: 'To', f: (w) => [w.owner_label || [w.owner_kind, w.owner_id].filter(Boolean).join(' '), w.url_host ? h('span', { class: 'mut' }, ` · ${w.url_host}`) : null, w.endpoint_enabled === false ? h('span', { class: 'mut' }, ' (endpoint off)') : null] },
      { t: 'Status', f: (w) => w.status, cls: (w) => (w.status === 'failed' || w.status === 'dead' ? 'neg' : w.status === 'delivered' ? 'good' : '') },
      { t: 'Tries', n: 1, f: (w) => w.attempts ?? '' }, { t: 'Delivered', f: (w) => ts(w.delivered) }, { t: 'Next try', f: (w) => (w.status === 'pending' ? ts(w.next_attempt) : '') },
      { t: 'Last error', cls: () => 'mut', f: (w) => w.last_error || '' }], rows),
    pager({ prev: s.cur.length ? () => { s.cur.pop(); render(); } : null,
      next: rows.length >= 50 && last?.created ? () => { s.cur.push(last.created); render(); } : null }));
}

// ------------------------------------------------------------------------------ settings
async function settingsSub() {
  return Promise.all([guard('Pages', adminPagesBox), guard('Account products', adminProductsBox), guard('Withdrawal methods', adminMethodsBox),
    guard('Weekly balance note', adminNoteScheduleBox), guard('Own-account transfers', adminOwnTransfersBox),
    guard('Exchange', adminExchangeBox), guard('Loan products', adminLoanProductsBox), toolsBox()]);
}

function toolsBox() {
  const dd = h('input', { placeholder: '@handle or number' }), da = h('input', { type: 'number', placeholder: 'amount' });
  const rc = h('input', { placeholder: 'rail client id (e.g. exchange)' }), rw = h('input', { placeholder: 'webhook url (https)' }), out = h('div', {});
  return box('Tools',
    row('Mock deposit (dev only):', dd, da, h('button', { onclick: () => run(async () => { const r = await api('/admin/dev/mock-deposit', { body: { destination: dd.value, amount: da.value } }); say(r.status, true); render(); }) }, 'Deposit')),
    row('New partner rail client:', rc, rw, h('button', { onclick: () => run(async () => { const r = await api('/admin/rail-clients', { body: { client_id: rc.value, label: rc.value, webhook_url: rw.value || null } }); out.replaceChildren(h('pre', {}, JSON.stringify(r, null, 2))); }) }, 'Create')), out);
}

// Inputs for the admin settings boxes. Rates are shown in percent and sent as fractions; an
// empty box means "none" for nullable fields and 0 otherwise.
const numIn = (v, { rate, width = '90px', ph = '' } = {}) => h('input', { type: 'number', step: 'any', min: '0', placeholder: ph, style: `width:${width}`,
  value: v == null ? '' : rate ? +(Number(v) * 100).toFixed(4) : +Number(v) });
const numOut = (el, { rate, nullable } = {}) => (el.value === '' ? (nullable ? null : '0') : rate ? String(Number(el.value) / 100) : el.value);

const DAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];

// The weekly 0.01 payout that carries a fresh balance note to every linked player with money.
async function adminNoteScheduleBox() {
  const s = await api('/admin/note-schedule');
  const on = h('input', { type: 'checkbox', checked: s.enabled });
  const day = h('select', {}, DAYS.map((d, i) => h('option', { value: i, selected: i === s.weekday }, d)));
  const hour = h('select', {}, Array.from({ length: 24 }, (_, i) => h('option', { value: i, selected: i === s.hour }, `${String(i).padStart(2, '0')}:00 UTC`)));
  const last = s.last_result ? Object.entries(s.last_result).map(([k, v]) => `${v} ${k}`).join(', ') : '';
  return h('div', { class: 'box' }, h('h2', {}, 'Weekly balance note'),
    h('p', { class: 'mut' }, 'Once a week every linked player whose own accounts hold more than 0 is sent 0.01 from their checking, with an encrypted note of their balances as the memo (more 0.01 parts if it does not fit one memo). This is separate from withdrawals, which carry their own note. If the time has already passed this week when you turn it on, it goes out within a minute.'),
    !s.notes_on ? h('p', { class: 'err' }, 'Balance notes are off on this server (BANK_NOTE_KEY is not set), so nothing is sent.') : null,
    h('div', { class: 'row' }, h('label', {}, on, ' On'), 'every', day, 'at', hour,
      h('button', { class: 'pri', onclick: () => run(async () => {
        await api('/admin/note-schedule', { method: 'PUT', body: { enabled: on.checked, weekday: Number(day.value), hour: Number(hour.value) } });
        await render(); say('Schedule saved.', true);
      }) }, 'Save')),
    h('p', { class: 'mut' }, s.enabled ? `Next: ${when(s.next_run)}.` : 'Off.', s.last_run ? ` Last: ${when(s.last_run)}${last ? ' (' + last + ')' : ''}.` : ' Never run.'));
}

async function adminOwnTransfersBox() {
  const s = await api('/admin/own-transfers');
  const on = h('input', { type: 'checkbox', checked: s.enabled });
  return h('div', { class: 'box' }, h('h2', {}, 'Own-account transfers'),
    h('p', { class: 'mut' }, 'Lets customers move money between their own personal accounts (checking ↔ savings) from the Accounts page, free of the transfer fee. Off by default. Paying anyone, including yourself by account number, is unaffected. You can always use it.'),
    h('div', { class: 'row' }, h('label', {}, on, ' On'), h('button', { class: 'pri', onclick: () => run(async () => {
      const r = await api('/admin/own-transfers', { method: 'PUT', body: { enabled: on.checked } });
      ctx.cfg.own_transfers = r.enabled; await render(); say('Saved.', true);
    }) }, 'Save')));
}

// Exchange feature flags, turned on in this order: linking, deposits, pulls, then secured loans.
const XFLAGS = [['enabled', 'Linking (and the Exchange tab)'], ['deposits', 'Send to the Exchange'], ['pulls', 'Withdraw from the Exchange'], ['secured_loans', 'TSE-secured loans and consents']];
async function adminExchangeBox() {
  const s = await api('/admin/exchange-settings');
  const checks = XFLAGS.map(([k, l]) => h('label', {}, h('input', { type: 'checkbox', value: k, checked: s[k] }), ' ', l, ' '));
  return h('div', { class: 'box' }, h('h2', {}, 'Exchange'),
    h('p', { class: 'mut' }, 'Moving money between BANK. and The Stock Exchange, and loans secured by TSE holdings. Each part is off until ticked here; the Exchange has its own switches too.'),
    !s.configured ? h('p', { class: 'err' }, 'Not configured on this server (BANK_EXCHANGE_API_URL and BANK_EXCHANGE_SECRET), so nothing reaches the Exchange.') : null,
    h('div', { class: 'row' }, checks, h('button', { class: 'pri', onclick: () => run(async () => {
      const body = Object.fromEntries(checks.map((l) => [l.firstChild.value, l.firstChild.checked]));
      ctx.cfg.exchange = await api('/admin/exchange-settings', { method: 'PUT', body }); await render(); say('Saved.', true);
    }) }, 'Save')));
}

// Loan products, including the Secured (TSE) one and its max loan-to-value. Saving asks for a code.
const LOAN_COLS = [['apr', 'APR %', { rate: true, width: '70px' }], ['min_amount', 'Min', {}], ['max_amount', 'Max', {}], ['min_term', 'Min mo', { width: '60px' }], ['max_term', 'Max mo', { width: '60px' }],
  ['origination_fee_pct', 'Fee %', { rate: true, width: '60px' }], ['late_fee', 'Late fee', { width: '70px' }], ['min_score', 'Min score', { width: '70px' }], ['auto_approve_score', 'Auto-approve at', { width: '80px' }],
  ['max_ltv', 'Max LTV %', { rate: true, width: '70px', nullable: true, ph: 'none' }]];
async function adminLoanProductsBox() {
  const products = await api('/admin/loan-products');
  const rows = products.map((p) => ({ ...p, on: h('input', { type: 'checkbox', checked: p.active }), inputs: Object.fromEntries(LOAN_COLS.map(([k, , o]) => [k, numIn(p[k], o)])) }));
  return h('div', { class: 'box' }, h('h2', {}, 'Loan products'),
    h('p', { class: 'mut' }, 'Terms for new applications (existing loans keep theirs). Max LTV applies to secured (TSE) products and must stay below 100% minus the Exchange\'s maintenance margin. Secured loans are never auto-approved.'),
    table([{ t: 'On', f: (p) => p.on }, { t: 'Product', f: (p) => p.name + (p.collateral_kind === 'tse' ? ' (TSE)' : '') }, ...LOAN_COLS.map(([k, t]) => ({ t, f: (p) => (k === 'max_ltv' && p.collateral_kind !== 'tse' ? '' : p.inputs[k]) })),
      { t: '', f: (p) => h('button', { class: 'pri', onclick: () => run(async () => {
        const body = { active: p.on.checked, ...Object.fromEntries(LOAN_COLS.filter(([k]) => k !== 'max_ltv' || p.collateral_kind === 'tse').map(([k, , o]) => [k, numOut(p.inputs[k], o)])) };
        for (const k of ['min_term', 'max_term', 'min_score', 'auto_approve_score']) body[k] = Number(body[k]);
        await api(`/admin/loan-products/${p.product_id}`, { method: 'PUT', body });
        await render(); say(`Saved ${p.name}.`, true);
      }) }, 'Save') }], rows));
}

async function adminPagesBox() {
  const p = await api('/admin/pages');
  const names = { cards: 'Cards', loans: 'Loans', business: 'Business', withdraw: 'Withdraw', support: 'Support', exchange: 'Exchange' };
  const checks = p.pages.map((k) => h('label', {}, h('input', { type: 'checkbox', value: k, checked: !p.disabled.includes(k) }), ' ', names[k] || k, ' '));
  return h('div', { class: 'box' }, h('h2', {}, 'Pages'),
    h('p', { class: 'mut' }, 'Unticked pages are hidden from customers and their API is switched off. Accounts, Security and Admin are always on. You still see every page.'),
    h('div', { class: 'row' }, checks, h('button', { class: 'pri', onclick: () => run(async () => {
      const r = await api('/admin/pages', { method: 'PUT', body: { disabled: checks.map((l) => l.firstChild).filter((c) => !c.checked).map((c) => c.value) } });
      ctx.cfg.disabled_pages = r.disabled; await render(); say('Pages saved.', true);
    }) }, 'Save')));
}

const PRODUCT_COLS = [
  ['interest_rate_apy', 'APY %', { rate: true }], ['daily_out_limit', 'Daily out limit', { nullable: true, ph: 'none' }],
  ['overdraft_limit', 'Overdraft limit', {}], ['overdraft_apr', 'Overdraft APR %', { rate: true }],
  ['monthly_fee', 'Monthly fee', {}], ['monthly_fee_waive_min', 'Waived at balance ≥', { nullable: true, ph: 'never' }],
  ['transfer_fee_flat', 'Transfer fee', {}], ['transfer_fee_pct', 'Transfer fee %', { rate: true }],
];
async function adminProductsBox() {
  const products = await api('/admin/products');
  return h('div', { class: 'box' }, h('h2', {}, 'Account products'),
    h('p', { class: 'mut' }, 'Terms for every account of a type. Rate and limit changes apply to existing accounts at once, except accounts given their own terms. Fees: the monthly fee is charged on the 1st for the month before; the transfer fee applies when paying someone else (moving money between your own accounts is free).'),
    table([{ t: 'Type', f: (p) => p.kind }, ...PRODUCT_COLS.map(([k, t]) => ({ t, f: (p) => p.inputs[k] })),
      { t: '', f: (p) => h('button', { class: 'pri', onclick: () => run(async () => {
        const body = Object.fromEntries(PRODUCT_COLS.map(([k, , o]) => [k, numOut(p.inputs[k], o)]));
        const r = await api(`/admin/products/${p.kind}`, { method: 'PUT', body });
        await render(); say(`Saved ${p.kind}. ${r.accounts_updated} account(s) updated.`, true);
      }) }, 'Save') }],
    products.map((p) => ({ ...p, inputs: Object.fromEntries(PRODUCT_COLS.map(([k, , o]) => [k, numIn(p[k], o)])) }))));
}

async function adminMethodsBox() {
  const methods = await api('/admin/withdrawal-methods');
  const rows = methods.map((m) => ({ ...m,
    on: h('input', { type: 'checkbox', checked: m.enabled }),
    lbl: h('input', { value: m.label || '', placeholder: m.key, maxlength: 40, style: 'width:130px' }),
    nt: h('input', { value: m.note || '', placeholder: 'shown to customers', maxlength: 200, style: 'width:180px' }),
    lo: numIn(m.min_amount, { ph: 'none' }), hi: numIn(m.max_amount, { ph: 'none' }),
    ff: numIn(m.fee_flat, { width: '70px' }), fp: numIn(m.fee_pct, { rate: true, width: '70px' }) }));
  return h('div', { class: 'box' }, h('h2', {}, 'Withdrawal methods'),
    h('p', { class: 'mut' }, 'Methods connected on this server. A disabled method disappears from the Withdraw page. The fee is added on top of the amount and refunded if the withdrawal fails.'),
    table([{ t: 'On', f: (m) => m.on }, { t: 'Method', f: (m) => m.key + (m.linked_minecraft ? ' (to linked Minecraft)' : '') }, { t: 'Name', f: (m) => m.lbl }, { t: 'Note', f: (m) => m.nt },
      { t: 'Min', f: (m) => m.lo }, { t: 'Max', f: (m) => m.hi }, { t: 'Fee', f: (m) => m.ff }, { t: 'Fee %', f: (m) => m.fp },
      { t: '', f: (m) => h('button', { class: 'pri', onclick: () => run(async () => {
        await api(`/admin/withdrawal-methods/${m.key}`, { method: 'PUT', body: { enabled: m.on.checked, label: m.lbl.value.trim() || null, note: m.nt.value.trim() || null,
          min_amount: numOut(m.lo, { nullable: true }), max_amount: numOut(m.hi, { nullable: true }), fee_flat: numOut(m.ff), fee_pct: numOut(m.fp, { rate: true }) } });
        await render(); say(`Saved ${m.label || m.key}.`, true);
      }) }, 'Save') }], rows));
}
