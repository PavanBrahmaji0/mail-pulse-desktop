'use strict';
const $ = s => document.querySelector(s);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const fmt = n => Number(n || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
const human = s => String(s ?? '').replaceAll('_', ' ');
const state = {tab: 'financial', data: null, accounts: {}, ctrl: null, es: null};

// ---------------- Helpers ----------------
async function api(path, {method = 'GET', json, form, signal} = {}) {
  const opts = {method, signal};
  if (json) Object.assign(opts, {headers: {'Content-Type': 'application/json'}, body: JSON.stringify(json)});
  if (form) opts.body = form;
  const r = await fetch(path, opts);
  const body = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof body.detail === 'string' ? body.detail : `Request failed (${r.status})`);
  return body;
}

function toast(msg, tone = 'ok', ms = 4000) {
  const el = Object.assign(document.createElement('div'), {className: `toast ${tone}`, textContent: msg});
  $('#toasts').append(el);
  setTimeout(() => el.remove(), ms);
}

const TONE = {
  High: 'err', anomaly: 'err', delayed: 'err', cancelled: 'err', security_alert: 'err', encrypted_failed: 'err', failed: 'err',
  Medium: 'warn', bill_due: 'warn', out_for_delivery: 'warn', subscription_change: 'warn', deadline: 'warn', action_required: 'warn',
  Low: 'ok', delivered: 'ok', credit: 'ok', success: 'ok',
  shipped: 'info', in_transit: 'info', ordered: 'info', debit: 'info', travel_booking: 'info', appointment: 'info',
};
const badge = v => v ? `<span class="badge ${TONE[v] || ''}">${esc(human(v))}</span>` : '';
const btn = (act, id, text, cls = 'ghost') => `<button type="button" class="btn sm ${cls}" data-act="${act}" data-id="${esc(id)}">${text}</button>`;
const sub = t => `<div class="muted">${t}</div>`;
const table = (heads, rows) =>
  `<div class="table-wrap"><table><thead><tr>${heads.map(h => `<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
const section = (title, body) => `<section class="panel section"><h3>${title}</h3>${body}</section>`;
const empty = msg => `<div class="panel empty"><div class="empty-icon">∅</div>${msg}</div>`;
const card = (title, meta, right, body, foot) => `
  <article class="panel card">
    <div class="card-top"><div><div class="title">${title}</div>${sub(meta)}</div>${right}</div>
    ${body}<div class="card-foot">${foot}</div>
  </article>`;

// ---------------- Tabs ----------------
const TABS = {
  financial: {label: 'Financial', count: 'financial_count', render: d => {
    const totals = Object.entries(d.totals_by_currency || {}).map(([cur, b]) =>
      `<div class="total"><span>${esc(cur)}</span><b>${fmt(b.due)}</b><small>due</small><b>${fmt(b.debit)}</b><small>debits</small><b class="ok">${fmt(b.credit)}</b><small>credits</small></div>`
    ).join('');
    const items = d.financial || [];
    return section('Currency totals', `<div class="totals">${totals || sub('No amounts extracted yet.')}</div>`) + (items.length
      ? section(`Transactions, bills &amp; alerts <span class="count">${items.length}</span>`, table(
        ['Date', 'Vendor', 'Type', 'Amount', 'Due', 'Account', 'Urgency', 'Summary', ''],
        items.map(f => `<tr>
          <td class="nowrap">${esc(f.event_date)}</td>
          <td><b>${esc(f.vendor)}</b> ${f.is_anomaly && f.change_type !== 'anomaly' ? badge('anomaly') : ''}</td>
          <td>${badge(f.change_type)}</td>
          <td class="num">${f.amount != null ? `${esc(f.currency || '')} ${fmt(f.amount)}` : '—'}</td>
          <td class="nowrap">${esc(f.due_date || '—')}</td>
          <td>${esc(f.account_name)}${f.account_last_4 ? sub(`••${esc(f.account_last_4)}`) : ''}</td>
          <td>${badge(f.urgency)}</td>
          <td class="wide">${esc(f.summary)}</td>
          <td>${btn('email', f.email_id, 'Open')}</td></tr>`)))
      : empty('No financial updates yet. Add an account in <b>Settings</b>, then <b>Scan emails</b>.'));
  }},
  deliveries: {label: 'Deliveries', count: 'deliveries_count', render: d => (d.deliveries || []).length
    ? `<div class="cards">${d.deliveries.map(x => card(esc(x.merchant), `${esc(x.event_date)} · ${esc(x.account_name)}`, badge(x.status),
        `<div>${esc(x.item_summary)}</div><div class="kv">${[
          x.carrier && `Carrier <b>${esc(x.carrier)}</b>`,
          x.tracking_number && `Tracking <code>${esc(x.tracking_number)}</code>`,
          x.expected_date && `Expected <b>${esc(x.expected_date)}</b>`].filter(Boolean).join('')}</div>`,
        `${x.tracking_url ? `<a href="${esc(x.tracking_url)}" target="_blank" rel="noopener">Track package ↗</a>` : '<span></span>'}${btn('email', x.email_id, 'Open email')}`)).join('')}</div>`
    : empty('No delivery or order updates for the current filters.')},
  important: {label: 'Action items', count: 'important_count', render: d => (d.important || []).length
    ? `<div class="cards">${d.important.map(i => card(esc(i.subject), `${esc(i.sender)} · ${esc(i.event_date)}`, badge(i.priority),
        `<div class="kv">${badge(i.kind)}${i.deadline ? `Deadline <b>${esc(i.deadline)}</b>` : ''}</div>
         ${i.action_required ? `<div><b>Action:</b> ${esc(i.action_required)}</div>` : ''}
         ${(i.takeaways || []).length ? `<ul class="takeaways">${i.takeaways.map(t => `<li>${esc(t)}</li>`).join('')}</ul>` : ''}`,
        `<span class="muted">${esc(i.account_name)}</span>${btn('email', i.email_id, 'Open email')}`)).join('')}</div>`
    : empty('No important or actionable emails for the current filters.')},
  pdfs: {label: 'PDFs', count: 'pdf_count', render: d => (d.pdfs || []).length
    ? section(`Extracted PDF attachments <span class="count">${d.pdfs.length}</span>`, table(
      ['File', 'Source email', 'Status', 'OCR', 'Summary', ''],
      d.pdfs.map(p => `<tr>
        <td><b>${esc(p.file_name)}</b>${sub(`${Math.round(p.size_bytes / 1024)} KB · ${esc(p.account_name)}`)}</td>
        <td>${esc(p.email_subject)}${sub(`${esc(p.sender_name)} · ${esc(p.received_date)}`)}</td>
        <td>${badge(p.status)}${p.unlocked_auto ? sub('auto-unlocked') : ''}${p.decrypt_failed ? `
          <form class="unlock" data-id="${esc(p.id)}"><input type="password" placeholder="PDF password" required><button class="btn sm primary">Unlock</button></form>` : ''}</td>
        <td class="nowrap">${p.page_count ? `${p.page_count}p · ${p.key_values_count} KV · ${p.tables_count} tbl` : '—'}</td>
        <td class="wide">${esc(p.summary || p.error || '—')}</td>
        <td class="nowrap">${btn('pdf', p.id, 'Inspect', '')}${btn('email', p.email_id, 'Email')}</td></tr>`)))
    : empty('No PDF attachments extracted yet.')},
  filtered: {label: 'Filtered', count: 'filtered_clutter', render: d => (d.filtered_emails || []).length
    ? section(`Filtered spam &amp; promotions <span class="count">${d.filtered_emails.length}</span>`, table(
      ['Date', 'Sender', 'Subject', 'Reason', ''],
      d.filtered_emails.map(e => `<tr><td class="nowrap">${esc(e.received_date)}</td><td>${esc(e.sender_name)}${sub(esc(e.account_name))}</td>
        <td class="wide">${esc(e.subject)}</td><td>${esc(e.filter_reason || 'Promotional')}</td><td>${btn('email', e.id, 'View')}</td></tr>`)))
    : empty('No spam or promotional clutter filtered yet.')},
};

const KPIS = [
  ['Emails cached', s => s.emails_scanned, s => `${s.relevant_emails} relevant · ${s.filtered_clutter} clutter`, '', null],
  ['Financial', s => s.financial_count, s => `${s.anomalies_count} anomaly alerts`, s => s.anomalies_count ? 'err' : 'info', 'financial'],
  ['Deliveries', s => s.deliveries_count, () => 'Orders & shipments', 'ok', 'deliveries'],
  ['Action items', s => s.important_count, () => 'Alerts, deadlines, bookings', 'warn', 'important'],
  ['PDFs', s => s.pdf_count, s => `${s.encrypted_pending} need a password`, s => s.encrypted_pending ? 'warn' : '', 'pdfs'],
];

function renderChrome() {
  const s = state.data?.stats || {};
  $('#kpis').innerHTML = KPIS.map(([lbl, val, note, tone, tab]) => {
    const attrs = tab ? `button type="button" data-act="tab" data-id="${tab}"` : 'div';
    return `<${attrs} class="panel kpi ${typeof tone === 'function' ? tone(s) : tone} ${tab === state.tab ? 'current' : ''}">
      <span class="lbl">${lbl}</span><span class="val">${val(s) ?? 0}</span><span class="muted">${esc(note(s))}</span></${tab ? 'button' : 'div'}>`;
  }).join('');
  $('#tabs').innerHTML = Object.entries(TABS).map(([k, t]) =>
    `<button type="button" role="tab" class="tab ${k === state.tab ? 'active' : ''}" aria-selected="${k === state.tab}" data-act="tab" data-id="${k}">
      ${t.label}<span class="chip">${s[t.count] ?? 0}</span></button>`).join('');
}

function render() {
  renderChrome();
  if (state.data) $('#panel').innerHTML = TABS[state.tab].render(state.data);
}

// ---------------- Data loading ----------------
async function loadDashboard() {
  state.ctrl?.abort();
  state.ctrl = new AbortController();
  const params = new URLSearchParams(Object.entries({
    account_id: $('#fAccount').value, category: $('#fCategory').value,
    date_from: $('#fFrom').value, date_to: $('#fTo').value, q: $('#fQuery').value.trim(),
  }).filter(([, v]) => v));
  try {
    state.data = await api('/api/dashboard?' + params, {signal: state.ctrl.signal});
  } catch (e) {
    if (e.name !== 'AbortError') toast(e.message, 'err');
    return;
  }
  const sel = $('#fAccount'), prev = sel.value;
  sel.innerHTML = '<option value="">All accounts</option>' +
    (state.data.accounts || []).map(a => `<option value="${esc(a.id)}">${esc(a.name)}</option>`).join('');
  sel.value = prev;
  render();
}

async function loadHealth(refresh = false) {
  try {
    const h = await api('/api/health' + (refresh ? '?refresh=1' : ''));
    const pill = (tone, text, extra = '') => `<span class="pill ${tone}"><i></i>${text}${extra}</span>`;
    $('#status').innerHTML = [
      pill(h.enabled_accounts_count ? 'ok' : 'warn', `${h.enabled_accounts_count}/${h.accounts_count} accounts`),
      h.ocria_nano_installed ? pill('ok', `OCRia v${esc(h.ocria_model?.version || '?')}`)
        : pill('warn', 'OCRia missing', ' <button type="button" data-act="pull">Install</button>'),
      h.ollama_available ? pill('ok', `AI · ${esc(h.ollama_model)}`) : pill('warn', 'AI offline · heuristics'),
    ].join('');
    if (h.scan?.status === 'running') { showProgress(h.scan); listenScan(); }
  } catch {
    $('#status').innerHTML = '<span class="pill err"><i></i>Backend offline</span>';
  }
}

const refreshAll = () => Promise.all([loadHealth(), loadDashboard()]);

// ---------------- Scan progress ----------------
function showProgress(s) {
  $('#progress').classList.remove('hidden');
  $('#btnScan').disabled = s.status === 'running';
  $('#progressStage').textContent = human(s.stage || 'working');
  $('#progressMsg').textContent = s.message || '';
  const pct = s.status === 'completed' ? 100 : s.total > 0 ? Math.max(6, Math.min(96, Math.round(s.done / s.total * 100))) : 8;
  $('#progressFill').style.width = `${pct}%`;
}

async function scanFinished(s) {
  $('#btnScan').disabled = false;
  setTimeout(() => $('#progress').classList.add('hidden'), 2500);
  const r = s.result;
  if (s.status === 'failed') toast(`Scan failed: ${s.error}`, 'err', 8000);
  else if (r) toast(`${r.emails_fetched} new · ${r.emails_cached_skipped} cached · ${r.emails_filtered} filtered${r.errors.length ? ` · ${r.errors.length} error(s): ${r.errors[0]}` : ''}`,
    r.errors.length ? 'warn' : 'ok', 7000);
  await refreshAll();
}

function listenScan() {
  state.es?.close();
  const es = state.es = new EventSource('/api/scan/events');
  es.onmessage = ev => {
    const s = JSON.parse(ev.data);
    showProgress(s);
    if (s.status !== 'running') { es.close(); state.es = null; scanFinished(s); }
  };
  es.onerror = () => { es.close(); state.es = null; pollScan(); };
}

async function pollScan() {
  const s = await api('/api/scan/status').catch(() => null);
  if (!s) return;
  showProgress(s);
  s.status === 'running' ? setTimeout(pollScan, 1000) : scanFinished(s);
}

// ---------------- Modals ----------------
const openModal = id => $(id).classList.remove('hidden');
const closeModals = () => document.querySelectorAll('.backdrop').forEach(m => m.classList.add('hidden'));

function showDetail(title, html, pdfHref) {
  $('#detailTitle').textContent = title;
  $('#detailBody').innerHTML = html;
  const link = $('#detailPdfLink');
  link.classList.toggle('hidden', !pdfHref);
  if (pdfHref) link.href = pdfHref;
  openModal('#detailModal');
}

async function viewEmail(id) {
  const e = await api(`/api/emails/${encodeURIComponent(id)}`);
  showDetail(e.subject || 'Email', `
    <dl class="meta"><dt>From</dt><dd>${esc(e.sender_name)} &lt;${esc(e.sender_email)}&gt;</dd>
      <dt>Date</dt><dd>${esc(e.received_at)}</dd><dt>Account</dt><dd>${esc(e.account_name)}</dd>
      <dt>Summary</dt><dd>${esc(e.summary)}</dd></dl>
    <h4>Content</h4><pre>${esc(e.body_text || '(No text body)')}</pre>`);
}

async function inspectPdf(id) {
  const {pdf: p, ocria: oc} = await api(`/api/pdfs/${encodeURIComponent(id)}/detail`);
  const href = `/api/pdfs/${encodeURIComponent(id)}/file`;
  if (!oc) return showDetail(p.file_name, `<p>${esc(p.error || 'No OCR output available.')}</p>`, href);
  const kv = Object.entries(oc.key_values || {});
  showDetail(p.file_name, `
    <dl class="meta"><dt>Email</dt><dd>${esc(p.email_subject)} · ${esc(p.sender_name)} · ${esc(p.received_date)}</dd>
      <dt>Summary</dt><dd>${esc(p.summary || '—')}</dd></dl>
    <h4>Key / value pairs (${kv.length})</h4>
    ${kv.length ? table(['Key', 'Value'], kv.map(([k, v]) => `<tr><td><b>${esc(k)}</b></td><td>${[].concat(v).map(esc).join('<br>')}</td></tr>`)) : sub('None detected.')}
    ${(oc.tables || []).map((t, i) => `<h4>Table ${i + 1} · page ${t.page}</h4>` +
      table(t.columns.map(esc), t.rows.map(r => `<tr>${t.columns.map(c => `<td>${esc(r[c])}</td>`).join('')}</tr>`))).join('')}
    <h4>Extracted text</h4><pre>${esc((oc.pages || []).map(pg => `--- Page ${pg.page} ---\n${pg.markdown || pg.text || ''}`).join('\n\n'))}</pre>`, href);
}

// ---------------- Settings & accounts ----------------
const F = {name: '#accName', provider: '#accProvider', email_address: '#accEmail', imap_host: '#accImapHost',
  imap_port: '#accImapPort', imap_username: '#accImapUser', imap_folder: '#accImapFolder',
  gmail_credentials_path: '#accGmailCred', gmail_token_path: '#accGmailToken'};

function toggleProvider() {
  const gmail = $('#accProvider').value === 'gmail';
  $('#imapFields').classList.toggle('hidden', gmail);
  $('#gmailFields').classList.toggle('hidden', !gmail);
}

async function loadAccounts() {
  const list = (await api('/api/accounts')).accounts || [];
  state.accounts = Object.fromEntries(list.map(a => [a.id, a]));
  $('#accountsList').innerHTML = list.map(a => `
    <div class="account">
      <div><b>${esc(a.name)}</b> ${badge(a.provider.toUpperCase())} ${a.enabled ? '' : '<span class="badge warn">disabled</span>'}
        ${sub(`${esc(a.email_address)} · last scan ${esc(a.last_scanned_at || 'never')}`)}
        ${a.last_error ? `<div class="error">${esc(a.last_error)}</div>` : ''}</div>
      <div class="form-actions">${btn('test', a.id, 'Test', '')}${btn('edit', a.id, 'Edit', '')}${btn('delete', a.id, 'Remove', 'danger')}</div>
    </div>`).join('') || sub('No accounts yet — add one below.');
}

function resetAccountForm() {
  $('#accountForm').reset();
  $('#accId').value = '';
  $('#accountFormTitle').textContent = 'Add email account';
  $('#accImapPass').placeholder = '16-char app password';
  $('#accCancelEdit').classList.add('hidden');
  toggleProvider();
}

function editAccount(id) {
  const a = state.accounts[id];
  $('#accId').value = a.id;
  for (const [k, sel] of Object.entries(F)) $(sel).value = a[k] ?? '';
  $('#accImapPass').value = '';
  $('#accImapPass').placeholder = a.has_password ? 'leave blank to keep' : 'app password';
  $('#accountFormTitle').textContent = `Edit: ${a.name}`;
  $('#accCancelEdit').classList.remove('hidden');
  toggleProvider();
  $('#accName').focus();
}

async function saveAccount() {
  const id = $('#accId').value;
  const payload = Object.fromEntries(Object.entries(F).map(([k, sel]) => [k, $(sel).value.trim()]));
  Object.assign(payload, {imap_port: Number(payload.imap_port || 993), imap_password: $('#accImapPass').value || null, enabled: true});
  await api(id ? `/api/accounts/${encodeURIComponent(id)}` : '/api/accounts', {method: id ? 'PUT' : 'POST', json: payload});
  toast('Account saved');
  resetAccountForm();
  await Promise.all([loadAccounts(), refreshAll()]);
}

const SETTINGS = {lookback_days: ['#setLookback', 14], max_emails_per_account: ['#setMaxEmails', 40], ocr_dpi: ['#setDpi', 300],
  ocr_backend: ['#setOcrBackend', 'ocria-nano'], ollama_model: ['#setOllamaModel', 'qwen2.5'],
  ollama_base_url: ['#setOllamaUrl', 'http://127.0.0.1:11434/v1']};

async function openSettings() {
  openModal('#settingsModal');
  const [, {settings: s}] = await Promise.all([loadAccounts(), api('/api/settings')]);
  for (const [k, [sel, def]] of Object.entries(SETTINGS)) $(sel).value = String(s[k] ?? def);
  $('#setPasswords').value = (s.pdf_passwords || []).join('\n');
  $('#setUnreadOnly').checked = !!s.unread_only;
  $('#setUseLlm').checked = s.use_llm !== false;
}

async function saveSettings() {
  const payload = Object.fromEntries(Object.entries(SETTINGS).map(([k, [sel, def]]) => {
    const v = $(sel).value.trim() || String(def);
    return [k, typeof def === 'number' ? Number(v) : v];
  }));
  Object.assign(payload, {
    pdf_passwords: [...new Set($('#setPasswords').value.split(/[\n,]+/).map(x => x.trim()).filter(Boolean))],
    unread_only: $('#setUnreadOnly').checked, use_llm: $('#setUseLlm').checked,
  });
  await api('/api/settings', {method: 'PUT', json: payload});
  toast('Settings saved locally');
  loadHealth(true);
}

// ---------------- Actions (event delegation) ----------------
async function busy(el, label, fn) {
  const orig = el?.innerHTML;
  if (el) { el.disabled = true; el.textContent = label; }
  try { return await fn(); } finally { if (el && el.isConnected) { el.disabled = false; el.innerHTML = orig; } }
}

const ACTIONS = {
  tab: id => { state.tab = id; render(); },
  email: viewEmail,
  pdf: inspectPdf,
  close: closeModals,
  settings: openSettings,
  cancelEdit: resetAccountForm,
  edit: editAccount,
  reset: () => { ['#fAccount', '#fCategory', '#fFrom', '#fTo', '#fQuery'].forEach(s => $(s).value = ''); loadDashboard(); },
  scan: async () => {
    $('#btnScan').disabled = true;
    try { showProgress((await api('/api/scan', {method: 'POST', json: {force_rescan: false}})).scan); listenScan(); }
    catch (e) { $('#btnScan').disabled = false; throw e; }
  },
  pull: (_, el) => busy(el, 'Installing…', async () => { await api('/api/models/pull', {method: 'POST'}); await loadHealth(); }),
  test: (id, el) => busy(el, 'Testing…', async () => toast((await api(`/api/accounts/${encodeURIComponent(id)}/test`, {method: 'POST'})).message)),
  delete: async id => {
    if (!confirm('Remove this account and its cached emails?')) return;
    await api(`/api/accounts/${encodeURIComponent(id)}`, {method: 'DELETE'});
    toast('Account removed');
    await Promise.all([loadAccounts(), refreshAll()]);
  },
  shortcut: (_, el) => busy(el, 'Creating…', async () => toast((await api('/api/shortcut/create', {method: 'POST'})).message)),
  clearCache: async () => {
    if (!confirm('Clear cached emails so the next scan re-processes them?')) return;
    await api('/api/cache/clear', {method: 'POST'});
    toast('Email cache cleared');
    await refreshAll();
  },
};

const run = p => Promise.resolve(p).catch(e => toast(e.message, 'err', 7000));

document.addEventListener('click', e => {
  const el = e.target.closest('[data-act]');
  if (el) return run(ACTIONS[el.dataset.act]?.(el.dataset.id, el));
  if (e.target.classList.contains('backdrop')) closeModals();
});

document.addEventListener('submit', e => {
  e.preventDefault();
  const f = e.target;
  if (f.id === 'accountForm') run(saveAccount());
  else if (f.id === 'settingsForm') run(saveSettings());
  else if (f.classList.contains('unlock')) {
    const fd = new FormData();
    fd.append('password', f.querySelector('input').value);
    run(busy(f.querySelector('button'), 'Unlocking…', async () => {
      await api(`/api/pdfs/${encodeURIComponent(f.dataset.id)}/unlock`, {method: 'POST', form: fd});
      toast('PDF unlocked and extracted');
      await loadDashboard();
    }));
  }
});

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') closeModals();
  else if (e.key === '/' && !/INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName)) { e.preventDefault(); $('#fQuery').focus(); }
});

let debounce;
$('#fQuery').addEventListener('input', () => { clearTimeout(debounce); debounce = setTimeout(loadDashboard, 250); });
['#fAccount', '#fCategory', '#fFrom', '#fTo'].forEach(s => $(s).addEventListener('change', loadDashboard));
$('#accProvider').addEventListener('change', toggleProvider);
renderChrome();
refreshAll();
