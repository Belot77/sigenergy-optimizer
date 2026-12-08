'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const { Script } = require('node:vm');

const template = readFileSync(join(__dirname, '../templates/index.html'), 'utf8');
const scriptMatch = template.match(/<script>\r?\n(\/\/ ------ State[^\n]*\n[\s\S]*?)<\/script>/);
assert.ok(scriptMatch, 'Expected the dashboard state script in templates/index.html');
const script = new Script(scriptMatch[1], { filename: 'templates/index.html' });

function openDashboard(timerOverrides = {}) {
  const noop = () => {};
  const classList = { add: noop, remove: noop, toggle: noop, contains: () => false };
  const style = { setProperty: noop, removeProperty: noop };
  const ids = /^(?:power-|powerStatusAge$|reasonBar$|lbl-gBattFlow$|nowFlow$|modeSelect$|emsMode$|expLim$|impLim$|pvMax$|essChgLim$|essDchLim$|haCtrl$|wsDot$|solarPolicySummary$|solarFailReason$|morningPvCutoff(?:Summary|Policies|Dump|Slow)$)/;
  const elements = new Map([...template.matchAll(/\bid="([^"]+)"/g)]
    .map(([, id]) => id)
    .filter(id => ids.test(id))
    .map(id => [id, { classList, style }]));
  elements.get('modeSelect').options = [{ text: 'Automated' }, { text: 'Manual' }];
  let response;
  let socket;
  const context = {
    ...timerOverrides,
    document: { getElementById: id => elements.get(id), documentElement: { classList } },
    window: { location: { href: 'http://test.invalid/', protocol: 'http:' } },
    URL,
    WebSocket: class {
      constructor(url) {
        assert.equal(url, 'ws://test.invalid/api/ws');
        socket = this;
      }
    },
    addonApiUrl: path => `./${path}`,
    buildAuthHeaders: () => ({}),
    fetch: async url => {
      assert.equal(url, './api/status');
      return { ok: true, json: async () => response };
    },
    console: { warn: (...args) => assert.fail(args.join(' ')) },
  };
  script.runInNewContext(context);
  return {
    elements,
    async poll(status) {
      response = status;
      await context.poll();
    },
    receive(status) {
      if (!socket) context.connectLiveWs();
      socket.onmessage({ data: JSON.stringify(status) });
    },
  };
}

function reportedRow(target_kw, target_source, ha_limit_kw, measured_power_kw) {
  return {
    target_kw, target_source, ha_limit_kw, ha_limit_status: 'reported',
    measured_power_kw, measured_power_status: 'reported',
  };
}

function rowText(dashboard, key) {
  return ['target', 'limit', 'measured'].map(field =>
    dashboard.elements.get(`power-${key}-${field}`).textContent);
}

test('REST renders separate targets, reported HA limits, and measured power including zero', async () => {
  const dashboard = openDashboard();
  await dashboard.poll({
    outcome_reason: 'Solar surplus',
    export_limit: 9,
    import_limit: 10,
    ess_charge_limit: 11,
    power_status: {
      snapshot_age_seconds: 0,
      grid_export: reportedRow(0, 'optimizer', 1.25, 0.5),
      grid_import: reportedRow(8, 'preset', 7, 0),
      ess_charge: reportedRow(4.5, 'optimizer', 0, -2.5),
    },
  });
  assert.equal(dashboard.elements.get('powerStatusAge').textContent, 'Snapshot age at refresh: 0 s');
  assert.deepEqual(rowText(dashboard, 'grid_export'), ['0.00 kW (Last optimizer)', '1.25 kW', '0.50 kW']);
  assert.deepEqual(rowText(dashboard, 'grid_import'), ['8.00 kW (Preset)', '7.00 kW', '0.00 kW']);
  assert.deepEqual(rowText(dashboard, 'ess_charge'), ['4.50 kW (Last optimizer)', '0.00 kW', '-2.50 kW (discharging)']);
  assert.equal(dashboard.elements.get('reasonBar').textContent, 'Control summary: Solar surplus');
  assert.match(dashboard.elements.get('lbl-gBattFlow').textContent, /^Battery power \(sensor or estimate\)/);
  assert.match(dashboard.elements.get('nowFlow').innerHTML, /Sensor snapshot/);
  assert.equal(dashboard.elements.get('expLim').value, '9.00');
  assert.equal(dashboard.elements.get('impLim').value, '10.00');
  assert.equal(dashboard.elements.get('essChgLim').value, '11.00');
});

test('WebSocket replaces previous evidence, and a later REST response clears missing evidence', async () => {
  const dashboard = openDashboard();
  const reported = reportedRow(3, 'preset', 4, 1);
  await dashboard.poll({
    power_status: { snapshot_age_seconds: 5, grid_export: reported, grid_import: reported, ess_charge: reported },
  });
  dashboard.receive({
    power_status: {
      snapshot_age_seconds: null,
      grid_export: {
        target_kw: null, target_source: null, ha_limit_kw: null, ha_limit_status: 'stale',
        measured_power_kw: null, measured_power_status: 'unverified',
      },
      grid_import: {
        target_kw: null, target_source: null, ha_limit_kw: null, ha_limit_status: 'unavailable',
        measured_power_kw: null, measured_power_status: 'unavailable',
      },
      ess_charge: reportedRow(0, 'optimizer', 2, 1.5),
    },
  });
  assert.equal(dashboard.elements.get('powerStatusAge').textContent, 'Snapshot age at refresh: Unknown');
  assert.deepEqual(rowText(dashboard, 'grid_export'), ['Unknown', 'Stale', 'Unverified']);
  assert.deepEqual(rowText(dashboard, 'grid_import'), ['Unknown', 'Unavailable', 'Unavailable']);
  assert.deepEqual(rowText(dashboard, 'ess_charge'), ['0.00 kW (Last optimizer)', '2.00 kW', '+1.50 kW (charging)']);

  await dashboard.poll({ export_limit: 8, battery_power_kw: 6 });
  for (const key of ['grid_export', 'grid_import', 'ess_charge']) {
    assert.deepEqual(rowText(dashboard, key), ['Unknown', 'Unavailable', 'Unavailable']);
  }
});

test('REST and WebSocket explain Solar Bypass budget states while preserving technical reasons', async () => {
  const dashboard = openDashboard();
  const deficit = 'energy_budget_not_positive';
  const reentry = 'aggregate_budget_reentry_qualifying';
  const deficitMessage = 'Solar Bypass paused. The remaining forecast is needed for the house and battery.';
  const reentryMessage = 'Solar Bypass is waiting for the recovered forecast budget to hold.';
  const status = fail_reason => ({
    sigenergy_mode: 'Automated',
    solar_surplus_diagnostics: { policy_active: false, fail_reason },
  });
  const summary = dashboard.elements.get('solarPolicySummary');
  const detail = dashboard.elements.get('solarFailReason');

  await dashboard.poll(status(deficit));
  assert.equal(summary.textContent, deficitMessage);
  assert.equal(detail.textContent, deficit);

  dashboard.receive(status(reentry));
  assert.equal(summary.textContent, reentryMessage);
  assert.equal(detail.textContent, reentry);

  dashboard.receive(status(deficit));
  assert.equal(summary.textContent, deficitMessage);
  assert.equal(detail.textContent, deficit);

  await dashboard.poll(status(reentry));
  assert.equal(summary.textContent, reentryMessage);
  assert.equal(detail.textContent, reentry);
});

test('Active and operator-owned Solar status take precedence over budget wording', async () => {
  const dashboard = openDashboard();
  const reason = 'energy_budget_not_positive';
  const summary = dashboard.elements.get('solarPolicySummary');
  const detail = dashboard.elements.get('solarFailReason');

  await dashboard.poll({
    sigenergy_mode: 'Automated',
    solar_surplus_diagnostics: { policy_active: true, fail_reason: reason },
  });
  assert.match(summary.textContent, /^Solar Surplus policy active/);
  assert.equal(detail.textContent, reason);

  dashboard.receive({
    sigenergy_mode: 'Manual',
    solar_surplus_diagnostics: { policy_active: false, fail_reason: reason },
  });
  assert.match(summary.textContent, /^Operator mode owns control \(Manual\)/);
  assert.equal(detail.textContent, 'Operator mode owns control');
});

test('Morning cutoff shows the stored result for each target date over REST and WebSocket', async () => {
  const dashboard = openDashboard();
  const summary = dashboard.elements.get('morningPvCutoffSummary');
  const policies = dashboard.elements.get('morningPvCutoffPolicies');
  const dump = dashboard.elements.get('morningPvCutoffDump');
  const slow = dashboard.elements.get('morningPvCutoffSlow');
  await dashboard.poll({
    outcome_reason: 'Import blocked, demand window',
    morning_pv_cutoff: {
      status: 'ready',
      minimum_kwh: 100,
      dump: { target_day: '2026-12-09', forecast_kwh: 89.0113, verdict: 'new_starts_blocked' },
      slow: { target_day: '2026-12-08', forecast_kwh: 100, verdict: 'minimum_met' },
    },
  });
  assert.equal(policies.hidden, false);
  assert.equal(summary.textContent, '100 kWh minimum');
  assert.equal(dump.textContent, '2026-12-09 · 89.01 kWh forecast · New starts blocked');
  assert.equal(slow.textContent, '2026-12-08 · 100 kWh forecast · Minimum met');
  assert.equal(dashboard.elements.get('reasonBar').textContent, 'Control summary: Import blocked, demand window');

  dashboard.receive({
    morning_pv_cutoff: {
      status: 'ready',
      minimum_kwh: 100,
      dump: { target_day: null, forecast_kwh: null, verdict: 'waiting_for_day' },
      slow: { target_day: '2026-12-08', forecast_kwh: 99.999, verdict: 'continuing' },
    },
  });
  assert.equal(dump.textContent, 'Target day unavailable');
  assert.equal(slow.textContent, '2026-12-08 · 99.999 kWh forecast · New starts blocked · Existing run allowed to continue');

  dashboard.receive({
    morning_pv_cutoff: {
      status: 'ready',
      minimum_kwh: 100,
      dump: { target_day: '2026-12-09', forecast_kwh: 99.999, verdict: 'new_starts_blocked' },
      slow: { target_day: '2026-12-08', forecast_kwh: null, verdict: 'forecast_unavailable' },
    },
  });
  assert.equal(dump.textContent, '2026-12-09 · 99.999 kWh forecast · New starts blocked');
  assert.equal(slow.textContent, '2026-12-08 · Trusted forecast unavailable');
});

test('Morning cutoff hides retained forecasts when its status becomes unavailable, stale, manual, or off', async () => {
  const dashboard = openDashboard();
  const summary = dashboard.elements.get('morningPvCutoffSummary');
  const policies = dashboard.elements.get('morningPvCutoffPolicies');
  const dump = dashboard.elements.get('morningPvCutoffDump');
  const slow = dashboard.elements.get('morningPvCutoffSlow');
  const ready = {
    status: 'ready',
    minimum_kwh: 100,
    dump: { target_day: '2026-12-09', forecast_kwh: 89, verdict: 'new_starts_blocked' },
    slow: { target_day: '2026-12-08', forecast_kwh: 103, verdict: 'minimum_met' },
  };
  await dashboard.poll({});
  assert.equal(policies.hidden, true);
  assert.equal(summary.textContent, 'Waiting for an optimizer decision.');

  for (const [status, minimum_kwh, expected] of [
    ['stale', null, 'Waiting for a fresh optimizer decision.'],
    ['manual', null, 'Paused while operator mode is in control.'],
    ['off', 0, 'Cutoff off.'],
    ['waiting', null, 'Waiting for an optimizer decision.'],
  ]) {
    dashboard.receive({ morning_pv_cutoff: ready });
    assert.equal(policies.hidden, false);
    assert.equal(summary.textContent, '100 kWh minimum');

    dashboard.receive({ morning_pv_cutoff: { status, minimum_kwh, dump: null, slow: null } });
    assert.equal(policies.hidden, true);
    assert.equal(summary.textContent, expected);
    assert.equal(dump.textContent, '');
    assert.equal(slow.textContent, '');
  }

  dashboard.receive({ morning_pv_cutoff: ready });
  assert.equal(policies.hidden, false);
  await dashboard.poll({});
  assert.equal(policies.hidden, true);
  assert.equal(summary.textContent, 'Waiting for an optimizer decision.');
});

test('Morning cutoff expires without another packet and ignores an obsolete expiry callback', async () => {
  const timers = new Map();
  let nextHandle = 0;
  let now = Date.now();
  const dashboard = openDashboard({
    Date: class extends Date {
      static now() { return now; }
    },
    setTimeout(callback, delay) {
      const handle = ++nextHandle;
      timers.set(handle, { callback, due: now + delay });
      return handle;
    },
    clearTimeout(handle) {
      timers.delete(handle);
    },
  });
  const summary = dashboard.elements.get('morningPvCutoffSummary');
  const policies = dashboard.elements.get('morningPvCutoffPolicies');
  const dump = dashboard.elements.get('morningPvCutoffDump');
  const slow = dashboard.elements.get('morningPvCutoffSlow');
  const cutoff = {
    status: 'ready',
    minimum_kwh: 100,
    expires_in_ms: 2000,
    dump: { target_day: '2026-12-09', forecast_kwh: 89, verdict: 'new_starts_blocked' },
    slow: { target_day: '2026-12-08', forecast_kwh: 103, verdict: 'minimum_met' },
  };

  await dashboard.poll({ morning_pv_cutoff: cutoff });
  assert.equal(policies.hidden, false);
  assert.equal(timers.size, 1);
  const [[initialHandle, initial]] = timers;
  assert.equal(initial.due, now + 2000);
  dashboard.receive({ outcome_reason: 'Import blocked, demand window' });
  assert.equal(timers.get(initialHandle), initial);
  timers.delete(initialHandle);
  now = initial.due;
  initial.callback();
  assert.equal(summary.textContent, 'Waiting for a fresh optimizer decision.');
  assert.equal(policies.hidden, true);
  assert.equal(dump.textContent, '');
  assert.equal(slow.textContent, '');

  await dashboard.poll({ morning_pv_cutoff: cutoff });
  assert.equal(timers.size, 1);
  const [[obsoleteHandle, obsolete]] = timers;
  dashboard.receive({
    morning_pv_cutoff: { ...cutoff, minimum_kwh: 95, expires_in_ms: 5000 },
  });
  assert.equal(timers.has(obsoleteHandle), false);
  assert.equal(timers.size, 1);
  const [[latestHandle, latest]] = timers;
  assert.equal(latest.due, now + 5000);
  now = obsolete.due;
  obsolete.callback();
  assert.equal(summary.textContent, '95 kWh minimum');
  assert.equal(policies.hidden, false);
  timers.delete(latestHandle);
  now = latest.due;
  latest.callback();
  assert.equal(summary.textContent, 'Waiting for a fresh optimizer decision.');
  assert.equal(policies.hidden, true);
  assert.equal(dump.textContent, '');
  assert.equal(slow.textContent, '');
});
