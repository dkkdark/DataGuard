import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright-core';
import { renderTimeSeriesChart } from '../dataguard/static/renderers.mjs';

const root = fileURLToPath(new URL('../', import.meta.url));
const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });

async function openConsole(t, viewport) {
  const directory = await mkdtemp(join(tmpdir(), 'dataguard-chart-'));
  const server = spawn('python3', ['-m', 'dataguard', '--host', '127.0.0.1', '--port', '0', '--db', join(directory, 'chart.db')], {
    cwd: root, stdio: ['ignore', 'pipe', 'pipe'],
  });
  let browser;
  t.after(async () => {
    try { await browser?.close(); }
    finally {
      try {
        if (server.pid && server.exitCode === null && server.signalCode === null) {
          const exited = once(server, 'exit');
          const timer = setTimeout(() => server.kill('SIGKILL'), 4000);
          try { server.kill('SIGTERM'); await exited; }
          finally { clearTimeout(timer); }
        }
      } finally { await rm(directory, { recursive: true, force: true }); }
    }
  });
  const origin = await new Promise((resolve, reject) => {
    let output = '', errors = '';
    const timer = setTimeout(() => fail(new Error(`Startup timeout ${errors}`)), 20000);
    function fail(error) { clearTimeout(timer); reject(error); }
    server.once('error', fail);
    server.once('exit', code => fail(new Error(`Server exited ${code} ${errors}`)));
    server.stderr.on('data', chunk => { errors = (errors + chunk).slice(-4096); });
    server.stdout.on('data', chunk => {
      output += chunk;
      const match = output.match(/^DATAGUARD_LISTENING (http:\/\/127\.0\.0\.1:\d+)\r?\n/m);
      if (match) { clearTimeout(timer); resolve(match[1]); }
    });
  });
  browser = await chromium.launch({ headless: true, ...(process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : { channel: 'chrome' }) });
  const page = await browser.newPage({ viewport, deviceScaleFactor: 1 });
  page.setDefaultTimeout(10000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', message => { if (message.type() === 'error') errors.push(message.text()); });
  const snapshot = page.waitForResponse(response => response.url() === origin + '/api/state');
  assert.equal((await page.goto(origin)).status(), 200);
  const response = await snapshot;
  assert.equal(response.status(), 200);
  const state = await response.json();
  assert.equal(state.historical_runs.length, 16);
  assert.equal(state.incidents.length, 0);
  const runs = state.historical_runs.slice().sort((a, b) => Date.parse(a.run_ts) - Date.parse(b.run_ts));
  assert.equal(new Set(runs.map(run => run.run_id)).size, 16);
  await page.locator('main[aria-busy="false"]').waitFor();
  await page.locator('#timeseries-chart-box svg').first().waitFor();
  await page.evaluate(async () => {
    await document.fonts.ready;
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  });
  assert.deepEqual(await page.evaluate(() => [innerWidth, innerHeight, devicePixelRatio]), [viewport.width, viewport.height, 1]);
  assert.deepEqual(errors, []);
  return { page, runs, errors };
}

// Read the unmodified layout before focus or hover can scroll a clipped chart.
function measureChart(chart) {
  const visible = el => {
    if (!el.getClientRects().length || getComputedStyle(el).visibility !== 'visible') return false;
    for (let node = el; node; node = node.parentElement) {
      const style = getComputedStyle(node);
      if (style.display === 'none' || Number(style.opacity) === 0) return false;
    }
    return true;
  };
  const measure = el => {
    const rect = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    const matrix = el.getScreenCTM();
    const scale = Math.hypot(matrix.c, matrix.d);
    let left = 0, right = innerWidth, top = -Infinity, bottom = Infinity;
    const scroll = [];
    for (let parent = el.parentElement; parent; parent = parent.parentElement) {
      const bounds = parent.getBoundingClientRect();
      const css = getComputedStyle(parent);
      const svg = parent instanceof SVGSVGElement;
      const clipX = svg || parent === chart || css.overflowX !== 'visible';
      const clipY = svg || parent === chart || css.overflowY !== 'visible';
      if (clipX) {
        const x = bounds.left + parent.clientLeft;
        left = Math.max(left, x);
        right = Math.min(right, svg ? bounds.right : x + parent.clientWidth);
        if (parent.scrollLeft) scroll.push([parent.id || parent.tagName, parent.scrollLeft]);
      }
      if (clipY) {
        const y = bounds.top + parent.clientTop;
        top = Math.max(top, y);
        bottom = Math.min(bottom, svg ? bounds.bottom : y + parent.clientHeight);
      }
    }
    return { name: el.dataset.runId || el.textContent.trim() || el.getAttribute('class'),
      left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
      width: rect.width, height: rect.height, size: parseFloat(style.fontSize) * scale,
      clip: { left, right, top, bottom }, scroll, fill: style.fill, fillOpacity: Number(style.fillOpacity),
      visible: visible(el) };
  };
  const elements = selector => [...chart.querySelectorAll(selector)].filter(visible).map(measure);
  return { scrollLeft: chart.scrollLeft, windowX: scrollX, documentWidth: document.documentElement.scrollWidth,
    points: [...chart.querySelectorAll('[data-run-id]')].map(measure),
    labels: elements('svg text'), bands: elements('svg .baseline-band, svg .threshold-band, svg [class*="normal-band"], svg [class*="mad-band"]') };
}

function assertContained(item) {
  const message = JSON.stringify(item);
  assert.ok(item.visible && item.width > 0 && item.height > 0, message);
  assert.deepEqual(item.scroll, [], message);
  assert.ok(item.left >= item.clip.left - 0.5 && item.right <= item.clip.right + 0.5 &&
    item.top >= item.clip.top - 0.5 && item.bottom <= item.clip.bottom + 0.5, `Clipped chart content ${message}`);
}

function dateMatches(text, run) {
  const iso = run.run_ts.slice(0, 10);
  const date = new Date(iso + 'T00:00:00Z');
  const month = date.toLocaleString('en-US', { month: 'short', timeZone: 'UTC' });
  const day = date.getUTCDate();
  const numeric = text.match(/^(?:(\d{4})[-/])?(\d{1,2})[-/](\d{1,2})$/);
  if (numeric) return (!numeric[1] || numeric[1] === iso.slice(0, 4)) && Number(numeric[2]) === date.getUTCMonth() + 1 && Number(numeric[3]) === day;
  return new RegExp(`^(?:${month}\\s+0?${day}|0?${day}\\s+${month})$`, 'i').test(text);
}

function verifyAxes(layout, runs, width) {
  const { labels, points, bands } = layout;
  assert.ok(labels.length >= 5, 'Missing chart axes or ticks');
  assert.ok(bands.length > 0, 'Missing visible threshold band');
  for (const band of bands) {
    assertContained(band);
    assert.ok(band.fill !== 'none' && band.fillOpacity > 0, 'Threshold band is unpainted');
    assert.ok(band.width >= (points.at(-1).left - points[0].right) * 0.95, 'Band must cover the historical series');
  }
  for (const [index, label] of labels.entries()) {
    assertContained(label);
    assert.ok(label.size >= 10, `Effective font below 10px ${JSON.stringify(label)}`);
    assert.ok(label.fill !== 'none' && label.fillOpacity > 0, label.name);
    for (const other of labels.slice(0, index)) {
      const overlapX = Math.min(label.right, other.right) - Math.max(label.left, other.left);
      const overlapY = Math.min(label.bottom, other.bottom) - Math.max(label.top, other.top);
      assert.ok(overlapX <= 0.5 || overlapY <= 0.5, `Overlapping labels ${label.name} / ${other.name}`);
    }
  }
  assert.ok(labels.some(label => /date|time|run|day/i.test(label.name)), 'Missing time axis title');
  assert.ok(labels.some(label => /USD|\$/i.test(label.name)), 'Missing currency unit');
  const first = labels.find(label => dateMatches(label.name, runs[0]));
  const last = labels.find(label => dateMatches(label.name, runs.at(-1)));
  assert.ok(first && last && first.right < last.left, `Missing complete chronological endpoint ticks ${labels.map(label => label.name)}`);
  assert.ok(first.top >= points[0].bottom - 1 && last.top >= points.at(-1).bottom - 1, 'Endpoint dates must label the time axis');
  const ticks = [];
  for (const label of labels) {
    const match = label.name.replaceAll(',', '').match(/^\$?\s*(\d+(?:\.\d+)?)\s*([kKmM]?)$/);
    if (!match) continue;
    const factor = { k: 1000, m: 1000000, '': 1 }[match[2].toLowerCase()];
    ticks.push({ value: Number(match[1]) * factor, y: (label.top + label.bottom) / 2, factor });
  }
  ticks.sort((a, b) => a.y - b.y);
  assert.ok(ticks.length >= 3, `Too few readable revenue ticks ${JSON.stringify(ticks)}`);
  for (let i = 1; i < ticks.length; i++) assert.ok(ticks[i - 1].value > ticks[i].value, 'Revenue ticks must decrease down the axis');
  const values = runs.map(run => run.gross_revenue_cents / 100);
  assert.ok(ticks[0].value >= Math.min(...values) && ticks.at(-1).value <= Math.max(...values), 'Revenue axis does not intersect the seeded USD range');
  if (width === 1440) {
    assert.ok(ticks.length >= 5 && ticks.every(tick => tick.factor === 1), 'Desktop must retain five unabridged USD ticks');
    assert.ok(labels.filter(label => runs.some(run => dateMatches(label.name, run))).length >= 4, 'Desktop must retain four date ticks');
  }
}

async function verifyTooltip(page, run, viewport) {
  const tip = page.locator('#chart-tooltip');
  assert.equal(await tip.isVisible(), true, run.run_id);
  const text = await tip.innerText();
  for (const value of [run.run_id, run.run_ts, `${run.row_count} rows`, currency.format(run.gross_revenue_cents / 100)]) {
    assert.ok(text.includes(value), `Expected ${value} in ${text}`);
  }
  const bounds = await tip.boundingBox();
  assert.ok(bounds && bounds.x >= 0 && bounds.y >= 0 && bounds.x + bounds.width <= viewport.width + 0.5 && bounds.y + bounds.height <= viewport.height + 0.5, `Clipped tooltip for ${run.run_id}`);
}

for (const viewport of [{ width: 390, height: 844 }, { width: 1440, height: 900 }]) {
  test(`${viewport.width}x${viewport.height} seeded history fits on first paint and exposes every exact observation`, { timeout: 90000 }, async t => {
    const { page, runs, errors } = await openConsole(t, viewport);
    const chart = page.locator('#timeseries-chart-box');
    const layout = await chart.evaluate(measureChart);
    assert.equal(layout.scrollLeft, 0);
    assert.equal(layout.windowX, 0);
    assert.ok(layout.documentWidth <= viewport.width);
    assert.deepEqual(layout.points.map(point => point.name), runs.map(run => run.run_id));
    for (const [index, point] of layout.points.entries()) {
      assertContained(point);
      if (index) assert.ok(point.left > layout.points[index - 1].right, `Indistinguishable markers at ${point.name}`);
    }
    verifyAxes(layout, runs, viewport.width);
    const points = chart.locator('[data-run-id]');
    const tip = page.locator('#chart-tooltip');
    assert.equal(await tip.isHidden(), true);
    await chart.evaluate(el => el.scrollIntoView({ block: 'center', inline: 'nearest' }));
    for (const [index, run] of runs.entries()) {
      const point = points.nth(index);
      await point.hover();
      assert.equal(await point.evaluate(el => el.matches(':hover')), true);
      await verifyTooltip(page, run, viewport);
      assert.equal(await chart.evaluate(el => el.scrollLeft), 0);
      await page.mouse.move(1, 1);
      assert.equal(await tip.isHidden(), true, `Stale pointer tooltip for ${run.run_id}`);
    }
    await points.first().focus();
    for (const [index, run] of runs.entries()) {
      if (index) await page.keyboard.press('Tab');
      assert.equal(await chart.locator('[data-run-id]:focus').getAttribute('data-run-id'), run.run_id);
      await verifyTooltip(page, run, viewport);
      assert.equal(await chart.evaluate(el => el.scrollLeft), 0);
    }
    await page.keyboard.press('Escape');
    assert.equal(await tip.isHidden(), true);
    assert.equal(await points.last().evaluate(el => el === document.activeElement), true);
    assert.deepEqual(errors, []);
  });
}

for (const count of [0, 1, 16]) {
  test(`finite chart geometry for ${count} equal zero-revenue observations`, () => {
    const runs = Array.from({ length: count }, (_, i) => ({
      run_id: `ZERO-${i}`, run_ts: new Date(Date.UTC(2026, 0, i + 1)).toISOString(),
      row_count: 0, gross_revenue_cents: 0,
    }));
    const html = renderTimeSeriesChart(runs);
    assert.doesNotMatch(html, /NaN|Infinity|undefined|null/i);
    assert.equal((html.match(/\bdata-run-id=/g) ?? []).length, count);
    if (!count) {
      assert.match(html, /no .*runs|no .*history|empty|no .*data/i);
      return;
    }
    const markers = [...html.matchAll(/<[^>]+\bdata-run-id=[^>]+>/g)].map(match => match[0]);
    const values = markers.map(marker => {
      const coordinate = name => {
        const raw = marker.match(new RegExp(`\\b${name}=["']([^"']+)["']`))?.[1];
        assert.ok(raw && Number.isFinite(Number(raw)), marker);
        return Number(raw);
      };
      assert.match(marker, /\bdata-revenue=["']0["']/);
      assert.match(marker, /\btabindex=["']0["']/);
      return [coordinate('cx'), coordinate('cy')];
    });
    assert.equal(new Set(values.map(([x]) => x)).size, count);
    assert.equal(new Set(values.map(([, y]) => y)).size, 1);
  });
}
