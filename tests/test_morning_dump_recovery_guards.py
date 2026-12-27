"""Automatic Dump recovery must not survive lost control or a second interruption."""
from __future__ import annotations

import asyncio
import unittest

from app.optimizer import BATTERY_EXPORT, DISCHARGE_MODES, EXPORT_BLOCKED, MODE_MAX_SELF
from test_morning_dump_recovery import RecoveryCase


class RecoveryGuardTests(RecoveryCase, unittest.IsolatedAsyncioTestCase):
    async def armed(self, clock, ha, opt):
        await self.cycle(clock, ha, opt, 0)
        state, dump, result = await self.cycle(clock, ha, opt, 6)
        self.assertTrue(result.automatic_application_completed, result.error)
        self.assertEqual("morning_dump", dump.trace_values["battery_export_final_owner"])
        self.assertEqual(BATTERY_EXPORT, dump.export_intent)
        self.assertGreater(dump.export_limit, .011)
        ha.plant[opt.cfg.sun_entity] = "unavailable"
        return state, dump

    async def qualifying(self, clock, ha, opt):
        await self.armed(clock, ha, opt)
        await self.cycle(clock, ha, opt, 12)
        ha.plant[opt.cfg.sun_entity] = "above_horizon"
        await self.cycle(clock, ha, opt, 18)
        _, decision, _ = await self.cycle(clock, ha, opt, 24)
        self.assertTrue(decision.trace_gates["morning_dump_refill_window_retired"])
        self.assertEqual("qualifying", decision.trace_values["morning_dump_recovery"])

    async def assert_stays_retired(self, clock, ha, opt, start):
        # Give a fresh admission more than a full qualification period.
        before = len(ha.requests)
        ha.plant[opt.cfg.sun_entity] = "above_horizon"
        for at in range(start, start + 61, 6):
            state, decision, _ = await self.cycle(clock, ha, opt, at)
            self.assertTrue(state.ha_control_enabled)
            self.assertEqual(opt.cfg.automated_option, state.sigenergy_mode)
            self.assertTrue(decision.trace_gates["morning_dump_refill_timing_evidence_trusted"])
            self.assertTrue(decision.trace_gates["morning_dump_refill_timing_feasible"])
            self.assertTrue(decision.trace_gates["morning_dump_refill_window_retired"])
            self.assertFalse(decision.morning_dump_active)
            self.assertNotEqual(BATTERY_EXPORT, decision.export_intent)
        self.assertFalse(any(method == "select_option" and value in DISCHARGE_MODES
                             for _, method, _, value in ha.requests[before:]))
        return decision

    async def test_failed_or_cancelled_export_close_cannot_recover(self):
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                clock, ha, opt = self.scenario()
                with clock.active():
                    await self.armed(clock, ha, opt)
                    export = opt.cfg.grid_export_limit
                    previous = ha.plant[export]
                    self.assertGreater(float(previous), .011)

                    def refuse_close(entity, value):
                        if entity == export and value <= .011:
                            # The fake HA updates the plant before calling its hook.
                            ha.plant[entity] = previous
                            if cancelled:
                                raise asyncio.CancelledError()
                            return False

                    ha.write_hook = refuse_close
                    if cancelled:
                        with self.assertRaises(asyncio.CancelledError):
                            await self.cycle(clock, ha, opt, 12)
                    else:
                        _, _, result = await self.cycle(clock, ha, opt, 12)
                        self.assertFalse(result.succeeded)
                        self.assertTrue(result.fallback_attempted)
                        self.assertFalse(result.fallback_succeeded)
                    ha.write_hook = None
                    await self.assert_stays_retired(clock, ha, opt, 18)

    async def test_stale_permissive_dump_is_clamped_during_pause(self):
        clock, ha, opt = self.scenario()
        with clock.active():
            state, stale = await self.armed(clock, ha, opt)
            _, paused, _ = await self.cycle(clock, ha, opt, 12)
            self.assertTrue(paused.trace_gates["morning_dump_refill_window_retired"])
            self.assertEqual("waiting_for_msc", paused.trace_values["morning_dump_recovery"])
            before = len(ha.requests)
            await opt._apply(state, stale)
            self.assertFalse(stale.morning_dump_active)
            self.assertEqual(EXPORT_BLOCKED, stale.export_intent)
            self.assertEqual(MODE_MAX_SELF, stale.ems_mode)
            self.assertEqual(0.0, stale.export_limit)
            for _, method, entity, value in ha.requests[before:]:
                if entity == opt.cfg.grid_export_limit:
                    self.assertLessEqual(value, .011)
                if method == "select_option":
                    self.assertNotIn(value, DISCHARGE_MODES)

    async def test_floor_during_qualification_survives_soc_rebound(self):
        clock, ha, opt = self.scenario()
        with clock.active():
            await self.qualifying(clock, ha, opt)
            soc = opt.cfg.battery_soc_sensor
            previous = ha.plant[soc]
            ha.plant[soc] = str(opt.cfg.morning_dump_min_soc)
            _, stop, _ = await self.cycle(clock, ha, opt, 30)
            self.assertTrue(stop.trace_gates["morning_dump_floor_window_retired"])
            ha.plant[soc] = previous
            rebound = await self.assert_stays_retired(clock, ha, opt, 36)
            self.assertTrue(rebound.trace_gates["morning_dump_floor_window_retired"])

    async def test_manual_then_automated_between_samples_breaks_continuity(self):
        clock, ha, opt = self.scenario()
        with clock.active():
            await self.qualifying(clock, ha, opt)
            await opt.apply_manual_mode(opt.cfg.manual_option)
            await opt.apply_manual_mode(opt.cfg.automated_option)
            await self.assert_stays_retired(clock, ha, opt, 30)

    async def test_missing_remote_control_breaks_continuity_without_writes(self):
        clock, ha, opt = self.scenario()
        with clock.active():
            await self.qualifying(clock, ha, opt)
            remote = opt.cfg.ha_control_switch
            ha.telemetry.remove(remote)
            del ha.state_values[remote]
            metadata = ha.states.pop(remote)
            before = len(ha.requests)
            calls = len(ha.calls)
            state, _, result = await self.cycle(clock, ha, opt, 30)
            self.assertEqual("missing", state.ha_control_switch_state)
            self.assertFalse(result.automatic_application_completed)
            self.assertEqual([], ha.requests[before:])
            self.assertNotIn(("turn_on", remote, True), ha.calls[calls:])
            ha.states[remote] = metadata
            ha.telemetry.add(remote)
            await self.assert_stays_retired(clock, ha, opt, 36)

    async def test_second_dropout_cannot_renew_qualification_or_allow_another_restart(self):
        for resumed in (False, True):
            with self.subTest(resumed=resumed):
                clock, ha, opt = self.scenario()
                with clock.active():
                    await self.qualifying(clock, ha, opt)
                    at = 24
                    if resumed:
                        for at in range(30, 67, 6):
                            _, decision, result = await self.cycle(clock, ha, opt, at)
                            if decision.morning_dump_active:
                                break
                        self.assertEqual(BATTERY_EXPORT, decision.export_intent)
                        self.assertEqual("resumed", decision.trace_values["morning_dump_recovery"])
                        self.assertTrue(result.automatic_application_completed, result.error)
                    ha.plant[opt.cfg.sun_entity] = "unavailable"
                    _, stopped, _ = await self.cycle(clock, ha, opt, at + 6)
                    self.assertTrue(stopped.trace_gates["morning_dump_refill_window_retired"])
                    await self.assert_stays_retired(clock, ha, opt, at + 12)
