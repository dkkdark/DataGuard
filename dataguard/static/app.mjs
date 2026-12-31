import * as render from './renderers.mjs';

const byId = id => document.getElementById(id);
const views = ['overview', 'incidents', 'quality', 'benchmark', 'comparison'];
const state = { snapshot: null, incidentId: null, nodeId: null, templateId: null, receipt: null, busy: false, view: 'overview' };
const mutationControls = ['btn-break-pipeline', 'btn-run-monitor', 'btn-reset-pipeline', 'btn-upload-csv', 'btn-dry-run', 'btn-approve-apply', 'template-select', 'clock-offset-select', 'toggle-ollama', 'fault-select', 'csv-file-input'];
const disabledBefore = new Map();
const invalidatedApprovals = new Set();
const invalidationKey = 'dataguard.invalidatedApprovals';
try {
  const saved = JSON.parse(sessionStorage.getItem(invalidationKey) || '[]');
  if (Array.isArray(saved)) for (const id of saved) if (typeof id === 'string') invalidatedApprovals.add(id);
} catch { /* Session storage is optional. */ }
function invalidateApproval(id, invalid = true) {
  if (!id) return;
  if (invalid) invalidatedApprovals.add(id);
  else invalidatedApprovals.delete(id);
  try { sessionStorage.setItem(invalidationKey, JSON.stringify([...invalidatedApprovals])); } catch { /* Keep the in-memory restriction. */ }
}
let detailGeneration = 0;
let pendingDetail = null;
let snapshotUnverified = false;

function approvalRestriction() {
  if (pendingDetail?.id === state.incidentId) return 'Verifying incident details before approval.';
  if (snapshotUnverified) return 'Pipeline state could not be verified. Recheck monitoring or reload before approval.';
  if (invalidatedApprovals.has(state.incidentId)) return 'Approval was cleared. Run the sandbox again before applying a repair.';
  return '';
}
function focusTarget(element) {
  if (!element || element === document.body) return null;
  if (element.id) return { id: element.id };
  if (element.matches('summary')) {
    const container = element.closest('[id]');
    if (container) {
      const summaries = [...container.querySelectorAll('summary')];
      const key = element.dataset.disclosure ?? element.textContent;
      const matches = summaries.filter(item => (item.dataset.disclosure ?? item.textContent) === key);
      return { containerId: container.id, summary: key, occurrence: matches.indexOf(element) };
    }
  }
  for (const key of ['incidentId', 'nodeId', 'runId']) {
    if (element.dataset?.[key] !== undefined) return { key, value: element.dataset[key] };
  }
  return null;
}
function restoreFocus(target) {
  if (!target || (document.activeElement && document.activeElement !== document.body)) return;
  const selectors = { incidentId: '[data-incident-id]', nodeId: '[data-node-id]', runId: '[data-run-id]' };
  let element;
  if (target.containerId) {
    const container = byId(target.containerId);
    const matches = [...(container?.querySelectorAll('summary') ?? [])].filter(item => (item.dataset.disclosure ?? item.textContent) === target.summary);
    element = matches[target.occurrence];
    if (element) {
      for (let parent = element.parentElement?.parentElement?.closest('details'); parent; parent = parent.parentElement?.closest('details')) {
        parent.open = true;
      }
    }
  } else if (target.id) {
    element = byId(target.id);
  } else {
    element = [...document.querySelectorAll(selectors[target.key])].find(item => item.dataset[target.key] === target.value);
  }
  if ((!element || element.disabled) && ['btn-dry-run', 'btn-approve-apply', 'template-select'].includes(target.id)) {
    element = byId('btn-dry-run');
    if (!element || element.disabled) element = byId('incidents-list')?.querySelector('[aria-pressed="true"]');
  }
  if (!element || element.disabled || element.closest('[hidden]')) {
    element = byId(`nav-${state.view}`);
    if (element?.closest('[hidden]')) element = byId('mobile-menu-toggle');
  }
  if (element && !element.disabled && !element.closest('[hidden]')) {
    element.focus({ preventScroll: true });
    element.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }
}
function html(id, value) {
  const element = byId(id);
  if (!element) return;
  const active = document.activeElement;
  const target = active && element.contains(active) ? focusTarget(active) : null;
  const walkthroughId = element.querySelector('[data-walkthrough-id]')?.dataset.walkthroughId;
  const disclosureStates = new Map();
  for (const summary of element.querySelectorAll('details > summary')) {
    const key = summary.dataset.disclosure ?? summary.textContent;
    if (!disclosureStates.has(key)) disclosureStates.set(key, []);
    disclosureStates.get(key).push(summary.parentElement.open);
  }
  element.innerHTML = value;
  const sameContext = walkthroughId === element.querySelector('[data-walkthrough-id]')?.dataset.walkthroughId;
  if (sameContext && disclosureStates.size) {
    for (const summary of element.querySelectorAll('details > summary')) {
      const key = summary.dataset.disclosure ?? summary.textContent;
      const states = disclosureStates.get(key);
      if (states?.length) summary.parentElement.open = states.shift();
    }
  }
  if (sameContext) restoreFocus(target);
  else if (target) restoreFocus({ key: 'incidentId', value: state.incidentId });
}
const on = (id, event, callback) => byId(id)?.addEventListener(event, callback);
const incidents = () => state.snapshot?.incidents ?? [];
const selectedIncident = () => incidents().find(item => item.incident_id === state.incidentId);
const incidentPath = id => `/api/incidents/${encodeURIComponent(id)}`;

function announce(message, tone = 'info') {
  const banner = byId('status-banner');
  if (!banner) return;
  if (state.snapshot && render.incompleteReporting(state.snapshot)) {
    message = `Finance reporting is incomplete. Missing orders require source replay. ${message}`;
    if (tone !== 'error') tone = 'warning';
  }
  banner.hidden = false;
  banner.dataset.tone = tone;
  banner.classList.remove('error', 'success', 'warning', 'info');
  banner.classList.add(tone);
  banner.textContent = message;
}
function narrativeNotice() {
  const narrative = state.snapshot?.narrative;
  return narrative?.degraded_reason ? `Local narrative unavailable. Offline diagnosis remains active. ${narrative.degraded_reason}` : '';
}
async function request(path, body) {
  const response = await fetch(path, {
    method: body === undefined ? 'GET' : 'POST',
    headers: body === undefined ? { Accept: 'application/json' } : { Accept: 'application/json', 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: 'same-origin', cache: 'no-store',
  });
  const text = await response.text();
  let data;
  try {
    data = JSON.parse(text);
    if (!data || typeof data !== 'object') throw new Error('Invalid response');
  } catch {
    const error = new Error(`The server returned an unreadable response (${response.status}).`);
    if (!response.ok) error.status = response.status;
    throw error;
  }
  if (!response.ok) {
    const detail = data.error ?? data;
    const message = detail.message ?? data.message ?? (typeof detail === 'string' ? detail : response.statusText);
    const error = new Error(message);
    error.status = response.status;
    error.code = detail.code ?? data.code;
    error.errors = data.errors ?? detail.errors ?? data.details?.errors ?? detail.details?.errors;
    throw error;
  }
  return data;
}
function report(error) {
  const prefixes = { 400: 'Invalid request', 403: 'Request forbidden', 409: 'Approval conflict', 413: 'Upload too large', 422: 'CSV rejected' };
  const prefix = error.status ? `${error.status} ${prefixes[error.status] ?? 'Request failed'}` : 'Connection or application error';
  announce(`${prefix}${error.code ? ` (${error.code})` : ''}. ${error.message}`, 'error');
}
function setBusy(busy) {
  state.busy = busy;
  document.querySelector('main')?.setAttribute('aria-busy', String(busy));
  if (busy) {
    for (const id of mutationControls) {
      const control = byId(id);
      if (control) { disabledBefore.set(control, control.disabled); control.disabled = true; }
    }
  } else {
    for (const [control, disabled] of disabledBefore) if (control.isConnected) control.disabled = disabled;
    disabledBefore.clear();
    const approveButton = byId('btn-approve-apply');
    if (approveButton && approvalRestriction()) approveButton.disabled = true;
    if (!state.snapshot) {
      for (const id of mutationControls) {
        const control = byId(id);
        if (control) control.disabled = true;
      }
    }
  }
}
function drawer(open) {
  const nav = byId('sidebar-nav');
  const toggle = byId('mobile-menu-toggle');
  const mobile = matchMedia('(max-width: 900px)').matches;
  const returnFocus = mobile && !open && nav?.contains(document.activeElement);
  toggle?.setAttribute('aria-expanded', String(open));
  nav?.classList.toggle('open', open);
  nav?.classList.toggle('is-open', open);
  nav?.closest('aside')?.classList.toggle('open', open);
  document.body.classList.toggle('menu-open', open);
  if (nav) nav.hidden = mobile && !open;
  if (mobile && open) byId(`nav-${state.view}`)?.focus();
  else if (returnFocus) toggle?.focus();
}
function showView(name, updateHash = true) {
  if (!views.includes(name)) name = 'overview';
  const leavingPanel = state.view !== name && byId(`view-${state.view}`)?.contains(document.activeElement);
  state.view = name;
  for (const view of views) {
    const active = view === name;
    const panel = byId(`view-${view}`);
    const tab = byId(`nav-${view}`);
    if (panel) { panel.hidden = !active; panel.classList.toggle('active', active); }
    if (tab) {
      tab.classList.toggle('active', active);
      tab.setAttribute('aria-selected', String(active));
      if (active) tab.setAttribute('aria-current', 'page'); else tab.removeAttribute('aria-current');
    }
  }
  drawer(false);
  if (leavingPanel) {
    const tab = byId(`nav-${name}`);
    (tab?.closest('[hidden]') ? byId('mobile-menu-toggle') : tab)?.focus();
  }
  if (updateHash) history.replaceState(null, '', `#${name}`);
}
function readReceipt(incident) {
  const receipt = incident?.dry_run_receipt ?? incident?.dry_run_receipt_json;
  if (typeof receipt !== 'string') return receipt ?? null;
  try { return JSON.parse(receipt); } catch { return null; }
}
// JSON object key order may change when SQLite receipts are serialized.
function sameReceiptValue(left, right) {
  if (left === right) return true;
  if (!left || !right || typeof left !== 'object' || typeof right !== 'object') return false;
  if (Array.isArray(left) !== Array.isArray(right)) return false;
  const keys = Object.keys(left);
  return keys.length === Object.keys(right).length && keys.every(key =>
    Object.hasOwn(right, key) && sameReceiptValue(left[key], right[key]));
}
function selectIncident(id) {
  state.incidentId = id;
  const incident = selectedIncident();
  state.receipt = readReceipt(incident);
  state.templateId = state.receipt?.template_id ?? incident?.recommended_template_id ?? null;
  if (id) {
    try { sessionStorage.setItem('dataguard.incident', id); } catch { /* Storage may be disabled. */ }
  }
}
function paintIncident() {
  const snapshot = state.snapshot;
  if (!snapshot) return;
  html('incidents-list', render.renderIncidentList(incidents(), state.incidentId));
  const auditEvents = (snapshot.audit_events ?? []).filter(event =>
    event.event_type === 'dry_run' && event.incident_id === state.incidentId);
  html('incident-walkthrough', render.renderIncidentWalkthrough(
    selectedIncident(), snapshot.templates, snapshot.revision, state.templateId,
    state.receipt, approvalRestriction(), auditEvents,
  ));
}
function inspectNode(id) {
  const snapshot = state.snapshot;
  const node = snapshot?.lineage?.nodes?.find(item => item.id === id);
  if (!node) { html('lineage-inspector', render.renderNodeInspector(null)); return; }
  state.nodeId = id;
  const data = Object.hasOwn(snapshot, id) ? snapshot[id] : node.sample_rows;
  const rows = Array.isArray(data) ? data.slice(-5).reverse() : data && typeof data === 'object' ? [data] : [];
  html('lineage-inspector', render.renderNodeInspector(node, rows));
  byId('lineage-graph-box')?.querySelectorAll('[data-node-id]').forEach(target => {
    target.setAttribute('aria-pressed', String(target.dataset.nodeId === id));
    target.classList.toggle('selected', target.dataset.nodeId === id);
  });
}
function syncOptions() {
  const meta = state.snapshot?.meta ?? {};
  const clock = byId('clock-offset-select');
  if (clock) {
    const value = String(meta.clock_offset_minutes ?? 0);
    if (![...clock.options].some(option => option.value === value)) clock.add(new Option(`${value} minutes`, value));
    clock.value = value;
  }
  const toggle = byId('toggle-ollama');
  if (toggle) toggle.checked = Boolean(meta.ollama_enabled);
}
function paint() {
  const snapshot = state.snapshot;
  html('kpi-strip', render.renderKpiStrip(snapshot));
  const tooltip = byId('chart-tooltip');
  const chart = byId('timeseries-chart-box');
  const nested = tooltip && chart?.contains(tooltip);
  html('timeseries-chart-box', render.renderTimeSeriesChart(snapshot.historical_runs));
  if (nested) chart.append(tooltip);
  repositionChartTooltip();
  html('lineage-graph-box', render.renderLineageGraph(snapshot.lineage));
  const nodes = snapshot.lineage?.nodes ?? [];
  const root = nodes.find(node => node.is_root_cause || node.status === 'root-cause');
  inspectNode(nodes.some(node => node.id === state.nodeId) ? state.nodeId : root?.id ?? nodes[0]?.id);
  html('recent-orders-table', render.renderOrdersTable((snapshot.stg_orders_validated ?? []).slice().sort((a, b) => b.stg_id - a.stg_id).slice(0, 12)));
  html('audit-feed', render.renderAuditFeed((snapshot.audit_events ?? []).slice().sort((a, b) => b.event_id - a.event_id)));
  html('checks-table', render.renderQualityChecks(snapshot.check_results));
  html('quarantined-table', render.renderQuarantinedTable(snapshot.quarantined_orders));
  paintIncident();
  syncOptions();
  const active = incidents().some(item => item.status !== 'resolved');
  const incomplete = render.incompleteReporting(snapshot);
  const health = incomplete ? (active ? 'Attention · Incomplete reporting' : 'Incomplete reporting')
    : active ? 'Attention required' : snapshot.healthy === false ? 'Degraded' : snapshot.exec_finance_kpi?.health_flag ?? 'Unknown';
  byId('global-health')?.classList.toggle('reporting-incomplete', incomplete);
  for (const id of ['data-revision', 'revision-badge', 'data-revision-badge']) if (byId(id)) byId(id).textContent = `Revision ${snapshot.revision}`;
  for (const id of ['global-health', 'health-status', 'global-health-status']) if (byId(id)) byId(id).textContent = health;
  const narrative = byId('narrative') ?? byId('diagnosis-narrative');
  const showNarrative = snapshot.narrative?.mode === 'ollama' && Boolean(snapshot.meta?.ollama_enabled && snapshot.narrative.text);
  if (narrative) narrative.textContent = showNarrative ? snapshot.narrative.text : '';
  const narrativePanel = byId('narrative-panel');
  if (narrativePanel) narrativePanel.hidden = !showNarrative;
}
async function fetchSnapshot() {
  const snapshot = await request('/api/state');
  if (!Number.isInteger(snapshot?.revision) || !Array.isArray(snapshot.incidents)) throw new Error('The server returned an incomplete pipeline snapshot.');
  return snapshot;
}
async function hydrate(preferredId, preferOpen = false, faultType = null) {
  const previousIds = new Set(incidents().map(item => item.incident_id));
  const snapshot = await fetchSnapshot();
  state.snapshot = snapshot;
  snapshotUnverified = false;
  const sorted = [...snapshot.incidents].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
  const open = sorted.find(incident => incident.status !== 'resolved');
  const preferred = sorted.find(incident => incident.incident_id === preferredId);
  let chosen = preferOpen ? open ?? preferred : preferred ?? open;
  if (faultType) {
    const matching = sorted.filter(item => item.status !== 'resolved' && item.fault_type === faultType);
    chosen = matching.find(item => item.incident_id === preferredId)
      ?? matching.find(item => !previousIds.has(item.incident_id))
      ?? matching[0];
  }
  const nextId = chosen?.incident_id ?? (faultType ? null : sorted[0]?.incident_id ?? null);
  if (state.snapshot && state.busy && state.incidentId !== nextId && (state.incidentId || faultType)) {
    invalidateApproval(nextId);
  }
  selectIncident(nextId);
  paint();
}
async function mutate(action, message, options = {}) {
  if (state.busy) return;
  const previousFocus = focusTarget(document.activeElement);
  detailGeneration++;
  if (pendingDetail) {
    // Cancelling verification cannot establish that a cached receipt is current.
    snapshotUnverified = true;
    pendingDetail = null;
    paintIncident();
  }
  const actionIncidentId = state.incidentId;
  // Every mutation closes approval before the request leaves the browser.
  invalidateApproval(actionIncidentId);
  paintIncident();
  setBusy(true);
  announce('Working…');
  let committed = false;
  try {
    const result = await action();
    committed = true;
    if (options.sandbox) {
      const receipt = result.receipt ?? result.dry_run_receipt ?? result;
      if (receipt.incident_id !== state.incidentId || receipt.template_id !== state.templateId || !Number.isInteger(receipt.revision)) throw new Error('The sandbox receipt does not match the selected incident.');
      const snapshot = await fetchSnapshot();
      state.snapshot = snapshot;
      snapshotUnverified = false;
      const incident = selectedIncident();
      if (!incident) throw new Error('The incident is no longer available. Review the refreshed pipeline.');
      const persisted = readReceipt(incident);
      state.receipt = persisted;
      const matches = sameReceiptValue(receipt, persisted);
      const current = receipt.revision === snapshot.revision;
      const valid = matches && current && persisted.valid_for_approval === true
        && incident.status !== 'resolved' && Boolean(incident.recommended_template_id)
        && render.templateOptions(snapshot.templates).some(item => item.id === state.templateId);
      if (valid) invalidateApproval(actionIncidentId, false);
      paint();
      let notice;
      if (!matches) {
        notice = 'Approval blocked. The saved sandbox result is missing or has changed. Run the sandbox again.';
      } else if (!current) {
        notice = 'Approval blocked. The pipeline revision changed during validation. Run the sandbox again.';
      } else if (!valid) {
        notice = persisted.blocked_reason || 'Approval blocked. Review the current incident and repair template.';
      } else {
        notice = 'Sandbox passed. Review the changes before approval.';
      }
      announce([notice, narrativeNotice()].filter(Boolean).join(' '), valid ? 'success' : 'warning');
      return;
    }
    const incidentId = result.incident_id ?? result.incident?.incident_id ?? (options.faultType ? null : state.incidentId);
    if (options.preferOpen) state.nodeId = null;
    await hydrate(incidentId, options.preferOpen, options.faultType);
    if (options.view) showView(options.view);
    if (options.faultType && !selectedIncident()) {
      announce('Fault injected, but monitoring returned no matching open incident. Recheck monitoring.', 'warning');
      return;
    }
    if (options.faultType) inspectNode(selectedIncident().root_cause_node);
    if (options.csvUnchanged?.()) {
      html('csv-validation-output', '');
      if (byId('csv-input')) byId('csv-input').value = '';
      if (byId('csv-file-input')) byId('csv-file-input').value = '';
    }
    const degraded = narrativeNotice();
    announce([message, degraded].filter(Boolean).join(' '), degraded ? 'warning' : 'success');
  } catch (error) {
    if (error.status === 422 && options.csvUnchanged?.()) {
      html('csv-validation-output', render.renderCsvErrors(error.errors ?? [{ row: 'File', message: error.message }]));
    }
    const uncertain = committed || !error.status || error.status >= 500;
    const csvRejected = error.status === 422 && Boolean(options.csvUnchanged);
    if (csvRejected || error.status === 409 || uncertain || options.approval || options.sandbox) {
      invalidateApproval(actionIncidentId);
      state.receipt = null;
      snapshotUnverified = true;
      try {
        await hydrate(actionIncidentId);
        const rejected = state.snapshot.metrics?.rejected_inputs;
        if (csvRejected && Number.isInteger(rejected)) {
          error.message += ` Rejected inputs recorded: ${rejected}.`;
        }
      } catch {
        snapshotUnverified = true;
        paintIncident();
        error.message += ' Refresh failed. Recheck monitoring or reload to verify pipeline state.';
      }
      if (uncertain) error.message = `The action may have completed. Verify the current state before retrying. ${error.message}`;
    }
    syncOptions();
    report(error);
  } finally {
    setBusy(false);
    const approval = byId('btn-approve-apply');
    const reviewReady = options.sandbox && previousFocus?.id === 'btn-dry-run' && approval && !approval.disabled;
    restoreFocus(reviewReady ? { id: 'btn-approve-apply' } : previousFocus);
  }
}
function monitor() {
  const minutes = Number(byId('clock-offset-select')?.value ?? 0);
  if (!Number.isInteger(minutes)) { announce('Select a valid time offset.', 'error'); return; }
  const options = { clock_offset_minutes: minutes, ollama_enabled: Boolean(byId('toggle-ollama')?.checked) };
  return mutate(() => request('/api/monitor/run', options), 'Monitoring complete.', { preferOpen: true });
}
function sandbox() {
  const incident = selectedIncident();
  const template = state.templateId;
  if (!incident || incident.status === 'resolved' || !template || state.busy) return;
  state.receipt = null;
  return mutate(() => request(`${incidentPath(incident.incident_id)}/dry-run`, { template_id: template }), '', { sandbox: true });
}
function approve() {
  const receipt = state.receipt;
  const incident = selectedIncident();
  if (state.busy || approvalRestriction() || !incident || incident.status === 'resolved' || !incident.recommended_template_id || !render.templateOptions(state.snapshot.templates).some(item => item.id === state.templateId) || receipt?.valid_for_approval !== true || receipt.incident_id !== incident.incident_id || receipt.template_id !== state.templateId || !Number.isInteger(receipt.revision) || receipt.revision !== state.snapshot.revision) {
    announce('Approval requires a successful sandbox run on the current revision.', 'warning');
    return;
  }
  const body = { template_id: receipt.template_id, revision: receipt.revision };
  return mutate(() => request(`${incidentPath(incident.incident_id)}/apply`, body), 'Repair applied and monitoring rechecked.', { approval: true });
}
let focusedChartPoint = null;
let hoveredChartPoint = null;

function showTooltip(point) {
  const tooltip = byId('chart-tooltip');
  if (!point || !tooltip) return;
  const { runId, time, rows, revenue } = point.dataset;
  tooltip.textContent = `${runId} · ${time} · ${rows} rows · ${render.formatCurrencyCents(revenue)}`;
  tooltip.hidden = false;
  Object.assign(tooltip.style, { position: 'fixed', pointerEvents: 'none', zIndex: '100', maxWidth: 'calc(100vw - 24px)', display: 'block' });
  const rect = point.getBoundingClientRect();
  const left = Math.max(12, Math.min(rect.left + rect.width / 2 - tooltip.offsetWidth / 2, innerWidth - tooltip.offsetWidth - 12));
  const above = rect.top - tooltip.offsetHeight - 12;
  tooltip.style.left = `${left}px`;
  const top = above > 8 ? above : rect.bottom + 12;
  tooltip.style.top = `${Math.max(8, Math.min(top, innerHeight - tooltip.offsetHeight - 8))}px`;
}
function repositionChartTooltip() {
  if (!hoveredChartPoint?.isConnected) hoveredChartPoint = null;
  if (focusedChartPoint !== document.activeElement || !focusedChartPoint?.isConnected) focusedChartPoint = null;
  const point = hoveredChartPoint ?? focusedChartPoint;
  if (point) showTooltip(point);
  else hideTooltip();
}
function hideTooltip() {
  hoveredChartPoint = null;
  focusedChartPoint = null;
  const tooltip = byId('chart-tooltip');
  if (tooltip) { tooltip.hidden = true; tooltip.style.display = 'none'; }
}
function distribute(markup, attribute, targets) {
  const template = document.createElement('template');
  template.innerHTML = markup;
  for (const [part, id] of Object.entries(targets)) {
    const section = template.content.querySelector(`[data-${attribute}-part="${part}"]`);
    if (section) html(id, section.innerHTML);
  }
}
async function loadReference(path, renderer, attribute, targets) {
  try { distribute(renderer(await request(path)), attribute, targets); }
  catch (error) {
    const target = byId(Object.values(targets)[0]);
    if (!target) return;
    target.textContent = `Unable to load ${attribute}. ${error.message} `;
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.textContent = 'Retry';
    retry.addEventListener('click', () => loadReference(path, renderer, attribute, targets));
    target.append(retry);
  }
}
function bind() {
  for (const view of views) on(`nav-${view}`, 'click', event => { event.preventDefault(); showView(view); });
  on('mobile-menu-toggle', 'click', () => drawer(byId('mobile-menu-toggle').getAttribute('aria-expanded') !== 'true'));
  matchMedia('(max-width: 900px)').addEventListener('change', () => drawer(false));
  window.addEventListener('hashchange', () => showView(location.hash.slice(1), false));
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') { drawer(false); hideTooltip(); }
  });
  on('btn-break-pipeline', 'click', () => {
    const fault = byId('fault-select')?.value;
    if (!fault) { announce('Select a fault to inject.', 'warning'); return; }
    mutate(() => request('/api/pipeline/break', { fault_type: fault }), 'Fault injected. Review the detected incident.', { preferOpen: true, faultType: fault, view: 'incidents' });
  });
  on('btn-run-monitor', 'click', monitor);
  on('clock-offset-select', 'change', monitor);
  on('toggle-ollama', 'change', monitor);
  on('btn-reset-pipeline', 'click', () => {
    if (!confirm('Reset the local pipeline to its seeded state? Current orders and incident history may be cleared.')) return;
    state.nodeId = null;
    mutate(() => request('/api/pipeline/reset', {}), 'Pipeline reset to seeded data.', { view: 'overview' });
  });
  let fileSelection = 0;
  let readingFile = false;
  on('csv-input', 'input', () => {
    fileSelection++;
    readingFile = false;
    const picker = byId('csv-file-input');
    if (picker) picker.value = '';
    html('csv-validation-output', '');
  });
  on('csv-file-input', 'change', async event => {
    const picker = event.target;
    const file = picker.files?.[0];
    const current = ++fileSelection;
    readingFile = false;
    if (!file) return;
    const input = byId('csv-input');
    if (!input) return;
    const draft = input.value;
    if (file.size > 1048576) {
      picker.value = '';
      announce('CSV exceeds the 1 MB request limit. Your draft is unchanged.', 'error');
      return;
    }
    readingFile = true;
    try {
      const text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer());
      if (current !== fileSelection || input.value !== draft) return;
      if (!text.trim()) {
        picker.value = '';
        announce('The selected CSV is empty. Your draft is unchanged.', 'warning');
        return;
      }
      if (draft.trim() && draft !== text && !confirm('Replace the current CSV draft with the selected file?')) {
        picker.value = '';
        announce('The current CSV draft was kept.');
        return;
      }
      input.value = text;
      html('csv-validation-output', '');
      announce(`${file.name} loaded. Review the CSV before uploading.`);
    } catch {
      if (current === fileSelection) {
        picker.value = '';
        announce('Unable to read the file as UTF-8 CSV. Your draft is unchanged.', 'error');
      }
    } finally {
      if (current === fileSelection) readingFile = false;
    }
  });
  on('btn-upload-csv', 'click', event => {
    event.preventDefault();
    if (readingFile) { announce('Wait for the selected CSV to finish loading.', 'warning'); return; }
    const csv = byId('csv-input')?.value ?? '';
    if (!csv.trim()) { announce('Choose a CSV file or paste order data first.', 'warning'); return; }
    html('csv-validation-output', '');
    const submittedSelection = fileSelection;
    const csvUnchanged = () => fileSelection === submittedSelection && byId('csv-input')?.value === csv;
    mutate(() => request('/api/orders/csv', { csv_text: csv }), 'Orders ingested. Quality results refreshed.', { csvUnchanged, preferOpen: true });
  });
  on('timeseries-chart-box', 'focusin', event => {
    const point = event.target.closest('[data-run-id]');
    if (!point) return;
    // A new keyboard selection takes precedence over a stationary pointer.
    hoveredChartPoint = null;
    focusedChartPoint = point;
    point.scrollIntoView({ block: 'nearest', inline: 'nearest' });
    showTooltip(point);
  });
  on('timeseries-chart-box', 'focusout', event => {
    if (event.target !== focusedChartPoint) return;
    focusedChartPoint = null;
    repositionChartTooltip();
  });
  on('timeseries-chart-box', 'pointerover', event => {
    const point = event.target.closest('[data-run-id]');
    if (!point) return;
    hoveredChartPoint = point;
    showTooltip(point);
  });
  on('timeseries-chart-box', 'pointerout', event => {
    const point = event.target.closest('[data-run-id]');
    if (!point || point !== hoveredChartPoint || point.contains(event.relatedTarget)) return;
    hoveredChartPoint = null;
    repositionChartTooltip();
  });
  // Focus can scroll both the chart container and the document.
  window.addEventListener('scroll', repositionChartTooltip, true);
  window.addEventListener('resize', repositionChartTooltip);
  on('lineage-graph-box', 'focusin', event => {
    const node = event.target.closest('[data-node-id]');
    if (node) node.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  });
  on('lineage-graph-box', 'click', event => {
    const node = event.target.closest('[data-node-id]');
    if (node) inspectNode(node.dataset.nodeId);
  });
  on('lineage-graph-box', 'keydown', event => {
    const node = event.target.closest('[data-node-id]');
    if (node && ['Enter', ' '].includes(event.key)) { event.preventDefault(); inspectNode(node.dataset.nodeId); }
  });
  on('incidents-list', 'click', async event => {
    const item = event.target.closest('[data-incident-id]');
    if (!item || state.busy) return;
    const id = item.dataset.incidentId;
    const generation = ++detailGeneration;
    // Selecting an incident starts a new review, even when it has a saved receipt.
    invalidateApproval(state.incidentId);
    invalidateApproval(id);
    pendingDetail = { id };
    selectIncident(id);
    paintIncident();
    const snapshot = state.snapshot;
    const initialTemplate = state.templateId;
    try {
      const result = await request(incidentPath(id));
      if (generation !== detailGeneration || state.busy || state.incidentId !== id || snapshot !== state.snapshot || initialTemplate !== state.templateId) return;
      const detail = result.incident ?? result;
      if (detail.incident_id !== id) throw new Error('Incident detail did not match the selection.');
      Object.assign(selectedIncident(), detail);
      selectIncident(id);
      pendingDetail = null;
      paintIncident();
    } catch (error) {
      if (generation !== detailGeneration || state.incidentId !== id || snapshot !== state.snapshot) return;
      pendingDetail = null;
      invalidateApproval(id);
      state.receipt = null;
      paintIncident();
      report(error);
    }
  });
  on('incident-walkthrough', 'change', event => {
    if (event.target.id !== 'template-select' || state.busy) return;
    detailGeneration++;
    pendingDetail = null;
    invalidateApproval(state.incidentId);
    state.templateId = event.target.value;
    state.receipt = null;
    paintIncident();
    restoreFocus({ id: 'template-select' });
  });
  on('incident-walkthrough', 'click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.id === 'btn-dry-run') sandbox();
    if (button.id === 'btn-approve-apply') approve();
  });
}
async function start() {
  bind();
  showView(location.hash.slice(1), false);
  setBusy(true);
  announce('Loading pipeline data…');
  let previous;
  try { previous = sessionStorage.getItem('dataguard.incident'); } catch { /* Optional selection persistence. */ }
  const graph = byId('lineage-graph-box');
  if (graph && typeof ResizeObserver !== 'undefined') {
    const resizeGraph = () => {
      const svg = graph.querySelector('svg');
      if (!svg || !graph.clientWidth) return;
      const narrow = svg.parentElement.clientWidth < 445;
      svg.style.minWidth = narrow ? '540px' : '0';
      svg.style.maxWidth = narrow ? 'none' : '100%';
      svg.style.width = narrow ? '540px' : '100%';
    };
    new ResizeObserver(resizeGraph).observe(graph);
    new MutationObserver(resizeGraph).observe(graph, { childList: true });
  }
  const references = [
    loadReference('/api/benchmark', render.renderBenchmark, 'benchmark', { summary: 'benchmark-summary', metadata: 'benchmark-metadata', table: 'benchmark-table', limits: 'ml-limits-panel' }),
    loadReference('/api/comparison', render.renderComparison, 'comparison', { matrix: 'comparison-matrix', gaps: 'comparison-gates-gaps' }),
  ];
  try {
    await hydrate(previous);
    const degraded = narrativeNotice();
    const offline = state.snapshot.narrative?.mode === 'offline_deterministic' ? state.snapshot.narrative.text : '';
    announce(degraded || offline || `Pipeline loaded at revision ${state.snapshot.revision}.`, degraded ? 'warning' : 'info');
  } catch (error) {
    report(error);
    const retry = document.createElement('button');
    retry.type = 'button';
    retry.textContent = 'Retry loading';
    retry.addEventListener('click', () => location.reload());
    byId('status-banner')?.append(' ', retry);
  } finally { setBusy(false); }
  await Promise.allSettled(references);
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
else start();
