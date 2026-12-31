const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
export function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, character => entities[character]);
}
const e = escapeHtml;
const numeric = 'font-variant-numeric:tabular-nums';
const money = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const number = new Intl.NumberFormat('en-US', { maximumFractionDigits: 2 });
const finite = value => value !== null && value !== '' && Number.isFinite(Number(value));
export const formatCurrencyCents = value => finite(value) ? money.format(Number(value) / 100) : '—';
const count = value => finite(value) ? number.format(Number(value)) : '—';
const percent = value => finite(value) ? `${(Number(value) * 100).toFixed(2)}%` : '—';
const list = value => Array.isArray(value) ? value : [];
const entries = value => Object.entries(value ?? {});
const display = value => value == null ? '—' : typeof value === 'object' ? JSON.stringify(value) : String(value);
const label = value => String(value ?? '').replaceAll('_', ' ');
const empty = text => `<p class="empty-state">${e(text)}</p>`;
const dateFormatter = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', year: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZone: 'UTC' });
function timestamp(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return e(value);
  return `<time datetime="${e(date.toISOString())}" title="${e(value)}" style="${numeric}">${e(dateFormatter.format(date))} UTC</time>`;
}
function identifier(value) {
  const full = String(value ?? '');
  if (!full) return '';
  const short = full.length > 20 ? `${full.slice(0, 9)}…${full.slice(-6)}` : full;
  return `<code title="${e(full)}" aria-label="${e(full)}">${e(short)}</code>`;
}
function disclosure(title, content, key = title) {
  return `<details style="min-width:0;max-width:100%;margin-block:8px"><summary data-disclosure="${e(key)}" style="cursor:pointer;color:#0F766E;font-weight:600">${e(title)}</summary>${content}</details>`;
}
function technical(value) {
  return `<pre class="technical-evidence" tabindex="0" style="max-width:100%;overflow-x:auto;max-height:24rem;white-space:pre">${e(JSON.stringify(value, null, 2))}</pre>`;
}
function sqlPreview(sql) {
  return disclosure('Inspect SQL', `<pre id="sql-preview" tabindex="0" aria-label="SQL preview" style="max-width:100%;overflow:auto;max-height:24rem;padding:12px;white-space:pre"><code>${e(sql)}</code></pre>`);
}
const stageNames = { raw_orders_ingest: 'Raw orders', stg_orders_validated: 'Validated orders', mart_daily_revenue: 'Daily revenue', mart_customer_ltv: 'Customer LTV', exec_finance_kpi: 'Finance KPI' };
const stageName = id => Object.hasOwn(stageNames, id) ? stageNames[id] : label(id);
const faultNames = { schema_drift: 'Order schema drift', duplicate_ids: 'Duplicate order IDs', missing_batch: 'Missing source batch', unusual_revenue: 'Unusual order revenue', freshness: 'Delayed order ingestion' };
const incidentTitle = item => Object.hasOwn(faultNames, item.fault_type) ? faultNames[item.fault_type] : item.title || label(item.fault_type);
const field = (object, key) => {
  const value = object?.[key] ?? object?.[`${key}_json`];
  if (typeof value !== 'string') return value;
  try { return JSON.parse(value); } catch { return value; }
};
function table(headers, rows, message = 'No records available', className = '') {
  if (!rows.length) return empty(message);
  return `<div class="table-scroll" style="overflow-x:auto"><table class="data-table ${className}" style="${numeric}"><thead><tr>${headers.map(header => `<th scope="col">${e(header)}</th>`).join('')}</tr></thead><tbody>${rows.map(row => `<tr>${row.map(cell => `<td>${cell}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}
function records(rows, message) {
  const keys = [...new Set(list(rows).flatMap(row => Object.keys(row ?? {})))];
  return table(keys, list(rows).map(row => keys.map(key => e(display(row[key])))), message);
}
function badge(value) {
  const tone = ['healthy', 'pass', 'resolved', 'complete'].includes(value) ? 'healthy' : ['critical', 'fail', 'root-cause', 'open'].includes(value) ? 'critical' : 'warning';
  return `<span class="badge ${tone}">${e(label(value || 'unknown'))}</span>`;
}
function details(value) {
  if (value == null) return '';
  if (Array.isArray(value)) return `<ul>${value.map(item => `<li>${details(item)}</li>`).join('')}</ul>`;
  if (typeof value === 'object') return `<dl>${entries(value).map(([key, item]) => `<dt>${e(label(key))}</dt><dd>${details(item)}</dd>`).join('')}</dl>`;
  return e(value);
}
export function incompleteReporting(state = {}) {
  return String(state.exec_finance_kpi?.health_flag ?? '').toLowerCase() === 'incomplete'
    || list(state.mart_daily_revenue).some(day => day.completeness_status === 'incomplete');
}
function metricCard(name, value) {
  return `<article class="kpi-card"><span class="kpi-label">${e(name)}</span><strong class="kpi-value" style="${numeric}">${e(value)}</strong></article>`;
}
export function renderKpiStrip(state = {}) {
  const kpi = state.exec_finance_kpi ?? {};
  const active = list(state.incidents).filter(item => item.status !== 'resolved').length;
  const metrics = state.metrics ?? {};
  const health = incompleteReporting(state) ? 'Incomplete' : active ? 'Attention' : state.healthy === false ? 'Degraded' : kpi.health_flag ?? 'Unknown';
  const values = [['Pipeline Health', health], ['Gross Verified GMV', formatCurrencyCents(kpi.total_gmv_cents)], ['Active Incidents', count(active)], ['False Repairs Blocked', count(metrics.false_repairs_blocked)], ['Verified Recoveries', count(metrics.incidents_resolved)]];
  return values.map(([name, value]) => metricCard(name, value)).join('');
}
function median(values) {
  const sorted = [...values].sort((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}
export function renderTimeSeriesChart(historicalRuns = []) {
  const runs = list(historicalRuns).filter(run => finite(run.gross_revenue_cents)).slice().sort((a, b) => String(a.run_ts).localeCompare(String(b.run_ts)));
  if (!runs.length) return empty('No historical runs yet.');
  const values = runs.map(run => Number(run.gross_revenue_cents));
  const center = median(values);
  const deviation = median(values.map(value => Math.abs(value - center)));
  const radius = 3 * 1.4826 * deviation;
  const low = Math.min(...values, center - radius);
  const high = Math.max(...values, center + radius);
  const padding = Math.max((high - low) * 0.1, Math.abs(center) * 0.01, 1);
  const min = low - padding;
  const max = high + padding;
  const x = index => runs.length === 1 ? 364 : 78 + index * 572 / (runs.length - 1);
  const y = value => 194 - (value - min) * 164 / (max - min);
  const grid = Array.from({ length: 5 }, (_, index) => {
    const value = min + (max - min) * index / 4;
    return `<line class="grid-tick" x1="78" x2="650" y1="${y(value)}" y2="${y(value)}" stroke="#CBD5E1"/><text class="revenue-tick" x="70" y="${y(value) + 4}" text-anchor="end">${e(count(value / 100))}</text>`;
  }).join('');
  const ticks = [...new Set([0, Math.round((runs.length - 1) / 3), Math.round((runs.length - 1) * 2 / 3), runs.length - 1])].map(index => `<text class="date-tick" x="${x(index)}" y="220" text-anchor="middle">${e(String(runs[index].run_ts ?? '').slice(5, 10) || index + 1)}</text>`).join('');
  const points = runs.map((run, index) => {
    const value = values[index];
    const description = `${run.run_id} · ${run.run_ts} · ${run.row_count} rows · ${formatCurrencyCents(value)}`;
    return `<circle class="chart-point" tabindex="0" role="img" aria-label="${e(description)}" data-run-id="${e(run.run_id)}" data-time="${e(run.run_ts)}" data-rows="${e(run.row_count)}" data-revenue="${e(value)}" cx="${x(index)}" cy="${y(value)}" r="5" fill="${Math.abs(value - center) > radius ? '#B45309' : '#0F766E'}" stroke="white" stroke-width="2"><title>${e(description)}</title></circle>`;
  }).join('');
  return `<svg class="timeseries-chart" viewBox="-88 -32 790 328" width="100%" role="group" aria-label="Historical gross revenue by run" style="${numeric};font-size:12px;fill:#475569"><text class="revenue-title" x="78" y="6">Revenue (USD)</text>${grid}<rect class="baseline-band" x="78" y="${y(center + radius)}" width="572" height="${Math.max(1, y(center - radius) - y(center + radius))}" fill="#0D9488" opacity="0.16"/><line x1="78" x2="650" y1="${y(center)}" y2="${y(center)}" stroke="#0F766E" stroke-dasharray="4 4"/><polyline points="${values.map((value, index) => `${x(index)},${y(value)}`).join(' ')}" stroke="#0F766E" stroke-width="2.5" fill="none" stroke-linejoin="round"/>${points}${ticks}<text class="date-title" x="364" y="250" text-anchor="middle">Run date</text></svg><small>Median ${e(formatCurrencyCents(center))} · Band ±3 scaled MAD · ${runs.length} runs</small>`;
}
const positions = { raw_orders_ingest: [92, 110], stg_orders_validated: [280, 110], mart_daily_revenue: [468, 54], mart_customer_ltv: [468, 166], exec_finance_kpi: [656, 110] };
function nodeStatus(node) {
  if (node.is_root_cause || ['root-cause', 'root_cause'].includes(node.status)) return 'root-cause';
  return node.is_impacted || node.status === 'impacted' ? 'impacted' : 'healthy';
}
export function renderLineageGraph(graph = {}) {
  const nodes = list(graph.nodes);
  if (!nodes.length) return empty('No lineage available.');
  const coordinates = new Map(nodes.map((node, index) => [node.id, positions[node.id] ?? [85 + index * 150, 110]]));
  const links = list(graph.edges).map(edge => {
    const from = coordinates.get(edge.from ?? edge.source ?? edge[0]);
    const to = coordinates.get(edge.to ?? edge.target ?? edge[1]);
    if (!from || !to) return '';
    const middle = (from[0] + to[0]) / 2;
    return `<path d="M ${from[0] + 76} ${from[1]} C ${middle} ${from[1]}, ${middle} ${to[1]}, ${to[0] - 79} ${to[1]}" fill="none" stroke="#64748B" stroke-width="2" marker-end="url(#lineage-arrow)"/>`;
  }).join('');
  const targets = nodes.map(node => {
    const [x, y] = coordinates.get(node.id);
    const status = nodeStatus(node);
    const [ink, fill] = { healthy: ['#0F766E', '#F0FDFA'], impacted: ['#92400E', '#FEF3C7'], 'root-cause': ['#B91C1C', '#FEE2E2'] }[status];
    const name = node.label && node.label !== node.id ? node.label : stageName(node.id);
    return `<g class="lineage-node ${status}" data-node-id="${e(node.id)}" role="button" tabindex="0" aria-label="${e(name)}, ${status}" transform="translate(${x} ${y})" style="cursor:pointer"><rect x="-76" y="-32" width="152" height="64" rx="8" fill="${fill}" stroke="${ink}"/><text text-anchor="middle" y="-4" font-size="15" font-weight="600" fill="#0F172A" ${name.length >= 14 ? 'textLength="138" lengthAdjust="spacingAndGlyphs"' : ''}>${e(name)}</text><text text-anchor="middle" y="18" font-size="14" fill="${ink}">${status}</text></g>`;
  }).join('');
  return `<div class="lineage-scroll" style="width:100%;max-width:100%;min-width:0;overflow-x:auto"><svg viewBox="0 0 748 220" preserveAspectRatio="xMidYMid meet" width="100%" style="display:block;width:100%;height:auto;min-width:min(100%,520px);max-width:100%;aspect-ratio:748/220" role="group" aria-label="Pipeline dependencies"><defs><marker id="lineage-arrow" markerWidth="6" markerHeight="6" refX="5" refY="3" orient="auto"><path d="M0 0 L6 3 L0 6 Z" fill="#64748B"/></marker></defs>${links}${targets}</svg></div>`;
}
export function renderNodeInspector(node, sampleRows = []) {
  if (!node) return empty('Select a pipeline node to inspect its data.');
  const rows = list(sampleRows);
  const columns = [...new Set(rows.flatMap(row => Object.keys(row ?? {})))];
  const schema = node.schema ? details(node.schema) : columns.length ? `<p>${columns.map(key => `<code>${e(key)}</code>`).join(' · ')}</p>` : empty('No schema information available.');
  return `<div style="min-width:0;overflow-wrap:anywhere"><strong>${e(node.label || stageName(node.id))}</strong> ${badge(nodeStatus(node))} <small>${identifier(node.id)}</small>${disclosure(`Schema and sample rows (${rows.length})`, `${schema}${records(rows, 'No sample rows in this stage.')}`, 'node-samples')}</div>`;
}
export function renderOrdersTable(rows = []) {
  return table(['Order ID', 'Customer', 'SKU', 'Qty', 'Unit price', 'Status', 'Created at', 'Batch'], list(rows).map(row => [e(row.order_id), e(row.customer_id), e(row.sku), e(count(row.quantity)), e(row.currency === 'USD' ? formatCurrencyCents(row.unit_price_cents) : `${finite(row.unit_price_cents) ? (Number(row.unit_price_cents) / 100).toFixed(2) : '—'} ${row.currency ?? ''}`), e(row.status), timestamp(row.created_at), identifier(row.batch_id)]), 'No staged orders.');
}
export function renderCsvErrors(errors = []) {
  return list(errors).length ? `<div role="alert"><h3>CSV validation failed</h3>${table(['Row', 'Diagnostic'], errors.map(error => [e(error.row ?? 'File'), e(error.message ?? error.error ?? display(error))]))}</div>` : '';
}
export function renderQualityChecks(checks = []) {
  return table(['Check', 'Status', 'Stage', 'Observed', 'Threshold', 'Details', 'Run at'], list(checks).map(check => [e(check.check_name ?? check.name), badge(check.status), e(check.target_node), e(display(check.observed_value)), e(display(check.threshold_spec)), check.details ? disclosure('Inspect', technical(field(check, 'details')), `check-${check.check_run_id ?? check.check_name ?? check.name}`) : '—', timestamp(check.run_at)]), 'No monitoring checks recorded.');
}
export function renderQuarantinedTable(rows = []) {
  return table(['Order', 'Batch', 'Reason', 'Quarantined at', 'Snapshot'], list(rows).map(row => [e(row.order_id), identifier(row.batch_id), e(row.reason), timestamp(row.quarantined_at), disclosure('Inspect row', technical(field(row, 'row_snapshot')), `quarantine-${row.quarantine_id ?? row.stg_id ?? row.order_id}`)]), 'No orders quarantined.');
}
export function renderAuditFeed(events = []) {
  if (!list(events).length) return empty('No recorded activity.');
  return `<ol class="audit-list" style="${numeric}">${events.map(event => `<li>${timestamp(event.created_at)} <strong>${e(label(event.event_type))}</strong><p>${e(event.summary)}</p><small>${e(event.actor)} · Revision ${e(event.revision)} ${identifier(event.incident_id)}</small></li>`).join('')}</ol>`;
}
export function renderIncidentList(incidents = [], selectedId) {
  if (!list(incidents).length) return empty('No incidents recorded.');
  return incidents.map(incident => `<button type="button" class="incident-item${incident.incident_id === selectedId ? ' active' : ''}" data-incident-id="${e(incident.incident_id)}" aria-pressed="${incident.incident_id === selectedId}"><strong>${e(incidentTitle(incident))}</strong> ${badge(incident.status)}<br><small style="${numeric};overflow-wrap:anywhere">${timestamp(incident.created_at)}<br>${identifier(incident.incident_id)}</small></button>`).join('');
}
function receiptChanges(receipt) {
  const before = receipt.before?.exec_finance_kpi ?? {};
  const after = receipt.after?.exec_finance_kpi ?? {};
  function change(name, a, b, currency = false) {
    const format = currency ? formatCurrencyCents : value => finite(value) ? count(value) : display(value);
    const delta = finite(a) && finite(b) ? Number(b) - Number(a) : null;
    return [e(name), `<span class="diff-before">${e(format(a))}</span>`, `<span class="diff-after">${e(format(b))}</span>`, delta === null ? '—' : `<strong class="${delta < 0 ? 'deletion' : delta > 0 ? 'addition' : 'unchanged'}">${delta > 0 ? '+' : ''}${e(format(delta))}</strong>`];
  }
  const rows = entries(receipt.table_diffs).map(([name, diff]) => change(name, diff.before ?? diff.before_count, diff.after ?? diff.after_count));
  const keys = [...new Set([...Object.keys(before), ...Object.keys(after)])];
  const kpis = keys.filter(key => !['updated_at', 'kpi_id'].includes(key)).map(key => change(key === 'total_gmv_cents' ? 'Total GMV' : label(key.replace(/_cents$/, '')), before[key], after[key], key.endsWith('_cents')));
  return [...rows, ...kpis];
}
const diffHeadings = ['Table / KPI', 'Before', 'After', 'Change'];
export function renderDryRunDiff(receipt, approvalRestriction = '') {
  if (!receipt) return empty('Run the sandbox to compare the proposed changes.');
  const changes = receiptChanges(receipt);
  const checks = receipt.post_checks?.checks ?? receipt.post_checks;
  const valid = receipt.valid_for_approval === true;
  const verdict = !valid
    ? `False repair blocked. ${receipt.blocked_reason || 'Sandbox validation failed.'}`
    : approvalRestriction
      ? `Sandbox passed at revision ${receipt.revision}. ${approvalRestriction}`
      : 'Ready for approval';
  const tone = !valid ? 'critical' : approvalRestriction ? 'muted' : 'healthy';
  const [ink, background, border] = {
    critical: ['#991B1B', '#FEF2F2', '#FCA5A5'],
    muted: ['#92400E', '#FFFBEB', '#FCD34D'],
    healthy: ['#115E59', '#F0FDFA', '#5EEAD4'],
  }[tone];
  const results = list(checks);
  const passed = results.filter(check => check.status === 'pass').length;
  const changed = changes.filter(row => !row[3].includes('class="unchanged"') && (row[3] !== '—' || row[1].replace('diff-before', '') !== row[2].replace('diff-after', '')));
  const unchanged = changes.filter(row => !changed.includes(row));
  const headings = diffHeadings;
  return `<section class="sandbox-result"><strong>Sandbox · Revision ${e(receipt.revision)}</strong><p class="sandbox-verdict ${tone}" role="${valid ? 'status' : 'alert'}" style="display:block;margin:8px 0 12px;padding:10px 12px;border:1px solid ${border};border-radius:6px;background:${background};color:${ink};font-weight:600;line-height:1.5;overflow-wrap:anywhere">${e(verdict)}</p>${incompleteReporting(receipt.after) ? '<p class="reporting-note warning">Finance reporting remains incomplete. Source replay is required to restore missing orders.</p>' : ''}${table(headings, changed, 'No row count or KPI changes reported.', 'diff-table')}${unchanged.length ? disclosure(`Unchanged values (${unchanged.length})`, table(headings, unchanged, '', 'diff-table'), 'unchanged-values') : ''}${disclosure(`Post-checks${results.length ? ` · ${passed}/${results.length} passed` : ''}`, renderQualityChecks(results), 'post-checks')}${sqlPreview(receipt.sql ?? 'No SQL was recorded.')}</section>`;
}
export function templateOptions(templates) {
  if (Array.isArray(templates)) return templates.map(item => typeof item === 'string' ? { id: item } : { ...item, id: item.template_id ?? item.id });
  return entries(templates).map(([id, value]) => typeof value === 'string' ? { id, sql: value } : { ...value, id });
}
function contributions(diagnosis) {
  const source = diagnosis.feature_contributions ?? diagnosis.contributions ?? diagnosis.feature_importance ?? {};
  const items = Array.isArray(source) ? source.map(item => [item.feature ?? item.name, item.contribution ?? item.weight ?? item.value]) : entries(source);
  const values = items.filter(([, value]) => finite(value));
  const max = Math.max(0.000001, ...values.map(([, value]) => Math.abs(Number(value))));
  return values.map(([name, value]) => `<div class="feature-contribution"><span>${e(label(name))}</span> <meter min="0" max="${max}" value="${Math.abs(Number(value))}"></meter> <code>${e(count(value))}</code></div>`).join('');
}
function completeHistoricalReceipt(receipt, event) {
  const record = value => value !== null && typeof value === 'object' && !Array.isArray(value);
  const text = value => typeof value === 'string' && value.trim().length > 0;
  const rowCount = value => Number.isSafeInteger(value) && value >= 0;
  if (!record(receipt) || receipt.incident_id !== event.incident_id
      || !Number.isInteger(receipt.revision) || receipt.revision !== event.revision
      || !text(receipt.template_id) || !text(receipt.sql)
      || typeof receipt.valid_for_approval !== 'boolean'
      || (!receipt.valid_for_approval && !text(receipt.blocked_reason))) return false;

  const targets = receipt.targets;
  if (Array.isArray(targets)) {
    if (!targets.length && receipt.valid_for_approval) return false;
    const missingBatch = receipt.template_id === 'quarantine_missing_source_batch';
    for (const target of targets) {
      if (!record(target) || !text(target.batch_id)) return false;
      if (missingBatch) {
        if (target.stg_id !== null || target.order_id !== null) return false;
      } else if (!Number.isSafeInteger(target.stg_id) || target.stg_id <= 0 || !text(target.order_id)) {
        return false;
      }
    }
  } else if (!record(targets) || !text(targets.batch_id) || !Array.isArray(targets.order_ids)
      || !targets.order_ids.every(text)) return false;

  for (const snapshot of [receipt.before, receipt.after]) {
    const kpi = snapshot?.exec_finance_kpi;
    if (!record(kpi) || !rowCount(kpi.total_orders) || !Number.isFinite(kpi.total_gmv_cents)) return false;
    if (snapshot.mart_daily_revenue != null && (!Array.isArray(snapshot.mart_daily_revenue)
        || !snapshot.mart_daily_revenue.every(record))) return false;
  }
  if (!record(receipt.table_diffs) || !Object.keys(receipt.table_diffs).length) return false;
  for (const diff of Object.values(receipt.table_diffs)) {
    if (!record(diff) || !rowCount(diff.before ?? diff.before_count)
        || !rowCount(diff.after ?? diff.after_count)) return false;
  }
  const checks = receipt.post_checks?.checks ?? receipt.post_checks;
  return Array.isArray(checks) && checks.length > 0 && checks.every(check =>
    record(check) && text(check.check_name ?? check.name) && ['pass', 'fail'].includes(check.status));
}
function historicalDecision(event, options) {
  const identity = `Event #${event.event_id} · Revision ${event.revision}`;
  const recorded = `<small>${timestamp(event.created_at)} · ${identifier(event.incident_id)}</small>`;
  const summary = `<article style="padding-block:8px"><strong>${e(identity)}</strong><br>${recorded}<p>${e(event.summary)}</p></article>`;
  const receipt = field(event, 'details')?.receipt;
  if (!completeHistoricalReceipt(receipt, event)) return summary;
  try {
    return historicalReceiptDisclosure(event, receipt, options, identity, recorded);
  } catch {
    // Isolate malformed archived evidence from the active investigation.
    return summary;
  }
}
function historicalTargetScope(targets) {
  if (!Array.isArray(targets)) {
    return `<div class="mono" style="overflow-wrap:anywhere">${details(targets)}</div>`;
  }
  if (!targets.length) return empty('No targets were selected for this blocked sandbox attempt.');
  if (targets[0].stg_id === null) {
    return `<p class="caption">Missing source delivery. No staging rows or order IDs were available.</p>${table(['Batch ID'], targets.map(target => [e(target.batch_id)]))}`;
  }
  return table(['Batch ID', 'Staging ID', 'Order ID'], targets.map(target => [
    e(target.batch_id), e(target.stg_id), e(target.order_id),
  ]));
}
function historicalReceiptDisclosure(event, receipt, options, identity, recorded) {
  const key = `historical-${event.event_id}`;
  const template = options.find(item => item.id === receipt.template_id);
  const name = template?.label || template?.name || template?.title || label(receipt.template_id);
  const passed = receipt.valid_for_approval;
  const verdict = passed ? 'Passed' : 'Blocked';
  const targets = receipt.targets;
  const checks = list(receipt.post_checks?.checks ?? receipt.post_checks);
  const scope = historicalTargetScope(targets);
  const sql = `<pre id="${e(key)}-sql" tabindex="0" aria-label="Recorded SQL for event ${e(event.event_id)}" style="max-height:24rem;overflow:auto"><code>${e(receipt.sql || 'No SQL was recorded.')}</code></pre>`;
  const body = `<div style="min-width:0;padding:10px 0 12px">
    ${recorded}
    <p style="margin-block:8px"><span class="badge ${passed ? 'healthy' : 'critical'}">${verdict}</span> <code>${e(receipt.template_id)}</code></p>
    ${receipt.blocked_reason ? `<p class="reporting-note warning">${e(receipt.blocked_reason)}</p>` : ''}
    ${disclosure('Target scope', scope, `${key}-scope`)}
    ${disclosure('Recorded SQL', sql, `${key}-sql`)}
    <h3 style="margin-block:12px 6px">Financial and row changes</h3>
    ${table(diffHeadings, receiptChanges(receipt), 'No row count or KPI changes recorded.', 'diff-table')}
    ${incompleteReporting(receipt.after) ? '<p class="reporting-note warning">Finance reporting remained incomplete in this simulation.</p>' : ''}
    ${disclosure(`Post-checks (${checks.length})`, renderQualityChecks(checks), `${key}-checks`)}
  </div>`;
  return disclosure(`${identity} · ${verdict} · ${name}`, body, key);
}
function sandboxHistory(events, incidentId, options) {
  const decisions = list(events)
    .filter(event => event.event_type === 'dry_run' && event.incident_id === incidentId)
    .sort((a, b) => b.event_id - a.event_id);
  if (!decisions.length) return '';
  return `<section aria-label="Sandbox history" style="min-width:0;border-top:1px solid #CBD5E1;padding-top:12px">
    <h3>Sandbox history (${decisions.length})</h3>
    <p class="caption">Read-only decisions · Newest first</p>
    ${decisions.map(event => historicalDecision(event, options)).join('')}
  </section>`;
}
export function renderIncidentWalkthrough(incident, templates = [], revision, selectedTemplate, suppliedReceipt, approvalRestriction = '', auditEvents = []) {
  if (!incident) return empty('Select an incident to inspect findings and recovery options.');
  const evidence = field(incident, 'evidence') ?? {};
  const diagnosis = field(incident, 'ml_diagnosis') ?? {};
  const options = templateOptions(templates);
  const receipt = suppliedReceipt === undefined ? field(incident, 'dry_run_receipt') : suppliedReceipt;
  const selected = selectedTemplate ?? receipt?.template_id ?? incident.recommended_template_id;
  const choice = options.find(item => item.id === selected);
  const matching = receipt && receipt.incident_id === incident.incident_id && receipt.template_id === selected ? receipt : null;
  const resolved = incident.status === 'resolved';
  const available = Boolean(incident.recommended_template_id && choice);
  const stale = matching && (!Number.isInteger(revision) || matching.revision !== revision);
  const restriction = resolved ? 'Already resolved. Approval is closed.'
    : !available ? 'No automated repair is available. Inspect the source and recheck monitoring.'
    : stale ? 'The data revision has changed. Run the sandbox again.'
    : approvalRestriction;
  const reason = restriction || (!matching ? 'Run the sandbox before approval.'
    : matching.valid_for_approval !== true ? matching.blocked_reason || 'Validation blocked approval.' : '');
  const rows = evidence.offending_rows ?? evidence.sample_rows ?? evidence.rows ?? evidence.examples;
  const impacted = list(field(incident, 'impacted_nodes'));
  const prediction = diagnosis.predicted_class ?? diagnosis.prediction ?? diagnosis.predicted_label ?? diagnosis.predicted_fault_type ?? diagnosis.label ?? diagnosis.fault_type;
  const confidence = diagnosis.confidence ?? diagnosis.confidence_score;
  const affected = evidence.affected_count ?? evidence.affected_row_count ?? (finite(evidence.affected_rows) && !Array.isArray(evidence.affected_rows) ? evidence.affected_rows : null);
  const scope = incident.fault_type === 'missing_batch' ? 'Missing delivery · Source data incomplete' : finite(affected) ? `${count(affected)} affected rows` : Array.isArray(evidence.order_ids) ? `${count(evidence.order_ids.length)} affected orders` : '';
  const samples = list(rows).filter(row => row && typeof row === 'object');
  const step = (heading, content) => `<section class="step walkthrough-step" style="min-width:0;padding:12px 0;border-top:1px solid #CBD5E1"><h3 style="margin:0 0 6px">${e(heading)}</h3>${content}</section>`;
  const diagnosisSummary = prediction ? `k-NN · ${e(label(prediction))}${finite(confidence) ? ` · ${e(percent(confidence))} confidence` : ''}` : 'No model prediction recorded.';
  const disagreement = prediction && incident.fault_type && prediction !== incident.fault_type;
  const warning = disagreement ? `<p class="model-warning warning"><strong>Model disagreement.</strong> The prediction differs from the ${e(label(incident.fault_type))} finding. Verified checks determine repair eligibility.</p>` : '';
  const findings = `<div>${e(scope)}${scope ? ' · ' : ''}${diagnosisSummary}</div>${warning}${disclosure('Model evidence and limitations', `<p>Nearest neighbors measure similarity to generated examples. They cannot establish causality or authorize a repair.</p>${contributions(diagnosis)}${technical(diagnosis)}`)}`;
  const source = `<strong title="${e(incident.root_cause_node)}">${e(stageName(incident.root_cause_node))}</strong>${impacted.length ? ` → ${impacted.map(id => `<span title="${e(id)}">${e(stageName(id))}</span>`).join(' · ')}` : ''}${evidence.batch_id ? `<br><small>Batch ${identifier(evidence.batch_id)}</small>` : ''}${disclosure('Recorded evidence and source rows', `${samples.length ? records(samples) : empty('No sample rows recorded.')}${technical(evidence)}`)}`;
  const selector = `<div style="display:flex;align-items:end;gap:10px;flex-wrap:wrap"><label for="template-select" style="min-width:0;flex:1 1 220px">Repair template<select id="template-select" style="display:block;width:100%;max-width:100%;margin-top:4px" ${resolved || !incident.recommended_template_id ? 'disabled' : ''}>${!available ? `<option value="">${e(resolved && matching ? label(matching.template_id) : 'No recommended template')}</option>` : ''}${options.map(item => `<option value="${e(item.id)}" ${item.id === selected ? 'selected' : ''}>${e(item.label || item.name || item.title || label(item.id))}</option>`).join('')}</select></label><button type="button" id="btn-dry-run" ${resolved || !available ? 'disabled' : ''}>Sandbox Dry-Run</button></div>`;
  const preview = matching ? '' : sqlPreview(resolved ? 'No historical SQL was recorded.' : choice?.sql ?? choice?.sql_preview ?? (available ? 'SQL will be returned by sandbox validation.' : 'No SQL available.'));
  const diff = matching ? renderDryRunDiff(matching, restriction) : resolved ? empty('No sandbox receipt was recorded for this incident.') : available ? renderDryRunDiff(null) : '';
  const history = resolved ? `<p>${incident.resolved_revision != null ? `Resolved at revision <strong>${e(incident.resolved_revision)}</strong>` : 'Resolved'} · ${timestamp(incident.updated_at)}</p>${incident.resolution_summary ? `<p>${e(incident.resolution_summary)}</p>` : ''}` : '';
  const approval = `${history}<p id="approval-reason" style="margin:6px 0 10px">${e(reason || `Validated against revision ${revision}. Approval applies this exact template.`)}</p><button type="button" id="btn-approve-apply" aria-describedby="approval-reason" ${reason ? 'disabled' : ''}>${reason ? 'Approval unavailable' : 'Approve &amp; Apply Fix'}</button>`;
  return `<div class="panel-body" data-walkthrough-id="${e(incident.incident_id)}" style="min-width:0;max-width:100%;overflow-wrap:anywhere;${numeric}"><header style="margin-bottom:12px"><h2 style="margin:0 0 6px">${e(incidentTitle(incident))}</h2>${badge(incident.status)} ${incident.severity ? badge(incident.severity) : ''} ${identifier(incident.incident_id)} · ${timestamp(incident.created_at)}</header>${step('1. Findings', findings)}${step('2. Source and downstream impact', source)}${step('3. Inspect and validate SQL', `${selector}${preview}<div id="dry-run-diff">${diff}</div>`)}${step(resolved ? '4. Recovery history' : '4. Approve recovery', approval)}${sandboxHistory(auditEvents, incident.incident_id, options)}</div>`;
}
export function renderBenchmark(result = {}) {
  const classes = Array.isArray(result.per_class) ? result.per_class.map(row => [row.label ?? row.class ?? row.fault_type, row]) : entries(result.per_class);
  const matrix = result.confusion_matrix ?? {};
  const labels = result.labels ?? result.class_names ?? (Array.isArray(matrix) ? classes.map(([name]) => name) : [...new Set([...Object.keys(matrix), ...Object.values(matrix).flatMap(row => Object.keys(row))])]);
  const matrixRows = entries(matrix).map(([key, row], index) => [e(Array.isArray(matrix) ? labels[index] : key), ...labels.map((name, column) => e(display(Array.isArray(row) ? row[column] : row[name] ?? 0)))]);
  const metrics = [
    ['Macro F1', result.macro_f1],
    ['False alarm rate', result.false_alarm_rate],
    ['False repair suggestion rate', result.false_repair_suggestion_rate],
  ];
  const training = result.train_size ?? result.train_ids?.length;
  const heldOut = result.test_size ?? result.test_ids?.length;
  const metadata = [
    result.seed != null ? `Seed ${result.seed}` : '',
    finite(training) ? `${count(training)} training examples` : '',
    finite(heldOut) ? `${count(heldOut)} held-out examples` : '',
  ].filter(Boolean).join(' · ');
  const cards = metrics.map(([name, value]) => metricCard(name, percent(value))).join('');
  return `<section data-benchmark-part="summary">${cards}</section><section data-benchmark-part="metadata">${e(metadata)}</section><section data-benchmark-part="table">${table(['Class', 'Precision', 'Recall', 'F1', 'Support'], classes.map(([name, row]) => [e(name), percent(row.precision), percent(row.recall), percent(row.f1), count(row.support)]))}<h3>Confusion matrix</h3>${table(['Actual / predicted', ...labels], matrixRows)}</section><section data-benchmark-part="limits">${details(result.limitations ?? 'Synthetic held-out examples cannot establish production performance.')}</section>`;
}
export function renderComparison(comparison = {}) {
  const rows = list(comparison.rows);
  const fields = [['step', 'Workflow step'], ['monte_carlo', 'Monte Carlo'], ['soda', 'Soda'], ['dataguard', 'DataGuard']];
  const extras = [...new Set(rows.flatMap(row => Object.keys(row)))].filter(key => !fields.some(([name]) => name === key));
  extras.forEach(key => fields.push([key, key.includes('github') ? 'GitHub review' : label(key)]));
  const sources = Array.isArray(comparison.sources) ? comparison.sources : Object.values(comparison.sources ?? {});
  const links = sources.map(source => {
    const url = typeof source === 'string' ? source : source.url ?? source.href;
    const title = source.title ?? source.label ?? url;
    return `<li>${/^https:\/\//i.test(url ?? '') ? `<a href="${e(url)}" target="_blank" rel="noopener noreferrer">${e(title)}</a>` : e(display(source))}</li>`;
  }).join('');
  const additional = entries(comparison).filter(([key]) => !['rows', 'sources', 'disclaimer'].includes(key));
  return `<section data-comparison-part="matrix"><p class="comparison-disclaimer">${e(comparison.disclaimer ?? 'Documentation comparison only. No live competitor trials were performed.')}</p>${table(fields.map(([, name]) => name), rows.map(row => fields.map(([key]) => details(row[key]))))}</section><section data-comparison-part="gaps">${additional.map(([key, value]) => `<h3>${e(label(key))}</h3>${details(value)}`).join('')}<h3>Documentation sources</h3><ul>${links}</ul></section>`;
}
