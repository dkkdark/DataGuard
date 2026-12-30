import test from 'node:test';
import assert from 'node:assert/strict';
import {
  escapeHtml, renderOrdersTable, renderCsvErrors, renderNodeInspector,
  renderTimeSeriesChart, renderLineageGraph, renderDryRunDiff,
  renderBenchmark, renderComparison, renderIncidentWalkthrough,
} from '../dataguard/static/renderers.mjs';
import { readFile } from 'node:fs/promises';
import { chromium } from 'playwright-core';

const attack = `<img src=x onerror=alert(1)> "quoted" 'single' & tail`;

function markup(value) {
  assert.equal(typeof value, 'string');
  assert.ok(value.trim().length > 0);
  return value;
}

function visible(html) {
  return html.replace(/<[^>]*>/g, ' ').replace(/&nbsp;|&#160;/gi, ' ')
    .replace(/&minus;|−/g, '-').replace(/\s+/g, ' ').trim();
}

function attribute(tag, name) {
  const match = tag.match(new RegExp(`\\s${name}\\s*=\\s*(["'])(.*?)\\1`, 'i'));
  return match?.[2];
}

function tagged(html, name) {
  return [...html.matchAll(/<[a-z][^>]*>/gi)].map(m => m[0])
    .filter(tag => attribute(tag, name) !== undefined);
}

function safeOutput(html) {
  markup(html);
  assert.doesNotMatch(html, /<\s*img\b/i);
  assert.doesNotMatch(html, /<[^>]*\sonerror\s*=\s*alert\(1\)/i);
  assert.ok(html.includes(escapeHtml(attack)), 'The escaped original value must remain inspectable');
}

const order = {
  stg_id: 17, batch_id: 'B-009', order_id: 'ORD-701', customer_id: 'C-312',
  sku: attack, quantity: 3, unit_price_cents: 1599, currency: 'USD',
  status: 'paid', created_at: '2026-03-01T10:00:00+00:00', schema_valid: 1,
};

test('renderers import and execute without browser globals', () => {
  assert.equal(typeof globalThis.window, 'undefined');
  assert.equal(typeof globalThis.document, 'undefined');
  assert.equal(escapeHtml('plain text 42'), 'plain text 42');
});

test('escapeHtml encodes markup, both quote styles and ampersands without losing text', () => {
  const escaped = escapeHtml(attack);
  assert.doesNotMatch(escaped, /[<>"']/);
  assert.match(escaped, /&(?:lt|#0*60|#x0*3c);img src=x onerror=alert\(1\)&(?:gt|#0*62|#x0*3e);/i);
  assert.match(escaped, /&(?:quot|#0*34|#x0*22);quoted&(?:quot|#0*34|#x0*22);/i);
  assert.match(escaped, /&(?:apos|#0*39|#x0*27);single&(?:apos|#0*39|#x0*27);/i);
  assert.match(escaped, /&(?:amp|#0*38|#x0*26); tail/i);
  assert.match(escapeHtml('&lt;script&gt;'), /&amp;lt;script&amp;gt;/i);
});

test('order table preserves real order identity and safely displays uploaded SKU', () => {
  const html = renderOrdersTable([order]);
  safeOutput(html);
  assert.match(html, /<table\b/i);
  assert.match(html, /<t[dh]\b/i);
  assert.match(visible(html), /ORD-701/);
  assert.match(visible(html), /C-312/);
});

test('CSV errors associate each rejected row with its escaped diagnostic', () => {
  const html = renderCsvErrors([{ row: 27, message: attack }, { row: 41, message: 'Invalid quantity' }]);
  safeOutput(html);
  const text = visible(html);
  assert.match(text, /\b27\b.*?onerror=alert\(1\)/i);
  assert.match(text, /\b41\b.*?Invalid quantity/i);
});

test('lineage inspector safely renders the selected node and its actual sample row', () => {
  const node = { id: 'stg_orders_validated', label: 'Validated orders', status: 'root-cause' };
  const html = renderNodeInspector(node, [order]);
  safeOutput(html);
  assert.match(visible(html), /Validated orders|stg_orders_validated/i);
  assert.match(visible(html), /ORD-701/);
  assert.match(visible(html), /sku/i);
});

function runs(count, flat = false) {
  return Array.from({ length: count }, (_, i) => ({
    run_id: `RUN-${100 + i}`,
    run_ts: new Date(Date.UTC(2026, 2, i + 1, 12)).toISOString(),
    batch_id: `B-${100 + i}`, row_count: 70 + i,
    gross_revenue_cents: flat ? 125000 : i === 16 ? 980000 : 125000 + (i % 5) * 1570,
    avg_order_cents: 1700, duplicate_count: 0, null_violation_count: 0,
    schema_drift_count: 0, freshness_lag_minutes: 5, status: 'healthy',
  }));
}

function finiteChart(html) {
  markup(html);
  assert.doesNotMatch(html, /NaN|[+-]?Infinity|undefined|null/i);
  for (const match of html.matchAll(/\s(?:cx|cy|x1|x2|y1|y2|r)=["']([^"']*)["']/gi)) {
    assert.match(match[1], /^-?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?%?$/i);
    assert.ok(Number.isFinite(parseFloat(match[1])));
  }
}

test('empty history has an honest empty state and no invented observations', () => {
  const html = renderTimeSeriesChart([]);
  finiteChart(html);
  assert.equal(tagged(html, 'data-run-id').length, 0);
  assert.match(visible(html), /no (?:historical |recent |available )?(?:runs|history|data|observations)|empty|not enough|awaiting|no .*yet/i);
});

for (const [label, history] of [
  ['one run', runs(1)], ['flat baseline', runs(16, true)],
  ['seventeen runs including a revenue spike', runs(17)],
]) {
  test(`time series preserves finite geometry and hover data for ${label}`, () => {
    const html = renderTimeSeriesChart(history);
    finiteChart(html);
    assert.match(html, /<svg\b[^>]*>[\s\S]*<\/svg>/i);
    const points = tagged(html, 'data-run-id');
    assert.equal(points.length, history.length);
    for (const run of history) {
      const matches = points.filter(p => attribute(p, 'data-run-id') === run.run_id);
      assert.equal(matches.length, 1, run.run_id);
      const point = matches[0];
      assert.equal(attribute(point, 'data-rows'), String(run.row_count));
      assert.equal(attribute(point, 'data-revenue'), String(run.gross_revenue_cents));
      assert.match(point, /\stabindex=["']0["']/i, 'Each hover target must be keyboard reachable');
    }
    if (history.length >= 16) {
      const labels = [...html.matchAll(/<text\b[^>]*>([\s\S]*?)<\/text>/gi)].map(m => visible(m[1]));
      assert.ok(labels.some(label => /date|time|run|day/i.test(label)), 'X axis identifies time or runs');
      assert.ok(labels.some(label => /revenue|gmv|usd|\$/i.test(label)), 'Y axis identifies revenue');
      assert.ok(labels.filter(label => /\d/.test(label)).length >= 3, 'Numeric or date ticks are visible');
      assert.match(html, /<(?:line|path|g)\b[^>]*(?:grid|tick)/i);
      assert.match(html, /<(?:rect|path|polygon|g)\b[^>]*(?:threshold|baseline|normal[-_ ]?band|mad[-_ ]?band|confidence[-_ ]?band)/i);
    }
  });
}

test('chart associates the outlier with a visibly higher revenue coordinate', () => {
  const history = runs(17);
  const points = tagged(renderTimeSeriesChart(history), 'data-run-id');
  function y(id) {
    const point = points.find(p => attribute(p, 'data-run-id') === id);
    assert.ok(point);
    const value = attribute(point, 'cy') ?? attribute(point, 'y') ?? attribute(point, 'transform')?.match(/translate\(\s*[-.\d]+[ ,]+([-.\d]+)/)?.[1];
    assert.ok(value !== undefined && Number.isFinite(Number(value)), `Missing plotted Y coordinate for ${id}`);
    return Number(value);
  }
  assert.ok(y('RUN-116') < y('RUN-100'));
});

const nodes = [
  { id: 'raw_orders_ingest', label: 'Raw orders', status: 'healthy' },
  { id: 'stg_orders_validated', label: 'Validated orders', status: 'root-cause' },
  { id: 'mart_daily_revenue', label: 'Daily revenue', status: 'impacted' },
  { id: 'mart_customer_ltv', label: 'Customer LTV', status: 'impacted' },
  { id: 'exec_finance_kpi', label: 'Finance KPI', status: 'impacted' },
];
const edges = [[0, 1], [1, 2], [1, 3], [2, 4], [3, 4]].map(([from, to]) => ({ from: nodes[from].id, to: nodes[to].id }));

test('lineage displays five selectable nodes with mutually exclusive causal classes and directed links', () => {
  const html = markup(renderLineageGraph({ nodes, edges }));
  const targets = tagged(html, 'data-node-id');
  assert.equal(targets.length, nodes.length);
  for (const node of nodes) {
    const matches = targets.filter(tag => attribute(tag, 'data-node-id') === node.id);
    assert.equal(matches.length, 1, node.id);
    const target = matches[0];
    const classes = attribute(target, 'class') ?? '';
    assert.match(classes, new RegExp(`(?:^|[\\s_-])${node.status}(?:$|[\\s_-])`));
    for (const other of ['root-cause', 'impacted', 'healthy'].filter(s => s !== node.status)) {
      assert.doesNotMatch(classes, new RegExp(`(?:^|[\\s_-])${other}(?:$|[\\s_-])`));
    }
    assert.ok(visible(html).includes(node.label));
    assert.ok(/^<button\b/i.test(target) || attribute(target, 'tabindex') === '0', node.id);
  }
  assert.match(html, /<svg\b/i);
  assert.ok((html.match(/<(?:line|path|polyline)\b/gi) ?? []).length >= edges.length);
  assert.match(html, /marker-end|arrow/i);
});

test('lineage status follows the supplied root instead of a hard-coded stage', () => {
  const changed = nodes.map((node, i) => ({ ...node, status: i === 0 ? 'root-cause' : 'impacted' }));
  const targets = tagged(renderLineageGraph({ nodes: changed, edges }), 'data-node-id');
  const root = targets.find(tag => attribute(tag, 'data-node-id') === nodes[0].id);
  const staging = targets.find(tag => attribute(tag, 'data-node-id') === nodes[1].id);
  assert.match(attribute(root, 'class'), /root-cause/);
  assert.match(attribute(staging, 'class'), /impacted/);
  assert.doesNotMatch(attribute(staging, 'class'), /root-cause/);
});

const receipt = {
  incident_id: 'INC-93', template_id: 'deduplicate_staging_orders', revision: 12,
  sql: 'DELETE FROM stg_orders_validated WHERE stg_id IN (SELECT MAX(stg_id) FROM stg_orders_validated GROUP BY order_id HAVING COUNT(*) > 1);',
  before: { exec_finance_kpi: { total_orders: 103, total_gmv_cents: 178945, active_customers: 61, health_flag: 'critical' } },
  after: { exec_finance_kpi: { total_orders: 101, total_gmv_cents: 171245, active_customers: 61, health_flag: 'healthy' } },
  table_diffs: { stg_orders_validated: { before: 103, after: 101 }, quarantined_orders: { before: 8, after: 10 } },
  post_checks: [{ check_name: 'duplicate_ids', status: 'pass' }],
  valid_for_approval: true, blocked_reason: '',
};

test('valid sandbox receipt exposes SQL, table counts, KPI changes and approval readiness', () => {
  const html = markup(renderDryRunDiff(receipt));
  const text = visible(html);
  assert.ok(html.includes(escapeHtml(receipt.sql)), 'Show the exact escaped SQL submitted for review');
  assert.match(text, /stg_orders_validated/i);
  assert.match(text, /quarantined_orders/i);
  for (const count of [103, 101, 8, 10]) assert.match(text, new RegExp(`\\b${count}\\b`));
  assert.match(text, /gmv|gross revenue/i);
  assert.match(text, /1,?789\.45|178,?945/);
  assert.match(text, /1,?712\.45|171,?245/);
  assert.match(text, /-\s*\$?\s*(?:77(?:\.00)?|7,?700)\b|\$\s*-\s*77(?:\.00)?\b/);
  assert.match(text, /-\s*2\b/);
  assert.match(text, /ready (?:for|to) (?:approval|approve|apply)|approval[- ]ready|valid for approval|eligible for approval/i);
  assert.doesNotMatch(text, /false repair blocked|approval blocked/i);
});

test('failed post-checks show the specific false-repair warning and never advertise approval', () => {
  const failed = { ...receipt, valid_for_approval: false,
    blocked_reason: `Duplicate IDs remain after validation. ${attack}`,
    post_checks: [{ check_name: 'duplicate_ids', status: 'fail' }] };
  const html = markup(renderDryRunDiff(failed));
  safeOutput(html);
  const text = visible(html);
  assert.match(text, /Duplicate IDs remain after validation/i);
  assert.match(text, /blocked|false repair|cannot (?:approve|apply)|approval denied/i);
  assert.doesNotMatch(text, /(?:^|[.!]\s+)ready for approval|approval[- ]ready|eligible for approval/i);
  assert.doesNotMatch(html, /<button\b(?![^>]*\bdisabled\b)[^>]*>\s*(?:approve|apply)/i);
});

test('benchmark presents held-out fractions as accurate metrics with class results and limitations', () => {
  const result = {
    macro_f1: 0.9375, false_alarm_rate: 0.025, false_repair_suggestion_rate: 0.0125,
    limitations: ['Synthetic orders do not represent production drift.', attack],
    per_class: { schema_drift: { precision: 0.92, recall: 0.88, f1: 0.8996, support: 25 } },
    confusion_matrix: { schema_drift: { schema_drift: 22, healthy: 3 }, healthy: { schema_drift: 1, healthy: 39 } },
  };
  const html = markup(renderBenchmark(result));
  safeOutput(html);
  const text = visible(html);
  assert.match(text, /F[- ]?1/i);
  assert.match(text, /93\.75\s*%|0\.9375\b/);
  assert.match(text, /false[- ]alarm/i);
  assert.match(text, /2\.50?\s*%|0\.025\b/);
  assert.match(text, /false[- ]repair/i);
  assert.match(text, /1\.25\s*%|0\.0125\b/);
  assert.match(text, /Synthetic orders do not represent production drift\./);
  assert.match(text, /schema[_ ]drift/i);
  assert.match(text, /precision/i);
  assert.match(text, /recall/i);
  assert.match(text, /confusion/i);
  assert.match(text, /\b22\b/);
  assert.match(text, /\b39\b/);
  assert.match(html, /<table\b/i);
});

test('comparison preserves evidence, non-live disclaimer and distinct workflow steps', () => {
  const comparison = {
    rows: [
      { step: 'Detect schema drift', monte_carlo: 'Trace upstream lineage', soda: 'Evaluate data contracts', dataguard: 'Inject a local schema fault' },
      { step: 'Replay on return', monte_carlo: 'Review documented investigation', soda: 'Review documented checks', dataguard: `Reopen persisted evidence ${attack}` },
    ],
    disclaimer: 'Documentation comparison only. No live competitor trials were performed.',
    sources: ['https://docs.getmontecarlo.com/docs/troubleshooting-agent', 'https://docs.soda.io/'],
  };
  const html = markup(renderComparison(comparison));
  safeOutput(html);
  const text = visible(html);
  assert.match(html, /<table\b/i);
  assert.match(text, /Monte Carlo/i);
  assert.match(text, /Soda/i);
  assert.match(text, /DataGuard/i);
  assert.ok(text.includes(comparison.disclaimer));
  for (const row of comparison.rows) {
    for (const value of Object.values(row)) assert.ok(text.includes(value.replace(attack, '').trim()), value);
  }
  for (const source of comparison.sources) assert.ok(html.includes(source), source);
});

const repairTemplates = [
  { template_id: receipt.template_id, label: 'Remove duplicate orders', sql: receipt.sql },
  { template_id: 'normalize_schema_drift_v2', label: 'Normalize order schema', sql: 'UPDATE stg_orders_validated SET schema_valid = 1 WHERE schema_valid = 0;' },
];

const openIncident = {
  incident_id: receipt.incident_id, status: 'open', fault_type: 'duplicate_ids',
  created_at: '2026-03-01T10:00:00+00:00', root_cause_node: 'stg_orders_validated',
  impacted_nodes: ['mart_daily_revenue', 'exec_finance_kpi'],
  recommended_template_id: receipt.template_id,
  evidence: { batch_id: 'B-009', order_ids: ['ORD-701'], sample_rows: [order] },
  ml_diagnosis: { predicted_class: 'duplicate_ids', confidence: 0.77123456789,
    feature_contributions: { duplicate_count: 0.82 }, nearest_neighbors: [{ id: 'TRAIN-SECRET-319' }] },
};

test('walkthrough summarizes the actual predicted_class and keeps technical evidence inspectable', () => {
  const incident = { ...openIncident, fault_type: 'schema_drift', root_cause_node: 'raw_orders_ingest',
    recommended_template_id: repairTemplates[1].template_id,
    ml_diagnosis: { ...openIncident.ml_diagnosis, predicted_class: 'schema_drift', prediction: 'obsolete_alias' } };
  const html = markup(renderIncidentWalkthrough(incident, repairTemplates, 12));
  const summary = visible(html.replace(/<details\b[^>]*>[\s\S]*?<\/details>/gi, ''));
  assert.match(summary, /k-NN.*schema drift.*77(?:\.1(?:2)?)?\s*%/i);
  assert.doesNotMatch(summary, /No model prediction|obsolete.alias|TRAIN-SECRET-319|0\.77123456789/i);
  assert.match(summary, /1 affected order/i);
  assert.match(summary, /Raw orders.*Finance KPI/i);
  assert.match(summary, /Normalize order schema/i);
  assert.match(summary, /Sandbox Dry-Run/i);
  assert.match(html, /<details\b[^>]*>[\s\S]*?TRAIN-SECRET-319[\s\S]*?<\/details>/i);
  assert.match(html, /<meter\b/i);
  assert.match(visible(html), /cannot establish causality|limitations/i);
  assert.ok(html.includes(escapeHtml(repairTemplates[1].sql)));
  safeOutput(html);
});

test('walkthrough permits only a successful receipt for this incident, template and revision', () => {
  for (const [name, incident, candidate, revision, restriction, enabled] of [
    ['current', openIncident, receipt, 12, '', true],
    ['absent', openIncident, null, 12, '', false],
    ['foreign incident', openIncident, { ...receipt, incident_id: 'INC-94' }, 12, '', false],
    ['other template', openIncident, { ...receipt, template_id: repairTemplates[1].template_id }, 12, '', false],
    ['stale', openIncident, receipt, 13, '', false],
    ['failed', openIncident, { ...receipt, valid_for_approval: false, blocked_reason: 'Duplicates remain' }, 12, '', false],
    ['resolved', { ...openIncident, status: 'resolved' }, receipt, 12, '', false],
    ['unverified', openIncident, receipt, 12, 'State verification failed', false],
  ]) {
    const html = renderIncidentWalkthrough(incident, repairTemplates, revision, receipt.template_id, candidate, restriction);
    const button = tagged(html, 'id').find(tag => attribute(tag, 'id') === 'btn-approve-apply');
    assert.ok(button, name);
    assert.equal(!/\sdisabled(?:\s|=|>)/i.test(button), enabled, name);
    if (!enabled) assert.doesNotMatch(visible(html), /ready for approval/i, name);
  }
});

// Exercise the real browser controller and renderers against controlled HTTP responses.
async function approvalConsole(t) {
  const browser = await chromium.launch({ channel: 'chrome', headless: true });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const modules = new Map(await Promise.all(['app.mjs', 'renderers.mjs'].map(async name =>
    [`/${name}`, await readFile(new URL(`../dataguard/static/${name}`, import.meta.url), 'utf8')])));
  const shell = `<!doctype html><html lang="en"><body>
    <nav id="sidebar-nav"><button id="nav-incidents">Incidents</button><button id="nav-quality">Quality</button></nav>
    <main><div id="status-banner" role="status"></div><button id="btn-run-monitor">Recheck</button>
    <select id="fault-select"><option value="duplicate_ids">Duplicates</option><option value="schema_drift">Schema drift</option></select>
    <button id="btn-break-pipeline">Break Pipeline</button>
    <div id="lineage-graph-box"></div><div id="lineage-inspector"></div>
    <section id="view-incidents"><div id="incidents-list"></div><div id="incident-walkthrough"></div></section>
    <section id="view-quality"><textarea id="csv-input"></textarea><button id="btn-upload-csv">Upload</button><div id="csv-validation-output"></div></section>
    </main><script type="module" src="/app.mjs"></script></body></html>`;
  const api = { saved: null, revision: 12, failState: false, transform: value => value,
    requests: [], csvGate: null, applyStatus: 409, rejectedInputs: 6,
    extraIncidents: [], breakResult: {}, onBreak: () => {} };
  const path = `/api/incidents/${receipt.incident_id}`;
  await page.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const key = url.pathname;
    if (url.origin !== 'http://127.0.0.1:8765') return route.abort();
    if (key === '/') return route.fulfill({ contentType: 'text/html', body: shell });
    if (modules.has(key)) return route.fulfill({ contentType: 'text/javascript', body: modules.get(key) });
    if (key === '/favicon.ico') return route.fulfill({ status: 204 });
    const body = request.postData() ? request.postDataJSON() : null;
    api.requests.push({ method: request.method(), key, body });
    const send = (json, status = 200) => route.fulfill({ status, json });
    const incident = { ...openIncident, dry_run_receipt: api.saved };
    if (key === '/api/benchmark' || key === '/api/comparison') return send({});
    if (key === '/api/state') {
      if (api.failState) return send({ error: { message: 'State unavailable' } }, 503);
      return send({ revision: api.revision, incidents: [incident, ...api.extraIncidents], templates: repairTemplates,
        meta: { clock_offset_minutes: 0, ollama_enabled: false }, lineage: { nodes, edges },
        historical_runs: runs(16), stg_orders_validated: [order], audit_events: [], check_results: [],
        quarantined_orders: [], metrics: { rejected_inputs: api.rejectedInputs }, narrative: {}, exec_finance_kpi: receipt.before.exec_finance_kpi });
    }
    if (key === path) return send({ incident });
    if (key === `${path}/dry-run`) {
      const result = structuredClone(receipt);
      api.saved = api.transform(structuredClone(result));
      return send(result);
    }
    if (key === '/api/pipeline/break') {
      api.onBreak();
      return send(api.breakResult);
    }
    if (key === '/api/orders/csv') {
      if (api.csvGate) await api.csvGate;
      api.rejectedInputs++;
      return send({ error: { message: 'Invalid CSV', errors: [{ row: 2, message: 'Invalid quantity' }] } }, 422);
    }
    if (key === '/api/monitor/run') return send({});
    if (key === `${path}/apply`) return send({ error: { code: 'STALE_REVISION', message: 'Revision changed' } }, api.applyStatus);
    errors.push(`Unexpected request ${request.method()} ${key}`);
    return send({ error: { message: 'Unexpected endpoint' } }, 404);
  });
  await page.goto('http://127.0.0.1:8765/#incidents');
  const approval = page.locator('#btn-approve-apply');
  const sandbox = page.locator('#btn-dry-run');
  const banner = page.locator('#status-banner');
  const idle = async () => {
    await page.waitForSelector('main[aria-busy="false"]');
    assert.deepEqual(errors, []);
  };
  await idle();
  assert.equal(await approval.isDisabled(), true);
  const validate = async () => {
    const count = api.requests.filter(item => item.key === `${path}/dry-run`).length;
    await sandbox.click();
    await idle();
    const calls = api.requests.filter(item => item.key === `${path}/dry-run`);
    assert.equal(calls.length, count + 1);
    assert.deepEqual(calls.at(-1), { method: 'POST', key: `${path}/dry-run`, body: { template_id: receipt.template_id } });
  };
  const blocked = async () => {
    assert.equal(await approval.isDisabled(), true, 'Approval must remain disabled after the request settles');
    assert.doesNotMatch(await page.locator('#incident-walkthrough').innerText(), /ready for approval/i);
    const before = api.requests.filter(item => item.key.endsWith('/apply')).length;
    await approval.dispatchEvent('click');
    await idle();
    assert.equal(api.requests.filter(item => item.key.endsWith('/apply')).length, before);
    assert.equal(await sandbox.isEnabled(), true, 'Fresh validation remains available');
    assert.equal(await page.locator('#btn-run-monitor').isEnabled(), true);
  };
  return { page, api, path, approval, banner, idle, validate, blocked };
}

test('CSV 422 clears a previously verified approval without any pending incident detail request', async t => {
  const { page, api, path, approval, banner, idle, validate, blocked } = await approvalConsole(t);
  await validate();
  assert.equal(await approval.isEnabled(), true);
  assert.equal(api.requests.filter(item => item.key === path).length, 0);
  await page.click('#nav-quality');
  const draft = 'order_id,quantity\nORD-701,invalid';
  await page.fill('#csv-input', draft);
  let release;
  api.csvGate = new Promise(resolve => { release = resolve; });
  const sent = page.waitForRequest(request => request.url().endsWith('/api/orders/csv'));
  try {
    await page.click('#btn-upload-csv');
    const request = await sent;
    assert.equal(request.method(), 'POST');
    assert.deepEqual(request.postDataJSON(), { csv_text: draft });
    assert.equal(await approval.isDisabled(), true, 'Approval must close when upload begins');
  } finally { release(); }
  await idle();
  assert.match(await banner.innerText(), /422/);
  const uploadIndex = api.requests.findIndex(item => item.key === '/api/orders/csv');
  assert.ok(uploadIndex >= 0);
  assert.ok(api.requests.slice(uploadIndex + 1).some(item => item.method === 'GET' && item.key === '/api/state'),
    'Rejected CSV must refresh authoritative metrics before the error is displayed');
  assert.match(await banner.innerText(), /rejected inputs recorded\s*:\s*7\b/i);
  assert.doesNotMatch(await banner.innerText(), /rejected inputs recorded\s*:\s*6\b/i);
  assert.match(await page.locator('#csv-validation-output').innerText(), /2[\s\S]*Invalid quantity/i);
  assert.equal(await page.inputValue('#csv-input'), draft);
  assert.equal(await page.locator('#btn-upload-csv').isEnabled(), true);
  await page.click('#nav-incidents');
  await blocked();
  await page.reload();
  await idle();
  await blocked();
  await validate();
  assert.equal(await approval.isEnabled(), true, 'A new verified receipt restores approval');
  await approval.click();
  await idle();
  assert.deepEqual(api.requests.filter(item => item.key.endsWith('/apply')), [
    { method: 'POST', key: `${path}/apply`, body: { template_id: receipt.template_id, revision: 12 } },
  ]);
  assert.match(await banner.innerText(), /409.*STALE_REVISION/i);
  await blocked();
});

function schemaIncident(id, createdAt, status = 'open') {
  return { ...openIncident, incident_id: id, created_at: createdAt, status,
    fault_type: 'schema_drift', root_cause_node: 'raw_orders_ingest',
    recommended_template_id: repairTemplates[1].template_id,
    ml_diagnosis: { predicted_class: 'schema_drift', confidence: 0.81 },
    evidence: { batch_id: `B-${id}`, order_ids: ['ORD-802'] } };
}

async function injectSchemaFault(page, api, idle) {
  await page.selectOption('#fault-select', 'schema_drift');
  const start = api.requests.length;
  await page.click('#btn-break-pipeline');
  await idle();
  const calls = api.requests.slice(start);
  assert.deepEqual(calls[0], { method: 'POST', key: '/api/pipeline/break', body: { fault_type: 'schema_drift' } });
  assert.ok(calls.slice(1).some(item => item.method === 'GET' && item.key === '/api/state'));
  assert.equal(await page.locator('#view-incidents').isVisible(), true);
}

test('Break Pipeline selects the newly detected matching fault despite a newer unrelated incident and resolved history', async t => {
  const { page, api, idle, validate, approval, blocked, banner } = await approvalConsole(t);
  await validate();
  assert.equal(await approval.isEnabled(), true);
  api.onBreak = () => {
    api.revision++;
    api.extraIncidents = [
      schemaIncident('INC-RESOLVED', '2026-03-03T12:00:00+00:00', 'resolved'),
      schemaIncident('INC-SCHEMA', '2026-03-01T09:00:00+00:00'),
      { ...openIncident, incident_id: 'INC-OTHER', created_at: '2026-03-02T12:00:00+00:00' },
    ];
  };
  await page.click('#nav-quality');
  await injectSchemaFault(page, api, idle);
  const selected = page.locator('#incidents-list [aria-pressed="true"]');
  assert.equal(await selected.count(), 1);
  assert.equal(await selected.getAttribute('data-incident-id'), 'INC-SCHEMA');
  assert.match(await page.locator('#incident-walkthrough').innerText(), /Order schema drift/i);
  assert.equal(await page.inputValue('#template-select'), repairTemplates[1].template_id);
  assert.equal(await page.locator('#lineage-graph-box [aria-pressed="true"]').getAttribute('data-node-id'), 'raw_orders_ingest');
  assert.match(await page.locator('#lineage-inspector').innerText(), /Raw orders/i);
  assert.match(await banner.innerText(), /fault injected/i);
  await blocked();
});

test('Break Pipeline honors the returned matching incident ID among multiple open incidents of the same fault', async t => {
  const { page, api, idle, blocked } = await approvalConsole(t);
  api.breakResult = { incident_id: 'INC-TARGET' };
  api.onBreak = () => {
    api.revision++;
    api.extraIncidents = [
      schemaIncident('INC-NEWER', '2026-03-04T10:00:00+00:00'),
      schemaIncident('INC-TARGET', '2026-03-02T10:00:00+00:00'),
    ];
  };
  await injectSchemaFault(page, api, idle);
  assert.equal(await page.locator('#incidents-list [aria-pressed="true"]').getAttribute('data-incident-id'), 'INC-TARGET');
  assert.match(await page.locator('#incident-walkthrough').innerText(), /B-INC-TARGET/);
  await blocked();
});

test('Break Pipeline warns and clears repair controls when no open incident matches the injected fault', async t => {
  const { page, api, idle, validate, approval, banner } = await approvalConsole(t);
  await validate();
  assert.equal(await approval.isEnabled(), true);
  api.breakResult = { incident_id: openIncident.incident_id };
  api.onBreak = () => {
    api.revision++;
    api.extraIncidents = [schemaIncident('INC-CLOSED', '2026-03-03T12:00:00+00:00', 'resolved')];
  };
  await injectSchemaFault(page, api, idle);
  assert.match(await banner.innerText(), /no matching open incident/i);
  assert.match(await banner.innerText(), /recheck monitoring/i);
  assert.equal(await page.locator('#incidents-list [aria-pressed="true"]').count(), 0);
  assert.equal(await page.locator('#incident-walkthrough [data-walkthrough-id]').count(), 0);
  assert.equal(await page.locator('#btn-approve-apply:enabled, #btn-dry-run:enabled').count(), 0);
  assert.equal(await page.locator('#btn-run-monitor').isEnabled(), true);
  assert.equal(api.requests.filter(item => item.key.endsWith('/apply')).length, 0);
});

test('CSV rejection reports the refreshed server counter even when it differs from a local increment', async t => {
  const { page, api, idle, banner, validate, blocked } = await approvalConsole(t);
  await validate();
  await page.click('#nav-quality');
  await page.fill('#csv-input', 'order_id,quantity\nORD-702,invalid');
  api.rejectedInputs = 30;
  await page.click('#btn-upload-csv');
  await idle();
  assert.match(await banner.innerText(), /422[\s\S]*rejected inputs recorded\s*:\s*31\b/i);
  assert.match(await page.locator('#csv-validation-output').innerText(), /2[\s\S]*Invalid quantity/i);
  await page.click('#nav-incidents');
  await blocked();
});

test('failed CSV rejection refresh preserves diagnostics without reporting a stale counter or reopening approval', async t => {
  const { page, api, idle, banner, validate, blocked } = await approvalConsole(t);
  await validate();
  await page.click('#nav-quality');
  api.failState = true;
  await page.fill('#csv-input', 'order_id,quantity\nORD-703,invalid');
  await page.click('#btn-upload-csv');
  await idle();
  assert.match(await banner.innerText(), /422[\s\S]*refresh failed/i);
  assert.doesNotMatch(await banner.innerText(), /rejected inputs recorded\s*:\s*\d+/i);
  assert.match(await page.locator('#csv-validation-output').innerText(), /2[\s\S]*Invalid quantity/i);
  await page.click('#nav-incidents');
  await blocked();
});

test('failed authoritative refresh after monitoring cannot revive cached approval', async t => {
  const { page, api, approval, banner, idle, validate, blocked } = await approvalConsole(t);
  await validate();
  assert.equal(await approval.isEnabled(), true);
  api.failState = true;
  await page.click('#btn-run-monitor');
  await idle();
  assert.ok(api.requests.some(item => item.key === '/api/monitor/run' && item.method === 'POST'));
  assert.match(await banner.innerText(), /refresh failed|state unavailable|verify/i);
  await blocked();
  api.failState = false;
  await validate();
  assert.equal(await approval.isEnabled(), true);
});

test('sandbox response must agree with the persisted receipt and current authoritative revision', async t => {
  const { api, approval, validate, blocked } = await approvalConsole(t);
  for (const transform of [
    () => null,
    saved => ({ ...saved, incident_id: 'INC-94' }),
    saved => ({ ...saved, template_id: repairTemplates[1].template_id }),
    saved => ({ ...saved, valid_for_approval: false, blocked_reason: 'Failed post-check' }),
    saved => ({ ...saved, sql: 'DELETE FROM stg_orders_validated;' }),
    saved => ({ ...saved, after: { exec_finance_kpi: { total_orders: 0 } } }),
  ]) {
    api.transform = transform;
    await validate();
    await blocked();
  }
  api.transform = value => value;
  api.revision = 13;
  await validate();
  await blocked();
  api.revision = 12;
  api.transform = saved => Object.fromEntries(Object.entries(saved).reverse());
  await validate();
  assert.equal(await approval.isEnabled(), true, 'JSON property order does not alter receipt identity');
});

test('changing templates and switching back requires fresh validation', async t => {
  const { page, approval, validate, blocked } = await approvalConsole(t);
  await validate();
  assert.equal(await approval.isEnabled(), true);
  await page.selectOption('#template-select', repairTemplates[1].template_id);
  await blocked();
  await page.selectOption('#template-select', receipt.template_id);
  await blocked();
  await validate();
  assert.equal(await approval.isEnabled(), true);
});
