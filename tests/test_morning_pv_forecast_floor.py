"""Morning forecast admission using existing policy and fake HA fixtures."""

from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.config import Settings
from app.models import BATTERY_EXPORT, SolarState
from app.optimizer import MODE_CMD_DISCHARGE_ESS, MODE_MAX_SELF, _ActuatorApplicationResult
from haos49_characterization_helpers import Haos49CharacterizationCase
from test_msc_settled_epoch_reuse import PeriodicReportHA, ReportClock


class MorningPvForecastFloorTests(unittest.TestCase):
    def setUp(self):
        self.fixture = Haos49CharacterizationCase("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def scenario(self, policy, **overrides):
        at = datetime(2026, 1, 15, 6 if policy == "dump" else 9).astimezone()
        clock = ReportClock()
        clock.BASE = at
        ha = PeriodicReportHA(clock)
        settings = {
            "morning_dump_enabled": policy == "dump",
            "morning_dump_min_soc": 15.0,
            "morning_slow_charge_enabled": policy == "slow",
            "morning_slow_charge_until": "11:00",
            "morning_slow_charge_sunset_cutoff": 1.0,
            "morning_slow_charge_rate_kw": 2.0,
            "morning_slow_charge_base_load_kw": 0.5,
            "morning_min_daily_pv_forecast_kwh": 100.0,
        }
        settings.update(overrides)
        optimizer = self.fixture.optimizer(ha, **settings)
        optimizer._tz = timezone(at.utcoffset() or timedelta())
        ha.configure(optimizer.cfg)
        self.configure_day(policy, optimizer, ha, at)
        return clock, ha, optimizer

    @staticmethod
    def configure_day(policy, optimizer, ha, at):
        cfg = optimizer.cfg
        sunrise = at.replace(hour=7)
        sunset = at.replace(hour=18)
        ha.plant.update({
            cfg.battery_soc_sensor: "80",
            cfg.rated_capacity_sensor: "40.3",
            cfg.available_discharge_sensor: "32.24",
            cfg.consumed_power_sensor: "0.5",
            cfg.pv_power_sensor: "0" if policy == "dump" else "6.5",
            cfg.solar_power_now_sensor: "0" if policy == "dump" else "6.5",
            cfg.battery_power_sensor: "-0.5" if policy == "dump" else "1",
            cfg.grid_export_power_sensor: "0" if policy == "dump" else "5",
            cfg.feedin_sensor: "0.05" if policy == "dump" else "0.15",
            cfg.sun_entity: "below_horizon" if policy == "dump" else "above_horizon",
        })
        ha.states[cfg.sun_entity]["attributes"] = {
            "next_rising": (sunrise if policy == "dump" else sunrise + timedelta(days=1)).isoformat(),
            "next_setting": sunset.isoformat(),
        }
        period_count = int((sunset - sunrise).total_seconds() / 1800)
        ha.states[cfg.forecast_today_sensor]["attributes"] = {
            "detailedForecast": [
                {"period_start": (sunrise + timedelta(minutes=30 * i)).isoformat(), "pv_estimate": 9.0}
                for i in range(period_count)
            ],
        }

    async def decision(self, clock, ha, optimizer, value, *, trusted=True):
        # Each decision sees independently reported, current fake HA state.
        clock.elapsed += 1.0
        cfg = optimizer.cfg
        ha.plant[cfg.forecast_today_sensor] = str(value)
        state = await optimizer._read_state()
        if not trusted:
            state.forecast_today_observation_trusted = False
            state.morning_daily_pv_forecast_kwh.clear()
        with patch.object(optimizer, "_optimizer_import_topup_summary_today", return_value={}):
            decision = optimizer._decide(state)
        return state, decision

    def assert_policy(self, policy, decision, expected):
        if policy == "dump":
            self.assertEqual(expected, decision.morning_dump_active)
            if expected:
                self.assertEqual(BATTERY_EXPORT, decision.export_intent)
                self.assertEqual("morning_dump", decision.trace_values["battery_export_final_owner"])
        else:
            self.assertEqual(expected, decision.morning_slow_charge_active)
            if expected:
                self.assertEqual(MODE_MAX_SELF, decision.ems_mode)
                self.assertEqual("morning_slow", decision.trace_values["ess_charge_limit_owner"])

    def test_zero_default_preserves_each_morning_policy_with_untrusted_daily_total(self):
        self.assertEqual(0.0, Settings.model_fields["morning_min_daily_pv_forecast_kwh"].default)

        async def run(policy):
            clock, ha, optimizer = self.scenario(policy, morning_min_daily_pv_forecast_kwh=0.0)
            with clock.active():
                _, decision = await self.decision(clock, ha, optimizer, 99.9, trusted=False)
                self.assert_policy(policy, decision, True)

        for policy in ("dump", "slow"):
            with self.subTest(policy=policy):
                asyncio.run(run(policy))

    def test_floor_includes_equality_and_requires_a_trusted_daily_total(self):
        async def run(policy):
            clock, ha, optimizer = self.scenario(policy)
            with clock.active():
                for value, trusted, eligible in (
                    (99.9, True, False), ("unavailable", True, False),
                    (101.0, False, False), (100.0, True, True), (101.0, True, True),
                ):
                    with self.subTest(value=value, trusted=trusted):
                        _, decision = await self.decision(clock, ha, optimizer, value, trusted=trusted)
                        self.assert_policy(policy, decision, eligible)

        for policy in ("dump", "slow"):
            with self.subTest(policy=policy):
                asyncio.run(run(policy))

    def test_recent_yesterday_report_cannot_supply_todays_floor(self):
        async def run(policy):
            clock, ha, optimizer = self.scenario(policy, hvac_solar_forecast_max_age_seconds=86400.0)
            cfg = optimizer.cfg
            today_entity = cfg.forecast_today_sensor
            ha.telemetry.remove(today_entity)
            ha._report(today_entity, "110", -12 * 3600.0)
            ha.plant[cfg.forecast_tomorrow_sensor] = "130"
            with clock.active():
                state, stale_calendar = await self.decision(clock, ha, optimizer, 110.0)
                self.assertTrue(state.forecast_today_observation_trusted)
                day = clock.BASE.date().isoformat()
                self.assertNotIn(day, state.morning_daily_pv_forecast_kwh)
                self.assert_policy(policy, stale_calendar, False)

                # Complete calendar-day detail can corroborate the old aggregate.
                midnight = clock.BASE.replace(hour=0)
                detail = [
                    {
                        "period_start": (midnight + timedelta(minutes=30 * i)).isoformat(),
                        "pv_estimate": 10.0 if 14 <= i < 36 else 0.0,
                    }
                    for i in range(48)
                ]
                attrs = ha.states[today_entity]["attributes"]
                original_detail = attrs["detailedForecast"]
                attrs["detailedForecast"] = detail
                state, corroborated = await self.decision(clock, ha, optimizer, 110.0)
                self.assertEqual(110.0, state.morning_daily_pv_forecast_kwh.get(day))
                self.assert_policy(policy, corroborated, True)

                ha._report(today_entity, "110", clock.elapsed + 60.0)
                state, future_report = await self.decision(clock, ha, optimizer, 110.0)
                self.assertNotIn(day, state.morning_daily_pv_forecast_kwh)
                self.assert_policy(policy, future_report, False)

                ha.telemetry.add(today_entity)
                state, conflicting_detail = await self.decision(clock, ha, optimizer, 111.0)
                self.assertTrue(state.forecast_today_observation_trusted)
                self.assertNotIn(day, state.morning_daily_pv_forecast_kwh)
                self.assert_policy(policy, conflicting_detail, False)

                ha.telemetry.remove(today_entity)
                ha._report(today_entity, "110", -12 * 3600.0)
                del detail[3]
                state, missing_detail = await self.decision(clock, ha, optimizer, 110.0)
                self.assertNotIn(day, state.morning_daily_pv_forecast_kwh)
                self.assert_policy(policy, missing_detail, False)

                attrs["detailedForecast"] = original_detail
                ha.telemetry.add(today_entity)
                _, current_calendar = await self.decision(clock, ha, optimizer, 110.0)
                self.assert_policy(policy, current_calendar, True)

        for policy in ("dump", "slow"):
            with self.subTest(policy=policy):
                asyncio.run(run(policy))

    def test_preview_and_failed_application_do_not_admit_a_continuation(self):
        async def run(policy):
            clock, ha, optimizer = self.scenario(policy)
            with clock.active():
                await self.decision(clock, ha, optimizer, 100.0)
                _, below_without_apply = await self.decision(clock, ha, optimizer, 99.9)
                self.assert_policy(policy, below_without_apply, False)

                state, entry = await self.decision(clock, ha, optimizer, 100.0)
                self.assert_policy(policy, entry, True)
                for result in (
                    _ActuatorApplicationResult(succeeded=False, error="simulated write failure"),
                    _ActuatorApplicationResult(succeeded=True),
                ):
                    with patch.object(optimizer, "_apply_with_msc_proof", return_value=result):
                        await optimizer._apply(state, entry)
                    _, below_after_failure = await self.decision(clock, ha, optimizer, 99.9)
                    self.assert_policy(policy, below_after_failure, False)

        for policy in ("dump", "slow"):
            with self.subTest(policy=policy):
                asyncio.run(run(policy))

    def test_automatic_completion_admits_only_the_current_solar_day(self):
        async def run(policy):
            clock, ha, optimizer = self.scenario(policy)
            with clock.active():
                state, entry = await self.decision(clock, ha, optimizer, 100.0)
                self.assert_policy(policy, entry, True)
                result = await optimizer._apply(state, entry)
                self.assertTrue(result.automatic_application_completed, result.error)

                _, below_floor = await self.decision(clock, ha, optimizer, 99.9)
                self.assert_policy(policy, below_floor, True)
                _, daily_total_untrusted = await self.decision(clock, ha, optimizer, 99.9, trusted=False)
                self.assert_policy(policy, daily_total_untrusted, True)

                # Advance the civil day while keeping the fake report clock bounded.
                clock.BASE += timedelta(days=1)
                self.configure_day(policy, optimizer, ha, clock.BASE)
                _, next_day = await self.decision(clock, ha, optimizer, 99.9)
                self.assert_policy(policy, next_day, False)
                _, new_entry = await self.decision(clock, ha, optimizer, 100.0)
                self.assert_policy(policy, new_entry, True)

        for policy in ("dump", "slow"):
            with self.subTest(policy=policy):
                asyncio.run(run(policy))

    def test_completed_high_tier_preemption_requires_fresh_forecast_for_reentry(self):
        async def run(policy):
            clock, ha, optimizer = self.scenario(policy)
            with clock.active():
                state, entry = await self.decision(clock, ha, optimizer, 100.0)
                result = await optimizer._apply(state, entry)
                self.assertTrue(result.automatic_application_completed, result.error)

                fit_entity = optimizer.cfg.feedin_sensor
                morning_fit = ha.plant[fit_entity]
                ha.plant[fit_entity] = "1.10"
                state, high = await self.decision(clock, ha, optimizer, 99.9)
                self.assertTrue(high.trace_values["morning_preempted"])
                self.assertEqual("high_price", high.trace_values["battery_export_final_owner"])
                self.assert_policy(policy, high, False)
                result = await optimizer._apply(state, high)
                self.assertTrue(result.automatic_application_completed, result.error)

                ha.plant[fit_entity] = morning_fit
                _, blocked = await self.decision(clock, ha, optimizer, 99.9)
                self.assert_policy(policy, blocked, False)
                _, fresh_entry = await self.decision(clock, ha, optimizer, 100.0)
                self.assert_policy(policy, fresh_entry, True)

        for policy in ("dump", "slow"):
            with self.subTest(policy=policy):
                asyncio.run(run(policy))

    def test_applied_dump_continues_after_local_sunrise_advances(self):
        async def run():
            clock, ha, optimizer = self.scenario("dump")
            with clock.active():
                state, entry = await self.decision(clock, ha, optimizer, 100.0)
                result = await optimizer._apply(state, entry)
                self.assertTrue(result.automatic_application_completed, result.error)

                clock.BASE += timedelta(hours=1, minutes=2)
                sun_entity = optimizer.cfg.sun_entity
                ha.plant[sun_entity] = "above_horizon"
                ha.states[sun_entity]["attributes"]["next_rising"] = (
                    clock.BASE.replace(minute=1) + timedelta(days=1)
                ).isoformat()
                _, after_sunrise = await self.decision(clock, ha, optimizer, 99.9)
                self.assert_policy("dump", after_sunrise, True)

        asyncio.run(run())

    def test_applied_dump_requires_current_pv_first_and_positive_export_limit(self):
        async def run(interruption):
            clock, ha, optimizer = self.scenario("dump")
            cfg = optimizer.cfg
            with clock.active():
                state, entry = await self.decision(clock, ha, optimizer, 100.0)
                result = await optimizer._apply(state, entry)
                self.assertTrue(result.automatic_application_completed, result.error)

                if interruption == "mode":
                    ha.plant[cfg.ems_mode_select] = MODE_CMD_DISCHARGE_ESS
                else:
                    ha.plant[cfg.grid_export_limit] = "0.01"
                state, blocked = await self.decision(clock, ha, optimizer, 99.9)
                if interruption == "mode":
                    self.assertTrue(state.ems_mode_observed)
                    self.assertEqual(MODE_CMD_DISCHARGE_ESS, state.current_ems_mode)
                else:
                    self.assertTrue(state.current_export_limit_observed)
                    self.assertEqual(0.01, state.current_export_limit)
                self.assert_policy("dump", blocked, False)

        for interruption in ("mode", "export_limit"):
            with self.subTest(interruption=interruption):
                asyncio.run(run(interruption))

    def test_failed_reapplication_retires_an_existing_continuation(self):
        async def run(policy):
            clock, ha, optimizer = self.scenario(policy)
            with clock.active():
                state, entry = await self.decision(clock, ha, optimizer, 100.0)
                result = await optimizer._apply(state, entry)
                self.assertTrue(result.automatic_application_completed, result.error)

                state, continuation = await self.decision(clock, ha, optimizer, 99.9)
                self.assert_policy(policy, continuation, True)
                interrupted = _ActuatorApplicationResult(succeeded=False, transition_pending=True)
                with patch.object(optimizer, "_apply_with_msc_proof", return_value=interrupted):
                    await optimizer._apply(state, continuation)

                _, blocked = await self.decision(clock, ha, optimizer, 99.9)
                self.assert_policy(policy, blocked, False)

        for policy in ("dump", "slow"):
            with self.subTest(policy=policy):
                asyncio.run(run(policy))

    def test_completed_grid_import_does_not_make_eligible_slow_the_charge_owner(self):
        async def run():
            clock, ha, optimizer = self.scenario("slow")
            with clock.active():
                price_entity = optimizer.cfg.price_sensor
                morning_price = ha.plant[price_entity]
                ha.plant[price_entity] = "-0.35"
                state, charging = await self.decision(clock, ha, optimizer, 100.0)
                self.assertTrue(charging.morning_slow_charge_active)
                self.assertEqual("grid_import", charging.trace_values["ess_charge_limit_owner"])
                result = await optimizer._apply(state, charging)
                self.assertTrue(result.automatic_application_completed, result.error)

                ha.plant[price_entity] = morning_price
                _, below_floor = await self.decision(clock, ha, optimizer, 99.9)
                self.assert_policy("slow", below_floor, False)

        asyncio.run(run())

    def test_meeting_forecast_floor_leaves_existing_soc_and_price_gates(self):
        async def run(policy):
            clock, ha, optimizer = self.scenario(policy, morning_slow_charge_min_feedin_price=0.10)
            with clock.active():
                if policy == "dump":
                    ha.plant[optimizer.cfg.battery_soc_sensor] = "15"
                else:
                    ha.plant[optimizer.cfg.feedin_sensor] = "0.05"
                _, decision = await self.decision(clock, ha, optimizer, 100.0)
                self.assert_policy(policy, decision, False)

        for policy in ("dump", "slow"):
            with self.subTest(policy=policy):
                asyncio.run(run(policy))

    def test_evening_boost_keeps_its_separate_tomorrow_threshold(self):
        optimizer = self.fixture.optimizer(
            evening_boost_enabled=True,
            evening_boost_min_tomorrow_forecast_kwh=80.0,
            morning_min_daily_pv_forecast_kwh=100.0,
        )
        optimizer._tz = timezone.utc
        evening = datetime(2026, 1, 15, 20, tzinfo=timezone.utc)
        state = SolarState(battery_soc=85.0, forecast_today_kwh=25.0, forecast_tomorrow_kwh=85.0)
        self.assertTrue(optimizer._evening_export_boost_active(
            state, evening.timestamp(), (evening - timedelta(hours=1)).timestamp(),
            sunrise_soc_target=60.0, bat_fill_need_kwh=20.0,
        ))
