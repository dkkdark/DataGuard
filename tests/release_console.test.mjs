import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { readFile } from 'node:fs/promises';
import { chromium } from 'playwright-core';

const views = [{ width: 1440, height: 900 }, { width: 390, height: 844 }];
const duplicate = 'deduplicate_staging_orders';
const missing = 'quarantine_missing_source_batch';
const narrative = 'Verified local analysis <img id="narrative-probe" src=x onerror=alert(1)> & source review.';
const disclaimer = 'Documentation comparison only. No live competitor trials were performed.';
const benchmark = {
  seed: 73, train_size: 120, test_size: 37,
  train_ids: Array.from({ length: 120 }, (_, i) => `train-${i}`),
  test_ids: Array.from({ length: 37 }, (_, i) => `test-${i}`),
  macro_f1: 0.9375, false_alarm_rate: 0.025, false_repair_suggestion_rate: 0.0125,
  per_class: { duplicate_ids: { precision: 0.9, recall: 0.8, f1: 0.847, support: 37 } },
  confusion_matrix: { duplicate_ids: { duplicate_ids: 30, healthy: 7 } },
  limitations: 'Synthetic single-fault examples cannot establish production performance.'
};
const comparison = { disclaimer, sources: [], rows: [{ step: 'Detect schema drift', monte_carlo: 'Trace lineage', soda: 'Check contracts', dataguard: 'Inspect evidence' }] };
const stages = [['raw_orders_ingest', 'Raw orders'], ['stg_orders_validated', 'Validated orders'], ['mart_daily_revenue', 'Daily revenue'], ['mart_customer_ltv', 'Customer LTV'], ['exec_finance_kpi', 'Finance KPI']];
const history = Array.from({ length: 16 }, (_, i) => ({
  run_id: `RUN-${100 + i}`, run_ts: new Date(Date.UTC(2026, 2, i + 1, 12)).toISOString(),
  row_count: 145 + i, gross_revenue_cents: 1567000 + (i % 5) * 1570, status: 'healthy'
}));
const templates = [
  { template_id: duplicate, label: 'Remove duplicate orders', sql: 'DELETE FROM stg_orders_validated WHERE stg_id = :stg_id;' },
  { template_id: missing, label: 'Quarantine missing delivery', sql: "UPDATE expected_batches SET resolution_state = 'quarantined' WHERE batch_id = :batch_id;" }
];

function fixture(fault, prediction) {
  const absent = fault === 'missing_batch';
  const incident = fault && {
    incident_id: 'INC-0123456789abcdef0123456789abcdef', created_at: '2026-03-16T12:00:00+00:00',
    status: 'open', severity: 'critical', fault_type: fault, detection_revision: 12,
    title: absent ? 'Incomplete source delivery' : 'Duplicate order IDs',
    root_cause_node: stages[absent ? 0 : 1][0], impacted_nodes: stages.slice(absent ? 1 : 2).map(([id]) => id),
    recommended_template_id: absent ? missing : duplicate,
    evidence: { batch_id: 'B-009', affected_count: absent ? 1 : 10, order_ids: absent ? [] : ['A1', 'A2', 'A3', 'A4', 'A5'],
      sample_rows: absent ? [{ batch_id: 'B-009', delivered_rows: 0 }] : [{ order_id: 'A1', sku: '<img id="evidence-probe" src=x>' }],
      ...(absent ? { missing_rows: 20, completeness: 'incomplete' } : { extra_rows: 5 }) },
    ml_diagnosis: { predicted_class: prediction ?? fault, confidence: 0.77123456789,
      feature_vector: { duplicate_fraction: 5 / 155 }, feature_contributions: { duplicate_fraction: 0.8123456789 },
      nearest_neighbors: [{ id: 'TRAIN-SECRET-319', distance: 0.123456789012345 }], limitations: benchmark.limitations }
  };
  const state = {
    revision: 12, healthy: !fault, incidents: incident ? [incident] : [], templates,
    meta: { clock_offset_minutes: 0, ollama_enabled: false }, historical_runs: history,
    lineage: { nodes: stages.map(([id, label]) => ({ id, label, status: incident?.root_cause_node === id ? 'root-cause' : incident?.impacted_nodes.includes(id) ? 'impacted' : 'healthy' })),
      edges: [[0, 1], [1, 2], [1, 3], [2, 4], [3, 4]].map(([a, b]) => ({ from: stages[a][0], to: stages[b][0] })) },
    exec_finance_kpi: { total_orders: 150, total_gmv_cents: 1543210, health_flag: fault ? 'critical' : 'healthy' },
    mart_daily_revenue: [{ day: '2026-03-16', completeness_status: absent ? 'incomplete' : 'complete' }],
    expected_batches: absent ? [{ batch_id: 'B-009', expected_min_rows: 20, delivered_rows: 0, resolution_state: 'open' }] : [],
    raw_orders_ingest: [], stg_orders_validated: [], quarantined_orders: [], audit_events: [],
    metrics: { incidents_resolved: 0, false_repairs_blocked: 0 },
    check_results: ['schema_drift', 'duplicate_ids', 'missing_batch', 'freshness'].map(check_name => ({ check_name, status: check_name === fault ? 'fail' : 'pass', details: `Evidence for ${check_name}` })),
    narrative: { mode: 'offline_deterministic', text: fault ? incident.title : 'All monitored checks passed.', degraded_reason: '' }
  };
  return { state, incident, calls: [], errors: [], service: { degraded: false } };
}

async function open(t, viewport, fault = null, prediction = null) {
  const api = fixture(fault, prediction);
  const { state, incident } = api;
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
      if (assets.has(path)) {
        const [type, body] = assets.get(path);
        return send(body, 200, type);
      }
      if (path === '/favicon.ico') return send('', 204, 'image/svg+xml');
      let raw = '';
      for await (const chunk of req) raw += chunk;
      const body = raw ? JSON.parse(raw) : null;
      api.calls.push({ method: req.method, path, body });
      const base = incident && '/api/incidents/' + incident.incident_id;
      if (req.method === 'GET') {
        if (path === '/api/state') return send(state);
        if (path === '/api/benchmark') return send(benchmark);
        if (path === '/api/comparison') return send(comparison);
        if (path === base) return send(incident);
      }
      if (req.method === 'POST' && path === '/api/monitor/run') {
        state.meta.ollama_enabled = body.ollama_enabled;
        const offline = state.healthy ? 'All monitored checks passed.' : incident.title;
        state.narrative = !body.ollama_enabled
          ? { mode: 'offline_deterministic', text: offline, degraded_reason: '' }
          : api.service.degraded
            ? { mode: 'degraded_fallback', text: offline, degraded_reason: 'Local Ollama timed out after 1.5 seconds. Showing offline findings.' }
            : { mode: 'ollama', text: narrative, degraded_reason: '' };
        return send({ healthy: state.healthy, checks: state.check_results, revision: state.revision, narrative: state.narrative, detected_incidents: state.incidents.filter(i => i.status === 'open') });
      }
      if (incident && req.method === 'POST' && path === base + '/dry-run') {
        const valid = body.template_id === incident.recommended_template_id;
        const after = { ...state.exec_finance_kpi, health_flag: fault === 'missing_batch' ? 'incomplete' : 'healthy' };
        incident.dry_run_receipt = { incident_id: incident.incident_id, template_id: body.template_id, revision: state.revision,
          sql: templates.find(item => item.template_id === body.template_id).sql,
          before: { exec_finance_kpi: { ...state.exec_finance_kpi } }, after: { exec_finance_kpi: after },
          table_diffs: { stg_orders_validated: { before: 150, after: 150 } },
          post_checks: state.check_results.map(c => ({ ...c, status: valid ? 'pass' : c.status })),
          valid_for_approval: valid, blocked_reason: valid ? '' : 'Template does not match the incident.' };
        return send(incident.dry_run_receipt);
      }
      if (incident && req.method === 'POST' && path === base + '/apply') {
        const saved = incident.dry_run_receipt;
        if (!saved?.valid_for_approval || body.revision !== state.revision || saved.template_id !== body.template_id || incident.status !== 'open') return send({ error: { code: 'UNVALIDATED_REPAIR', message: 'Approval refused.' } }, 409);
        state.revision++;
        incident.status = 'resolved';
        incident.resolved_revision = state.revision;
        incident.updated_at = '2026-03-16T12:05:00+00:00';
        state.healthy = true;
        state.check_results = saved.post_checks;
        state.exec_finance_kpi = saved.after.exec_finance_kpi;
        state.metrics.incidents_resolved++;
        if (state.expected_batches.length) state.expected_batches[0].resolution_state = 'quarantined';
        for (const node of state.lineage.nodes) node.status = 'healthy';
        state.narrative.text = 'All monitored checks passed.';
        return send({ incident_id: incident.incident_id, revision: state.revision, status: 'resolved', narrative: state.narrative });
      }
      api.errors.push(`Unexpected ${req.method} ${path}`);
      send({ error: { message: 'Unexpected request' } }, 404);
    } catch (error) {
      api.errors.push(error.message);
      send({ error: { message: error.message } }, 500);
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  let browser;
  t.after(async () => {
    try { await browser?.close(); }
    finally { await new Promise(resolve => { server.close(resolve); server.closeAllConnections(); }); }
    assert.deepEqual(api.errors, []);
  });
  browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : { channel: 'chrome' }) });
  const page = await browser.newPage({ viewport, deviceScaleFactor: 1 });
  page.setDefaultTimeout(7000);
  page.on('pageerror', e => api.errors.push(e.message));
  page.on('console', m => { if (m.type() === 'error') api.errors.push(m.text()); });
  page.on('dialog', async d => { api.errors.push(d.message()); await d.dismiss(); });
  const origin = `http://127.0.0.1:${server.address().port}`;
  await page.route('**/*', route => new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
  const idle = async () => {
    await page.locator('main[aria-busy="false"]').waitFor();
    await page.locator('#data-revision').filter({ hasText: /Revision \d+/ }).waitFor();
    await page.evaluate(() => document.fonts.ready.then(() => true));
    assert.deepEqual(api.errors, []);
  };
  const nav = async name => {
    if (viewport.width === 390) await page.click('#mobile-menu-toggle');
    await page.click('#nav-' + name);
    await page.locator('#view-' + name).waitFor();
  };
  const act = async (selector, suffix) => {
    const [response] = await Promise.all([page.waitForResponse(r => r.request().method() === 'POST' && new URL(r.url()).pathname.endsWith(suffix)), page.click(selector)]);
    assert.equal(response.status(), 200);
    await response.finished();
    await idle();
    return response.json();
  };
  await page.goto(origin + (fault ? '/#incidents' : '/#overview'));
  await idle();
  assert.equal(await page.evaluate(() => devicePixelRatio), 1);
  return { ...api, page, nav, act, idle };
}

async function contained(page) {
  const sizes = await page.evaluate(() => [innerWidth, document.documentElement.scrollWidth, document.body.scrollWidth]);
  assert.ok(sizes.slice(1).every(n => n <= sizes[0]), `Viewport overflow ${sizes}`);
}

async function inset(locator, parent) {
  const space = await locator.evaluate((el, selector) => {
    const box = el.closest(selector).getBoundingClientRect();
    const range = document.createRange();
    range.selectNodeContents(el);
    const text = range.getBoundingClientRect();
    return { left: text.left - box.left, right: box.right - text.right, top: text.top - box.top };
  }, parent);
  assert.ok(space.left >= 8 && space.right >= 8 && space.top >= 6, `Content needs breathing room ${JSON.stringify(space)}`);
}

async function contrast(pre) {
  const ratios = await pre.evaluate(el => {
    const rgb = color => color.match(/[\d.]+/g).map(Number);
    const blend = (front, back) => front.slice(0, 3).map((v, i) => v * (front[3] ?? 1) + back[i] * (1 - (front[3] ?? 1)));
    const luminance = color => color.map(v => v / 255).map(v => v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4).reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    const values = [];
    while (walker.nextNode()) {
      const text = walker.currentNode;
      if (!text.textContent.trim()) continue;
      const layers = [];
      for (let node = text.parentElement; node; node = node.parentElement) layers.unshift(rgb(getComputedStyle(node).backgroundColor));
      const bg = layers.reduce((base, layer) => blend(layer, base), [255, 255, 255]);
      const fg = blend(rgb(getComputedStyle(text.parentElement).color), bg);
      const [dark, light] = [luminance(bg), luminance(fg)].sort((a, b) => a - b);
      values.push((light + 0.05) / (dark + 0.05));
    }
    return values;
  });
  assert.ok(ratios.length && ratios.every(r => r >= 4.5), `Expanded evidence contrast ${ratios}`);
}

async function readableSvg(page, selector, minimum) {
  const labels = await page.locator(selector + ' svg text').evaluateAll(elements => elements.filter(el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden').map(el => {
    const box = el.getBoundingClientRect();
    const svg = el.ownerSVGElement.getBoundingClientRect();
    const matrix = el.getScreenCTM();
    return { text: el.textContent, size: parseFloat(getComputedStyle(el).fontSize) * Math.hypot(matrix.c, matrix.d),
      fits: box.left >= svg.left - 1 && box.right <= svg.right + 1 && box.top >= svg.top - 1 && box.bottom <= svg.bottom + 1 };
  }));
  assert.ok(labels.length >= minimum, `Missing visible labels in ${selector}`);
  for (const label of labels) {
    assert.ok(label.size >= 10 && label.fits, `Unreadable or clipped SVG label ${JSON.stringify(label)}`);
  }
  return labels.map(l => l.text);
}

for (const viewport of views) {
  const size = `${viewport.width}x${viewport.height}`;
  for (const prediction of ['healthy', 'duplicate_ids']) {
    test(`${size} critical duplicate finding with ${prediction} model vote`, async t => {
      const { page } = await open(t, viewport, 'duplicate_ids', prediction);
      const walk = page.locator('#incident-walkthrough');
      const text = (await walk.innerText()).replace(/\s+/g, ' ');
      assert.match(text, /critical/i);
      assert.match(text, /duplicate[ _](?:order[ _])?ids/i);
      assert.match(text, /10 affected rows|5 (?:extra|duplicate) (?:rows|orders|ids)/i);
      assert.match(text, /77(?:\.1(?:2)?)?\s*%/);
      assert.doesNotMatch(text, /TRAIN-SECRET-319|0\.77123456789|feature_vector|No model prediction/i);
      const disagreement = /disagree|mismatch|conflict(?:s|ing)? with|differs? from|does not match|contradict/i;
      if (prediction === 'healthy') {
        assert.match(text, /(?:k[- ]?nn|model|prediction).{0,55}\bhealthy\b/i);
        assert.match(text, disagreement);
        assert.match(text, /(?:verified|contract|deterministic|quality) (?:checks?|rules?).{0,100}(?:govern|determine|decide|authori|control|take precedence|override|guide|drive|eligib|approval|repair)|(?:repair|decision|approval).{0,90}(?:based on|governed by|determined by|controlled by).{0,40}(?:checks?|rules?)/i);
      } else {
        assert.match(text, /(?:k[- ]?nn|model|prediction).{0,55}duplicate[ _](?:order[ _])?ids/i);
        assert.doesNotMatch(text, disagreement);
        assert.doesNotMatch(text, /\bhealthy\b/i);
      }
      assert.equal(await page.locator('#btn-approve-apply').isDisabled(), true);
      assert.equal(await page.locator('#btn-dry-run').isEnabled(), true);
      assert.equal(await page.locator('#template-select').inputValue(), duplicate);
      const box = await walk.boundingBox();
      const action = await page.locator('#btn-dry-run').boundingBox();
      assert.ok(action && action.y - box.y < viewport.height, 'Sandbox is buried below the compact walkthrough');
      await contained(page);
    });
  }

  test(`${size} expanded model, source and SQL evidence remains readable and escaped`, async t => {
    const { page } = await open(t, viewport, 'duplicate_ids', 'healthy');
    const walk = page.locator('#incident-walkthrough');
    const blocks = walk.locator('details pre');
    assert.ok(await blocks.count() >= 3);
    assert.equal(await walk.locator('pre:visible').count(), 0);
    for (const block of await blocks.all()) {
      const summary = block.locator('xpath=ancestor::details[1]').locator(':scope > summary');
      await summary.press('Enter');
      await block.waitFor();
      await contrast(block);
      await contained(page);
    }
    const expanded = await walk.innerText();
    assert.match(expanded, /TRAIN-SECRET-319/);
    assert.match(expanded, /extra_rows/);
    assert.ok(expanded.includes(templates[0].sql));
    assert.ok(expanded.includes('<img id="evidence-probe" src=x>'));
    assert.equal(await page.locator('#evidence-probe').count(), 0);
    assert.equal(await page.locator('#btn-approve-apply').isDisabled(), true);
  });

  test(`${size} incomplete reporting survives approved quarantine, monitoring and reload`, async t => {
    const { page, state, calls, act, idle, nav } = await open(t, viewport, 'missing_batch');
    const approve = page.locator('#btn-approve-apply');
    assert.equal(await approve.isDisabled(), true);
    await page.selectOption('#template-select', duplicate);
    const rejected = await act('#btn-dry-run', '/dry-run');
    assert.equal(rejected.valid_for_approval, false);
    assert.equal(await approve.isDisabled(), true);
    assert.match(await page.innerText('#dry-run-diff'), /blocked|does not match/i);
    await page.selectOption('#template-select', missing);
    const receipt = await act('#btn-dry-run', '/dry-run');
    assert.equal(receipt.valid_for_approval, true);
    assert.equal(await approve.isEnabled(), true);
    assert.match(await page.innerText('#dry-run-diff'), /incomplete/i);
    await inset(page.locator('#dry-run-diff').getByText(/Sandbox.*Revision/i).first(), '#dry-run-diff');
    await contained(page);
    await page.selectOption('#template-select', duplicate);
    await page.selectOption('#template-select', missing);
    assert.equal(await approve.isDisabled(), true);
    await act('#btn-dry-run', '/dry-run');
    assert.equal(await approve.isEnabled(), true);
    await act('#btn-approve-apply', '/apply');
    assert.deepEqual(calls.filter(c => c.path.endsWith('/apply')).map(c => c.body), [{ template_id: missing, revision: 12 }]);
    assert.equal(await approve.isDisabled(), true);
    assert.equal(state.healthy, true);
    assert.ok(state.check_results.every(c => c.status === 'pass'));
    const qualified = async () => {
      const health = await page.innerText('#global-health');
      const banner = await page.innerText('#status-banner');
      assert.match(`${health} ${banner}`, /incomplete|partial reporting|missing source|missing delivery/i);
      assert.doesNotMatch(health.trim(), /^(?:healthy|all clear|complete)$/i);
      assert.ok(await page.locator('#global-health').isVisible());
      await contained(page);
    };
    await qualified();
    await nav('overview');
    const overview = async () => {
      await qualified();
      const kpis = await page.innerText('#kpi-strip');
      assert.match(kpis, /incomplete|partial|missing source/i);
      assert.match(kpis, /15,432\.10/);
      assert.match(kpis, /verified recoveries\s*1/i);
    };
    await overview();
    const result = await act('#btn-run-monitor', '/monitor/run');
    assert.equal(result.healthy, true);
    await overview();
    await page.reload();
    await idle();
    await overview();
    await nav('incidents');
    assert.equal(await approve.isDisabled(), true);
    assert.match(await page.innerText('#incident-walkthrough'), /resolved/i);
  });

  for (const mode of ['ollama', 'degraded_fallback']) {
    test(`${size} quarantined delivery remains incomplete with ${mode} after recheck and reload`, async t => {
      const { page, state, service, calls, act, idle, nav } = await open(t, viewport, 'missing_batch');
      assert.equal(await page.inputValue('#template-select'), missing);
      assert.equal(await page.locator('#btn-approve-apply').isDisabled(), true);
      const receipt = await act('#btn-dry-run', '/dry-run');
      assert.equal(receipt.valid_for_approval, true);
      assert.equal(receipt.after.exec_finance_kpi.health_flag, 'incomplete');
      assert.equal(await page.locator('#btn-approve-apply').isEnabled(), true);
      const applied = await act('#btn-approve-apply', '/apply');
      assert.equal(applied.status, 'resolved');
      assert.equal(state.expected_batches[0].resolution_state, 'quarantined');
      assert.equal(state.expected_batches[0].delivered_rows, 0);
      assert.equal(await page.locator('#btn-approve-apply').isDisabled(), true);
      await nav('overview');
      const verify = async expectedMode => {
        assert.equal(await page.isChecked('#toggle-ollama'), true);
        assert.equal(state.narrative.mode, expectedMode);
        assert.equal(state.healthy, true);
        assert.ok(state.check_results.length && state.check_results.every(c => c.status === 'pass'));
        assert.equal(state.exec_finance_kpi.health_flag, 'incomplete');
        for (const selector of ['#global-health', '#status-banner', '#kpi-strip']) {
          const target = page.locator(selector);
          assert.equal(await target.isVisible(), true, selector);
          assert.match(await target.innerText(), /incomplete|partial reporting|missing source|missing delivery/i, selector);
        }
        const banner = await page.innerText('#status-banner');
        assert.match(banner, /source replay|missing orders|missing delivery/i);
        const kpis = await page.innerText('#kpi-strip');
        assert.match(kpis, /15,432\.10/);
        assert.match(kpis, /verified recoveries\s*1/i);
        assert.equal(await page.locator('#narrative-probe').count(), 0);
        if (expectedMode === 'ollama') {
          assert.ok((await page.innerText('body')).includes(narrative));
          assert.doesNotMatch(banner, /unavailable|degraded|fallback|timed out/i);
        } else {
          assert.match(banner, /offline/i);
          assert.match(banner, /unavailable|degraded|fallback|timed out/i);
          assert.doesNotMatch(await page.innerText('body'), /Verified local analysis/);
        }
        await contained(page);
      };
      const monitor = async (control, expectedMode) => {
        const result = await act(control, '/monitor/run');
        assert.equal(result.healthy, true);
        assert.equal(result.narrative.mode, expectedMode);
        assert.deepEqual(result.detected_incidents, []);
        assert.equal(calls.filter(c => c.path === '/api/monitor/run').at(-1).body.ollama_enabled, true);
        await verify(expectedMode);
      };
      assert.equal(await page.isChecked('#toggle-ollama'), false);
      await monitor('#toggle-ollama', 'ollama');
      service.degraded = mode === 'degraded_fallback';
      await monitor('#btn-run-monitor', mode);
      const snapshots = calls.filter(c => c.path === '/api/state').length;
      await page.reload();
      await idle();
      assert.ok(calls.filter(c => c.path === '/api/state').length > snapshots);
      await verify(mode);
      await monitor('#btn-run-monitor', mode);
      await nav('incidents');
      assert.match(await page.innerText('#incident-walkthrough'), /resolved/i);
      assert.equal(await page.locator('#btn-approve-apply').isDisabled(), true);
      assert.equal(calls.filter(c => c.path.endsWith('/apply')).length, 1);
    });
  }

  test(`${size} successful opt-in narrative is visible as literal text immediately and after reload`, async t => {
    const { page, act, idle, calls } = await open(t, viewport);
    assert.equal(await page.isChecked('#toggle-ollama'), false);
    assert.doesNotMatch(await page.innerText('body'), /Verified local analysis/);
    const result = await act('#toggle-ollama', '/monitor/run');
    assert.equal(result.narrative.mode, 'ollama');
    assert.equal(calls.find(c => c.path === '/api/monitor/run').body.ollama_enabled, true);
    const visible = async () => {
      assert.equal(await page.isChecked('#toggle-ollama'), true);
      assert.ok((await page.innerText('body')).includes(narrative));
      assert.equal(await page.locator('#narrative-probe').count(), 0);
      assert.doesNotMatch(await page.innerText('#status-banner'), /unavailable|degraded|fallback/i);
      await contained(page);
    };
    await visible();
    await page.reload();
    await idle();
    await visible();
    await act('#toggle-ollama', '/monitor/run');
    assert.equal(await page.isChecked('#toggle-ollama'), false);
    assert.doesNotMatch(await page.innerText('body'), /Verified local analysis/);
  });

  test(`${size} benchmark has three distinct metric cards and a compact sample note`, async t => {
    const { page, nav } = await open(t, viewport);
    await nav('benchmark');
    const summary = page.locator('#benchmark-summary');
    await summary.filter({ hasText: /macro/i }).waitFor();
    const cards = summary.locator('.kpi-card, [data-metric], article');
    assert.equal(await cards.count(), 3);
    const metrics = [[/macro[ _-]?f1/i, /93\.75\s*%/], [/false[ _-]alarm/i, /2\.50?\s*%/], [/false[ _-]repair/i, /1\.25\s*%/]];
    const boxes = [];
    for (const [label, value] of metrics) {
      const card = cards.filter({ hasText: label });
      assert.equal(await card.count(), 1);
      const text = await card.innerText();
      assert.match(text, value);
      assert.equal((text.match(/%/g) ?? []).length, 1);
      assert.doesNotMatch(text, /seed|held.out examples/i);
      const box = await card.boundingBox();
      assert.ok(box && box.width >= 125 && box.height >= 45 && box.height <= 165, JSON.stringify(box));
      assert.ok(box.x >= 0 && box.x + box.width <= viewport.width + 1);
      for (const other of boxes) assert.ok(box.x >= other.x + other.width - 1 || other.x >= box.x + box.width - 1 || box.y >= other.y + other.height - 1 || other.y >= box.y + box.height - 1, 'Metric cards overlap');
      boxes.push(box);
    }
    if (viewport.width === 1440) {
      assert.ok(boxes.every(box => Math.abs(box.y - boxes[0].y) <= 2));
      assert.ok(boxes.reduce((sum, box) => sum + box.width, 0) >= (await summary.boundingBox()).width * 0.85);
    }
    const note = page.locator('#view-benchmark').getByText(/seed\s*[:#]?\s*73/i).first();
    await note.waitFor();
    const noteBox = await note.boundingBox();
    assert.ok(noteBox.height > 0 && noteBox.height <= 72);
    const noteText = await note.evaluate(el => {
      for (let node = el; node && node.id !== 'view-benchmark'; node = node.parentElement) {
        if (/\b37\b/.test(node.innerText) && !node.innerText.includes('%') && node.getBoundingClientRect().height <= 72) return node.innerText;
      }
      return '';
    });
    assert.match(noteText, /\b37\b/);
    assert.match(noteText, /held.out|sample|example|test/i);
    await contained(page);
    await nav('comparison');
    const disclosure = page.locator('#comparison-matrix').getByText(disclaimer, { exact: true });
    await disclosure.waitFor();
    await inset(disclosure, '#comparison-matrix');
    await contained(page);
  });

  test(`${size} keyboard navigation reaches chart values and every lineage node without clipping`, async t => {
    const { page } = await open(t, viewport);
    const chart = page.locator('#timeseries-chart-box');
    const points = chart.locator('[data-run-id]');
    assert.equal(await points.count(), history.length);
    const ticks = await readableSvg(page, '#timeseries-chart-box', 5);
    assert.ok(ticks.filter(text => /\d/.test(text)).length >= 3);
    await points.first().evaluate(el => el.scrollIntoView({ block: 'center', inline: 'nearest' }));
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(history.length, 16);
    const tip = page.locator('#chart-tooltip');
    const visitedRuns = new Set();
    const scrollPositions = new Set();
    const pointA = points.nth(1);
    const pointB = points.nth(2);
    const verifyMixedTooltip = async (expected, excluded) => {
      assert.equal(await pointA.evaluate(el => document.activeElement === el), true, 'Click focus must remain on point A');
      assert.equal(await tip.isVisible(), true, `Missing tooltip for ${expected.run_id}`);
      const text = await tip.innerText();
      assert.ok(text.includes(expected.run_id), text);
      assert.ok(!text.includes(excluded.run_id), text);
      assert.ok(text.includes(expected.run_ts), text);
      assert.ok(text.includes(`${expected.row_count} rows`), text);
      assert.ok(text.includes((expected.gross_revenue_cents / 100).toLocaleString('en-US', { minimumFractionDigits: 2 })), text);
      const bounds = await tip.boundingBox();
      assert.ok(bounds && bounds.width > 0 && bounds.height > 0 && bounds.x >= 0 && bounds.y >= 0 && bounds.x + bounds.width <= viewport.width + 1 && bounds.y + bounds.height <= viewport.height + 1, `Mixed-input tooltip clipped for ${expected.run_id}`);
      await contained(page);
    };
    await pointA.click();
    await verifyMixedTooltip(history[1], history[2]);
    await pointB.hover();
    assert.equal(await pointB.evaluate(el => el.matches(':hover')), true);
    await verifyMixedTooltip(history[2], history[1]);
    await page.mouse.move(1, 1);
    assert.equal(await chart.locator('[data-run-id]:hover').count(), 0);
    await verifyMixedTooltip(history[1], history[2]);
    await page.keyboard.press('Escape');
    assert.equal(await tip.isHidden(), true);
    assert.equal(await pointA.evaluate(el => document.activeElement === el), true);
    await points.first().focus();
    for (const [index, run] of history.entries()) {
      if (index) await page.keyboard.press('Tab');
      const point = points.nth(index);
      assert.equal(await point.evaluate(el => el === document.activeElement), true, run.run_id);
      assert.equal(await point.getAttribute('data-run-id'), run.run_id);
      const position = await point.evaluate(async el => {
        const chart = document.getElementById('timeseries-chart-box');
        let previous = '', stable = 0;
        for (let frame = 0; frame < 120; frame++) {
          await new Promise(resolve => requestAnimationFrame(resolve));
          const rect = el.getBoundingClientRect();
          const current = [scrollX, scrollY, chart.scrollLeft, chart.scrollTop, rect.left, rect.top].join(',');
          stable = current === previous ? stable + 1 : 0;
          previous = current;
          if (stable >= 3) {
            const box = chart.getBoundingClientRect();
            return { left: chart.scrollLeft, overflow: chart.scrollWidth > chart.clientWidth,
              visible: rect.width > 0 && rect.height > 0 && rect.left >= Math.max(0, box.left) - 1 &&
                rect.right <= Math.min(innerWidth, box.right) + 1 && rect.top >= Math.max(0, box.top) - 1 &&
                rect.bottom <= Math.min(innerHeight, box.bottom) + 1 };
          }
        }
        throw new Error('Chart scrolling did not settle');
      });
      assert.ok(position.visible, `Focused point clipped for ${run.run_id}`);
      scrollPositions.add(position.left);
      if (index === history.length - 1 && position.overflow) assert.ok(scrollPositions.size > 1, 'Keyboard traversal must scroll the overflowing chart');
      assert.equal(await tip.isVisible(), true, `Tooltip disappeared after scrolling to ${run.run_id}`);
      const shown = await tip.innerText();
      assert.ok(shown.includes(run.run_id), shown);
      assert.ok(shown.includes(run.run_ts), shown);
      assert.ok(shown.includes(`${run.row_count} rows`), shown);
      assert.ok(shown.includes((run.gross_revenue_cents / 100).toLocaleString('en-US', { minimumFractionDigits: 2 })), shown);
      const bounds = await tip.boundingBox();
      assert.ok(bounds && bounds.width > 0 && bounds.height > 0 && bounds.x >= 0 && bounds.y >= 0 && bounds.x + bounds.width <= viewport.width + 1 && bounds.y + bounds.height <= viewport.height + 1, `Tooltip clipped for ${run.run_id} ${JSON.stringify(bounds)}`);
      const marker = await point.boundingBox();
      const center = marker.x + marker.width / 2;
      assert.ok(center >= bounds.x - 1 && center <= bounds.x + bounds.width + 1, `Tooltip detached from ${run.run_id}`);
      assert.ok(bounds.y + bounds.height <= marker.y + 1 || bounds.y >= marker.y + marker.height - 1, `Tooltip obscures ${run.run_id}`);
      assert.equal(await point.evaluate(el => el === document.activeElement), true);
      visitedRuns.add(run.run_id);
      await contained(page);
    }
    assert.equal(visitedRuns.size, 16);
    await page.keyboard.press('Escape');
    assert.equal(await tip.isHidden(), true);
    const graph = page.locator('#lineage-graph-box');
    const nodes = graph.locator('[data-node-id]');
    assert.equal(await nodes.count(), stages.length);
    const labels = await readableSvg(page, '#lineage-graph-box', 5);
    for (const [, name] of stages) assert.ok(labels.includes(name), name);
    await nodes.first().focus();
    const visited = new Set();
    for (let i = 0; i < stages.length; i++) {
      if (i) await page.keyboard.press('Tab');
      const focused = graph.locator('[data-node-id]:focus');
      assert.equal(await focused.count(), 1);
      const id = await focused.getAttribute('data-node-id');
      const stage = stages.find(([key]) => key === id);
      assert.ok(stage && !visited.has(id));
      visited.add(id);
      await page.keyboard.press(i % 2 ? 'Space' : 'Enter');
      assert.equal(await focused.getAttribute('aria-pressed'), 'true');
      assert.equal(await graph.locator('[aria-pressed="true"]').count(), 1);
      assert.ok((await page.innerText('#lineage-inspector')).includes(stage[1]));
      const visible = await focused.evaluate(el => {
        const box = el.getBoundingClientRect();
        let left = 0, right = innerWidth;
        for (let parent = el.parentElement; parent; parent = parent.parentElement) {
          if (['auto', 'hidden', 'scroll', 'clip'].includes(getComputedStyle(parent).overflowX)) {
            const rect = parent.getBoundingClientRect();
            left = Math.max(left, rect.left);
            right = Math.min(right, rect.right);
          }
        }
        return box.left >= left - 1 && box.right <= right + 1 && box.width > 0 && box.height > 0;
      });
      assert.ok(visible, `Keyboard-selected ${id} is clipped`);
      await contained(page);
    }
    assert.equal(visited.size, 5);
  });
}
