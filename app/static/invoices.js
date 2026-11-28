// Business tab > Invoices (admins only for now): issue signed, payable invoices from the selected
// business, with receiver details imported from the DemocracyCraft company docket. Everything from the server goes in via h().
import { h, fmt, when, api, say, run, table } from './lib.js';

const box = (title, ...kids) => h('div', { class: 'box' }, h('h2', {}, title), ...kids);
const row = (...c) => h('div', { class: 'row' }, ...c);

const toBase64 = (buf) => { let s = ''; const b = new Uint8Array(buf); for (let i = 0; i < b.length; i += 0x8000) s += String.fromCharCode(...b.subarray(i, i + 0x8000)); return btoa(s); };

export async function invoicesBoxes({ render, org: cur }) {
  const issuer = cur.org_id;
  const [orgs, invoices] = await Promise.all([api('/admin/invoices/orgs'), api(`/admin/invoices?org_id=${issuer}`)]);
  const org = orgs.find((o) => o.org_id === issuer);
  const file = h('input', { type: 'file', accept: 'image/png,image/jpeg' });
  const issuerBox = box(`Invoice logo for ${cur.name}`, h('p', { class: 'mut' }, org?.has_logo ? 'A logo is set and shows on this business\'s invoices.' : 'No logo yet.'),
    row(file, h('button', { onclick: () => run(async () => {
      const f = file.files[0]; if (!f) throw new Error('Choose a PNG or JPEG (up to 256 KB).');
      await api(`/admin/orgs/${issuer}/logo`, { body: { data: toBase64(await f.arrayBuffer()) } }); render();
    }, 'Logo saved.') }, 'Upload logo')));

  const url = h('input', { placeholder: 'https://www.democracycraft.net/threads/…', style: 'width:360px' });
  const f = { name: h('input', { placeholder: 'receiver (entity name)' }), firm: h('input', { placeholder: 'in-game firm' }), no: h('input', { placeholder: 'docket no. e.g. DOC-CO-0132' }),
    kind: h('input', { placeholder: 'type of firm' }), contact: h('input', { placeholder: 'legal correspondence designee' }), addr: h('input', { placeholder: 'address (manual)' }), docket: h('input', { type: 'hidden' }) };
  const lines = h('textarea', { rows: 4, style: 'width:100%', placeholder: 'description | qty | unit price\nConsulting | 2 | 150' });
  const due = h('input', { type: 'date' }), notes = h('input', { placeholder: 'notes (optional)', style: 'width:260px' }), billTo = h('input', { placeholder: 'only this @handle/account may pay (optional)' });
  const stat = h('p', { class: 'mut' });
  let imp = {}; // last import, for the fields that have no input of their own
  const fetchDocket = () => run(async () => {
    const d = imp = await api('/admin/invoices/docket', { body: { url: url.value } });
    stat.textContent = d.status ? `Docket status: ${d.status}${d.status === 'Ongoing' ? '' : '. Not active, check this company before invoicing.'}${d.licence ? ` · Licensed as ${d.licence}` : ''}` : '';
    stat.className = d.status && d.status !== 'Ongoing' ? 'err' : 'mut';
    f.name.value = d.entity_name || ''; f.firm.value = d.ingame_firm || ''; f.no.value = d.docket_no || f.no.value;
    f.kind.value = d.firm_type || ''; f.contact.value = d.designee || ''; f.docket.value = d.url || '';
  }, 'Imported. Check the fields, then save.');
  const parseLines = () => lines.value.split('\n').map((l) => l.trim()).filter(Boolean).map((l) => { const [description, qty, unit_price] = l.split('|').map((x) => x.trim()); return { description, qty: qty || '1', unit_price }; });
  const create = () => run(async () => {
    const details = {}; if (f.kind.value) details['Type of firm'] = f.kind.value; if (f.contact.value) details['Correspondence'] = f.contact.value; if (f.addr.value) details['Address'] = f.addr.value; if (imp.licence) details['Licence'] = imp.licence; if (imp.owner) details['Owner'] = imp.owner;
    await api('/admin/invoices', { body: { org_id: issuer, receiver: { name: f.name.value || null, firm: f.firm.value || null, docket_no: f.no.value || null, docket_url: f.docket.value || null, details },
      lines: parseLines(), due: due.value || null, notes: notes.value || null, bill_to: billTo.value || null } });
    render();
  }, 'Draft saved. Sign it below to issue it.');
  const form = box(`New invoice from ${cur.name}`, row('Company docket', url, h('button', { onclick: fetchDocket }, 'Fetch details')), stat,
    row(f.name, f.firm, f.no), row(f.kind, f.contact, f.addr), h('p', { class: 'mut' }, 'Line items, one per row:'), lines, row('Due', due, notes, billTo),
    row(h('button', { class: 'pri', onclick: create }, 'Save draft')));

  const list = box('Invoices (admin only)', table([
    { t: '#', f: (i) => i.number }, { t: 'To', f: (i) => i.receiver.name || '' }, { t: 'From', f: (i) => i.from },
    { t: 'Amount', n: 1, f: (i) => fmt(i.amount) }, { t: 'Status', f: (i) => i.status },
    { t: 'Signed', f: (i) => (i.signature ? `${i.signature.name}, ${when(i.signature.ts)}` : '') },
    { t: '', f: (i) => h('span', {}, h('a', { href: i.link, target: '_blank' }, 'open'), ' ',
      i.status === 'draft' ? h('button', { class: 'pri', onclick: () => run(async () => { const n = prompt('Type your full name to sign this invoice'); if (!n) return; await api(`/admin/invoices/${i.invoice_id}/sign`, { body: { name: n } }); render(); }, 'Signed and issued.') }, 'sign') : '', ' ',
      i.signature ? h('button', { onclick: () => run(async () => { const v = await api(`/admin/invoices/${i.invoice_id}/verify`); say(v.valid ? 'Seal matches the invoice.' : 'SEAL DOES NOT MATCH: the invoice changed after signing.', v.valid); }) }, 'verify') : '', ' ',
      ['draft', 'open'].includes(i.status) ? h('button', { class: 'danger', onclick: () => { if (confirm(`Void ${i.number}?`)) run(async () => { await api(`/admin/invoices/${i.invoice_id}/void`, { body: {} }); render(); }); } }, 'void') : '') },
  ], invoices));
  return [issuerBox, form, list];
}
