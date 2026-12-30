import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { access, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';

const root = fileURLToPath(new URL('../', import.meta.url));
const normalize = 'normalize_schema_drift_v2';
const deduplicate = 'deduplicate_staging_orders';
const quarantine = 'quarantine_revenue_outliers';
const missing = 'quarantine_missing_source_batch';
const money = cents => (cents / 100).toLocaleString('en-US', { style: 'currency', currency: 'USD' });
const pathFor = id => `/api/incidents/${encodeURIComponent(id)}`;
const incident = (state, id) => {
  const item = state.incidents.find(row => row.incident_id === id);
  assert.ok(item, `Missing incident ${id}`);
  return item;
};

async function chrome() {
  const candidates = process.env.CHROME_PATH ? [process.env.CHROME_PATH] : [
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/Applications/Chromium.app/Contents/MacOS/Chromium',
    '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium', '/usr/bin/chromium-browser', '/snap/bin/chromium',
  ];
  for (const executablePath of candidates) {
    try { await access(executablePath); } catch { continue; }
    return chromium.launch({ executablePath, headless: true });
  }
  assert.ok(!process.env.CHROME_PATH, 'CHROME_PATH does not exist');
  return chromium.launch({ channel: 'chrome', headless: true });
}

function listen(server) {
  return new Promise((resolve, reject) => {
    let output = '';
    let diagnostics = '';
    const timer = setTimeout(() => fail(new Error(`Startup timeout ${diagnostics}`)), 20000);
    function fail(error) { clearTimeout(timer); reject(error); }
    server.stderr.on('data', chunk => { diagnostics = (diagnostics + chunk).slice(-6000); });
    server.once('error', fail);
    server.once('exit', code => fail(new Error(`Server exited ${code} ${diagnostics}`)));
    server.stdout.on('data', chunk => {
      output += chunk;
      const match = output.match(/^DATAGUARD_LISTENING (http:\/\/127\.0\.0\.1:\d+)\r?\n/m);
      if (match) { clearTimeout(timer); resolve(match[1]); }
    });
  });
}

async function stop(server) {
  if (!server.pid || server.exitCode !== null || server.signalCode !== null) return;
  const exited = once(server, 'exit');
  const timer = setTimeout(() => server.kill('SIGKILL'), 4000);
  try { server.kill('SIGTERM'); await exited; }
  finally { clearTimeout(timer); }
}

function reconcile(state) {
  const rows = state.stg_orders_validated.filter(r => r.schema_valid === 1 && r.currency === 'USD' && r.unit_price_cents !== null);
  const gross = rows.reduce((sum, r) => sum + r.quantity * r.unit_price_cents, 0);
  const kpi = state.exec_finance_kpi;
  assert.equal(kpi.total_orders, rows.length);
  assert.equal(kpi.total_gmv_cents, gross);
  assert.equal(kpi.active_customers, new Set(rows.map(r => r.customer_id)).size);
  assert.ok(Math.abs(kpi.avg_order_value_cents - gross / rows.length) < 1e-6);
  for (const [table, field] of [['mart_daily_revenue', 'gross_revenue_cents'], ['mart_customer_ltv', 'lifetime_value_cents']]) {
    assert.equal(state[table].reduce((sum, r) => sum + r[field], 0), gross);
    assert.equal(state[table].reduce((sum, r) => sum + r.order_count, 0), rows.length);
  }
  return gross;
}

function unchanged(before, after) {
  for (const key of ['revision', 'raw_orders_ingest', 'stg_orders_validated', 'expected_batches', 'quarantined_orders', 'mart_daily_revenue', 'mart_customer_ltv', 'exec_finance_kpi']) {
    assert.deepEqual(after[key], before[key], `Unexpected live change to ${key}`);
  }
}

function orders(state) {
  return state.stg_orders_validated.map(r => [r.order_id, r.batch_id, r.customer_id, r.sku, r.quantity, r.unit_price_cents, r.currency, r.schema_valid, r.status, r.created_at]).sort((a, b) => a[0].localeCompare(b[0]));
}

async function fixture(t, mobile = false) {
  const dir = await mkdtemp(join(tmpdir(), 'dataguard-release-'));
  const server = spawn('python3', ['-m', 'dataguard', '--host', '127.0.0.1', '--port', '0', '--db', join(dir, 'private.db')], { cwd: root, stdio: ['ignore', 'pipe', 'pipe'] });
  let browser;
  const errors = [];
  let expectedConflict = null;
  let conflictDiagnostics = 0;
  t.after(async () => {
    try { await browser?.close(); }
    finally {
      try { await stop(server); }
      finally { await rm(dir, { recursive: true, force: true }); }
    }
    assert.deepEqual(errors, [], 'Unexpected browser errors');
    assert.ok(conflictDiagnostics <= 1, 'Repeated conflict diagnostics');
  });
  const origin = await listen(server);
  browser = await chrome();
  const viewport = mobile ? { width: 390, height: 844 } : { width: 1440, height: 900 };
  const page = await browser.newPage({ viewport, deviceScaleFactor: 1, hasTouch: mobile });
  page.setDefaultTimeout(12000);
  const el = selector => page.locator(selector);
  page.on('pageerror', error => errors.push(error.stack || error.message));
  page.on('requestfailed', req => errors.push(`${req.url()} ${req.failure()?.errorText}`));
  page.on('response', res => {
    if (res.status() >= 400 && !(res.status() === 409 && res.url() === expectedConflict)) errors.push(`${res.status()} ${res.url()}`);
  });
  page.on('console', message => {
    if (message.type() !== 'error') return;
    if (message.location().url === expectedConflict && /^Failed to load resource:.*\b409\b/.test(message.text())) {
      conflictDiagnostics++;
      return;
    }
    errors.push(`${message.location().url} ${message.text()}`);
  });
  async function idle() {
    await el('main[aria-busy="false"]').waitFor({ state: 'attached' });
    await el('#data-revision').filter({ hasText: /Revision \d+/ }).waitFor();
    assert.deepEqual(errors, []);
  }
  async function fit() {
    const sizes = await page.evaluate(() => [innerWidth, innerHeight, devicePixelRatio, document.documentElement.scrollWidth, document.body.scrollWidth]);
    assert.deepEqual(sizes.slice(0, 3), [viewport.width, viewport.height, 1]);
    assert.ok(sizes.slice(3).every(n => n <= viewport.width), `Viewport overflow ${sizes}`);
  }
  async function reload() {
    assert.equal((await page.reload()).status(), 200);
    await idle();
    await fit();
  }
  async function text(selector, pattern) {
    const target = el(selector);
    await target.waitFor();
    const value = await target.innerText();
    assert.match(value, pattern, selector);
    return value;
  }
  async function click(selector) {
    const target = el(selector);
    if (mobile) await target.tap();
    else await target.click();
  }
  async function navigate(view) {
    if (mobile) {
      assert.ok(await el('#sidebar-nav').isHidden());
      await click('#mobile-menu-toggle');
      assert.equal(await el('#mobile-menu-toggle').getAttribute('aria-expanded'), 'true');
      await el('#sidebar-nav').waitFor();
    }
    await click(`#nav-${view}`);
    await el(`#view-${view}`).waitFor();
    if (mobile) {
      assert.ok(await el('#sidebar-nav').isHidden());
      assert.equal(await el('#mobile-menu-toggle').getAttribute('aria-expanded'), 'false');
    }
    await fit();
  }
  async function api(endpoint, data, status = 200) {
    const response = await fetch(origin + endpoint, data === undefined ? {} : {
      method: 'POST', headers: { Origin: origin, 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    const body = await response.json();
    assert.equal(response.status, status, JSON.stringify(body));
    return body;
  }
  const state = () => api('/api/state');
  async function mutate(endpoint, selector, status = 200) {
    if (status === 409) expectedConflict = origin + endpoint;
    const [response] = await Promise.all([
      page.waitForResponse(r => r.url() === origin + endpoint && r.request().method() === 'POST'),
      click(selector),
    ]);
    const body = await response.json();
    assert.equal(response.status(), status, JSON.stringify(body));
    await idle();
    await fit();
    return { body, payload: response.request().postDataJSON() };
  }
  async function inject(fault) {
    const before = await state();
    await el('#fault-select').selectOption(fault);
    const { body, payload } = await mutate('/api/pipeline/break', '#btn-break-pipeline');
    assert.deepEqual(payload, { fault_type: fault });
    const broken = await state();
    assert.equal(broken.revision, before.revision + 1);
    assert.equal(broken.metrics.faults_injected, before.metrics.faults_injected + 1);
    const item = incident(broken, body.incident_id);
    assert.equal(item.fault_type, fault);
    assert.equal(item.status, 'open');
    assert.equal(item.detection_revision, broken.revision);
    await el(`#incident-walkthrough [data-walkthrough-id="${item.incident_id}"]`).waitFor();
    assert.ok(await el('#btn-approve-apply').isDisabled());
    return { item, broken };
  }
  async function sandbox(id, template, valid = true) {
    const before = await state();
    assert.equal(await el('#template-select').inputValue(), template);
    assert.ok(await el('#btn-dry-run').isEnabled());
    const { body, payload } = await mutate(`${pathFor(id)}/dry-run`, '#btn-dry-run');
    assert.deepEqual(payload, { template_id: template });
    assert.equal(body.incident_id, id);
    assert.equal(body.template_id, template);
    assert.equal(body.revision, before.revision);
    assert.equal(body.valid_for_approval, valid, body.blocked_reason);
    assert.equal(await el('#btn-approve-apply').isEnabled(), valid);
    const after = await state();
    unchanged(before, after);
    assert.equal(after.metrics.dry_runs_executed, before.metrics.dry_runs_executed + 1);
    assert.equal(after.metrics.false_repairs_blocked, before.metrics.false_repairs_blocked + Number(!valid));
    assert.deepEqual(incident(after, id).dry_run_receipt, body);
    await text('#dry-run-diff', valid ? /ready for approval/i : /blocked/i);
    return body;
  }
  async function apply(receipt) {
    const before = await state();
    const id = receipt.incident_id;
    const { body, payload } = await mutate(`${pathFor(id)}/apply`, '#btn-approve-apply');
    assert.deepEqual(payload, { template_id: receipt.template_id, revision: receipt.revision });
    assert.equal(body.incident_id, id);
    assert.equal(body.status, 'resolved');
    const after = await state();
    assert.equal(after.revision, before.revision + 1);
    assert.equal(body.revision, after.revision);
    assert.equal(incident(after, id).status, 'resolved');
    assert.equal(incident(after, id).resolved_revision, after.revision);
    assert.equal(after.metrics.incidents_resolved, before.metrics.incidents_resolved + 1);
    assert.equal(after.audit_events.filter(e => e.event_type === 'repair_applied' && e.incident_id === id).length, 1);
    assert.equal(after.exec_finance_kpi.total_gmv_cents, receipt.after.exec_finance_kpi.total_gmv_cents);
    assert.equal(after.exec_finance_kpi.total_orders, receipt.after.exec_finance_kpi.total_orders);
    assert.ok(await el('#btn-approve-apply').isDisabled());
    reconcile(after);
    return after;
  }
  assert.equal((await page.goto(origin)).status(), 200);
  await idle();
  await fit();
  const baseline = await state();
  assert.equal(baseline.healthy, true);
  assert.equal(baseline.exec_finance_kpi.total_orders, 150);
  assert.equal(baseline.incidents.length, 0);
  assert.ok(reconcile(baseline) > 0);
  return { page, el, click, fit, reload, navigate, text, api, state, mutate, inject, sandbox, apply, baseline };
}

const options = { timeout: 120000 };

test('390px touch recovery reconciles the sandbox, committed orders and reloaded evidence', options, async t => {
  const f = await fixture(t, true);
  const { page, el, baseline } = f;
  const gross = reconcile(baseline);
  const { item, broken } = await f.inject('schema_drift');
  const id = item.incident_id;
  assert.equal(item.root_cause_node, 'raw_orders_ingest');
  assert.ok(item.impacted_nodes.includes('exec_finance_kpi'));
  const invalid = broken.stg_orders_validated.filter(r => !r.schema_valid && r.unit_price_cents === null);
  assert.equal(invalid.length, 8);
  assert.deepEqual(item.evidence.order_ids.toSorted(), invalid.map(r => r.order_id).sort());
  const loss = baseline.stg_orders_validated.filter(r => item.evidence.order_ids.includes(r.order_id)).reduce((sum, r) => sum + r.quantity * r.unit_price_cents, 0);
  assert.equal(reconcile(broken), gross - loss);
  await f.text('#incident-walkthrough', /schema drift/i);
  const evidence = el('#incident-walkthrough details').filter({ has: page.locator('summary', { hasText: /source rows|recorded evidence/i }) });
  await evidence.locator('summary').first().tap();
  assert.ok((await evidence.innerText()).includes(invalid[0].order_id));
  assert.match(await evidence.innerText(), /legacy_price_usd/);
  await f.fit();
  await evidence.locator('summary').first().tap();
  await f.navigate('overview');
  assert.ok((await el('#kpi-strip').innerText()).includes(money(gross - loss)));
  const point = el('#timeseries-chart-box [data-run-id]').first();
  await point.scrollIntoViewIfNeeded();
  await point.focus();
  const tooltip = await f.text('#chart-tooltip', /rows/i);
  assert.ok(tooltip.includes(await point.getAttribute('data-run-id')));
  await page.keyboard.press('Escape');
  assert.ok(await el('#chart-tooltip').isHidden());
  const finance = el('#lineage-graph-box [data-node-id="exec_finance_kpi"]');
  await finance.scrollIntoViewIfNeeded();
  await finance.focus();
  await page.keyboard.press('Enter');
  assert.equal(await finance.getAttribute('aria-pressed'), 'true');
  await f.text('#lineage-inspector', /finance kpi/i);
  await f.fit();
  await f.navigate('incidents');
  const receipt = await f.sandbox(id, normalize);
  assert.equal(receipt.before.exec_finance_kpi.total_orders, 142);
  assert.equal(receipt.after.exec_finance_kpi.total_orders, 150);
  assert.equal(receipt.after.exec_finance_kpi.total_gmv_cents, gross);
  assert.equal(receipt.targets.length, 8);
  assert.ok(receipt.post_checks.length >= 8 && receipt.post_checks.every(c => c.status === 'pass'));
  const diff = await f.text('#dry-run-diff', /GMV/i);
  for (const value of [money(gross - loss), money(gross), money(loss), '142', '150']) assert.ok(diff.includes(value), value);
  await el('#dry-run-diff summary').filter({ hasText: /inspect sql/i }).tap();
  await f.text('#sql-preview', /UPDATE\s+stg_orders_validated/i);
  await f.fit();
  await el('#dry-run-diff summary').filter({ hasText: /inspect sql/i }).tap();
  const recovered = await f.apply(receipt);
  assert.equal(recovered.healthy, true);
  assert.deepEqual(orders(recovered), orders(baseline));
  assert.equal(reconcile(recovered), gross);
  await f.reload();
  await f.text('#incident-walkthrough', /resolved/i);
  assert.ok(await el('#btn-approve-apply').isDisabled());
  const persisted = await f.api(pathFor(id));
  assert.deepEqual(persisted.evidence, item.evidence);
  assert.deepEqual(persisted.dry_run_receipt, receipt);
  assert.equal(persisted.resolved_revision, recovered.revision);
  const refreshed = await f.state();
  unchanged(recovered, refreshed);
  assert.equal(refreshed.metrics.incidents_resolved, 1);
  await f.navigate('overview');
  assert.ok((await el('#kpi-strip').innerText()).includes(money(gross)));
  await f.text('#global-health', /healthy/i);
});

test('a second HTTP client invalidates approval and fresh validation recovers the same incident', options, async t => {
  const f = await fixture(t);
  const { item } = await f.inject('schema_drift');
  const id = item.incident_id;
  const receipt = await f.sandbox(id, normalize);
  const changed = await f.api('/api/monitor/run', { clock_offset_minutes: 60 });
  assert.ok(changed.revision > receipt.revision);
  const concurrent = await f.state();
  assert.equal(incident(concurrent, id).status, 'open');
  assert.equal(concurrent.meta.clock_offset_minutes, 60);
  assert.ok(await f.el('#btn-approve-apply').isEnabled());
  const { body, payload } = await f.mutate(`${pathFor(id)}/apply`, '#btn-approve-apply', 409);
  assert.equal(body.error.code, 'STALE_REVISION');
  assert.deepEqual(payload, { template_id: normalize, revision: receipt.revision });
  const banner = await f.text('#status-banner', /409/);
  assert.match(banner, /conflict|stale/i);
  assert.match(banner, /sandbox|validat/i);
  assert.ok(await f.el('#btn-approve-apply').isDisabled());
  assert.ok(await f.el('#btn-dry-run').isEnabled());
  assert.equal(await f.el('#clock-offset-select').inputValue(), '60');
  const rejected = await f.state();
  unchanged(concurrent, rejected);
  assert.equal(rejected.metrics.stale_approvals_refused, concurrent.metrics.stale_approvals_refused + 1);
  assert.equal(rejected.metrics.incidents_resolved, 0);
  assert.equal(rejected.audit_events.filter(e => e.event_type === 'repair_applied').length, 0);
  assert.equal(incident(rejected, id).status, 'open');
  await f.reload();
  assert.ok(await f.el('#btn-approve-apply').isDisabled());
  await f.el(`#incidents-list [data-incident-id="${id}"][aria-pressed="true"]`).waitFor();
  const fresh = await f.sandbox(id, normalize);
  assert.equal(fresh.revision, concurrent.revision);
  assert.notEqual(fresh.revision, receipt.revision);
  const after = await f.apply(fresh);
  assert.equal(after.healthy, true);
  assert.equal(after.metrics.stale_approvals_refused, 1);
  assert.equal(after.metrics.dry_runs_executed, 2);
  assert.equal(after.metrics.incidents_resolved, 1);
  assert.deepEqual(orders(after), orders(f.baseline));
});

test('seeded duplicate disagreement stays actionable and mixed repairs preserve valid replays', options, async t => {
  const f = await fixture(t);
  const { item, broken } = await f.inject('duplicate_ids');
  const id = item.incident_id;
  const detail = await f.api(pathFor(id));
  assert.equal(detail.severity, 'critical');
  assert.equal(detail.evidence.extra_rows, 5);
  assert.equal(broken.stg_orders_validated.length, 155);
  assert.equal(detail.ml_diagnosis.predicted_class, 'healthy');
  assert.ok(broken.check_results.slice(0, 8).some(c => c.check_name === 'duplicate_ids' && c.status === 'fail'));
  const walk = await f.text('#incident-walkthrough', /critical/i);
  assert.match(walk, /duplicate order ids/i);
  assert.match(walk, /\bhealthy\b/i);
  assert.match(walk, /disagree|conflict|mismatch|differs|does not match/i);
  assert.match(walk, /(?:verified|contract|rule|deterministic)[ -]*(?:quality )?checks?|verified rules?/i);
  assert.match(walk, /govern|authorit|precedence|determine|override|take priority|decide|control|eligibility/i);
  const percentages = [...walk.matchAll(/(\d+(?:\.\d+)?)\s*%/g)].map(m => Number(m[1]));
  assert.ok(percentages.some(n => Math.abs(n - detail.ml_diagnosis.confidence * 100) <= 0.51));
  assert.equal(await f.el('#template-select').inputValue(), deduplicate);
  const model = f.el('#incident-walkthrough details').filter({ has: f.page.locator('summary', { hasText: /model evidence/i }) });
  await model.locator('summary').first().click();
  const technical = model.locator('pre').first();
  await technical.waitFor();
  assert.match(await technical.innerText(), /predicted_class/);
  const contrast = await technical.evaluate(node => {
    function luminance(css) {
      const rgb = css.match(/[\d.]+/g).slice(0, 3).map(Number).map(n => n / 255).map(n => n <= 0.04045 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4);
      return rgb[0] * 0.2126 + rgb[1] * 0.7152 + rgb[2] * 0.0722;
    }
    let parent = node;
    while (parent && getComputedStyle(parent).backgroundColor === 'rgba(0, 0, 0, 0)') parent = parent.parentElement;
    const foreground = luminance(getComputedStyle(node).color);
    const background = luminance(parent ? getComputedStyle(parent).backgroundColor : 'rgb(255,255,255)');
    return (Math.max(foreground, background) + 0.05) / (Math.min(foreground, background) + 0.05);
  });
  assert.ok(contrast >= 4.5, `Technical evidence contrast ${contrast}`);
  await model.locator('summary').first().click();
  const { item: revenue, broken: mixed } = await f.inject('unusual_revenue');
  const corrupt = mixed.stg_orders_validated.find(r => r.unit_price_cents > 500000);
  assert.ok(corrupt);
  const valid = mixed.stg_orders_validated.find(r => r.order_id === corrupt.order_id && r.stg_id > corrupt.stg_id && r.unit_price_cents <= 500000);
  assert.ok(valid, 'The fixture must exercise a valid replay of the corrupted earliest copy');
  assert.equal(incident(mixed, id).status, 'open');
  async function select(identifier) {
    const [response] = await Promise.all([
      f.page.waitForResponse(r => new URL(r.url()).pathname === pathFor(identifier) && r.request().method() === 'GET'),
      f.click(`#incidents-list [data-incident-id="${identifier}"]`),
    ]);
    assert.equal(response.status(), 200);
    assert.equal((await response.json()).incident_id, identifier);
    await f.el(`#incident-walkthrough [data-walkthrough-id="${identifier}"]`).waitFor();
    await f.page.waitForFunction(() => !document.querySelector('#approval-reason')?.innerText.includes('Verifying incident'));
  }
  await select(id);
  const blocked = await f.sandbox(id, deduplicate, false);
  assert.match(blocked.blocked_reason, /valid (?:copy|row|order|replay|representation)|surviv|earliest|corrupt|outlier|invalid price|out.of.range|discard|price.*(?:invalid|bound)|revenue.*first/i);
  const warning = await f.text('#dry-run-diff', /blocked/i);
  assert.ok(warning.includes(blocked.blocked_reason));
  const refused = await f.state();
  unchanged(mixed, refused);
  assert.equal(refused.metrics.false_repairs_blocked, 1);
  assert.equal(refused.metrics.incidents_resolved, 0);
  await select(revenue.incident_id);
  const first = await f.sandbox(revenue.incident_id, quarantine);
  const partial = await f.apply(first);
  assert.equal(incident(partial, id).status, 'open');
  assert.equal(partial.healthy, false);
  assert.ok(partial.stg_orders_validated.some(r => r.stg_id === valid.stg_id && r.unit_price_cents === valid.unit_price_cents));
  assert.ok(!partial.stg_orders_validated.some(r => r.stg_id === corrupt.stg_id));
  const archived = partial.quarantined_orders.find(r => r.stg_id === corrupt.stg_id);
  assert.ok(archived);
  assert.equal(JSON.parse(archived.row_snapshot_json).unit_price_cents, corrupt.unit_price_cents);
  await select(id);
  const second = await f.sandbox(id, deduplicate);
  const fixed = await f.apply(second);
  assert.equal(fixed.healthy, true);
  assert.equal(fixed.metrics.false_repairs_blocked, 1);
  assert.equal(fixed.metrics.incidents_resolved, 2);
  assert.equal(fixed.quarantined_orders.length, 5);
  assert.ok(!fixed.quarantined_orders.some(r => r.stg_id === valid.stg_id));
  assert.deepEqual(orders(fixed), orders(f.baseline));
  assert.equal(reconcile(fixed), reconcile(f.baseline));
  await f.reload();
  unchanged(fixed, await f.state());
});

test('missing delivery remains visibly incomplete after quarantine, recheck and reload', options, async t => {
  const f = await fixture(t);
  const { item, broken } = await f.inject('missing_batch');
  const batch = broken.expected_batches.find(b => b.batch_id === item.evidence.batch_id);
  assert.ok(batch);
  assert.equal(batch.delivered_rows, 0);
  assert.equal(batch.expected_min_rows, 50);
  assert.deepEqual(item.evidence.order_ids, []);
  const receipt = await f.sandbox(item.incident_id, missing);
  assert.equal(receipt.after.exec_finance_kpi.health_flag, 'incomplete');
  const recovered = await f.apply(receipt);
  async function verify(state) {
    assert.equal(state.healthy, true);
    assert.equal(state.exec_finance_kpi.health_flag, 'incomplete');
    assert.match(state.narrative.text, /incomplete/i);
    assert.equal(incident(state, item.incident_id).status, 'resolved');
    assert.equal(state.metrics.incidents_resolved, 1);
    assert.equal(state.expected_batches.find(b => b.batch_id === batch.batch_id).resolution_state, 'quarantined_missing_source');
    assert.deepEqual(state.mart_daily_revenue.filter(r => r.completeness_status === 'incomplete').map(r => r.day), [batch.expected_by.slice(0, 10)]);
    assert.deepEqual(state.raw_orders_ingest, f.baseline.raw_orders_ingest);
    assert.deepEqual(state.stg_orders_validated, f.baseline.stg_orders_validated);
    assert.equal(reconcile(state), reconcile(f.baseline));
    const health = await f.text('#global-health', /incomplete/i);
    assert.doesNotMatch(health, /^healthy$/i);
  }
  await verify(recovered);
  await f.navigate('overview');
  await f.text('#kpi-strip', /incomplete/i);
  const { body } = await f.mutate('/api/monitor/run', '#btn-run-monitor');
  assert.equal(body.healthy, true);
  assert.ok(body.checks.length >= 8 && body.checks.every(c => c.status === 'pass'));
  assert.match(body.narrative.text, /incomplete/i);
  await verify(await f.state());
  await f.text('#kpi-strip', /incomplete/i);
  await f.reload();
  await verify(await f.state());
  await f.text('#kpi-strip', /incomplete/i);
  await f.text('#status-banner', /incomplete/i);
});

test('one imported USD order survives a single-batch schema recovery at desktop width', options, async t => {
  const f = await fixture(t);
  await f.navigate('quality');
  const csv = 'order_id,customer_id,sku,quantity,unit_price_cents,currency,status,created_at\n' +
    `RELEASE-001,CUS-RELEASE,SKU-208,2,1999,USD,paid,${new Date().toISOString()}`;
  await f.el('#csv-input').fill(csv);
  const { body: upload } = await f.mutate('/api/orders/csv', '#btn-upload-csv');
  assert.equal(upload.rows_ingested, 1);
  assert.equal(await f.el('#csv-input').inputValue(), '');
  const imported = await f.state();
  assert.equal(imported.metrics.csv_rows_ingested, 1);
  assert.equal(imported.exec_finance_kpi.total_orders, 151);
  const expected = reconcile(f.baseline) + 3998;
  assert.equal(reconcile(imported), expected);
  assert.equal(imported.stg_orders_validated.filter(r => r.order_id === 'RELEASE-001' && r.batch_id === upload.batch_id).length, 1);
  const { item, broken } = await f.inject('schema_drift');
  const invalid = broken.stg_orders_validated.filter(r => r.schema_valid === 0 && r.unit_price_cents === null);
  assert.ok(invalid.length > 0);
  assert.equal(new Set(invalid.map(r => r.batch_id)).size, 1);
  assert.equal(item.evidence.batch_id, invalid[0].batch_id);
  assert.deepEqual(item.evidence.order_ids.toSorted(), invalid.map(r => r.order_id).sort());
  assert.equal(item.recommended_template_id, normalize);
  assert.ok(reconcile(broken) < expected);
  const lost = imported.stg_orders_validated.filter(r => item.evidence.order_ids.includes(r.order_id)).reduce((sum, r) => sum + r.quantity * r.unit_price_cents, 0);
  assert.equal(reconcile(broken), expected - lost);
  const receipt = await f.sandbox(item.incident_id, normalize);
  assert.deepEqual(receipt.targets.map(r => r.order_id).sort(), item.evidence.order_ids.toSorted());
  assert.ok(receipt.targets.every(r => r.batch_id === item.evidence.batch_id));
  assert.equal(receipt.before.exec_finance_kpi.total_orders, 151 - invalid.length);
  assert.equal(receipt.after.exec_finance_kpi.total_orders, 151);
  assert.equal(receipt.after.exec_finance_kpi.total_gmv_cents, expected);
  const diff = await f.text('#dry-run-diff', /GMV/i);
  assert.ok(diff.includes(money(expected)) && diff.includes(money(lost)));
  const recovered = await f.apply(receipt);
  assert.equal(recovered.healthy, true);
  assert.deepEqual(orders(recovered), orders(imported));
  assert.deepEqual(recovered.raw_orders_ingest, broken.raw_orders_ingest);
  assert.equal(recovered.metrics.csv_rows_ingested, 1);
  assert.equal(recovered.metrics.false_repairs_blocked, 0);
  assert.equal(reconcile(recovered), expected);
  await f.reload();
  const persisted = await f.state();
  unchanged(recovered, persisted);
  assert.deepEqual(incident(persisted, item.incident_id).dry_run_receipt, receipt);
  await f.navigate('overview');
  await f.text('#recent-orders-table', /RELEASE-001/);
  assert.ok((await f.el('#kpi-strip').innerText()).includes(money(expected)));
});
