"""Live-shaped HA reports with simulated time and no real device writes."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from test_morning_dump_refill_reentry import fixture_module as fm
from app.optimizer import MODE_CMD_DISCHARGE_PV, MODE_MAX_SELF


class RecoveryCase(TestCase):
    def scenario(self):
        fixture = fm.Haos49CharacterizationCase("runTest")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        clock = fm.ReportClock()
        clock.BASE = datetime(2026, 12, 28, 5, 55, 42).astimezone()
        ha = fm.PeriodicReportHA(clock)
        opt = fixture.optimizer(
            ha, morning_dump_enabled=True, morning_dump_min_soc=15.0,
            morning_dump_hours_before_sunrise=1.0, morning_min_daily_pv_forecast_kwh=100.0,
            morning_slow_charge_enabled=True, morning_slow_charge_until="11:59",
            morning_slow_charge_sunset_cutoff=2.0, ess_charge_limit_value=21.0,
            morning_slow_charge_rate_kw=2.0, ess_max_charging_limit="number.test_charge",
            ess_max_discharging_limit="number.test_discharge",
        )
        opt._tz = timezone(clock.BASE.utcoffset())
        opt._ws_connected = True
        c = opt.cfg
        ha.configure(c)
        poll = opt._solar_provider_source[1]
        ha.plant.update({
            c.rated_capacity_sensor: "40.3", c.battery_soc_sensor: "39.5",
            c.available_discharge_sensor: "16.0", c.consumed_power_sensor: "0.8",
            c.pv_power_sensor: "0", c.battery_power_sensor: "-1.0",
            c.grid_import_power_sensor: "0", c.grid_export_power_sensor: "0",
            c.forecast_today_sensor: "141.6783", c.feedin_sensor: "0.124",
            c.sun_entity: "above_horizon", c.ess_rated_charge_power_sensor: "21",
            c.ess_rated_discharge_power_sensor: "24", poll: clock.at(-60).isoformat(),
        })
        ha.telemetry.add(poll)
        ha.states[poll] = {"attributes": {"next_auto_update": clock.at(7200).isoformat()}}
        start = clock.BASE.replace(minute=46, second=33)
        ha.states[c.sun_entity]["attributes"] = {
            "next_rising": (start + timedelta(days=1)).isoformat(),
            "next_setting": start.replace(hour=20, minute=24, second=2).isoformat(),
        }
        ha.states[c.forecast_today_sensor]["attributes"] = {
            "detailedForecast": [
                {"period_start": (start.replace(minute=30, second=0)
                                  + timedelta(minutes=30 * i)).isoformat(), "pv_estimate": 10.0}
                for i in range(31)
            ]
        }
        return clock, ha, opt

    async def cycle(self, clock, ha, opt, at):
        self.assertGreaterEqual(at, clock.elapsed)
        clock.elapsed = at
        if at == 6:
            ha.plant[opt._solar_provider_source[1]] = clock.at(5).isoformat()
        s = await opt._read_state()
        with patch.object(opt, "_optimizer_import_topup_summary_today", return_value={}):
            d = opt._decide(s)
        return s, d, await opt._apply(s, d)


class MorningDumpRecoveryTests(RecoveryCase):
    def test_one_sun_loss_waits_for_handover_and_stable_flow(self):
        async def run():
            clock, ha, opt = self.scenario()
            cfg = opt.cfg
            with clock.active():
                for at in (0, 6, 11.6, 14.9, 18.5, 24.7, 28.3, 32, 37.7, 41.2, 46.7, 50, 56, 59.3):
                    ha.plant[cfg.sun_entity] = "unavailable" if at == 11.6 else "above_horizon"
                    ha.plant[cfg.grid_import_power_sensor] = "1.19" if at == 18.5 else "0"
                    ha.plant[cfg.grid_export_power_sensor] = "2.586" if at == 24.7 else "0"
                    s, d, result = await self.cycle(clock, ha, opt, at)
                    self.assertEqual(at <= 6 or at == 59.3, d.morning_dump_active)
                    if at == 6:
                        self.assertTrue(result.automatic_application_completed)
                        self.assertTrue(d.trace_gates["solar_provider_authority_trusted"])
                    if at in (11.6, 14.9):
                        self.assertTrue(result.automatic_transition_pending)
                        self.assertEqual(0, d.export_limit)
                        self.assertEqual("waiting_for_msc", d.trace_values["morning_dump_recovery"])
                    if at == 18.5:
                        self.assertTrue(result.automatic_application_completed)
                        self.assertEqual(MODE_MAX_SELF, s.current_ems_mode)
                        self.assertLessEqual(s.current_export_limit, .011)
                    if 11.6 <= at < 59.3:
                        self.assertTrue(d.trace_gates["morning_dump_refill_window_retired"])
                    if at == 59.3:
                        self.assertTrue(result.automatic_application_completed)
                        self.assertFalse(d.trace_gates["morning_dump_refill_window_retired"])
                        self.assertEqual("resumed", d.trace_values["morning_dump_recovery"])
                        self.assertEqual("morning_dump", d.trace_values["battery_export_final_owner"])
                        self.assertEqual(24.0, d.export_limit)
                        self.assertEqual(0, d.import_limit)
                commands = [x[0] for x in ha.requests if x[2:] == (cfg.ems_mode_select, MODE_CMD_DISCHARGE_PV)]
                self.assertEqual(2, len(commands))
                self.assertGreaterEqual(commands[-1], 59.3)
                self.assertFalse(any(x[2] == cfg.grid_import_limit and x[3] > .011 for x in ha.requests))
        asyncio.run(run())

    def test_mixed_failure_or_change_cannot_use_sun_exception(self):
        async def run(kind):
            clock, ha, opt = self.scenario()
            c = opt.cfg
            periods = ha.states[c.forecast_today_sensor]["attributes"]["detailedForecast"]
            with clock.active():
                for at in range(0, 73, 6):
                    ha.plant[c.sun_entity] = "unavailable" if at == 12 else "above_horizon"
                    if kind == "new_poll" and at == 30:
                        ha.plant[opt._solar_provider_source[1]] = clock.at(at - 1).isoformat()
                    if kind == "lost_source" and at == 30:
                        opt.on_ws_disconnect()
                    if kind == "window_shift" and at == 30:
                        ha.states[c.sun_entity]["attributes"]["next_rising"] = clock.at(86401).isoformat()
                    if kind == "capacity":
                        ha.plant[c.rated_capacity_sensor] = "unavailable" if at == 12 else "40.3"
                    if kind == "energy":
                        ha.plant[c.available_discharge_sensor] = "unavailable" if at == 30 else "16.0"
                    if kind == "daily":
                        ha.plant[c.forecast_today_sensor] = "99" if at == 12 else "141.6783"
                    if kind == "mixed_shortfall":
                        # Same provider generation, with limited energy. A rise in
                        # refill need coincides with the loss of the deadline.
                        for p in periods:
                            p["pv_estimate"] = 5.5
                        ha.plant[c.available_discharge_sensor] = "0.3" if at == 12 else "16.0"
                    if kind == "shortfall":
                        for p in periods:
                            p["pv_estimate"] = 1.0 if at == 36 else 10.0
                    if kind == "flow":
                        ha.plant[c.grid_export_power_sensor] = "0.4" if at >= 24 else "0"
                    if kind == "long_gap" and 30 <= at < 48:
                        continue
                    if kind == "frozen" and at == 30:
                        ha.telemetry.remove(c.grid_import_power_sensor)
                    _, d, result = await self.cycle(clock, ha, opt, at)
                    if at == 6:
                        self.assertTrue(d.morning_dump_active and result.automatic_application_completed)
                        self.assertIsNotNone(opt._dump_anchor)
                    if at == 12 and kind == "mixed_shortfall":
                        self.assertEqual("refill_deadline_untrusted", d.trace_values["morning_dump_refill_timing_reason"])
                        self.assertIsNone(opt._dump_recovery)
                    if at >= 12:
                        self.assertFalse(d.morning_dump_active)
                        self.assertTrue(d.trace_gates["morning_dump_refill_window_retired"])
        for kind in ("new_poll", "lost_source", "window_shift", "capacity", "energy", "daily",
                     "mixed_shortfall", "shortfall", "flow", "long_gap", "frozen"):
            with self.subTest(kind=kind):
                asyncio.run(run(kind))

    def test_final_helper_cannot_outlive_proof(self):
        async def run(kind):
            clock, ha, opt = self.scenario()
            c = opt.cfg
            with clock.active():
                for at in range(0, 55, 6):
                    ha.plant[c.sun_entity] = "unavailable" if at == 12 else "above_horizon"
                    if at == 54:
                        ha.helper_hook = (opt.on_ws_disconnect if kind == "disconnect"
                                          else lambda: setattr(clock, "elapsed", clock.elapsed + 16))
                    _, d, result = await self.cycle(clock, ha, opt, at)
                self.assertTrue(d.morning_dump_active)
                self.assertFalse(result.succeeded)
                self.assertTrue(result.fallback_attempted)
                self.assertLessEqual(float(ha.plant[c.grid_export_limit]), .011)
                self.assertEqual(MODE_MAX_SELF, ha.plant[c.ems_mode_select])
                self.assertIsNone(opt._dump_recovery)
                self.assertIsNotNone(opt._morning_dump_retired_window_id)
        for kind in ("disconnect", "timeout"):
            with self.subTest(kind=kind):
                asyncio.run(run(kind))

    def test_dispatch_rechecks_live_permission_after_export_write(self):
        async def run(kind):
            clock, ha, opt = self.scenario()
            c = opt.cfg
            with clock.active():
                for at in range(0, 54, 6):
                    ha.plant[c.sun_entity] = "unavailable" if at == 12 else "above_horizon"
                    await self.cycle(clock, ha, opt, at)

                def change_after_write(entity, value):
                    if entity != c.grid_export_limit or value <= .011:
                        return
                    if kind == "sun":
                        ha.plant[c.sun_entity] = "unavailable"
                        ha._report(c.sun_entity, "unavailable", clock.elapsed)
                    elif kind == "import":
                        ha.plant[c.grid_import_limit] = "10"
                    elif kind == "demand":
                        ha.plant[c.demand_window_sensor] = "on"
                        ha._report(c.demand_window_sensor, "on", clock.elapsed)
                    elif kind == "changed_payload":
                        old = ha.states[c.forecast_today_sensor] | {"state": "141.6783"}
                        new = {"state": "2", "attributes": {"detailedForecast": [
                            dict(p, pv_estimate=0.02) for p in old["attributes"]["detailedForecast"]
                        ]}}
                        opt.on_provider_state_observation(c.forecast_today_sensor, old, new)
                    else:
                        opt.on_provider_state_observation(
                            opt._solar_provider_source[1], {"state": clock.at(5).isoformat()},
                            {"state": clock.at(53).isoformat(),
                             "attributes": {"next_auto_update": clock.at(7200).isoformat()}},
                        )

                ha.write_hook = change_after_write
                ha.requests.clear()
                _, decision, result = await self.cycle(clock, ha, opt, 54)
                self.assertTrue(decision.morning_dump_active)
                self.assertFalse(result.succeeded)
                self.assertTrue(result.fallback_attempted)
                self.assertFalse(any(x[2:] == (c.ems_mode_select, MODE_CMD_DISCHARGE_PV)
                                     for x in ha.requests))
                self.assertLessEqual(float(ha.plant[c.grid_export_limit]), .011)
                self.assertIsNone(opt._dump_recovery)
        for kind in ("sun", "import", "demand", "provider", "changed_payload"):
            with self.subTest(kind=kind):
                asyncio.run(run(kind))

    def test_dispatch_interruption_closes_before_propagating(self):
        async def run(error, stage):
            clock, ha, opt = self.scenario()
            c = opt.cfg
            with clock.active():
                for at in range(0, 54, 6):
                    ha.plant[c.sun_entity] = "unavailable" if at == 12 else "above_horizon"
                    await self.cycle(clock, ha, opt, at)

                def interrupt():
                    raise error()

                select = ha.select_option

                async def interrupted_select(entity, value):
                    accepted = await select(entity, value)
                    if value == MODE_CMD_DISCHARGE_PV:
                        interrupt()
                    return accepted

                if stage == "helper":
                    ha.helper_hook = interrupt
                elif stage == "mode":
                    ha.select_option = interrupted_select
                else:
                    ha.write_hook = lambda e, v: interrupt() if e == c.grid_export_limit and v > .011 else None
                with self.assertRaises(error):
                    await self.cycle(clock, ha, opt, 54)
                self.assertIsNone(opt._dump_recovery)
                self.assertIsNotNone(opt._morning_dump_retired_window_id)
                self.assertEqual(MODE_MAX_SELF, ha.plant[c.ems_mode_select])
                self.assertLessEqual(float(ha.plant[c.grid_export_limit]), .011)
        for error in (asyncio.CancelledError, RuntimeError):
            for stage in ("helper", "mode", "number"):
                with self.subTest(error=error, stage=stage):
                    asyncio.run(run(error, stage))
