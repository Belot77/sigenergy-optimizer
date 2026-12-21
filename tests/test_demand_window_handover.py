"""Demand Window scheduling with the actual Boost policy and fake HA reports."""
from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import test_evening_boost_reentry_stability as boost
from app.ha_ws_client import HAWebSocketClient
from app.optimizer import MODE_CMD_DISCHARGE_PV, MODE_MAX_SELF


class DemandHandoverTests(unittest.TestCase):
    def setUp(self):
        self.loop = asyncio.Runner()
        self.addCleanup(self.loop.close)
        policy = self.policy = boost.EveningBoostReentryStabilityTests()
        policy.setUp()
        self.addCleanup(policy.tearDown)
        self.ha = boost.ReportingActuatorHA([datetime.fromtimestamp(policy.START.timestamp(), timezone.utc)])
        self.opt = policy.optimizer = policy.new_optimizer(self.ha)
        self.opt._tz = timezone(policy.START.astimezone().utcoffset() or timedelta())
        self.opt._ws_connected = True
        self.cfg = self.opt.cfg
        self.ws = HAWebSocketClient(
            "http://example.invalid", "", self.opt.trigger_queue, self.opt.get_watch_entities(),
            on_state_observation=self.opt.on_provider_state_observation,
        )
        self.demand = "on"
        for sec in (0, 30, 60, 90, 120):
            decision = policy.real_tick(sec, mutate=self.during_boost)
        self.assertEqual("evening_export_boost", decision.trace_values["battery_export_final_owner"])
        self.ha.calls.clear()

    def during_boost(self, states, cfg, when):
        states[cfg.demand_window_sensor]["state"] = self.demand

    def exit_boost(self, sec=125):
        def change(states, cfg, when):
            self.during_boost(states, cfg, when)
            states[cfg.feedin_sensor]["state"] = "0.00"

        self.policy.real_tick(sec, mutate=change)
        return self.opt._pending_msc_status

    def reports(self, sec, *, msc=False):
        cfg = self.cfg
        stamp = (self.policy.START + timedelta(seconds=sec)).astimezone(timezone.utc).isoformat()
        return {
            entity: dict(state=value, last_updated=stamp, last_reported=stamp)
            for entity, value in (
                (cfg.grid_export_limit, "0.01"),
                (cfg.ems_mode_select, MODE_MAX_SELF if msc else MODE_CMD_DISCHARGE_PV),
                (cfg.demand_window_sensor, "on"),
                (cfg.sigenergy_mode_select, cfg.automated_option),
                (cfg.ha_control_switch, "on"),
            )
        }

    async def event(self, rows, *, msc=False):
        entity = self.cfg.ems_mode_select if msc else self.cfg.grid_export_limit
        await self.ws._handle_message({
            "type": "event", "event": {"event_type": "state_changed", "data": {
                "entity_id": entity, "old_state": {"state": MODE_CMD_DISCHARGE_PV if msc else "6.6"},
                "new_state": rows[entity],
            }},
        })

    def drain_early(self, sec, *, msc=False, full=False):
        rows = self.reports(sec, msc=msc)
        before = list(self.ha.calls)

        async def run():
            if full:
                while not self.opt.trigger_queue.full():
                    self.opt.trigger_queue.put_nowait("sensor.test")
            await self.event(rows, msc=msc)
            await self.event(rows, msc=msc)
            return await asyncio.wait_for(self.opt._drain_queue(3.0), timeout=1.0)

        with self.policy.fixture.optimizer_time(self.policy.START + timedelta(seconds=sec + .2)), patch.object(
            self.ha, "get_state_report_metadata", return_value=rows,
        ) as read:
            phase, _ = self.loop.run(run())
            read.assert_awaited_once()
        self.assertEqual("msc" if msc else "close", phase)
        self.assertEqual(before, self.ha.calls)
        self.assertFalse(self.opt._handover_wake_current(self.opt._msc_transition))

    def test_real_boost_exit_needs_both_fresh_confirmations(self):
        cfg = self.cfg
        self.assertEqual("close", self.exit_boost().phase)
        self.assertIn(("set_number", cfg.grid_export_limit, .01), self.ha.calls)
        self.assertNotIn(("select_option", cfg.ems_mode_select, MODE_MAX_SELF), self.ha.calls)
        self.drain_early(126, full=True)
        self.assertEqual("msc", self.exit_boost(126.3).phase)
        self.assertIn(("select_option", cfg.ems_mode_select, MODE_MAX_SELF), self.ha.calls)
        self.drain_early(127, msc=True)
        self.assertIsNone(self.exit_boost(127.3))
        self.assertEqual([.01, .01, 25.0], [
            v for _, entity, v in self.ha.calls if entity == cfg.ess_max_discharging_limit
        ])
        self.assertFalse(any(entity == cfg.grid_import_limit and v > .011 for _, entity, v in self.ha.calls))

    def test_off_or_unavailable_demand_keeps_normal_schedule(self):
        for value in ("off", "unavailable"):
            with self.subTest(value=value):
                self.demand = value
                transition = self.exit_boost()
                self.assertFalse(transition.demand_exit)

    def test_reject_wrong_phase_stale_duplicate_or_superseded_observations(self):
        t = self.exit_boost()
        rows = self.reports(126)
        wake = self.opt._handover_wake_current
        with self.policy.fixture.optimizer_time(self.policy.START + timedelta(seconds=127)):
            asyncio.run(self.event(self.reports(126, msc=True), msc=True))
            self.assertFalse(wake(t))
            for sec in (124, 125, 200):
                asyncio.run(self.event(self.reports(sec)))
                self.assertFalse(wake(t))
            t.close_accepted = False
            asyncio.run(self.event(rows))
            self.assertFalse(wake(t))
            t.close_accepted = True
            self.assertTrue(wake(t))
            for attr, value in (
                ("_manual_mode_override", self.cfg.full_export_option),
                ("_operator_epoch", self.opt._operator_epoch + 1),
                ("_ws_connected", False), ("_pending_msc_status", None),
                ("_accepted_restrictive_settlement", object()), ("_accepted_restrictive_retry", object()),
                ("_number_settlement_requests", {}), ("_msc_maintenance_generation", 99999),
            ):
                with self.subTest(attr=attr), patch.object(self.opt, attr, value):
                    self.assertFalse(wake(t))
            with patch.object(t, "boost_origin", None):
                self.assertFalse(wake(t))
            with patch.object(t, "close_requested_at", t.close_requested_at + .1):
                self.assertFalse(wake(t))

    def test_mode_probe_requires_current_closure_authority_and_demand(self):
        self.exit_boost()
        t = self.exit_boost(126)
        cfg = self.cfg
        with self.policy.fixture.optimizer_time(self.policy.START + timedelta(seconds=128)):
            asyncio.run(self.event(self.reports(127, msc=True), msc=True))
            for entity, bad in (
                (cfg.grid_export_limit, "6.6"), (cfg.grid_export_limit, "nan"),
                (cfg.demand_window_sensor, "off"), (cfg.sigenergy_mode_select, cfg.manual_option),
                (cfg.ha_control_switch, "off"), (cfg.ems_mode_select, MODE_CMD_DISCHARGE_PV),
            ):
                rows = self.reports(127, msc=True)
                rows[entity]["state"] = bad
                with self.subTest(entity=entity), patch.object(t, "wake_consumed", None), patch.object(
                    self.ha, "get_state_report_metadata", return_value=rows,
                ):
                    self.assertFalse(asyncio.run(self.opt._probe_handover(t, 1.0)))

    def test_takeover_during_probe_and_slow_read_cannot_trigger_early_writes(self):
        t = self.exit_boost()
        rows = self.reports(126)
        before = list(self.ha.calls)

        async def receive(entities):
            self.assertFalse(self.opt._control_lock.locked())
            self.opt._operator_epoch += 1
            return rows

        async def timeout(entities):
            await asyncio.Event().wait()

        with self.policy.fixture.optimizer_time(self.policy.START + timedelta(seconds=127)):
            asyncio.run(self.event(rows))
            for read in (timeout, receive):
                with patch.object(self.ha, "get_state_report_metadata", side_effect=read), patch.object(
                    t, "wake_consumed", None,
                ):
                    self.assertFalse(asyncio.run(self.opt._probe_handover(t, .01)))
        self.assertEqual(before, self.ha.calls)

    def test_lagging_or_failed_probe_keeps_original_queue_deadline(self):
        self.exit_boost()
        rows = self.reports(126)
        before = list(self.ha.calls)

        async def run():
            await self.event(rows)
            return await self.opt._drain_queue(.25)

        with self.policy.fixture.optimizer_time(self.policy.START + timedelta(seconds=127)):
            for late in (self.reports(124), {}, OSError("offline")):
                with self.subTest(late=type(late)), patch.object(
                    self.opt._msc_transition, "wake_consumed", None,
                ), patch.object(self.ha, "get_state_report_metadata", side_effect=[late]) as read:
                    self.assertIsNone(self.loop.run(run()))
                    read.assert_awaited_once()
        self.assertEqual(before, self.ha.calls)

    def test_event_during_debounce_only_advances_its_original_request(self):
        t = self.exit_boost()
        rows = self.reports(126)

        async def replace_request(entities):
            t.close_requested_at += .01
            return rows

        async def run():
            self.opt.trigger_queue.put_nowait("sensor.load")
            task = asyncio.create_task(self.opt._drain_queue(.3))
            await asyncio.sleep(.01)
            await self.event(rows)
            return await task

        with self.policy.fixture.optimizer_time(self.policy.START + timedelta(seconds=127)), patch.object(
            self.ha, "get_state_report_metadata", side_effect=replace_request,
        ) as read:
            self.assertIsNone(self.loop.run(run()))
            read.assert_awaited_once()

    def test_full_snapshot_lag_including_lost_closure_preserves_one_normal_check(self):
        # Simulate an early probe followed by a different full snapshot. The
        # regular check must survive even if no further entity changes arrive.
        t = self.exit_boost()
        opt = self.opt

        async def run(phase, after):
            calls = []

            async def drain(window, *, allow_handover=True):
                calls.append(window)
                if len(calls) == 1:
                    return phase, asyncio.get_running_loop().time() + 1
                self.assertFalse(allow_handover)
                return None

            async def tick():
                t.phase = after
                opt._last_cycle_error = ""
                if len(calls) == 2 or (phase, after) == ("close", "msc"):
                    opt._running = False

            opt.trigger_queue.put_nowait("sensor.test")
            with patch.object(opt, "_tick", new=AsyncMock()), patch.object(opt, "_safe_tick", tick), patch.object(
                opt, "_drain_queue", drain,
            ):
                await asyncio.wait_for(opt.run_forever(), timeout=1)
            return calls

        for phase, after in (("close", "close"), ("msc", "msc"), ("msc", "close"), ("close", "msc")):
            with self.subTest(phase=phase, after=after):
                calls = self.loop.run(run(phase, after))
                self.assertEqual(3.0, calls[0])
                if (phase, after) == ("close", "msc"):
                    self.assertEqual(1, len(calls))
                else:
                    self.assertEqual(2, len(calls))
                    self.assertTrue(0 < calls[1] <= 1)
