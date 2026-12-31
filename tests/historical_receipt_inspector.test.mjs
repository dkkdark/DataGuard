import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { readFile } from 'node:fs/promises';
import { chromium } from 'playwright-core';

const duplicate = 'deduplicate_staging_orders';
const schema = 'normalize_schema_drift_v2';
const primary = 'INC-701';
const foreign = 'INC-702';
const legacy = 'Legacy sandbox record retained without a receipt.';
const templates = [
  { template_id: duplicate, label: 'Remove duplicate orders', sql: 'DELETE FROM stg_orders_validated WHERE stg_id = :stg_id;' },
  { template_id: schema, label: 'Normalize order schema', sql: 'UPDATE stg_orders_validated SET schema_valid = 1 WHERE stg_id = :stg_id;' }
];

function decision(event_id, incident_id, revision, valid, minute, cents) {
  const template_id = valid ? duplicate : schema;
  const created_at = `2026-03-16T12:${minute}:00+00:00`;
  const targets = { batch_id: `B-${event_id}<&>`, order_ids: [`ORD-${event_id}-A`, `ORD-${event_id}-<img src=x>&'`] };
  const sql = `${templates.find(t => t.template_id === template_id).sql}\n-- audit-${event_id} <img id="sql-probe-${event_id}" src=x> & 'quoted'`;
  const receipt = {
    incident_id, template_id, revision, sql, targets,
    before: { exec_finance_kpi: { total_orders: 103, total_gmv_cents: cents } },
    after: { exec_finance_kpi: { total_orders: 101, total_gmv_cents: cents - 1234 } },
    table_diffs: { stg_orders_validated: { before: 103, after: 101 } },
    post_checks: [{ check_name: `scope_check_${event_id}`, status: valid ? 'pass' : 'fail', observed_value: `observed-${event_id}`, threshold_spec: 'zero', target_node: 'stg_orders_validated' }],
    valid_for_approval: valid,
    blocked_reason: valid ? '' : `Duplicates remain <img id="reason-probe-${event_id}" src=x> & unsafe scope.`
  };
  return { event_id, incident_id, revision, created_at, event_type: 'dry_run', actor: 'local', summary: `Sandbox decision ${event_id}`, details: { receipt } };
}

function fixture() {
  const passed = decision(731, primary, 17, true, '11', 12345);
  const failed = decision(732, primary, 18, false, '22', 24680);
  const other = decision(733, foreign, 17, true, '33', 37901);
  const old = { event_id: 730, incident_id: primary, event_type: 'dry_run', revision: 16, created_at: '2026-03-16T12:04:00+00:00', actor: 'local', summary: legacy, details: {} };
  const incident = (incident_id, created_at) => ({
    incident_id, created_at, status: 'open', severity: 'critical', fault_type: 'duplicate_ids',
    recommended_template_id: duplicate, root_cause_node: 'stg_orders_validated', impacted_nodes: ['exec_finance_kpi'],
    evidence: { batch_id: 'LIVE-BATCH', order_ids: ['LIVE-ORDER'] },
    ml_diagnosis: { predicted_class: 'duplicate_ids', confidence: 0.81 }, dry_run_receipt: null
  });
  const current = incident(primary, '2026-03-16T12:01:00+00:00');
  const second = incident(foreign, '2026-03-16T11:59:00+00:00');
  const state = {
    revision: 19, healthy: false, incidents: [current, second], templates,
    audit_events: [failed, other, old, passed], meta: { clock_offset_minutes: 0, ollama_enabled: false },
    historical_runs: [], lineage: { nodes: [], edges: [] }, metrics: {}, narrative: {},
    exec_finance_kpi: { total_orders: 150, total_gmv_cents: 54321, health_flag: 'critical' },
    stg_orders_validated: [], quarantined_orders: [], check_results: [], mart_daily_revenue: []
  };
  const active = { ...passed.details.receipt, revision: 19, sql: templates[0].sql + '\n-- CURRENT-ONLY',
    targets: current.evidence, before: { exec_finance_kpi: state.exec_finance_kpi },
    after: { exec_finance_kpi: { total_orders: 149, total_gmv_cents: 51000 } },
    table_diffs: { stg_orders_validated: { before: 150, after: 149 } },
    post_checks: [{ check_name: 'current_check', status: 'pass' }] };
  return { state, current, active, passed, failed, other };
}

async function openConsole(t, viewport) {
  const api = fixture();
  const errors = [], writes = [], reads = [];
  const assets = new Map();
  for (const [file, type] of [['index.html', 'text/html'], ['styles.css', 'text/css'], ['app.mjs', 'text/javascript'], ['renderers.mjs', 'text/javascript']]) {
    assets.set(file === 'index.html' ? '/' : '/' + file, [type, await readFile(new URL('../dataguard/static/' + file, import.meta.url))]);
  }
  const server = createServer(async (req, res) => {
    const path = new URL(req.url, 'http://127.0.0.1').pathname;
    function send(data, status = 200, type = 'application/json') {
      res.writeHead(status, { 'Content-Type': type + '; charset=utf-8', 'Cache-Control': 'no-store',
        'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; object-src 'none'; base-uri 'none'" });
      res.end(type === 'application/json' ? JSON.stringify(data) : data);
    }
    try {
      if (req.method === 'GET') {
        if (assets.has(path)) {
          const [type, body] = assets.get(path);
          return send(body, 200, type);
        }
        if (path === '/favicon.ico') return send('', 204, 'image/svg+xml');
        reads.push(path);
        if (path === '/api/state') return send(api.state);
        if (path === '/api/benchmark' || path === '/api/comparison') return send({});
        const incident = api.state.incidents.find(i => path === '/api/incidents/' + i.incident_id);
        if (incident) return send({ incident });
      } else {
        let raw = '';
        for await (const chunk of req) raw += chunk;
        const body = raw ? JSON.parse(raw) : null;
        writes.push({ method: req.method, path, body });
        if (req.method === 'POST' && path === `/api/incidents/${primary}/dry-run` && body?.template_id === duplicate) {
          api.current.dry_run_receipt = structuredClone(api.active);
          return send(api.active);
        }
      }
      errors.push(`${req.method} ${path}`);
      send({ error: { message: 'Unexpected request' } }, 404);
    } catch (error) {
      errors.push(error.message);
      send({ error: { message: error.message } }, 500);
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  let browser;
  t.after(async () => {
    try { await browser?.close(); }
    finally { await new Promise(resolve => { server.close(resolve); server.closeAllConnections(); }); }
    assert.deepEqual(errors, []);
  });
  browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : { channel: 'chrome' }) });
  const page = await browser.newPage({ viewport, deviceScaleFactor: 1 });
  page.setDefaultTimeout(7000);
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
  page.on('dialog', async dialog => { errors.push(dialog.message()); await dialog.dismiss(); });
  const origin = `http://127.0.0.1:${server.address().port}`;
  await page.route('**/*', route => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    errors.push('External request ' + route.request().url());
    return route.abort();
  });
  const walk = page.locator('#incident-walkthrough');
  const idle = async () => {
    await page.locator('main[aria-busy="false"]').waitFor();
    await walk.locator('#template-select').waitFor();
    await page.evaluate(() => document.fonts.ready.then(() => true));
    assert.deepEqual(errors, []);
  };
  await page.goto(origin + '/#incidents');
  await idle();
  assert.deepEqual(await page.evaluate(() => [innerWidth, innerHeight, devicePixelRatio]), [viewport.width, viewport.height, 1]);
  const select = async id => {
    const path = '/api/incidents/' + id;
    const [response] = await Promise.all([page.waitForResponse(r => r.url() === origin + path), page.locator(`#incidents-list [data-incident-id="${id}"]`).click()]);
    assert.equal(response.status(), 200);
    await response.finished();
    await page.waitForFunction(id => document.querySelector('#incidents-list [aria-pressed=true]')?.dataset.incidentId === id && !/verifying incident/i.test(document.querySelector('#approval-reason')?.innerText ?? ''), id);
    await idle();
  };
  return { ...api, page, walk, idle, select, writes, reads, errors };
}

const invitation = /ready (?:for|to) (?:approval|approve|apply)|approval[- ]ready|eligible for approval|valid for approval|approve\s*(?:&|and)\s*apply|apply (?:this )?fix now/i;

async function integrity(page) {
  const result = await page.evaluate(() => {
    const ids = [...document.querySelectorAll('[id]')].map(el => el.id);
    return { duplicates: ids.filter((id, i) => ids.indexOf(id) !== i),
      overflow: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - innerWidth,
      probes: document.querySelectorAll('#incident-walkthrough img, [id^="sql-probe-"], [id^="reason-probe-"]').length };
  });
  assert.deepEqual(result, { duplicates: [], overflow: 0, probes: 0 });
  for (const id of ['template-select', 'btn-dry-run', 'btn-approve-apply', 'sql-preview', 'dry-run-diff']) {
    assert.equal(await page.locator('#' + id).count(), 1, id);
  }
}

async function controls(page) {
  return page.evaluate(() => ({
    template: document.getElementById('template-select').value,
    sql: document.getElementById('sql-preview').textContent,
    diff: document.getElementById('dry-run-diff').textContent,
    reason: document.getElementById('approval-reason').textContent,
    disabled: document.getElementById('btn-approve-apply').disabled,
    sandboxDisabled: document.getElementById('btn-dry-run').disabled,
    selection: document.querySelector('#incidents-list [aria-pressed=true]')?.dataset.incidentId
  }));
}

// Find the event disclosure by its evidence, independently of layout and order.
function eventPanel(walk, event) {
  const receipt = event.details.receipt;
  if (Array.isArray(receipt.targets)) {
    return walk.locator('details').filter({ hasText: `audit-${event.event_id}` })
      .filter({ hasText: receipt.post_checks[0].check_name })
      .filter({ hasText: `Event #${event.event_id}` });
  }
  return walk.locator('details').filter({ hasText: `audit-${event.event_id}` })
    .filter({ hasText: receipt.targets.batch_id }).filter({ hasText: receipt.post_checks[0].check_name })
    .filter({ hasNotText: /CURRENT-ONLY/ }).last();
}

async function toggle(summary, open) {
  await summary.waitFor();
  assert.ok((await summary.innerText()).trim(), 'Disclosure needs a visible name');
  await summary.focus();
  assert.equal(await summary.evaluate(el => document.activeElement === el && el.tabIndex >= 0), true);
  await summary.press('Enter');
  assert.equal(await summary.evaluate(el => el.parentElement.open), open);
}

async function inspect(api, event, siblings) {
  const { walk, page, writes } = api;
  const before = await controls(page);
  const mutations = structuredClone(writes);
  const panel = eventPanel(walk, event);
  assert.equal(await panel.count(), 1, `Missing independent receipt disclosure ${event.event_id}`);
  const receipt = event.details.receipt;
  const summary = panel.locator(':scope > summary');
  const ancestors = panel.locator('xpath=ancestor::details');
  for (const ancestor of await ancestors.all()) {
    if (!await ancestor.evaluate(el => el.open)) await toggle(ancestor.locator(':scope > summary'), true);
  }
  assert.equal(await panel.evaluate(el => el.open), false, 'Historical evidence starts collapsed');
  assert.ok(!(await walk.innerText()).includes(receipt.sql));
  await toggle(summary, true);
  assert.deepEqual(await controls(page), before);
  for (const nested of await panel.locator('details').all()) {
    if (!await nested.evaluate(el => el.open)) await toggle(nested.locator(':scope > summary'), true);
  }
  const text = await panel.innerText();
  const flat = text.replace(/\s+/g, ' ');
  assert.ok(flat.includes(String(event.event_id)), 'Event identity is inspectable');
  assert.match(flat, new RegExp(`(?:revision|rev\\.?|r)\\s*[:#]?\\s*${event.revision}\\b`, 'i'));
  const stamp = event.created_at.slice(11, 16);
  assert.ok(flat.includes(stamp), `Expected event time ${stamp}`);
  assert.ok(flat.includes(receipt.template_id) || flat.includes(templates.find(t => t.template_id === receipt.template_id).label), 'Historical template must be identifiable');
  assert.match(flat, receipt.valid_for_approval ? /passed|successful|validated|valid\b/i : /blocked|failed|rejected/i);
  if (!receipt.valid_for_approval) assert.ok(text.includes(receipt.blocked_reason));
  assert.doesNotMatch(flat, invitation);
  assert.equal(await panel.locator('button, select, input, textarea, [role="button"]:not(summary)').count(), 0, 'Historical evidence is read-only');
  assert.ok(text.includes(receipt.sql), 'Exact multiline SQL must survive HTML escaping');
  const arrayScope = Array.isArray(receipt.targets);
  const tokens = arrayScope ? receipt.targets.flatMap(row => [row.batch_id, row.stg_id, row.order_id].filter(value => value !== null).map(String)) : receipt.targets.order_ids;
  if (arrayScope) {
    const scope = panel.locator('details').filter({ has: page.locator('summary').filter({ hasText: /target scope/i }) });
    assert.equal(await scope.count(), 1);
    const scopeText = await scope.innerText();
    assert.doesNotMatch(scopeText, /\b(?:null|undefined)\b|\[object Object\]/i);
    if (!receipt.targets.length) {
      assert.equal(receipt.valid_for_approval, false);
      assert.match(scopeText, /no targets|zero targets|0 targets|no rows selected/i);
      assert.equal(await scope.locator('tbody tr').count(), 0);
    } else {
      const rows = await scope.locator('tbody tr').evaluateAll(rows => rows.map(row => [...row.cells].map(cell => cell.innerText.trim())));
      assert.equal(rows.length, receipt.targets.length);
      for (const row of receipt.targets) {
        const expected = row.stg_id === null ? [row.batch_id] : [row.batch_id, String(row.stg_id), row.order_id];
        assert.ok(rows.some(cells => cells.length === expected.length && expected.every(value => cells.includes(value))), `Missing exact target ${JSON.stringify(expected)}`);
      }
      if (receipt.template_id === 'quarantine_missing_source_batch') {
        assert.match(scopeText, /missing source|missing delivery/i);
        assert.match(scopeText, /no staging rows|no order IDs|no rows available/i);
      }
    }
    assert.equal(await panel.locator('pre').filter({ hasText: `audit-${event.event_id}` }).textContent(), receipt.sql);
  } else {
    for (const target of [receipt.targets.batch_id, ...receipt.targets.order_ids]) assert.ok(text.includes(target), `Missing literal target ${target}`);
  }
  for (const side of ['before', 'after']) {
    const value = receipt[side].exec_finance_kpi.total_gmv_cents;
    assert.ok(text.includes('$' + (value / 100).toFixed(2)), `Missing ${side} GMV`);
  }
  assert.match(flat, /gmv|gross revenue/i);
  assert.match(flat, /before/i);
  assert.match(flat, /after/i);
  const check = receipt.post_checks[0];
  assert.ok(text.includes(check.check_name));
  assert.match(flat, new RegExp(`\\b${check.status}\\b`, 'i'));
  assert.ok(text.includes(check.observed_value));
  for (const sibling of siblings) {
    assert.ok(!text.includes(`audit-${sibling.event_id}`), 'Receipts must have separate disclosures');
    const targets = sibling.details.receipt.targets;
    for (const row of Array.isArray(targets) ? targets : [targets]) assert.ok(!text.includes(row.batch_id));
  }
  const readable = await panel.evaluate((el, tokens) => tokens.map(token => {
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (!node.textContent.includes(token)) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const rect = range.getBoundingClientRect();
      if (!rect.width || !rect.height) continue;
      const style = getComputedStyle(node.parentElement);
      if (parseFloat(style.fontSize) < 10 || style.visibility !== 'visible') continue;
      let clipped = false;
      for (let parent = node.parentElement; parent; parent = parent.parentElement) {
        const css = getComputedStyle(parent);
        if (['hidden', 'clip'].includes(css.overflowX) && parent.scrollWidth > parent.clientWidth + 1) clipped = true;
        if (['hidden', 'clip'].includes(css.overflowY) && parent.scrollHeight > parent.clientHeight + 1) clipped = true;
      }
      if (!clipped) return true;
    }
    return false;
  }), [`audit-${event.event_id}`, ...tokens, check.check_name]);
  assert.ok(readable.every(Boolean), `Clipped or unreadable evidence ${JSON.stringify(readable)}`);
  await integrity(page);
  assert.deepEqual(await controls(page), before);
  await toggle(summary, false);
  assert.ok(!(await walk.innerText()).includes(receipt.sql));
  assert.deepEqual(await controls(page), before);
  assert.deepEqual(writes, mutations);
}

async function initial(api, selected, events, excluded) {
  const { page, walk } = api;
  const state = await controls(page);
  assert.equal(state.selection, selected);
  assert.equal(state.template, duplicate);
  assert.equal(state.disabled, true);
  assert.equal(state.sandboxDisabled, false);
  const visible = await walk.innerText();
  assert.doesNotMatch(visible, /audit-73[123]|scope_check_73[123]|valid_for_approval|post_checks|target[s]?"\s*:|<img|CURRENT-ONLY/);
  assert.doesNotMatch(visible, invitation);
  assert.equal(await walk.locator('pre:visible').count(), 0);
  const content = await walk.textContent();
  for (const event of excluded) {
    assert.ok(!content.includes(`audit-${event.event_id}`));
    assert.ok(!content.includes(event.details.receipt.targets.batch_id));
    assert.ok(!content.includes(event.summary));
  }
  if (selected === primary) {
    assert.ok(content.includes(legacy), 'Summary-only history remains available for the selected incident');
  } else assert.ok(!content.includes(legacy));
  await integrity(page);
  for (const event of events) await inspect(api, event, [...events, ...excluded].filter(e => e !== event));
  if (selected === primary) assert.ok((await walk.innerText()).includes(legacy), 'Legacy text is readable alongside the receipt list');
  assert.deepEqual(await controls(page), state);
}

for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
  const size = `${viewport.width}x${viewport.height}`;
  test(`${size} audit receipts remain distinct, escaped and scoped through reload and incident switching`, async t => {
    const api = await openConsole(t, viewport);
    const { page, passed, failed, other, select, idle, reads, writes } = api;
    const primaryHistory = () => initial(api, primary, [passed, failed], [other]);
    await primaryHistory();
    const snapshots = reads.filter(path => path === '/api/state').length;
    await page.reload();
    await idle();
    assert.ok(reads.filter(path => path === '/api/state').length > snapshots);
    await primaryHistory();
    await select(foreign);
    await initial(api, foreign, [other], [passed, failed]);
    await page.reload();
    await idle();
    await initial(api, foreign, [other], [passed, failed]);
    await select(primary);
    await primaryHistory();
    assert.deepEqual(writes, []);
    assert.deepEqual(api.errors, []);
  });

  test(`${size} incomplete and malformed receipts retain escaped summaries without affecting recovery`, async t => {
    const api = await openConsole(t, viewport);
    const { state, page, walk, idle, select, writes, passed, failed, other } = api;
    const corruptions = [
      ['partial receipt', r => ({ template_id: r.template_id, sql: r.sql, valid_for_approval: true })],
      ['passing empty array', r => ({ ...r, targets: [] })],
      ['null target', r => ({ ...r, targets: [null] })],
      ['primitive target', r => ({ ...r, targets: ['invalid'] })],
      ['mixed targets', r => ({ ...r, targets: [{ batch_id: r.targets.batch_id, stg_id: 51, order_id: r.targets.order_ids[0] }, null] })],
      ['blank array batch', r => ({ ...r, targets: [{ batch_id: ' ', stg_id: 51, order_id: r.targets.order_ids[0] }] })],
      ['missing staging ID', r => ({ ...r, targets: [{ batch_id: r.targets.batch_id, order_id: r.targets.order_ids[0] }] })],
      ['string staging ID', r => ({ ...r, targets: [{ batch_id: r.targets.batch_id, stg_id: '51', order_id: r.targets.order_ids[0] }] })],
      ['zero staging ID', r => ({ ...r, targets: [{ batch_id: r.targets.batch_id, stg_id: 0, order_id: r.targets.order_ids[0] }] })],
      ['fractional staging ID', r => ({ ...r, targets: [{ batch_id: r.targets.batch_id, stg_id: 1.5, order_id: r.targets.order_ids[0] }] })],
      ['blank array order', r => ({ ...r, targets: [{ batch_id: r.targets.batch_id, stg_id: 51, order_id: ' ' }] })],
      ['null IDs on staged repair', r => ({ ...r, targets: [{ batch_id: r.targets.batch_id, stg_id: null, order_id: null }] })],
      ['missing batch with invented order', r => ({ ...r, template_id: 'quarantine_missing_source_batch', targets: [{ batch_id: r.targets.batch_id, stg_id: null, order_id: r.targets.order_ids[0] }] })],
      ['missing batch with omitted IDs', r => ({ ...r, template_id: 'quarantine_missing_source_batch', targets: [{ batch_id: r.targets.batch_id }] })],
      ['blocked malformed target', r => ({ ...r, valid_for_approval: false, blocked_reason: 'Wrong scope', targets: [false] })],
      ['missing scope', r => ({ ...r, targets: undefined })],
      ['missing order list', r => ({ ...r, targets: { batch_id: r.targets.batch_id } })],
      ['invalid order', r => ({ ...r, targets: { ...r.targets, order_ids: [null] } })],
      ['blank batch', r => ({ ...r, targets: { ...r.targets, batch_id: ' ' } })],
      ['missing before', r => ({ ...r, before: undefined })],
      ['partial after', r => ({ ...r, after: { exec_finance_kpi: { total_orders: 101 } } })],
      ['invalid GMV', r => ({ ...r, before: { exec_finance_kpi: { total_orders: 103, total_gmv_cents: 'invalid' } } })],
      ['invalid daily data', r => ({ ...r, after: { ...r.after, mart_daily_revenue: [null] } })],
      ['empty changes', r => ({ ...r, table_diffs: {} })],
      ['null table change', r => ({ ...r, table_diffs: { stg_orders_validated: null } })],
      ['partial counts', r => ({ ...r, table_diffs: { stg_orders_validated: { before: 103 } } })],
      ['negative count', r => ({ ...r, table_diffs: { stg_orders_validated: { before: 103, after: -1 } } })],
      ['missing checks', r => ({ ...r, post_checks: undefined })],
      ['empty checks', r => ({ ...r, post_checks: [] })],
      ['null check', r => ({ ...r, post_checks: { checks: [null] } })],
      ['unknown verdict', r => ({ ...r, post_checks: [{ check_name: 'invalid_check', status: 'unknown' }] })],
      ['unnamed check', r => ({ ...r, post_checks: [{ status: 'pass' }] })],
      ['blank SQL', r => ({ ...r, sql: ' ' })],
      ['missing template', r => ({ ...r, template_id: undefined })],
      ['string approval', r => ({ ...r, valid_for_approval: 'true' })],
      ['missing refusal reason', r => ({ ...r, valid_for_approval: false, blocked_reason: '' })],
      ['foreign receipt', r => ({ ...r, incident_id: foreign })],
      ['different revision', r => ({ ...r, revision: 18 })],
      ['non-object receipt', () => 'INVALID-ARCHIVE-PAYLOAD'],
      ['null receipt', () => null]
    ];
    const damaged = corruptions.map(([name, corrupt], index) => {
      const event = decision(800 + index, primary, state.revision, true, '44', 98765);
      event.summary = `Archived ${event.event_id} ${name} <img id="archive-${event.event_id}" src=x> & 'retained'`;
      event.details.receipt = corrupt(event.details.receipt);
      return event;
    });
    const baseline = await controls(page);
    assert.equal(baseline.disabled, true);
    state.audit_events.unshift(...damaged);
    const verify = async () => {
      const visible = await walk.innerText();
      const all = await walk.textContent();
      const disclosures = await walk.locator('summary').allTextContents();
      for (const event of damaged) {
        const id = event.event_id;
        assert.ok(visible.includes(event.summary), `Missing literal fallback for ${event.summary}`);
        assert.equal(all.split(event.summary).length - 1, 1, `Repeated summary ${id}`);
        assert.ok(!disclosures.some(text => text.includes(String(id))), `Invalid receipt ${id} became expandable`);
        for (const token of [`audit-${id}`, `B-${id}<&>`, `ORD-${id}-A`, `scope_check_${id}`, `observed-${id}`]) {
          assert.ok(!all.includes(token), `Leaked invalid evidence ${token}`);
        }
      }
      assert.doesNotMatch(all, /INVALID-ARCHIVE-PAYLOAD|invalid_check|\$987\.65|\$975\.31/);
      assert.doesNotMatch(visible, invitation);
      assert.ok(visible.includes(legacy));
      assert.equal(await walk.locator('pre:visible').count(), 0);
      assert.equal(await page.locator('[id^="archive-"]').count(), 0);
      await integrity(page);
      await inspect(api, passed, [failed, other]);
      await inspect(api, failed, [passed, other]);
    };
    await page.reload();
    await idle();
    await verify();
    assert.deepEqual(await controls(page), baseline);
    await select(foreign);
    const foreignText = await walk.textContent();
    for (const event of damaged) assert.ok(!foreignText.includes(event.summary));
    await inspect(api, other, [passed, failed]);
    await select(primary);
    await verify();
    assert.equal(await page.locator('#btn-approve-apply').isDisabled(), true);
    assert.deepEqual(writes, []);
    await page.click('#btn-dry-run');
    await idle();
    const verified = await controls(page);
    assert.equal(verified.disabled, false);
    assert.equal(verified.sql, api.active.sql);
    assert.match(verified.diff, /current_check/);
    await inspect(api, passed, [failed, other]);
    assert.deepEqual(await controls(page), verified);
    assert.deepEqual(writes, [{ method: 'POST', path: `/api/incidents/${primary}/dry-run`, body: { template_id: duplicate } }]);
    assert.deepEqual(api.errors, []);
  });

  test(`${size} resolved incidents retain independent production array receipts after reload and switching`, async t => {
    const api = await openConsole(t, viewport);
    const { state, current, page, walk, idle, select, writes } = api;
    const missing = 'quarantine_missing_source_batch';
    const missingSql = "UPDATE expected_batches SET resolution_state = 'quarantined' WHERE batch_id = :batch_id;";
    state.templates = [...templates, { template_id: missing, label: 'Quarantine missing delivery', sql: missingSql }];
    const blocked = decision(741, primary, 18, false, '21', 24680);
    const passed = decision(742, primary, 18, true, '22', 12345);
    const absent = decision(743, foreign, 17, true, '23', 37901);
    const rows = [
      { batch_id: 'B-742<&>', stg_id: 9417, order_id: 'ORD-742-A' },
      { batch_id: 'B-742<&>', stg_id: 9528, order_id: `ORD-742-<img src=x>&'` }
    ];
    Object.assign(blocked.details.receipt, {
      template_id: duplicate, targets: [], sql: templates[0].sql + '\n-- audit-741 <img src=x> & blocked',
      blocked_reason: 'Wrong template <img src=x> & no eligible orders.',
      after: structuredClone(blocked.details.receipt.before),
      table_diffs: { stg_orders_validated: { before: 103, after: 103 } }
    });
    Object.assign(passed.details.receipt, {
      template_id: schema, targets: rows, sql: templates[1].sql + '\n-- audit-742 <img src=x> & repaired',
      table_diffs: { stg_orders_validated: { before: 103, after: 103 } },
      after: { exec_finance_kpi: { total_orders: 105, total_gmv_cents: 13579 } }
    });
    Object.assign(absent.details.receipt, {
      template_id: missing, targets: [{ batch_id: 'MISSING-743-<img src=x>&', stg_id: null, order_id: null }],
      sql: missingSql + '\n-- audit-743 <img src=x> & incomplete',
      table_diffs: { expected_batches: { before: 1, after: 1 } },
      after: { exec_finance_kpi: { total_orders: 103, total_gmv_cents: 37901, health_flag: 'incomplete' } }
    });
    const resolved = { status: 'resolved', updated_at: '2026-03-16T12:30:00+00:00', root_cause_node: 'raw_orders_ingest' };
    Object.assign(current, resolved, { fault_type: 'schema_drift', recommended_template_id: schema, resolved_revision: 19,
      dry_run_receipt: structuredClone(passed.details.receipt), evidence: { batch_id: 'LIVE-SCHEMA', order_ids: ['LIVE-1'] } });
    Object.assign(state.incidents[1], resolved, { fault_type: 'missing_batch', recommended_template_id: missing, resolved_revision: 18,
      dry_run_receipt: structuredClone(absent.details.receipt), evidence: { batch_id: 'LIVE-MISSING', order_ids: [] } });
    state.audit_events = [blocked, absent, state.audit_events.find(event => event.event_id === 730), passed];
    const verify = async (id, expected, excluded) => {
      const before = await controls(page);
      assert.equal(before.selection, id);
      assert.equal(before.template, id === primary ? schema : missing);
      assert.equal(before.disabled, true);
      assert.equal(before.sandboxDisabled, true);
      assert.equal(await page.locator('#template-select').isDisabled(), true);
      assert.match(before.reason, /resolved|closed/i);
      const visible = await walk.innerText();
      assert.doesNotMatch(visible, invitation);
      assert.doesNotMatch(visible, /audit-74[123]|scope_check_74[123]|<img|valid_for_approval|post_checks/);
      assert.equal(await walk.locator('pre:visible').count(), 0);
      assert.equal(visible.includes(legacy), id === primary);
      const content = await walk.textContent();
      for (const event of excluded) {
        assert.ok(!content.includes(`audit-${event.event_id}`));
        assert.ok(!content.includes(event.summary));
      }
      for (const event of expected) {
        const panel = eventPanel(walk, event);
        assert.equal(await panel.count(), 1, `Expected one archived decision ${event.event_id}`);
        assert.match(await panel.locator(':scope > summary').innerText(), event.details.receipt.valid_for_approval ? /passed/i : /blocked/i);
        await inspect(api, event, [...expected, ...excluded].filter(other => other !== event));
      }
      assert.deepEqual(await controls(page), before);
      assert.deepEqual(writes, []);
      await integrity(page);
    };
    const verifyPrimary = () => verify(primary, [blocked, passed], [absent]);
    const verifyMissing = () => verify(foreign, [absent], [blocked, passed]);
    await page.reload();
    await idle();
    await verifyPrimary();
    const first = eventPanel(walk, blocked);
    const second = eventPanel(walk, passed);
    await toggle(first.locator(':scope > summary'), true);
    assert.equal(await second.evaluate(el => el.open), false);
    await toggle(second.locator(':scope > summary'), true);
    assert.equal(await first.evaluate(el => el.open), true);
    await toggle(first.locator(':scope > summary'), false);
    assert.equal(await second.evaluate(el => el.open), true);
    assert.equal(await page.locator('#btn-approve-apply').isDisabled(), true);
    await select(foreign);
    await verifyMissing();
    await page.reload();
    await idle();
    await verifyMissing();
    await select(primary);
    await verifyPrimary();
    assert.deepEqual(writes, []);
    assert.deepEqual(api.errors, []);
  });

  test(`${size} history preserves current approval and cannot restore invalidated approval`, async t => {
    const api = await openConsole(t, viewport);
    const { page, walk, passed, failed, other, writes, idle, active } = api;
    const approval = page.locator('#btn-approve-apply');
    assert.equal(await approval.isDisabled(), true);
    await page.click('#btn-dry-run');
    await idle();
    const expected = [{ method: 'POST', path: `/api/incidents/${primary}/dry-run`, body: { template_id: duplicate } }];
    assert.deepEqual(writes, expected);
    assert.equal(await approval.isEnabled(), true);
    const verified = await controls(page);
    assert.equal(verified.sql, active.sql);
    assert.match(verified.diff, /Ready for approval/i);
    assert.match(verified.diff, /current_check/);
    assert.doesNotMatch(verified.diff, /audit-73[123]/);
    await inspect(api, failed, [passed, other]);
    await inspect(api, passed, [failed, other]);
    assert.deepEqual(await controls(page), verified);
    await page.selectOption('#template-select', schema);
    assert.equal(await approval.isDisabled(), true);
    assert.equal(await page.inputValue('#template-select'), schema);
    await inspect(api, passed, [failed, other]);
    assert.equal(await page.inputValue('#template-select'), schema);
    await page.selectOption('#template-select', duplicate);
    assert.equal(await approval.isDisabled(), true);
    await inspect(api, passed, [failed, other]);
    assert.doesNotMatch(await walk.innerText(), invitation);
    await page.reload();
    await idle();
    assert.equal(await approval.isDisabled(), true);
    await inspect(api, passed, [failed, other]);
    await api.select(foreign);
    await api.select(primary);
    assert.equal(await approval.isDisabled(), true);
    await inspect(api, failed, [passed, other]);
    await inspect(api, passed, [failed, other]);
    assert.equal(await approval.isDisabled(), true);
    assert.doesNotMatch(await walk.innerText(), /ready for approval/i);
    assert.equal(await page.locator('#btn-dry-run').isEnabled(), true);
    assert.deepEqual(writes, expected);
    assert.deepEqual(api.errors, []);
  });
}
