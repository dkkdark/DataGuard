import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

const read = path => readFileSync(new URL('../' + path, import.meta.url), 'utf8');
const htmlSource = () => read('dataguard/static/index.html');
const cssSource = () => read('dataguard/static/styles.css');
const markup = () => htmlSource().replace(/<!--[\s\S]*?-->/g, '').replace(/<(script|style|template)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, '');
const styles = () => cssSource().replace(/\/\*[\s\S]*?\*\//g, '');

const groups = {
  navigation: 'brand-shield sidebar-nav mobile-menu-toggle nav-overview nav-incidents nav-quality nav-benchmark nav-comparison',
  operations: 'fault-select btn-break-pipeline btn-run-monitor btn-reset-pipeline clock-offset-select toggle-ollama status-banner',
  overview: 'view-overview kpi-strip timeseries-chart-box chart-tooltip lineage-graph-box lineage-inspector recent-orders-table audit-feed',
  incidents: 'view-incidents incidents-list incident-walkthrough template-select sql-preview btn-dry-run dry-run-diff btn-approve-apply',
  quality: 'view-quality checks-table quarantined-table csv-input csv-file-input btn-upload-csv csv-validation-output',
  benchmark: 'view-benchmark benchmark-summary benchmark-table ml-limits-panel',
  comparison: 'view-comparison comparison-matrix comparison-gates-gaps'
};

function attr(tag, name) {
  const match = tag.match(new RegExp('\\s' + name + '\\s*=\\s*(?:"([^"]*)"|\'([^\']*)\'|([^\\s>]+))', 'i'));
  return match && (match[1] ?? match[2] ?? match[3]);
}

function elements() {
  return [...markup().matchAll(/<[a-z][\w:-]*(?:[^>"']|"[^"]*"|'[^']*')*>/gi)].map(match => match[0]);
}

function byId(id) {
  const matches = elements().filter(tag => attr(tag, 'id') === id);
  assert.equal(matches.length, 1, `Expected exactly one #${id}`);
  return matches[0];
}

function blockAt(source, opening) {
  let depth = 1;
  for (let i = opening + 1; i < source.length; i++) {
    if (source[i] === '{') depth++;
    if (source[i] === '}' && --depth === 0) return source.slice(opening + 1, i);
  }
  assert.fail('Unclosed CSS block');
}

test('package exposes the declared native test runners and browser dependency', () => {
  const pkg = JSON.parse(read('package.json'));
  assert.equal(pkg.type, 'module');
  assert.equal(pkg.scripts?.test, 'node --test tests/*.test.mjs');
  assert.equal(pkg.scripts?.e2e, 'node --test e2e/browser_e2e.test.mjs');
  const version = pkg.devDependencies?.['playwright-core'];
  assert.equal(typeof version, 'string');
  assert.ok(version.trim(), 'Missing playwright-core version');
  assert.doesNotMatch(version, /^(?:file:|git\+|https?:)/i);
  for (const hook of ['preinstall', 'install', 'postinstall']) {
    assert.ok(!Object.hasOwn(pkg.scripts, hook), `Unexpected ${hook} hook`);
  }
  const dependencies = { ...pkg.dependencies, ...pkg.devDependencies };
  for (const name of Object.keys(dependencies)) {
    assert.doesNotMatch(name, /^(?:react|react-dom|vue|svelte|@angular\/core|next|vite|webpack|tailwindcss|bootstrap|playwright|@playwright\/test)$/i, `Unexpected framework ${name}`);
  }
});

for (const [group, names] of Object.entries(groups)) {
  test(`frozen ${group} DOM IDs exist exactly once in live markup`, () => {
    for (const id of names.split(' ')) byId(id);
  });
}

test('semantic landmarks and accessible status feedback are present', () => {
  const html = markup();
  for (const tag of ['nav', 'header', 'main', 'section']) {
    assert.match(html, new RegExp('<' + tag + '\\b', 'i'), `Missing ${tag} landmark`);
  }
  assert.equal(attr(byId('status-banner'), 'role'), 'status');
  assert.match(attr(elements().find(tag => /^<html\b/i.test(tag)) || '', 'lang') || '', /^en(?:-|$)/i);
  assert.ok(elements().some(tag => /^<meta\b/i.test(tag) && attr(tag, 'name') === 'viewport' && /width\s*=\s*device-width/i.test(attr(tag, 'content') || '')), 'Missing mobile viewport declaration');
  assert.ok(elements().some(tag => /^<link\b/i.test(tag) && /\bstylesheet\b/i.test(attr(tag, 'rel') || '') && /(?:^|\/)styles\.css(?:[?#].*)?$/.test(attr(tag, 'href') || '')), 'Shell must load styles.css');
});

test('brand shield is a geometric SVG with multiple facets', () => {
  const shield = byId('brand-shield');
  assert.match(shield, /^<svg\b/i);
  const html = markup();
  const start = html.indexOf(shield) + shield.length;
  const end = html.slice(start).search(/<\/svg\s*>/i);
  assert.ok(end >= 0, 'Missing closing shield SVG tag');
  const geometry = html.slice(start, start + end);
  const facets = geometry.match(/<(?:path|polygon|polyline|rect|use)\b/gi) || [];
  assert.ok(facets.length >= 2, 'Expected multiple geometric shield facets');
});

test('operational and recovery controls expose native interactive elements', () => {
  for (const id of ['fault-select', 'clock-offset-select', 'template-select']) {
    assert.match(byId(id), /^<select\b/i, `#${id} must be a selector`);
  }
  for (const id of ['btn-break-pipeline', 'btn-run-monitor', 'btn-reset-pipeline', 'btn-dry-run', 'btn-approve-apply', 'btn-upload-csv', 'mobile-menu-toggle']) {
    assert.match(byId(id), /^<button\b/i, `#${id} must be keyboard operable`);
  }
  assert.match(byId('csv-file-input'), /^<input\b/i);
  assert.equal(attr(byId('csv-file-input'), 'type')?.toLowerCase(), 'file');
  assert.match(byId('csv-input'), /^<textarea\b/i);
  assert.match(markup().replace(/<[^>]+>/g, ' '), /break\s+pipeline/i);
});

for (const [file, source] of [['index.html', htmlSource], ['styles.css', cssSource]]) {
  test(`${file} excludes emoji, remote assets and placeholder copy`, () => {
    const text = source();
    assert.doesNotMatch(text, /\p{Extended_Pictographic}/u);
    assert.doesNotMatch(text, /\blorem\b|\bipsum\b|\bdolor sit amet\b/i);
    assert.doesNotMatch(text, /(?:cdn\.|cdnjs\.|unpkg\.com|jsdelivr\.net|fonts\.(?:googleapis|gstatic)\.com|esm\.sh)/i);
    assert.doesNotMatch(text, /(?:\b(?:src|srcset|poster)\s*=\s*["']?\s*|url\(\s*["']?\s*|@import\s+["']\s*)(?:https?:)?\/\//i);
    if (file === 'index.html') {
      for (const tag of elements().filter(tag => /^<link\b/i.test(tag))) {
        assert.doesNotMatch(attr(tag, 'href') || '', /^(?:https?:)?\/\//i);
      }
      assert.doesNotMatch(markup(), /\b(?:class|id)\s*=\s*["'][^"']*\bhero\b/i);
    }
  });
}

test('CSS custom properties expose the required console palette', () => {
  const css = styles();
  for (const color of ['0F172A', 'F8FAFC', '0D9488', 'D97706', 'DC2626']) {
    assert.match(css, new RegExp('--[\\w-]+\\s*:\\s*#' + color + '(?=\\s*[;}])', 'i'), `Missing #${color} token`);
  }
  assert.match(css, /#(?:fff|ffffff)\b|\bwhite\b/i);
  assert.match(css, /font-variant-numeric\s*:[^;}]*\btabular-nums\b/i);
  assert.match(css, /font-family\s*:[^;}]*monospace/i);
});

test('keyboard focus has a visible outline and the action bar stays accessible', () => {
  const css = styles();
  const focus = [...css.matchAll(/[^{}]*:focus-visible[^{}]*\{([^{}]*)\}/gi)];
  assert.ok(focus.some(match => /\boutline(?:-width)?\s*:\s*(?!none\b|0(?:px)?\s*[;}])[^;}]+/i.test(match[1].trim() + ';') && !/outline\s*:\s*(?:none|0(?:px)?)\s*(?:;|$)/i.test(match[1])), 'Expected a visible focus outline');
  assert.match(css, /position\s*:\s*sticky\b/i);
  assert.match(css, /\btop\s*:\s*0(?:px|rem|em)?\s*[;}]/i);
});

test('tables, SQL diffs and long content have dedicated presentation rules', () => {
  const css = styles();
  assert.match(css, /(?:\btable\b|\.table[\w-]*)[^{}]*\{[^{}]*(?:border-collapse|border-spacing|table-layout|width)\s*:/i);
  assert.match(css, /(?:\bth\b|\btd\b)[^{}]*\{[^{}]*padding(?:-\w+)?\s*:/i);
  assert.match(css, /\.[\w-]*(?:diff|added|addition|insert|plus)[\w-]*[^{}]*\{[^{}]+\}/i);
  assert.match(css, /\.[\w-]*(?:removed|deleted|deletion|minus|remove|delete|before|del\b)[\w-]*[^{}]*\{[^{}]+\}/i);
  assert.match(css, /overflow-x\s*:\s*auto\b/i);
});

test('900px breakpoint changes layout and permits a 390px viewport', () => {
  const css = styles();
  const media = [...css.matchAll(/@media\s*(?:only\s+)?(?:screen\s+and\s*)?\(\s*max-width\s*:\s*900px\s*\)\s*\{/gi)];
  assert.ok(media.length, 'Missing max-width: 900px breakpoint');
  const mobile = media.map(match => blockAt(css, match.index + match[0].length - 1)).join('\n');
  assert.match(mobile, /(?:grid-template-columns|flex-direction|flex-wrap|display|position|transform|margin-inline-start|margin-left)\s*:/i);
  assert.match(mobile, /(?:sidebar|mobile-menu|drawer|\bnav\b|menu-toggle)/i);
  for (const rule of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const selectors = rule[1].split(',').map(selector => selector.trim());
    if (!selectors.some(selector => /^(?:html|body|:root)(?:[.#:][\w-]+)*$/i.test(selector))) continue;
    for (const declaration of rule[2].matchAll(/\bmin-(?:width|inline-size)\s*:\s*(\d*\.?\d+)\s*(px|rem|em|pt|cm|in)\b/gi)) {
      assert.equal(Number(declaration[1]), 0, `Fixed minimum viewport width in ${rule[1].trim()}`);
    }
    assert.doesNotMatch(rule[2], /(?:^|;)\s*(?:width|inline-size)\s*:\s*(?:[4-9]\d{2}|\d{4,})px\b/i, 'Fixed desktop viewport width');
  }
});
