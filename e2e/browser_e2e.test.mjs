import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const root = fileURLToPath(new URL('../', import.meta.url));
const evidence = path.join(root, 'evidence');
const normalize = 'normalize_schema_drift_v2';
const wrong = 'deduplicate_staging_orders';

function listening(server) {
  return new Promise((resolve, reject) => {
    let output = '';
    let errors = '';
    const timer = setTimeout(() => fail(new Error(`Server startup timed out. ${errors}`)), 20000);
    function fail(error) {
      clearTimeout(timer);
      reject(error);
    }
    server.stderr.on('data', chunk => { errors = (errors + chunk).slice(-8000); });
    server.once('error', fail);
    server.once('exit', code => fail(new Error(`Server exited with ${code}. ${errors}`)));
    server.stdout.on('data', chunk => {
      output += chunk;
      const match = output.match(/^DATAGUARD_LISTENING (http:\/\/127\.0\.0\.1:\d+)\r?\n/m);
      if (match) {
        clearTimeout(timer);
        resolve(match[1]);
      }
    });
  });
}

async function stop(server) {
  if (!server.pid || server.exitCode !== null || server.signalCode !== null) return;
  const exited = once(server, 'exit');
  const force = setTimeout(() => server.kill('SIGKILL'), 4000);
  try {
    server.kill('SIGTERM');
    await exited;
  } finally {
    clearTimeout(force);
  }
}

async function launch() {
  if (process.env.CHROME_PATH) return chromium.launch({ executablePath: process.env.CHROME_PATH, headless: true });
  const candidates = [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
    '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium', '/usr/bin/chromium-browser', '/snap/bin/chromium',
  ];
  for (const executablePath of candidates) {
    try { await fs.access(executablePath); } catch { continue; }
    return chromium.launch({ executablePath, headless: true });
  }
  return chromium.launch({ channel: 'chrome', headless: true });
}

async function screenshot(page, name, width, height) {
  assert.equal(await page.evaluate(() => devicePixelRatio), 1);
  assert.deepEqual(page.viewportSize(), { width, height });
  await page.evaluate(() => document.fonts.ready.then(() => true));
  const file = path.join(evidence, `${name}.png`);
  await page.screenshot({ path: file, type: 'png', fullPage: false, animations: 'disabled', scale: 'device' });
  const png = await fs.readFile(file);
  assert.ok(png.length > 10000, `${name} screenshot appears empty`);
  assert.equal(png.subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
  assert.equal(png.toString('ascii', 12, 16), 'IHDR');
  assert.equal(png.readUInt32BE(16), width);
  assert.equal(png.readUInt32BE(20), height);
}

async function idle(page) {
  await page.locator('main[aria-busy="false"]').waitFor({ state: 'attached' });
  await page.locator('#data-revision').filter({ hasText: /Revision \d+/ }).waitFor();
}

async function visibleText(page, selector, pattern) {
  const element = page.locator(selector);
  await element.filter({ hasText: pattern }).waitFor({ state: 'visible' });
  const text = await element.innerText();
  assert.match(text, pattern, selector);
  return text;
}

async function mutation(page, endpoint, action, status = 200) {
  const [response] = await Promise.all([
    page.waitForResponse(r => new URL(r.url()).pathname === endpoint && r.request().method() === 'POST'),
    action(),
  ]);
  const body = await response.json();
  assert.equal(response.status(), status, JSON.stringify(body));
  await idle(page);
  return body;
}

async function mobileWidth(page) {
  const dimensions = await page.evaluate(() => ({
    viewport: innerWidth,
    document: document.documentElement.scrollWidth,
    body: document.body.scrollWidth,
  }));
  assert.equal(dimensions.viewport, 390);
  assert.ok(dimensions.document <= 390 && dimensions.body <= 390, JSON.stringify(dimensions));
}

async function reveal(page, selector) {
  const target = page.locator(selector);
  for (let depth = 0; depth < 5 && !(await target.isVisible()); depth++) {
    const closed = target.locator('xpath=ancestor::details[not(@open)]').first();
    await closed.locator(':scope > summary').click();
  }
  await target.waitFor({ state: 'visible' });
  return target;
}

test('DataGuard live pipeline investigation, safe recovery and responsive evidence', { timeout: 180000 }, async () => {
  const temporary = await fs.mkdtemp(path.join(os.tmpdir(), 'dataguard-e2e-'));
  const server = spawn('python3', ['-m', 'dataguard', '--host', '127.0.0.1', '--port', '0', '--db', path.join(temporary, 'e2e.db')], {
    cwd: root, stdio: ['ignore', 'pipe', 'pipe'],
  });
  let browser;
  const errors = [];
  const expectedDiagnostics = [];
  try {
    const origin = await listening(server);
    await fs.mkdir(evidence, { recursive: true });
    browser = await launch();
    async function openPage(width, height) {
      const page = await browser.newPage({ viewport: { width, height }, deviceScaleFactor: 1 });
      page.setDefaultTimeout(12000);
      page.on('pageerror', error => errors.push(`Page exception: ${error.stack || error.message}`));
      page.on('console', message => {
        if (message.type() !== 'error') return;
        const url = message.location().url;
        // Chrome emits a network diagnostic for the intentional HTTP 422.
        if (url === `${origin}/api/orders/csv` && /^Failed to load resource:.*\b422\b/.test(message.text())) {
          expectedDiagnostics.push(message.text());
          return;
        }
        errors.push(`${url} ${message.text()}`);
      });
      page.on('requestfailed', request => errors.push(`${request.url()} ${request.failure()?.errorText}`));
      const response = await page.goto(origin, { waitUntil: 'load' });
      assert.equal(response.status(), 200);
      await idle(page);
      return page;
    }
    const page = await openPage(1440, 900);
    const get = async endpoint => {
      const response = await page.request.get(origin + endpoint);
      assert.equal(response.status(), 200);
      return response.json();
    };
    const state = () => get('/api/state');
    const click = selector => () => page.locator(selector).click();
    const initial = await state();
    assert.equal(initial.healthy, true);
    assert.equal(initial.historical_runs.length, 16);
    assert.equal(initial.exec_finance_kpi.total_orders, 150);
    assert.ok(initial.exec_finance_kpi.total_gmv_cents > 0);
    assert.equal(initial.incidents.length, 0);
    assert.ok(initial.check_results.length > 0 && initial.check_results.every(c => c.status === 'pass'));
    await visibleText(page, '#global-health', /healthy/i);
    await visibleText(page, '#recent-orders-table', /ORD-10150/);
    assert.equal(await page.locator('#timeseries-chart-box [data-run-id]').count(), 16);
    const run = initial.historical_runs[7];
    const point = page.locator(`#timeseries-chart-box [data-run-id="${run.run_id}"]`);
    await point.hover();
    const tooltip = await visibleText(page, '#chart-tooltip', /rows/);
    assert.ok(tooltip.includes(run.run_id));
    assert.ok(tooltip.includes(`${run.row_count} rows`));
    assert.ok(tooltip.includes((run.gross_revenue_cents / 100).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })));
    await page.keyboard.press('Escape');
    assert.equal(await page.locator('#chart-tooltip').isHidden(), true);
    const graph = page.locator('#lineage-graph-box');
    assert.equal(await graph.locator('[data-node-id]').count(), 5);
    const finance = graph.locator('[data-node-id="exec_finance_kpi"]');
    const graphBounds = await graph.boundingBox();
    const financeBounds = await finance.boundingBox();
    assert.ok(financeBounds.x >= graphBounds.x && financeBounds.x + financeBounds.width <= graphBounds.x + graphBounds.width + 1, 'Finance node must fit the desktop graph');
    await finance.click();
    assert.equal(await finance.getAttribute('aria-pressed'), 'true');
    await visibleText(page, '#lineage-inspector', /finance[ _]kpi/i);
    const inspectorBefore = await page.locator('#lineage-inspector').innerText();
    await graph.locator('[data-node-id="stg_orders_validated"]').click();
    await visibleText(page, '#lineage-inspector', /validated orders|stg_orders_validated/i);
    assert.notEqual(await page.locator('#lineage-inspector').innerText(), inspectorBefore);
    assert.deepEqual(errors, []);

    await page.locator('#fault-select').selectOption('schema_drift');
    const injected = await mutation(page, '/api/pipeline/break', click('#btn-break-pipeline'));
    const broken = await state();
    const incident = broken.incidents.find(i => i.incident_id === injected.incident_id);
    assert.ok(incident);
    assert.equal(incident.status, 'open');
    assert.equal(incident.fault_type, 'schema_drift');
    assert.equal(incident.root_cause_node, 'raw_orders_ingest');
    assert.ok(incident.impacted_nodes.includes('exec_finance_kpi'));
    assert.equal(incident.recommended_template_id, normalize);
    assert.equal(broken.healthy, false);
    assert.ok(broken.revision > initial.revision);
    assert.ok(broken.exec_finance_kpi.total_gmv_cents < initial.exec_finance_kpi.total_gmv_cents);
    const invalid = broken.stg_orders_validated.filter(row => row.schema_valid === 0 && row.unit_price_cents === null);
    assert.equal(invalid.length, 8);
    assert.deepEqual([...incident.evidence.order_ids].sort(), invalid.map(row => row.order_id).sort());
    assert.ok(invalid.every(row => row.batch_id === incident.evidence.batch_id));
    assert.ok(incident.ml_diagnosis.nearest_neighbors.length > 0);
    const walk = await visibleText(page, '#incident-walkthrough', /schema[ _]drift/i);
    assert.match(walk, /k[- ]?nn|nearest neighbou?r/i);
    assert.doesNotMatch(walk, /no model prediction recorded/i);
    assert.match(walk, new RegExp(incident.ml_diagnosis.predicted_class.replaceAll('_', '[ _-]'), 'i'));
    const percentages = [...walk.matchAll(/(\d+(?:\.\d+)?)\s*%/g)].map(match => Number(match[1]));
    assert.ok(percentages.some(value => Math.abs(value - incident.ml_diagnosis.confidence * 100) <= 0.51), 'Visible confidence must match the model vote');
    assert.match(walk, /raw[ _]orders|raw_orders_ingest/i);
    assert.match(walk, /finance|downstream|impact/i);
    const approval = page.locator('#btn-approve-apply');
    const templates = page.locator('#template-select');
    assert.equal(await approval.isDisabled(), true);
    const endpoint = `/api/incidents/${incident.incident_id}`;
    const sandbox = () => mutation(page, `${endpoint}/dry-run`, click('#btn-dry-run'));
    await templates.selectOption(wrong);
    const blocked = await sandbox();
    assert.equal(blocked.template_id, wrong);
    assert.equal(blocked.valid_for_approval, false);
    assert.match(blocked.blocked_reason, /does not match/i);
    await visibleText(page, '#status-banner', /does not match|blocked/i);
    assert.equal(await approval.isDisabled(), true);
    const refused = await state();
    assert.equal(refused.metrics.false_repairs_blocked, initial.metrics.false_repairs_blocked + 1);
    assert.equal(refused.revision, broken.revision);
    assert.deepEqual(refused.stg_orders_validated, broken.stg_orders_validated);
    assert.deepEqual(refused.exec_finance_kpi, broken.exec_finance_kpi);

    await templates.selectOption(normalize);
    const receipt = await sandbox();
    assert.equal(receipt.valid_for_approval, true);
    assert.equal(receipt.incident_id, incident.incident_id);
    assert.equal(receipt.template_id, normalize);
    assert.equal(receipt.revision, broken.revision);
    assert.equal(receipt.targets.length, invalid.length);
    assert.ok(receipt.post_checks.length > 0 && receipt.post_checks.every(c => c.status === 'pass'));
    assert.equal(receipt.before.exec_finance_kpi.total_gmv_cents, broken.exec_finance_kpi.total_gmv_cents);
    assert.equal(receipt.after.exec_finance_kpi.total_gmv_cents, initial.exec_finance_kpi.total_gmv_cents);
    assert.deepEqual(receipt.table_diffs.stg_orders_validated, { before: 150, after: 150 });
    const preview = await reveal(page, '#sql-preview');
    const sql = await preview.innerText();
    assert.match(sql, /UPDATE\s+stg_orders_validated/i);
    assert.match(sql, /legacy_price_usd/i);
    assert.match(sql, /unit_price_cents/i);
    assert.match(sql, /WHERE\s+stg_id\s*=\s*:stg_id/i);
    const disclosure = preview.locator('xpath=ancestor::details[1]');
    if (await disclosure.count()) await disclosure.locator(':scope > summary').click();
    const diff = await visibleText(page, '#dry-run-diff', /before/i);
    assert.match(diff, /after/i);
    assert.match(diff, /gmv|revenue/i);
    assert.match(diff, /pass|ready|valid/i);
    assert.equal(await approval.isEnabled(), true);
    const validated = await state();
    assert.deepEqual(validated.stg_orders_validated, broken.stg_orders_validated);
    assert.deepEqual(validated.raw_orders_ingest, broken.raw_orders_ingest);
    assert.deepEqual(validated.exec_finance_kpi, broken.exec_finance_kpi);
    assert.equal(validated.revision, broken.revision);
    assert.deepEqual((await get(endpoint)).dry_run_receipt, receipt);

    // A prior successful receipt cannot authorize a changed selection.
    await templates.selectOption(wrong);
    assert.equal(await approval.isDisabled(), true);
    await templates.selectOption(normalize);
    assert.equal(await approval.isDisabled(), true);
    const finalReceipt = await sandbox();
    assert.equal(finalReceipt.valid_for_approval, true);
    assert.equal(await approval.isEnabled(), true);
    await page.locator('#dry-run-diff').evaluate(element => element.scrollIntoView({ block: 'center' }));
    await screenshot(page, 'desktop', 1440, 900);
    assert.deepEqual(errors, []);

    const applied = await mutation(page, `${endpoint}/apply`, click('#btn-approve-apply'));
    assert.equal(applied.status, 'resolved');
    assert.equal(applied.revision, broken.revision + 1);
    await visibleText(page, '#status-banner', /repair applied/i);
    assert.equal(await approval.isDisabled(), true);
    const recovered = await state();
    assert.equal(recovered.healthy, true);
    assert.equal(recovered.metrics.incidents_resolved, 1);
    assert.equal(recovered.exec_finance_kpi.total_gmv_cents, initial.exec_finance_kpi.total_gmv_cents);
    assert.deepEqual(recovered.raw_orders_ingest, broken.raw_orders_ingest);
    assert.deepEqual(recovered.stg_orders_validated.map(r => [r.order_id, r.unit_price_cents, r.schema_valid]), initial.stg_orders_validated.map(r => [r.order_id, r.unit_price_cents, r.schema_valid]));
    const duplicate = await page.request.post(`${origin}${endpoint}/apply`, {
      headers: { Origin: origin }, data: { template_id: normalize, revision: finalReceipt.revision },
    });
    assert.equal(duplicate.status(), 409);
    assert.equal((await duplicate.json()).error.code, 'DUPLICATE_APPROVAL');
    const afterDuplicate = await state();
    assert.equal(afterDuplicate.revision, recovered.revision);
    assert.equal(afterDuplicate.metrics.duplicate_approvals_refused, recovered.metrics.duplicate_approvals_refused + 1);
    assert.deepEqual(afterDuplicate.stg_orders_validated, recovered.stg_orders_validated);
    assert.equal(afterDuplicate.audit_events.filter(e => e.event_type === 'repair_applied').length, 1);
    await page.reload();
    await idle(page);
    await visibleText(page, '#incidents-list', /resolved/i);
    assert.equal(await approval.isDisabled(), true);
    const persisted = await get(endpoint);
    assert.equal(persisted.status, 'resolved');
    assert.equal(persisted.resolved_revision, recovered.revision);
    assert.deepEqual(persisted.evidence, incident.evidence);
    assert.deepEqual(persisted.ml_diagnosis, incident.ml_diagnosis);
    assert.deepEqual(persisted.dry_run_receipt, finalReceipt);
    const refreshed = await state();
    assert.ok(refreshed.metrics.false_repairs_blocked >= 1);
    assert.equal(refreshed.metrics.incidents_resolved, 1);
    assert.equal(refreshed.healthy, true);

    await page.locator('#nav-quality').click();
    await visibleText(page, '#checks-table', /schema[ _]drift/i);
    const header = 'order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at';
    const validRow = `E2E-001,CUS-E2E,SKU-E2E,2,1999,USD,paid,${new Date().toISOString()}`;
    const csv = page.locator('#csv-input');
    const invalidCsv = `${header}\n${validRow}\n${validRow.replace('E2E-001', '=BAD')}`;
    await csv.fill(invalidCsv);
    const rejected = await mutation(page, '/api/orders/csv', click('#btn-upload-csv'), 422);
    assert.equal(rejected.error.code, 'CSV_VALIDATION_FAILED');
    assert.equal(rejected.errors[0].row, 3);
    await visibleText(page, '#status-banner', /422 CSV rejected/i);
    const diagnostic = await visibleText(page, '#csv-validation-output', /formula/i);
    assert.match(diagnostic, /3/);
    assert.equal(await csv.inputValue(), invalidCsv);
    const rejectedState = await state();
    assert.equal(rejectedState.revision, refreshed.revision);
    assert.equal(rejectedState.metrics.rejected_inputs, refreshed.metrics.rejected_inputs + 1);
    assert.deepEqual(rejectedState.raw_orders_ingest, refreshed.raw_orders_ingest);
    assert.deepEqual(rejectedState.stg_orders_validated, refreshed.stg_orders_validated);
    await csv.fill(`${header}\n${validRow}`);
    const uploaded = await mutation(page, '/api/orders/csv', click('#btn-upload-csv'));
    assert.equal(uploaded.rows_ingested, 1);
    await visibleText(page, '#status-banner', /orders ingested/i);
    assert.equal(await csv.inputValue(), '');
    assert.equal((await page.locator('#csv-validation-output').innerText()).trim(), '');
    const imported = await state();
    assert.equal(imported.exec_finance_kpi.total_gmv_cents, recovered.exec_finance_kpi.total_gmv_cents + 3998);
    assert.equal(imported.metrics.csv_rows_ingested, 1);
    assert.equal(imported.stg_orders_validated.filter(r => r.order_id === 'E2E-001').length, 1);
    await page.locator('#nav-overview').click();
    await visibleText(page, '#recent-orders-table', /E2E-001/);

    const shift = value => mutation(page, '/api/monitor/run', () => page.locator('#clock-offset-select').selectOption(value));
    const late = await shift('180');
    assert.equal(late.healthy, false);
    const freshness = late.detected_incidents.find(i => i.fault_type === 'freshness');
    assert.ok(freshness && freshness.evidence.lag_minutes > 120);
    assert.equal(freshness.recommended_template_id, null);
    await visibleText(page, '#global-health', /attention/i);
    await page.reload();
    await idle(page);
    assert.equal(await page.locator('#clock-offset-select').inputValue(), '180');
    assert.equal((await state()).meta.clock_offset_minutes, 180);
    const fallback = await mutation(page, '/api/monitor/run', () => page.locator('#toggle-ollama').check());
    assert.equal(fallback.narrative.mode, 'degraded_fallback', 'Run degraded-mode acceptance with local Ollama unavailable');
    assert.ok(fallback.narrative.degraded_reason);
    await visibleText(page, '#status-banner', /offline diagnosis remains active/i);
    assert.ok(fallback.detected_incidents.some(i => i.fault_type === 'freshness'));
    await mutation(page, '/api/monitor/run', () => page.locator('#toggle-ollama').uncheck());
    assert.equal((await shift('0')).healthy, true);
    const rechecked = await mutation(page, '/api/monitor/run', click('#btn-run-monitor'));
    assert.equal(rechecked.healthy, true);
    assert.ok(rechecked.checks.every(c => c.status === 'pass'));

    await page.locator('#nav-benchmark').click();
    const summary = await visibleText(page, '#benchmark-summary', /macro[ _-]?f1/i);
    assert.match(summary, /false[ _-]?alarm/i);
    assert.match(summary, /false[ _-]?repair/i);
    assert.match(summary, /\d/);
    const results = await visibleText(page, '#benchmark-table', /precision/i);
    assert.match(results, /recall/i);
    assert.match(results, /schema[ _]drift/i);
    assert.match(results, /duplicate[ _]ids/i);
    await visibleText(page, '#ml-limits-panel', /synthetic/i);
    const benchmark = await get('/api/benchmark');
    assert.equal(benchmark.test_size, 180);
    assert.equal(benchmark.train_size, 540);
    const train = new Set(benchmark.train_ids);
    assert.ok(benchmark.test_ids.every(id => !train.has(id)));
    assert.ok(benchmark.macro_f1 > 0 && benchmark.macro_f1 <= 1);
    assert.equal(Object.values(benchmark.confusion_matrix).flatMap(row => Object.values(row)).reduce((a, b) => a + b, 0), benchmark.test_size);
    await page.locator('#nav-comparison').click();
    const comparison = await visibleText(page, '#comparison-matrix', /Monte Carlo/i);
    for (const pattern of [/Soda/i, /GitHub/i, /DataGuard/i, /detect/i, /replay/i]) assert.match(comparison, pattern);
    const comparisonView = await page.locator('#view-comparison').innerText();
    assert.match(comparisonView, /documentation comparison only|no live competitor/i);
    const gaps = await visibleText(page, '#comparison-gates-gaps', /minutes|hours/i);
    assert.match(gaps, /replay/i);
    assert.match(gaps, /warehouse scale|not independently tested/i);
    assert.deepEqual(errors, []);

    const mobile = await openPage(390, 844);
    await mobileWidth(mobile);
    const toggle = mobile.locator('#mobile-menu-toggle');
    const nav = mobile.locator('#sidebar-nav');
    assert.equal(await toggle.isVisible(), true);
    assert.equal(await nav.isHidden(), true);
    await toggle.click();
    await nav.waitFor({ state: 'visible' });
    assert.equal(await toggle.getAttribute('aria-expanded'), 'true');
    await mobileWidth(mobile);
    await mobile.locator('#nav-incidents').click();
    assert.equal(await nav.isHidden(), true);
    assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
    await visibleText(mobile, '#incidents-list', /schema[ _]drift/i);
    await mobileWidth(mobile);
    await toggle.click();
    await mobile.keyboard.press('Escape');
    assert.equal(await nav.isHidden(), true);
    await toggle.click();
    await mobile.locator('#nav-overview').click();
    await visibleText(mobile, '#global-health', /healthy/i);
    await visibleText(mobile, '#recent-orders-table', /E2E-001/);
    await mobile.evaluate(() => window.scrollTo(0, 0));
    await mobileWidth(mobile);
    await screenshot(mobile, 'mobile', 390, 844);
    await mobileWidth(mobile);
    assert.ok(expectedDiagnostics.length <= 1, 'Unexpected repeated CSV network errors');
    assert.deepEqual(errors, [], 'Browser console and page exceptions');
  } finally {
    try {
      await browser?.close();
    } finally {
      try { await stop(server); }
      finally { await fs.rm(temporary, { recursive: true, force: true }); }
    }
  }
});
