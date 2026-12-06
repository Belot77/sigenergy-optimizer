'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { Script } = require('node:vm');

const template = readFileSync(join(__dirname, '../templates/index.html'), 'utf8');
const scripts = [...template.matchAll(/^<script>\r?\n([\s\S]*?)^<\/script>/gm)].map(([, source]) => source);
const state = scripts.find(source => source.startsWith('// ------ State'));
const dashboard = scripts.find(source => source.includes('async function loadDecisionTrace('));
assert.ok(state && dashboard, 'Expected dashboard state and trace scripts');
const startup = dashboard.lastIndexOf('\ninitTheme();');
assert.notEqual(startup, -1, 'Expected dashboard startup block');
const script = new Script(state + dashboard.slice(0, startup), { filename: 'templates/index.html' });

const PREVIEW = './api/decision_trace/preview';
const RECENT_500 = './api/decision_trace?limit=500&as_array=true';
const LOGS_500 = './api/logs?n=500';

function summaryRow(index, overrides = {}) {
  return {
    ts: '2026-11-26T05:40:09+00:00',
    ems_mode: 'Maximum Self Consumption',
    outcome_reason: 'decision ' + index + ' summary',
    export_limit_kw: 0,
    ess_charge_limit_kw: 12.5,
    application_status: 'applied',
    solar_provider_state: 'VALID',
    solar_provider_reason: 'provider_success_verified',
    solar_provider_verified_polled: '2026-11-26T05:40:06+00:00',
    solar_provider_deadline: '2026-11-26T08:40:06+00:00',
    ...overrides,
  };
}

function preview(rows) {
  return { ok: true, json: async () => ({ rows }) };
}

function traceResponse(blob, readBody = async () => blob) {
  return {
    ok: true,
    headers: new Headers({ 'Content-Type': blob.type }),
    blob: readBody,
    text: async () => assert.fail('Recent downloads should preserve raw bytes'),
    json: async () => assert.fail('Recent downloads should preserve raw bytes'),
  };
}

function deferred() {
  let resolve;
  const pending = new Promise(resolvePromise => { resolve = resolvePromise; });
  return { pending, resolve };
}

function openDashboard(handleRequest, { clickDownload = () => {} } = {}) {
  const elements = new Map(Object.entries({
    logContent: { innerHTML: 'Original view' },
    logMeta: { textContent: '' },
    logLineLimit: { value: '500' },
    logLevelFilter: { value: 'info' },
    uiApiKey: { value: '', addEventListener() {} },
  }));
  const requests = [];
  const downloads = [];
  const timers = new Map();
  const links = new Set();
  const objects = new Map();
  const revoked = [];
  let nextTimer = 0;
  let nextUrl = 0;

  function getElementById(id) {
    if (!elements.has(id)) {
      elements.set(id, { textContent: '', innerHTML: '', hidden: false, classList: { add() {}, remove() {} } });
    }
    return elements.get(id);
  }

  const context = {
    document: {
      getElementById,
      querySelectorAll: () => [],
      createElement(tag) {
        assert.equal(tag, 'a');
        return {
          style: {},
          click() {
            assert.ok(links.has(this), 'The download link should be attached');
            assert.ok(objects.has(this.href), 'The Blob URL should still be available');
            clickDownload();
            downloads.push({ href: this.href, filename: this.download });
          },
          remove() { links.delete(this); },
        };
      },
      body: {
        appendChild(element) { links.add(element); return element; },
        removeChild(element) { links.delete(element); return element; },
      },
      execCommand() { assert.fail('Recent downloads should leave the clipboard alone'); },
    },
    window: { location: { href: 'http://test.invalid/', protocol: 'http:' } },
    fetch: async (url, options) => {
      requests.push({ url, options });
      return handleRequest(url, options);
    },
    navigator: { clipboard: { writeText() { assert.fail('Recent downloads should leave the clipboard alone'); } } },
    sessionStorage: { getItem: () => 'test-api-key' },
    AbortController,
    Blob,
    URL: class extends URL {
      static createObjectURL(blob) {
        const url = `blob:http://test.invalid/trace-${++nextUrl}`;
        objects.set(url, blob);
        return url;
      }
      static revokeObjectURL(url) {
        assert.ok(objects.delete(url), 'Each object URL should be revoked once');
        revoked.push(url);
      }
    },
    setTimeout(callback, delay) {
      const id = ++nextTimer;
      timers.set(id, { callback, delay });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
  };
  context.window.fetch = context.fetch;
  script.runInNewContext(context);

  return {
    context, elements, requests, downloads, timers, links, objects, revoked,
    expireNextRequest(expectedDelay) {
      assert.equal(timers.size, 1);
      const [id, { callback, delay }] = timers.entries().next().value;
      assert.equal(delay, expectedDelay);
      timers.delete(id);
      callback();
    },
    text() {
      return [...elements.values()].map(element => [element.textContent, element.innerHTML].join(' ')).join(' ');
    },
  };
}

test('Decision Trace opens a bounded summary and shows the latest Solcast status', async () => {
  const rows = Array.from({ length: 20 }, (_, index) => summaryRow(index));
  rows[0] = summaryRow(0, { outcome_reason: '<img src=x onerror=example()>' });
  const ui = openDashboard((url) => {
    assert.equal(url, PREVIEW);
    return preview(rows);
  });

  await ui.context.loadDecisionTrace();

  assert.deepEqual(ui.requests.map(({ url }) => url), [PREVIEW]);
  assert.equal(ui.requests[0].options.headers['x-api-key'], 'test-api-key');
  assert.match(ui.text(), /Solcast Verified/);
  assert.match(ui.text(), /poll/i);
  assert.match(ui.text(), /expir|deadline/i);
  assert.match(ui.text(), /decision 19 summary/);
  const content = ui.elements.get('logContent').innerHTML;
  assert.doesNotMatch(content, /<img src=x onerror=example\(\)>/);
  assert.match(content, /&lt;img src=x onerror=example\(\)&gt;/);
  assert.ok(content.length < 20_000, '500-row selection must not expand preview markup');
  assert.equal(ui.timers.size, 0);
});

test('Recent download saves the original 500-row Blob without rendering it', async () => {
  const payload = 'large raw diagnostic '.repeat(500);
  const trace = JSON.stringify(Array.from({ length: 500 }, (_, index) => ({
    index,
    values: { all_evidence: payload },
    application: { error: index === 499 ? 'last record retained' : null },
  })));
  const blob = new Blob([trace], { type: 'application/json' });
  const pending = deferred();
  const ui = openDashboard((url) => {
    assert.equal(url, RECENT_500);
    return pending.pending;
  });
  const button = { disabled: false };
  ui.elements.get('logLineLimit').value = '';

  assert.equal(ui.requests.length, 0);
  const downloading = ui.context.downloadRecentTrace(button);
  assert.equal(button.disabled, true);
  assert.match(ui.text(), /prepar|loading|download/i);
  pending.resolve(traceResponse(blob));
  await downloading;

  assert.deepEqual(ui.requests.map(({ url }) => url), [RECENT_500]);
  assert.equal(ui.requests[0].options.headers['x-api-key'], 'test-api-key');
  assert.equal(ui.requests[0].options.cache, 'no-store');
  assert.equal(ui.downloads.length, 1);
  const [{ href, filename }] = ui.downloads;
  assert.match(filename, /^sigenergy_decision_trace_recent_\d{8}T\d{6}Z\.json$/);
  assert.equal(ui.objects.get(href), blob);
  assert.equal(ui.links.size, 0);
  assert.equal(ui.revoked.length, 0);
  assert.equal(ui.elements.get('logContent').innerHTML, 'Original view');
  assert.equal(button.disabled, false);
  ui.expireNextRequest(1000);
  assert.deepEqual(ui.revoked, [href]);
  assert.equal(ui.objects.size, 0);
});

test('Recent download captures the selected maximum when clicked', async () => {
  const body = deferred();
  const ui = openDashboard((url) => {
    assert.equal(url, './api/decision_trace?limit=2000&as_array=true');
    return body.pending;
  });
  const button = { disabled: false };
  const select = ui.elements.get('logLineLimit');
  select.value = '2000';
  const downloading = ui.context.downloadRecentTrace(button);
  select.value = '200';
  body.resolve(traceResponse(new Blob(['[{}]'], { type: 'application/json' })));
  await downloading;

  assert.equal(ui.requests.length, 1);
  assert.equal(ui.downloads.length, 1);
  assert.equal(button.disabled, false);
  ui.expireNextRequest(1000);
});

test('An empty recent trace reports that no decisions have been recorded', async () => {
  const ui = openDashboard(() => traceResponse(new Blob(['[]'], { type: 'application/json' })));
  const button = { disabled: false };

  await ui.context.downloadRecentTrace(button);

  assert.match(ui.text(), /No decisions recorded yet/);
  assert.equal(ui.downloads.length, 0);
  assert.equal(ui.objects.size, 0);
  assert.equal(ui.timers.size, 0);
  assert.equal(button.disabled, false);
});

test('A superseded preview cannot replace ordinary logs', async () => {
  const pending = deferred();
  const ui = openDashboard((url) => {
    if (url === PREVIEW) return pending.pending;
    assert.equal(url, LOGS_500);
    return { ok: true, text: async () => 'INFO ordinary optimizer log' };
  });

  const loadingPreview = ui.context.loadDecisionTrace();
  await ui.context.loadLogs();
  pending.resolve(preview([summaryRow(0, { outcome_reason: 'stale preview arrived late' })]));
  await loadingPreview;

  assert.deepEqual(ui.requests.map(({ url }) => url), [PREVIEW, LOGS_500]);
  assert.match(ui.elements.get('logContent').innerHTML, /ordinary optimizer log/);
  assert.doesNotMatch(ui.elements.get('logContent').innerHTML, /stale preview arrived late/);
  assert.equal(ui.timers.size, 0);
});

test('A stalled preview times out and can be reopened', async () => {
  let first = true;
  const ui = openDashboard((url, { signal }) => {
    assert.equal(url, PREVIEW);
    if (!first) return preview([summaryRow(0)]);
    first = false;
    return new Promise((resolve, reject) => {
      assert.ok(signal, 'Preview should send an abort signal');
      signal.addEventListener('abort', () => reject(signal.reason), { once: true });
    });
  });

  const stalled = ui.context.loadDecisionTrace();
  ui.expireNextRequest(10000);
  await stalled;
  assert.match(ui.text(), /timed out|timeout/i);
  assert.equal(ui.timers.size, 0);

  await ui.context.loadDecisionTrace();
  assert.match(ui.elements.get('logContent').innerHTML, /decision 0 summary/);
  assert.equal(ui.timers.size, 0);
});


test('A stalled recent download body times out and allows a retry', async () => {
  const blob = new Blob(['[{"values":"complete"}]'], { type: 'application/json' });
  const bodyStarted = deferred();
  let first = true;
  const ui = openDashboard((url, { signal }) => {
    assert.equal(url, RECENT_500);
    if (!first) return traceResponse(blob);
    first = false;
    return traceResponse(blob, () => new Promise((resolve, reject) => {
      signal.addEventListener('abort', () => reject(signal.reason), { once: true });
      bodyStarted.resolve();
    }));
  });
  const button = { disabled: false };

  const downloading = ui.context.downloadRecentTrace(button);
  await bodyStarted.pending;
  assert.equal(button.disabled, true);
  ui.expireNextRequest(30000);
  await downloading;

  assert.match(ui.text(), /timed out|timeout/i);
  assert.equal(button.disabled, false);
  assert.equal(ui.downloads.length, 0);
  assert.equal(ui.objects.size, 0);
  assert.equal(ui.elements.get('logContent').innerHTML, 'Original view');

  await ui.context.downloadRecentTrace(button);

  assert.deepEqual(ui.requests.map(({ url }) => url), [RECENT_500, RECENT_500]);
  assert.equal(ui.downloads.length, 1);
  assert.equal(ui.objects.get(ui.downloads[0].href), blob);
  assert.equal(button.disabled, false);
  ui.expireNextRequest(1000);
});

test('Recent download reports auth errors and refuses a non-JSON ingress response', async () => {
  const denied = {
    ok: false,
    status: 401,
    statusText: 'Unauthorized',
    json: async () => ({ detail: 'Invalid API key' }),
  };
  const html = new Blob(['<html>Sign in</html>'], { type: 'text/html' });
  let nonJsonRead = false;
  let first = true;
  const ui = openDashboard((url) => {
    assert.equal(url, RECENT_500);
    if (first) {
      first = false;
      return denied;
    }
    return traceResponse(html, async () => {
      nonJsonRead = true;
      return html;
    });
  });
  const button = { disabled: false };

  await ui.context.downloadRecentTrace(button);
  assert.match(ui.text(), /Invalid API key/);
  assert.equal(button.disabled, false);

  await ui.context.downloadRecentTrace(button);
  assert.match(ui.text(), /JSON/);
  assert.equal(nonJsonRead, false);
  assert.equal(ui.downloads.length, 0);
  assert.equal(ui.objects.size, 0);
  assert.equal(ui.timers.size, 0);
  assert.equal(button.disabled, false);
});

test('A failed download click still removes the link and schedules cleanup', async () => {
  const blob = new Blob(['[{}]'], { type: 'application/json' });
  const ui = openDashboard(() => traceResponse(blob), {
    clickDownload() { throw new Error('Download blocked'); },
  });
  const button = { disabled: false };

  await ui.context.downloadRecentTrace(button);

  assert.match(ui.text(), /Download blocked/);
  assert.equal(ui.downloads.length, 0);
  assert.equal(ui.links.size, 0);
  assert.equal(ui.objects.size, 1);
  assert.equal(button.disabled, false);
  ui.expireNextRequest(1000);
  assert.equal(ui.objects.size, 0);
  assert.equal(ui.revoked.length, 1);
});

test('Recent download completion preserves newer ordinary log status', async () => {
  const pending = deferred();
  const ui = openDashboard((url) => {
    if (url === RECENT_500) return pending.pending;
    assert.equal(url, LOGS_500);
    return { ok: true, text: async () => 'INFO ordinary optimizer log' };
  });
  const button = { disabled: false };

  const downloading = ui.context.downloadRecentTrace(button);
  await ui.context.loadLogs();
  const ordinaryStatus = ui.elements.get('logMeta').textContent;
  pending.resolve(traceResponse(new Blob(['[{}]'], { type: 'application/json' })));
  await downloading;

  assert.equal(ui.elements.get('logMeta').textContent, ordinaryStatus);
  assert.match(ui.elements.get('logContent').innerHTML, /ordinary optimizer log/);
  assert.equal(ui.downloads.length, 1);
  assert.equal(button.disabled, false);
  ui.expireNextRequest(1000);
});
