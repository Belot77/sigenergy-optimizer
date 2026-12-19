"""Offline discharge confirmation with real tick, authority and service paths.

A fixed battery-export decision isolates the actuator protocol. Accepted writes
and observed HA settings are independent, and neither models physical power.
"""
from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import test_deliberate_export_target_deadband as deadband
import test_evening_boost_reentry_stability as boost
from app.models import BATTERY_EXPORT, Decision
from app.optimizer import MODE_CMD_DISCHARGE_PV, MODE_MAX_SELF


class NonblockingDischargeConfirmationTests(unittest.TestCase):
    TARGET = 4.7

    def setUp(self):
        self.fixture = deadband.DeliberateExportTargetDeadbandTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def configure(self, *, current=4.5, delay=4.2, report=None, service_time=0.0, deadband=.1):
        clock, ha, opt = self.fixture.scenario(current, deadband=deadband)
        self.clock, self.ha, self.opt = clock, ha, opt
        self.cfg = opt.cfg
        self.outcomes = []
        self.decisions = []
        export = self.cfg.grid_export_limit
        deliver = ha._report

        def delayed(entity, value, at):
            if entity == export and ha.active_target == self.TARGET:
                if at < delay:
                    return  # Keep the old value and its original report timestamp.
                if report is not None:
                    value, at = report(at)
            deliver(entity, value, at)

        ha._report = delayed
        if service_time:
            original_set = ha.set_number

            async def slow_service(entity, value):
                accepted = await original_set(entity, value)
                if entity == export and value == self.TARGET:
                    await clock.sleep(service_time)
                return accepted

            ha.set_number = slow_service

        def fixed_decision(state):
            decision = Decision(
                ems_mode=MODE_CMD_DISCHARGE_PV, export_limit=self.TARGET,
                export_intent=BATTERY_EXPORT, import_limit=0.0, ess_charge_limit=25.0,
                ess_discharge_limit=24.0, pv_max_power_limit=25.0,
                trace_values={"battery_export_final_owner": "evening_export_boost"},
            )
            self.decisions.append(decision)
            return decision

        opt._decide = fixed_decision
        self.capture_applications()

    def capture_applications(self):
        opt = self.opt

        def record(state, decision, result=None, **kwargs):
            self.outcomes.append((decision.trace_values.get("discharge_confirmation"), result))

        opt._record_application_trace = record
        for name in ("_publish_hvac_solar_permission", "_handle_notifications", "_handle_daily_summaries"):
            setattr(opt, name, AsyncMock())
        for name in ("_record_automation_audit", "_accumulate_history", "_record_price_tracking"):
            setattr(opt, name, Mock())

    async def tick(self):
        with self.clock.active():
            try:
                await self.opt._tick()
            except RuntimeError as error:
                # A real failed application raises even after a verified fallback.
                if not self.outcomes or self.outcomes[-1][1] is None:
                    raise
                result = self.outcomes[-1][1]
                self.assertFalse(result.succeeded)
                self.assertEqual(result.error, str(error))

    def set_before_request(self, entity, value, at=-1.0):
        self.ha._state_value_metadata.pop(entity, None)
        self.ha.plant[entity] = value
        self.ha._report(entity, value, at)

    def assert_single_target(self):
        self.assertEqual([self.TARGET], [r[3] for r in self.fixture.target_requests(self.ha)])
        self.assertFalse(any(entity == self.cfg.grid_import_limit and value > .011
                             for _, _, entity, value in self.ha.requests))

    def assert_closed(self, *, by):
        self.assert_single_target()
        closes = [i for i, (_, _, entity, value) in enumerate(self.ha.requests)
                  if entity == self.cfg.grid_export_limit and value <= .011]
        self.assertTrue(closes, self.ha.requests)
        first = closes[0]
        self.assertLessEqual(self.ha.requests[first][0], by + 1e-6, self.ha.requests)
        # MSC recovery may independently permit discharge for house load.
        self.assertFalse(any(e["request_index"] < first for e in self.ha.ess_dispatch_evidence))
        self.assertFalse(self.outcomes[-1][1].automatic_application_completed)
        return self.ha.requests[first][0]

    def test_timely_and_delayed_exact_reports_prove_the_original_request_once(self):
        for delay, demand in ((0.4, "off"), (4.2, "off"), (5.4, "on")):
            with self.subTest(delay=delay, demand=demand):
                self.configure(delay=delay)
                self.set_before_request(self.cfg.demand_window_sensor, demand)
                asyncio.run(self.tick())
                self.assert_single_target()
                self.fixture.assert_proven_target_before_ess(self.clock, self.ha, self.TARGET)
                self.assertGreaterEqual(self.ha.ess_dispatch_evidence[0]["at"], delay)
                self.assertFalse(any(entity == self.cfg.grid_export_limit and value <= .011
                                     for _, _, entity, value in self.ha.requests))
                status, result = self.outcomes[-1]
                self.assertTrue(result.automatic_application_completed, result.error)
                self.assertFalse(result.fallback_attempted)
                self.assertEqual(self.opt.last_decision.export_limit, self.TARGET)
                if delay > 3:
                    self.assertEqual("confirmed", status)
                    self.assertGreaterEqual(len(self.decisions), 2)

    def test_exact_proof_inside_tolerance_survives_a_smaller_write_deadband(self):
        for value in ("4.690", "4.710"):
            with self.subTest(value=value):
                self.configure(deadband=.001, report=lambda at, value=value: (value, at))
                asyncio.run(self.tick())
                self.assert_single_target()
                self.fixture.assert_proven_target_before_ess(self.clock, self.ha, self.TARGET)
                self.assertEqual("confirmed", self.outcomes[-1][0])
                self.assertTrue(self.outcomes[-1][1].automatic_application_completed)

    def test_deadline_runs_from_dispatch_including_slow_service_acceptance(self):
        for delay, service in ((6.0, 0.0), (90.0, 1.2)):
            with self.subTest(delay=delay, service=service):
                self.configure(delay=delay, service_time=service)
                asyncio.run(self.tick())
                self.assertAlmostEqual(6.0, self.assert_closed(by=6.0))
                self.assertEqual("expired", self.outcomes[-1][0])
                self.assertIsNone(self.opt.last_decision)

    def test_ineligible_changes_and_failed_evidence_keep_original_timeout(self):
        for case in ("decrease", "closed", "enter", "import", "rejected", "stale",
                     "fresh_wrong", "conflict", "missing", "changed_report"):
            with self.subTest(case=case):
                if case in {"fresh_wrong", "changed_report"}:
                    stamp = 0.5 if case == "fresh_wrong" else -0.5
                    self.configure(delay=0.6, report=lambda at, stamp=stamp: ("4.5", stamp))
                else:
                    self.configure(current={"decrease": 4.9, "closed": .01}.get(case, 4.5))
                # Keep the import restriction independently active. An ordinary
                # fallback outside the window can restore normal import in MSC.
                self.set_before_request(self.cfg.demand_window_sensor, "on")
                if case == "enter":
                    self.set_before_request(self.cfg.ems_mode_select, MODE_MAX_SELF)
                elif case == "import":
                    self.set_before_request(self.cfg.grid_import_limit, "1.0")
                elif case == "rejected":
                    self.ha.write_hook = lambda entity, value: (
                        False if entity == self.cfg.grid_export_limit and value == self.TARGET else None
                    )
                elif case == "stale":
                    self.set_before_request(self.cfg.grid_export_limit, "4.5", at=-3600)
                elif case in {"conflict", "missing"}:
                    self.ha.export_report_policy = case
                asyncio.run(self.tick())
                self.assert_closed(by=3.0)

    def test_late_report_requires_a_current_exact_match(self):
        for name, report in (
            ("pre", lambda at: ("4.7", -0.1)),
            ("equal", lambda at: ("4.7", 0.0)),
            ("future", lambda at: ("4.7", at + 1)),
            ("lower", lambda at: ("4.688", at)),
            ("higher", lambda at: ("4.712", at)),
            ("closed", lambda at: ("0.01", at)),
        ):
            with self.subTest(report=name):
                self.configure(delay=3.4, report=report)
                asyncio.run(self.tick())
                self.assertGreaterEqual(self.assert_closed(by=6.0), 3.4)

    def test_changed_live_controls_do_not_resume_original_discharge(self):
        for sensor, value in (
            ("demand_window_sensor", "on"),
            ("demand_window_sensor", "unavailable"),
            ("grid_import_limit", "1.0"),
            ("grid_import_power_sensor", "2.0"),
            ("ems_mode_select", MODE_MAX_SELF),
        ):
            with self.subTest(sensor=sensor, value=value):
                self.configure()
                self.ha.delayed_reports.append((3.2, 3.2, getattr(self.cfg, sensor), value))
                asyncio.run(self.tick())
                self.assertGreaterEqual(self.assert_closed(by=6.0), 3.2)

    def test_fresh_tariff_veto_or_different_owner_defeats_an_exact_report(self):
        for change in ("tariff", "owner"):
            with self.subTest(change=change):
                self.configure()
                self.ha.delayed_reports.append((3.2, 3.2, self.cfg.feedin_sensor, "0.02"))
                decide = self.opt._decide
                changed = []

                def current_policy(state, change=change, decide=decide, changed=changed):
                    original = decide(state)
                    if state.feedin_price < .05:
                        changed.append(state.feedin_price)
                        if change == "tariff":
                            return Decision(ems_mode=MODE_MAX_SELF)
                        original.trace_values["battery_export_final_owner"] = "morning_dump"
                    return original

                self.opt._decide = current_policy
                asyncio.run(self.tick())
                self.assertIn(.02, changed)
                self.assertGreaterEqual(self.assert_closed(by=6.0), 3.2)

    def test_external_takeover_stops_every_automatic_write(self):
        for change in ("manual", "remote_off"):
            with self.subTest(change=change):
                self.configure()
                entity, value = ((self.cfg.sigenergy_mode_select, self.cfg.manual_option)
                                 if change == "manual" else (self.cfg.ha_control_switch, "off"))
                self.ha.delayed_reports.append((3.2, 3.2, entity, value))
                asyncio.run(self.tick())
                self.assert_single_target()
                self.assertFalse([r for r in self.ha.requests if r[0] >= 3.2])
                self.assertFalse(self.ha.ess_dispatch_evidence)

    def run_real_boost(self, *, drop_price=False):
        # The existing policy fixture qualifies over 120 seconds with a known
        # empty import history. From here both decision and application are real.
        policy = boost.EveningBoostReentryStabilityTests()
        policy.setUp()
        self.addCleanup(policy.tearDown)
        admitted = policy.qualify()
        policy.prepare(125)
        self.opt, self.cfg = policy.optimizer, policy.optimizer.cfg
        self.TARGET = admitted.export_limit
        self.assertGreater(self.TARGET, .25)
        self.clock = clock = deadband.support.ReportClock()
        clock.BASE = datetime.fromtimestamp(policy.START.timestamp(), timezone.utc)
        clock.elapsed = 125.0
        self.ha = ha = deadband.ExportReportHA(clock)
        ha.configure(self.cfg)
        ha.next_fast, ha.next_ems, ha.next_telemetry = 125.1, 126.0, 126.0
        ha.states.update(self.opt.ha.states)
        for entity, row in self.opt.ha.states.items():
            self.set_before_request(entity, row["state"], at=125.0)
        self.set_before_request(self.cfg.ems_mode_select, MODE_CMD_DISCHARGE_PV, at=124.0)
        self.set_before_request(self.cfg.grid_export_limit, str(self.TARGET - .2), at=124.0)
        self.opt.ha = ha
        deliver = ha._report

        def delayed(entity, value, at):
            if entity == self.cfg.grid_export_limit and ha.active_target is not None and at < 129.2:
                return
            deliver(entity, value, at)

        ha._report = delayed
        if drop_price:
            ha.delayed_reports.append((128.2, 128.2, self.cfg.feedin_sensor, "0.00"))
        self.outcomes = []
        self.capture_applications()
        asyncio.run(self.tick())
        self.assertEqual("pending", self.outcomes[0][0])
        return admitted

    def test_real_boost_stays_admitted_after_a_delayed_increase(self):
        admitted = self.run_real_boost()
        self.assert_single_target()
        self.fixture.assert_proven_target_before_ess(self.clock, self.ha, self.TARGET)
        self.assertEqual("confirmed", self.outcomes[-1][0])
        current = self.opt.last_decision
        self.assertIsNot(current, admitted)
        self.assertTrue(current.evening_export_boost_active)
        self.assertEqual("evening_export_boost", current.trace_values["battery_export_final_owner"])
        self.assertTrue(current.trace_gates["evening_boost_reentry_application_retained"])
        self.assertEqual(admitted.trace_values["evening_boost_reentry_generation"],
                         current.trace_values["evening_boost_reentry_generation"])
        self.assertEqual("admitted", self.opt._evening_boost_reentry.phase)

    def test_real_boost_tariff_drop_during_confirmation_closes_and_requalifies(self):
        admitted = self.run_real_boost(drop_price=True)
        self.assertGreaterEqual(self.assert_closed(by=131.0), 129.2)
        self.assertEqual("rejected", self.outcomes[-1][0])
        self.assertIs(admitted, self.opt.last_decision)
        self.assertEqual("closed", self.opt._evening_boost_reentry.phase)

    def test_operator_can_take_lock_while_late_report_is_in_flight(self):
        async def run(option):
            self.configure(delay=3.1)
            clock, ha, opt = self.clock, self.ha, self.opt
            original = ha.get_state_report_metadata
            started, acquired, tasks, late_writes = [], [], [], []

            def watch(service):
                async def send(entity, value):
                    if tasks and asyncio.current_task() is not tasks[0]:
                        late_writes.append((entity, value))
                    return await service(entity, value)
                return send

            ha.set_number = watch(ha.set_number)
            ha.select_option = watch(ha.select_option)

            async def take_over(entities):
                rows = await original(entities)
                if not tasks and clock.elapsed >= 3.1 and self.cfg.grid_export_limit in entities:
                    # Return the pre-takeover read only after the operator has
                    # had a chance to take the lock, even if it proves target.
                    started.append((clock.elapsed, opt._control_lock.locked()))
                    tasks.append(asyncio.create_task(opt.apply_manual_mode(
                        getattr(self.cfg, option),
                        authorize_before_apply=lambda: acquired.append(clock.elapsed),
                    )))
                    await clock.real_sleep(0)
                return rows

            ha.get_state_report_metadata = take_over
            with clock.active():
                await self.tick()
                self.assertTrue(tasks)
                await tasks[0]
            self.assertTrue(acquired)
            self.assertEqual([(acquired[0], False)], started)
            self.assertEqual(getattr(self.cfg, option), opt._manual_mode_override)
            self.assertEqual(1, sum(r[2] == self.cfg.grid_export_limit and r[3] == self.TARGET
                                    for r in ha.requests))
            self.assertFalse(late_writes)

        for option in ("manual_option", "full_export_option", "block_flow_option"):
            with self.subTest(option=option):
                asyncio.run(run(option))
