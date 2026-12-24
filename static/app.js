const $ = (selector) => document.querySelector(selector);
const state = { shipments: [], selected: null, conversationId: null, selectedCase: null, agentName: sessionStorage.getItem('delliveryAgent') || '' };
const languageNames = { english: 'English', hinglish: 'Hinglish', hindi: 'हिन्दी', tamil: 'தமிழ்' };
const statusNames = { ndr: 'Needs outreach', contacted: 'Contacted', pending_human: 'Needs human review', action_pending_tms: 'Action pending TMS', tms_action_failed: 'TMS action failed', reattempt_scheduled: 'Re-attempt scheduled', address_update_pending: 'Address update', prepaid_requested: 'Prepaid requested', delivered: 'Delivered · rescued', rto_confirmed: 'RTO confirmed', opted_out: 'Opted out' };
const money = (amount) => new Intl.NumberFormat('en-IN', { style: 'currency', currency: 'INR', maximumFractionDigits: 0 }).format(amount || 0);
const safe = (value) => String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
async function api(path, options = {}) {
  const response = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...options });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.detail || `Request failed (${response.status})`);
  return data;
}
function toast(message) { const el = $('#toast'); el.textContent = message; el.classList.add('show'); setTimeout(() => el.classList.remove('show'), 2600); }
function renderMetrics(metrics) {
  const cards = [
    ['Median time to resolve', metrics.time_to_resolve_minutes === null ? '—' : `${metrics.time_to_resolve_minutes}m`, 'Across completed conversations', '◷'],
    ['Customers contacted', metrics.contacted, `${metrics.contact_rate}% of eligible NDRs`, '↗'],
    ['Customer response rate', `${metrics.response_rate}%`, 'Of contacted customers', '↩'],
    ['Resolved outcomes', metrics.resolved, 'Confirmed TMS outcomes', '✓'],
    ['Rescued', metrics.rescued, `${metrics.rescue_rate}% of contacted${metrics.llm_cost_per_rescued_inr === null ? '' : ` · ₹${metrics.llm_cost_per_rescued_inr} AI / rescue`}`, '⌁'],
    ['Re-attempt success', `${metrics.reattempt_success_rate}%`, `${metrics.rescued} delivered / ${metrics.reattempt_scheduled} scheduled`, '↗'],
    ['RTO rate', `${metrics.rto_rate}%`, `${metrics.rto_confirmed} confirmed RTOs / ${metrics.total} NDRs`, '↘'],
  ];
  $('#metrics').innerHTML = cards.map(([label, value, note, icon]) => `<article class="metric-card"><span class="metric-icon">${icon}</span><div class="metric-label">${label}</div><div class="metric-value">${value}</div><div class="metric-note">${note}</div></article>`).join('');
  $('#nav-count').textContent = metrics.total - metrics.resolved;
}
function renderShipments(items) {
  state.shipments = items;
  $('#result-count').textContent = `Showing ${items.length} shipment${items.length === 1 ? '' : 's'}`;
  $('#shipment-rows').innerHTML = items.length ? items.map(s => {
    const sla = s.sla_breached ? '<span class="sla-badge breached">Over 30 min</span>' : s.sla_minutes_remaining === null ? '<span class="sla-badge">—</span>' : `<span class="sla-badge running">${s.sla_minutes_remaining} min left</span>`;
    const activityDate = s.last_activity ? new Date(s.last_activity) : null;
    const activity = activityDate && !Number.isNaN(activityDate.valueOf()) ? activityDate.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '—';
    return `<tr data-awb="${safe(s.awb)}"><td><div class="shipment-cell"><span class="shipment-icon">▱</span><span><strong>${safe(s.awb)}</strong><small>${safe(s.customer)} · ${safe(s.phone)}</small></span></div></td><td class="reason">${safe(s.reason)}</td><td>${safe(s.city)}<small class="table-subline">${safe(s.brand)}</small></td><td>${money(s.cod_amount)}</td><td><span class="status-pill ${safe(s.status)}">${safe(statusNames[s.status] || s.status)}</span></td><td><span class="lang-tag">${safe(languageNames[s.language] || s.language)}</span></td><td>${sla}</td><td class="agent-name">${safe(s.assigned_agent)}</td><td class="last-activity">${safe(activity)}</td><td class="row-arrow">›</td></tr>`;
  }).join('') : '<tr><td class="empty-row" colspan="10">No shipments match these filters.</td></tr>';
  document.querySelectorAll('#shipment-rows tr[data-awb]').forEach(row => row.addEventListener('click', () => openShipment(row.dataset.awb)));
}
function currentFilters() {
  const params = new URLSearchParams();
  const status = $('#status-filter').value, reason = $('#reason-filter').value, q = $('#search').value.trim();
  if (status !== 'all') params.set('status', status);
  if (reason !== 'all') params.set('reason', reason);
  if ($('#language-filter').value !== 'all') params.set('language', $('#language-filter').value);
  if ($('#brand-filter').value !== 'all') params.set('brand', $('#brand-filter').value);
  if ($('#start-date').value) params.set('start_date', $('#start-date').value);
  if ($('#end-date').value) params.set('end_date', $('#end-date').value);
  if (q) params.set('q', q);
  return params;
}
async function loadFilterOptions() {
  const data = await api('/api/filters');
  $('#language-filter').innerHTML = '<option value="all">All languages</option>' + data.languages.map(value => `<option value="${safe(value)}">${safe(languageNames[value] || value)}</option>`).join('');
  $('#brand-filter').innerHTML = '<option value="all">All brands</option>' + data.brands.map(value => `<option value="${safe(value === 'Unassigned' ? '__unassigned__' : value)}">${safe(value)}</option>`).join('');
}
async function loadTmsStatus() {
  const status = await api('/api/tms/status');
  const pill = $('#sync-status');
  if (status.mode !== 'remote') {
    pill.className = 'live-pill local';
    pill.innerHTML = `<i></i> AI ${status.llm_configured ? 'ready' : 'rules only'} · local TMS`;
    $('#sync-tms').disabled = true;
    $('#sync-tms').title = 'Configure remote TMS mode and verified contract values in .env';
  } else if (status.sync_configured) {
    if (status.connected === false) {
      pill.className = 'live-pill error';
      pill.innerHTML = `<i></i> TMS connection failed${status.last_error ? ` · ${safe(status.last_error)}` : ''}`;
    } else {
      pill.className = 'live-pill ready';
      pill.innerHTML = `<i></i> ${status.connected ? `TMS connected · ${status.records_fetched} NDRs` : 'Connecting to TMS'} · AI ${status.llm_configured ? 'ready' : 'rules only'}`;
    }
    $('#sync-tms').disabled = false;
    $('#sync-tms').title = 'Fetch NDR pages from the configured TMS';
  } else {
    pill.className = 'live-pill error';
    pill.innerHTML = `<i></i> ${status.connected === false ? 'TMS connection failed' : 'TMS contract incomplete'} · AI ${status.llm_configured ? 'ready' : 'rules only'}`;
    $('#sync-tms').disabled = true;
    $('#sync-tms').title = `Missing: ${status.missing_contract.join(', ')}`;
  }
}
async function loadShipments() {
  const data = await api(`/api/shipments?${currentFilters()}`);
  renderMetrics(data.metrics); renderShipments(data.items);
  $('#last-updated').textContent = `Updated ${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
}
async function refreshOperationalData() {
  try {
    await loadShipments();
    const queue = await api('/api/interventions');
    $('#case-count').textContent = queue.count;
    await loadTmsStatus();
  } catch (error) {
    $('#sync-status').className = 'live-pill error';
    $('#sync-status').textContent = 'Data refresh failed';
  }
}
function drawConversation(messages) {
  const area = $('#conversation-messages');
  if (!area) return;
  area.innerHTML = messages.length ? messages.map(m => `<div class="bubble ${m.sender === 'agent' || m.sender === 'operator' ? 'agent' : 'customer'}">${m.sender === 'operator' ? '<strong>Operator · </strong>' : ''}${safe(m.text)}<time>${new Date(m.created_at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</time></div>`).join('') : '<div class="empty-state">No messages yet. Start the rescue conversation.</div>';
  area.scrollTop = area.scrollHeight;
}
async function openShipment(awb) {
  const data = await api(`/api/shipments/${encodeURIComponent(awb)}`);
  state.selected = data; state.selectedCase = null; state.conversationId = data.conversation_id;
  $('.drawer-header .eyebrow').textContent = 'SHIPMENT DETAILS';
  $('#detail-awb').textContent = data.awb;
  const timeline = data.timeline.map(e => `<div class="timeline-event"><strong>${safe(e.text)}</strong><small>${new Date(e.created_at).toLocaleString()}</small>${Object.keys(e.details || {}).length ? `<div class="event-details">${safe(JSON.stringify(e.details))}</div>` : ''}</div>`).join('') || '<div class="empty-state">No events yet.</div>';
  const actions = data.human_takeover ? '<button class="secondary-button takeover-button" id="release-btn">↩ Resume automation</button>' : '<button class="secondary-button takeover-button" id="takeover-btn">◉ Take over conversation</button>';
  const chatPlaceholder = data.human_takeover ? 'Reply to customer as operator…' : 'Simulate a customer reply…';
  const chat = data.conversation_id ? `<div class="conversation" id="conversation-messages"></div><form class="chat-composer" id="chat-form"><input id="chat-input" placeholder="${chatPlaceholder}" autocomplete="off" required><button>Send</button></form>` : '<div class="empty-state">No conversation started yet.</div>';
  $('#drawer-content').innerHTML = `<div class="detail-meta"><div class="meta-card"><span>Customer</span><strong>${safe(data.customer)}</strong></div><div class="meta-card"><span>Phone · masked</span><strong>${safe(data.phone)}</strong></div><div class="meta-card"><span>Failure reason</span><strong>${safe(data.reason)}</strong></div><div class="meta-card"><span>Brand</span><strong>${safe(data.brand)}</strong></div><div class="meta-card"><span>Assigned agent</span><strong>${safe(data.assigned_agent)}</strong></div><div class="meta-card"><span>Language</span><strong>${safe(languageNames[data.language] || data.language)}</strong></div><div class="meta-card"><span>COD value</span><strong>${money(data.cod_amount)}</strong></div><div class="meta-card"><span>Shipment status</span><strong>${safe(statusNames[data.status] || data.status)}</strong></div></div><div class="drawer-actions">${actions}${!data.conversation_id ? '<button class="primary-button" id="start-chat">Start rescue chat</button>' : ''}</div><h3 class="section-title">Customer conversation</h3>${chat}<h3 class="section-title">Complete chronological event timeline</h3><div class="timeline">${timeline}</div>`;
  $('#drawer').classList.add('open'); $('#backdrop').classList.add('open');
  if (data.conversation_id) drawConversation(data.messages);
  $('#start-chat')?.addEventListener('click', startChat);
  $('#chat-form')?.addEventListener('submit', sendChat);
  $('#takeover-btn')?.addEventListener('click', () => changeTakeover('takeover'));
  $('#release-btn')?.addEventListener('click', () => changeTakeover('release'));
}
async function startChat() {
  try { const data = await api('/api/conversations', { method: 'POST', body: JSON.stringify({ awb: state.selected.awb }) }); state.conversationId = data.conversation_id; toast('Rescue conversation started'); await refreshDetail(); await loadShipments(); }
  catch (error) { toast(error.message); }
}
async function refreshDetail() { if (state.selected) await openShipment(state.selected.awb); }
async function sendChat(event) {
  event.preventDefault(); const input = $('#chat-input'); const text = input.value.trim(); if (!text || !state.conversationId) return;
  input.disabled = true;
  try {
    if (state.selected.human_takeover) await api(`/api/shipments/${state.selected.awb}/operator-messages`, { method: 'POST', body: JSON.stringify({ text }) });
    else await api(`/api/conversations/${state.conversationId}/messages`, { method: 'POST', body: JSON.stringify({ text }) });
    await refreshDetail(); await loadShipments();
  }
  catch (error) { toast(error.message); input.disabled = false; }
}
async function changeTakeover(action) {
  try {
    let body = {};
    if (action === 'takeover') {
      const name = window.prompt('Enter your agent name', state.agentName);
      if (!name || !name.trim()) return;
      state.agentName = name.trim(); sessionStorage.setItem('delliveryAgent', state.agentName);
      body = { agent: state.agentName };
    }
    await api(`/api/shipments/${state.selected.awb}/${action}`, { method: 'POST', body: JSON.stringify(body) });
    toast(action === 'takeover' ? `Assigned to ${state.agentName}` : 'Automation resumed'); await refreshDetail();
  }
  catch (error) { toast(error.message); }
}
async function openInterventions() {
  try {
    const data = await api('/api/interventions');
    state.interventions = data.items;
    $('#case-count').textContent = data.count;
    state.selected = null; state.selectedCase = null;
    $('.drawer-header .eyebrow').textContent = 'HUMAN TAKEOVER';
    $('#detail-awb').textContent = `${data.count} active case${data.count === 1 ? '' : 's'}`;
    const list = data.items.length ? `<div class="intervention-list">${data.items.map(item => `<article class="intervention-card" data-case-id="${item.id}"><div class="case-reason">${safe(item.status === 'claimed' ? 'Owned · ' + (item.assigned_agent || 'Agent') : 'Needs ownership')}</div><h3 class="section-title">${safe(item.awb)} <span class="table-subline">${safe(item.customer)}</span></h3><p>${safe(item.reason)}</p><small>${safe(item.brand)} · ${safe(item.city)} · Created ${new Date(item.created_at).toLocaleString()}</small></article>`).join('')}</div>` : '<div class="empty-interventions"><strong>No cases need intervention</strong>Cases will appear here only after a real escalation, repeated ambiguity, or TMS write failure.</div>';
    $('#drawer-content').innerHTML = `<p class="case-meta">Open escalations from real shipment conversations and TMS events.</p>${list}`;
    document.querySelectorAll('[data-case-id]').forEach(card => card.addEventListener('click', () => openInterventionCase(Number(card.dataset.caseId))));
    $('#drawer').classList.add('open'); $('#backdrop').classList.add('open');
  } catch (error) { toast(error.message); }
}
function renderCaseTimeline(events) {
  return events.map(event => `<div class="timeline-event"><strong>${safe(event.text)}</strong><small>${new Date(event.created_at).toLocaleString()}</small>${Object.keys(event.details || {}).length ? `<div class="event-details">${safe(JSON.stringify(event.details))}</div>` : ''}</div>`).join('') || '<div class="empty-state">No shipment events recorded.</div>';
}
async function openInterventionCase(caseId) {
  const item = (state.interventions || []).find(candidate => candidate.id === caseId);
  if (!item) return;
  state.selectedCase = item;
  $('.drawer-header .eyebrow').textContent = 'HUMAN INTERVENTION';
  $('#detail-awb').textContent = `${item.awb} · Case #${item.id}`;
  const owner = item.assigned_agent || 'Unassigned';
  const ownsCase = item.status === 'claimed' && item.assigned_agent === state.agentName;
  const actions = item.status === 'open'
    ? '<button class="primary-button" id="claim-case">Take ownership</button>'
    : ownsCase
      ? '<button class="secondary-button" id="resolve-case">Mark resolved</button><button class="secondary-button" id="close-case">Close case</button>'
      : `<span class="case-meta">Owned by ${safe(owner)}${state.agentName ? '' : ' · take ownership by entering your agent name'}</span>`;
  const conversation = item.messages.length
    ? `<div class="conversation" id="conversation-messages"></div>${ownsCase ? '<form class="chat-composer" id="case-reply-form"><input id="case-reply" placeholder="Reply to customer as assigned agent…" autocomplete="off" required><button>Send</button></form>' : ''}`
    : '<div class="empty-interventions">No conversation is attached to this case.</div>';
  $('#drawer-content').innerHTML = `<div class="detail-meta"><div class="meta-card"><span>Escalation reason</span><strong>${safe(item.reason)}</strong></div><div class="meta-card"><span>Case status</span><strong>${safe(item.status)}</strong></div><div class="meta-card"><span>Customer</span><strong>${safe(item.customer)}</strong></div><div class="meta-card"><span>Brand / location</span><strong>${safe(item.brand)} · ${safe(item.city)}</strong></div><div class="meta-card"><span>Assigned agent</span><strong>${safe(owner)}</strong></div><div class="meta-card"><span>Escalated</span><strong>${new Date(item.created_at).toLocaleString()}</strong></div></div><div class="case-actions">${actions}</div><h3 class="section-title">Conversation history</h3>${conversation}<h3 class="section-title">Chronological shipment events</h3><div class="timeline">${renderCaseTimeline(item.timeline)}</div><button class="secondary-button" id="back-to-cases">← Back to intervention queue</button>`;
  if (item.messages.length) drawConversation(item.messages);
  $('#claim-case')?.addEventListener('click', () => claimCase(item.id));
  $('#resolve-case')?.addEventListener('click', () => finishCase(item.id, 'resolve'));
  $('#close-case')?.addEventListener('click', () => finishCase(item.id, 'close'));
  $('#case-reply-form')?.addEventListener('submit', sendCaseReply);
  $('#back-to-cases').addEventListener('click', openInterventions);
}
async function claimCase(caseId) {
  const name = window.prompt('Enter your agent name', state.agentName);
  if (!name || !name.trim()) return;
  try {
    state.agentName = name.trim(); sessionStorage.setItem('delliveryAgent', state.agentName);
    await api(`/api/interventions/${caseId}/claim`, { method: 'POST', body: JSON.stringify({ agent: state.agentName }) });
    toast('Case assigned to you'); await reloadInterventionsAndCase(caseId);
  } catch (error) { toast(error.message); }
}
async function finishCase(caseId, action) {
  const note = window.prompt(action === 'resolve' ? 'Resolution note (optional)' : 'Closure note (optional)', '');
  if (note === null) return;
  try {
    await api(`/api/interventions/${caseId}/${action}`, { method: 'POST', body: JSON.stringify({ note }) });
    toast(action === 'resolve' ? 'Case resolved' : 'Case closed'); await openInterventions();
  } catch (error) { toast(error.message); }
}
async function reloadInterventionsAndCase(caseId) {
  const data = await api('/api/interventions'); state.interventions = data.items;
  const item = data.items.find(candidate => candidate.id === caseId);
  if (item) await openInterventionCase(caseId); else await openInterventions();
}
async function sendCaseReply(event) {
  event.preventDefault();
  const text = $('#case-reply').value.trim();
  if (!text || !state.selectedCase) return;
  try {
    await api(`/api/shipments/${encodeURIComponent(state.selectedCase.awb)}/operator-messages`, { method: 'POST', body: JSON.stringify({ text }) });
    await reloadInterventionsAndCase(state.selectedCase.id);
  } catch (error) { toast(error.message); }
}
function closeDrawer() { $('#drawer').classList.remove('open'); $('#backdrop').classList.remove('open'); }
$('#refresh').addEventListener('click', () => loadShipments().then(() => toast('Shipment list updated')).catch(e => toast(e.message)));
$('#search').addEventListener('input', () => { clearTimeout(window.searchTimer); window.searchTimer = setTimeout(() => loadShipments().catch(e => toast(e.message)), 200); });
$('#status-filter').addEventListener('change', () => loadShipments().catch(e => toast(e.message)));
$('#reason-filter').addEventListener('change', () => loadShipments().catch(e => toast(e.message)));
$('#language-filter').addEventListener('change', () => loadShipments().catch(e => toast(e.message)));
$('#brand-filter').addEventListener('change', () => loadShipments().catch(e => toast(e.message)));
$('#start-date').addEventListener('change', () => loadShipments().catch(e => toast(e.message)));
$('#end-date').addEventListener('change', () => loadShipments().catch(e => toast(e.message)));
$('#export-shipments').addEventListener('click', () => { window.location.href = `/api/export.csv?kind=shipments&${currentFilters()}`; });
$('#export-metrics').addEventListener('click', () => { window.location.href = `/api/export.csv?kind=metrics&${currentFilters()}`; });
$('#sync-tms').addEventListener('click', async () => {
  const adminKey = window.prompt('Enter the configured TMS sync admin key');
  if (!adminKey) return;
  try {
    const result = await api('/api/tms/sync', { method: 'POST', headers: { 'X-Admin-Key': adminKey } });
    await loadFilterOptions(); await loadShipments();
    toast(`TMS sync complete · ${result.fetched} records fetched`);
  } catch (error) { toast(error.message); }
});
$('#close-drawer').addEventListener('click', closeDrawer); $('#backdrop').addEventListener('click', closeDrawer);
$('#nav-takeover').addEventListener('click', openInterventions);
loadFilterOptions().then(async () => { await loadShipments(); const queue = await api('/api/interventions'); $('#case-count').textContent = queue.count; }).catch(error => toast(error.message));
loadTmsStatus().catch(() => { $('#sync-status').textContent = 'TMS status unavailable'; });
window.setInterval(refreshOperationalData, 30000);
