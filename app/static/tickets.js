// Support tickets: the customer Support tab and the admin Tickets sub-tab. Tickets opened from
// #bank_support on Discord show up here too (the private thread and this page are the same
// conversation). Everything from the server goes in via h() (textContent).
import { h, fmt, when, api, say, run, table, qs, pager } from './lib.js';

const row = (...c) => h('div', { class: 'row' }, ...c);
const box = (title, ...kids) => h('div', { class: 'box' }, h('h2', {}, title), ...kids);
const ts = (v) => (v ? when(v) : '');
const label = (s) => String(s || '').replace(/_/g, ' ');
const kv = (pairs) => table([{ t: 'Field', f: (r) => r[0] }, { t: 'Value', f: (r) => r[1] }], pairs);
let meta = null;
const getMeta = async () => (meta ||= await api('/api/support/meta'));
const catLabel = (v) => meta?.categories.find((c) => c.value === v)?.label || v;

// One message per line; staff and system lines look different from the opener's.
function thread(msgs) {
  return h('div', { class: 'tickets-thread' }, msgs.map((m) => h('div', { class: `tmsg ${m.role}` },
    h('div', { class: 'mut' }, m.role === 'system' ? '⚙️ ' : m.role === 'admin' ? '🛠️ Support · ' : '', m.author || '', ' · ', ts(m.created)),
    h('div', { style: 'white-space:pre-wrap' }, m.body))));
}

function replyBox(post) {
  const ta = h('textarea', { rows: 3, placeholder: 'Write a reply…', maxlength: 4000, style: 'width:100%' });
  return h('div', {}, ta, row(h('button', { class: 'pri', onclick: () => run(async () => {
    if (!ta.value.trim()) throw new Error('Write something first.');
    await post(ta.value); ta.value = '';
  }, 'Reply sent.') }, 'Send')));
}

// ------------------------------------------------------------------------------ customer
let mine = { open: null, offset: 0 };

export async function supportView({ render, me }) {
  await getMeta();
  if (mine.open) return ticketDetail(render);
  const list = await api('/api/support/tickets' + qs({ offset: mine.offset, limit: 50 }));
  return h('div', {}, newTicketBox(render, me), box('Your tickets',
    table([{ t: 'Ticket', f: (t) => h('a', { href: '#', onclick: (e) => { e.preventDefault(); mine.open = t.ticket_id; render(); } }, t.ticket_id) },
      { t: 'Subject', f: (t) => t.subject }, { t: 'Category', f: (t) => catLabel(t.category) },
      { t: 'Status', f: (t) => label(t.status) }, { t: 'From', f: (t) => t.source }, { t: 'Updated', f: (t) => ts(t.updated) }], list.rows),
    list.total > 50 ? pager({ prev: mine.offset ? () => { mine.offset -= 50; render(); } : null,
      next: mine.offset + 50 < list.total ? () => { mine.offset += 50; render(); } : null, prevText: 'Previous', nextText: 'Next' }) : null));
}

function newTicketBox(render, me) {
  if (!me.discord) return box('Open a ticket', h('p', { class: 'mut' }, 'Sign in with Discord to open a ticket, or open one from #bank_support on the Discord server.'));
  const cat = h('select', {}, meta.categories.map((c) => h('option', { value: c.value }, c.label)));
  const pri = h('select', {}, meta.priorities.map((p) => h('option', { value: p, selected: p === 'normal' }, label(p))));
  const subject = h('input', { placeholder: 'subject', maxlength: 150, style: 'flex:1' });
  const body = h('textarea', { rows: 5, placeholder: 'What happened? Include any relevant details.', maxlength: 4000, style: 'width:100%' });
  return box('Open a ticket',
    h('p', { class: 'mut' }, 'Staff answer here and in a private thread in #bank_support on Discord. You can reply in either place.'),
    row(cat, pri, subject), body,
    row(h('button', { class: 'pri', onclick: () => run(async () => {
      const t = await api('/api/support/tickets', { body: { category: cat.value, priority: pri.value, subject: subject.value, body: body.value } });
      mine.open = t.ticket_id; await render(); say(`Ticket ${t.ticket_id} opened.`, true);
    }) }, 'Open ticket')));
}

async function ticketDetail(render) {
  const back = h('button', { onclick: () => { mine.open = null; render(); } }, 'All tickets');
  let t;
  try { t = await api(`/api/support/tickets/${encodeURIComponent(mine.open)}`); }
  catch (e) { mine.open = null; return box('Ticket', h('p', { class: 'err' }, e.message), row(back)); }
  const closed = t.status === 'closed';
  return h('div', {},
    box(`${t.ticket_id}: ${t.subject}`,
      kv([['Status', label(t.status)], ['Category', catLabel(t.category)], ['Priority', label(t.priority)], ['Opened', ts(t.created)],
        ...(t.pending_close_at ? [['Closing', `${ts(t.pending_close_at)} (reply to keep it open)`]] : [])]),
      row(back, closed ? null : h('button', { class: 'danger', onclick: () => { if (confirm('Close this ticket?')) run(async () => { await api(`/api/support/tickets/${t.ticket_id}/close`, { body: {} }); render(); }, 'Ticket closed.'); } }, 'Close ticket'))),
    box('Conversation', thread(t.messages),
      closed ? h('p', { class: 'mut' }, 'This ticket is closed. Open a new one if you need more help.')
        : replyBox(async (b) => { await api(`/api/support/tickets/${t.ticket_id}/messages`, { body: { body: b } }); await render(); })));
}

// ------------------------------------------------------------------------------ admin
const st = { f: { q: '', status: '', category: '', priority: '', assigned: '', sort: '' }, offset: 0, open: null };
const PAGE = 50;

// ctx: { render, me, openCustomer, filterRow, opts } from admin.js
export async function ticketsSub(ctx) {
  await getMeta();
  if (st.open) return ticketAdminDetail(ctx);
  const { render, filterRow, opts } = ctx;
  const admins = await api('/admin/support/admins');
  const r = await api('/admin/support/tickets' + qs({ ...st.f, offset: st.offset, limit: PAGE }));
  const apply = () => { st.offset = 0; render(); };
  return [
    box('Support tickets',
      filterRow(st.f, [['q', 'search id / subject / user / text'], ['status', 'status', opts(meta.statuses.map((s) => [s, label(s)]), 'not closed')],
        ['category', 'category', opts(meta.categories.map((c) => [c.value, c.label]), 'any category')],
        ['priority', 'priority', opts(meta.priorities, 'any priority')],
        ['assigned', 'assignee', [['', 'anyone'], ['none', 'unassigned'], ...admins.map((a) => [a.customer_id, '@' + a.handle])]],
        ['sort', 'sort', [['', 'recently updated'], ['priority', 'priority'], ['-created', 'newest'], ['created', 'oldest'], ['updated', 'least recently updated']]]], apply),
      table([
        { t: 'Ticket', f: (t) => h('a', { href: '#', onclick: (e) => { e.preventDefault(); st.open = t.ticket_id; render(); } }, t.ticket_id) },
        { t: 'Subject', f: (t) => t.subject }, { t: 'User', f: (t) => (t.customer_handle ? `@${t.customer_handle}` : `${t.opener_name} (no account)`) },
        { t: 'Category', f: (t) => catLabel(t.category) }, { t: 'Priority', f: (t) => t.priority, cls: (t) => (t.priority === 'urgent' || t.priority === 'high' ? 'neg' : '') },
        { t: 'Status', f: (t) => label(t.status) + (t.pending_close_at ? ' ⏳' : '') }, { t: 'Assigned', f: (t) => (t.assigned_handle ? '@' + t.assigned_handle : '') },
        { t: 'From', f: (t) => t.source }, { t: 'Updated', f: (t) => ts(t.updated) }], r.rows),
      pager({ prev: st.offset > 0 ? () => { st.offset = Math.max(0, st.offset - PAGE); render(); } : null,
        next: st.offset + r.rows.length < r.total ? () => { st.offset += PAGE; render(); } : null,
        info: r.rows.length ? `${st.offset + 1}–${st.offset + r.rows.length} of ${r.total}` : '', prevText: 'Previous', nextText: 'Next' })),
    await bansBox(render),
  ];
}

async function ticketAdminDetail({ render, me, openCustomer }) {
  const back = h('button', { onclick: () => { st.open = null; render(); } }, 'All tickets');
  let t, admins;
  try { [t, admins] = await Promise.all([api(`/admin/support/tickets/${encodeURIComponent(st.open)}`), api('/admin/support/admins')]); }
  catch (e) { return [box('Ticket', h('p', { class: 'err' }, e.message), row(back, h('button', { onclick: () => render() }, 'Try again')))]; }
  const patch = (body, ok) => run(async () => { await api(`/admin/support/tickets/${t.ticket_id}`, { method: 'PATCH', body }); await render(); say(ok, true); });
  const status = h('select', { onchange: () => patch({ status: status.value }, 'Status changed.') }, meta.statuses.map((s) => h('option', { value: s, selected: s === t.status }, label(s))));
  const priority = h('select', { onchange: () => patch({ priority: priority.value }, 'Priority changed.') }, meta.priorities.map((p) => h('option', { value: p, selected: p === t.priority }, label(p))));
  const assignee = h('select', { onchange: () => patch({ assigned_admin_id: assignee.value }, 'Assignee changed.') },
    h('option', { value: '' }, 'unassigned'), admins.map((a) => h('option', { value: a.customer_id, selected: a.customer_id === t.assigned_admin_id }, '@' + a.handle)));
  const closed = t.status === 'closed';
  return [
    box(`${t.ticket_id}: ${t.subject}`,
      kv([['User', `${t.opener_name} · Discord ${t.opener_discord_id}`], ['Bank customer', t.customer_handle ? `@${t.customer_handle}` : 'none (no bank account)'],
        ['Category', catLabel(t.category)], ['From', t.source], ['Opened', ts(t.created)], ['Updated', ts(t.updated)],
        ['Discord thread', t.has_thread ? 'yes' : 'none'], ...(t.pending_close_at ? [['Closing', `${ts(t.pending_close_at)} (by ${t.pending_close_by})`]] : [])]),
      row('Status', status, 'Priority', priority, 'Assigned', assignee),
      row(back, t.assigned_admin_id === me.customer_id ? null : h('button', { onclick: () => patch({ assigned_admin_id: me.customer_id }, 'Assigned to you.') }, 'Assign to me'),
        h('button', { class: 'danger', onclick: () => { const reason = prompt(`Ban ${t.opener_name} from opening tickets? Reason:`); if (reason !== null) run(async () => { await api('/admin/support/bans', { body: { discord_id: t.opener_discord_id, reason } }); await render(); }, 'Banned.'); } }, 'Ban user'))),
    box('Conversation', thread(t.messages),
      closed ? h('p', { class: 'mut' }, 'Closed.') : replyBox(async (b) => { await api(`/admin/support/tickets/${t.ticket_id}/messages`, { body: { body: b } }); await render(); })),
    snapshotBox(t, render, openCustomer),
  ];
}

function snapshotBox(t, render, openCustomer) {
  const s = t.snapshot || {};
  const refresh = h('button', { onclick: () => run(async () => { await api(`/admin/support/tickets/${t.ticket_id}/snapshot`, { body: {} }); await render(); }, 'Snapshot refreshed.') }, 'Refresh');
  if (!s.linked) return box('Account snapshot', h('p', { class: 'mut' }, 'This person has no bank account (or had none when the snapshot was taken).'), row(refresh));
  const p = s.profile || {};
  const accts = Array.isArray(s.accounts) ? s.accounts : [];
  return box('Account snapshot',
    h('p', { class: 'mut' }, `Taken ${ts(s.captured_at)}.`, s.error ? ` ${s.error}.` : ''),
    kv([['Customer', `@${p.handle || ''}`], ['Status', p.status || ''], ['Since', ts(p.created)],
      ['Minecraft', s.minecraft?.mc_username || 'not linked'], ['Loans', String((s.loans || []).length)],
      ['Cards', String((s.cards || []).length)], ['Withdrawals (recent)', String((s.withdrawals || []).length)]]),
    accts.length ? table([{ t: 'Account', f: (a) => `${a.owner_kind || ''} · ${a.kind || ''}` + (a.nickname ? ` · ${a.nickname}` : '') },
      { t: 'Number', f: (a) => a.number || '' }, { t: 'Status', f: (a) => a.status || '' },
      { t: 'Balance', n: 1, f: (a) => (a.balance == null ? '' : fmt(a.balance)) }, { t: 'Available', n: 1, f: (a) => (a.available == null ? '' : fmt(a.available)) }], accts) : null,
    row(refresh, p.customer_id ? h('button', { onclick: () => openCustomer(p.customer_id) }, 'Open customer') : null));
}

async function bansBox(render) {
  const bans = await api('/admin/support/bans');
  const id = h('input', { placeholder: 'Discord id' }), reason = h('input', { placeholder: 'reason' });
  return box('Ticket bans',
    table([{ t: 'Discord id', f: (b) => b.discord_id }, { t: 'Reason', f: (b) => b.reason }, { t: 'By', f: (b) => (b.banned_by ? '@' + b.banned_by : '') },
      { t: 'Since', f: (b) => ts(b.banned) },
      { t: '', f: (b) => h('button', { onclick: () => run(async () => { await api(`/admin/support/bans/${b.discord_id}`, { method: 'DELETE' }); await render(); }, 'Ban lifted.') }, 'lift') }], bans),
    row(id, reason, h('button', { class: 'danger', onclick: () => run(async () => { await api('/admin/support/bans', { body: { discord_id: id.value.trim(), reason: reason.value } }); await render(); }, 'Banned.') }, 'Ban')));
}
