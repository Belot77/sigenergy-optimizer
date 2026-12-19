"""Control ownership, expiry and bookkeeping during an accepted export increase."""
import asyncio
import unittest
from unittest.mock import patch

import test_nonblocking_discharge_confirmation as support


class DischargeConfirmationTransactions(unittest.TestCase):
    def setUp(self):
        self.rig = support.NonblockingDischargeConfirmationTests()
        self.rig.setUp()
        self.addCleanup(self.rig.doCleanups)

    def test_run_now_and_config_cannot_split_confirmation_or_commit_it_early(self):
        async def run():
            r = self.rig
            r.configure()
            opt, ha, clock = r.opt, r.ha, r.clock
            observed = asyncio.Event()
            resume = asyncio.Event()
            original = ha.bulk_states

            async def hold(entities):
                if clock.elapsed >= 3 and not observed.is_set():
                    observed.set()
                    await resume.wait()
                return await original(entities)

            async def configure():
                async with opt.configuration_transaction():
                    self.assertIsNotNone(opt.last_decision)

            ha.bulk_states = hold
            ledger = opt._import_topup_ledger
            with clock.active(), patch.object(type(ledger), "invalidate", autospec=True) as invalidate:
                first = asyncio.create_task(opt._tick())
                await observed.wait()
                self.assertFalse(opt._control_lock.locked())
                self.assertIsNone(opt.last_decision)
                self.assertEqual(["pending"], [status for status, _ in r.outcomes])
                opt._handle_notifications.assert_not_awaited()
                opt._accumulate_history.assert_not_called()
                self.assertFalse(any(c.args[-1] == "application_not_confirmed" for c in invalidate.call_args_list))
                second = asyncio.create_task(opt.run_once())
                settings = asyncio.create_task(configure())
                await clock.real_sleep(0)
                self.assertFalse(second.done())
                self.assertFalse(settings.done())
                self.assertEqual(len(r.decisions), 1)
                resume.set()
                await asyncio.gather(first, second, settings)
                r.assert_single_target()
                self.assertEqual([status for status, _ in r.outcomes], ["pending", "confirmed", None])
                self.assertEqual(opt._handle_notifications.await_count, 2)
                self.assertEqual(opt._accumulate_history.call_count, 2)

        asyncio.run(run())

    def test_queued_block_interrupts_final_read_before_any_old_write(self):
        async def run():
            r = self.rig
            r.configure()
            opt, ha, clock = r.opt, r.ha, r.clock
            original = ha.get_state_report_metadata
            queued = []
            interrupted = []
            after_queue = []
            original_number = ha.set_number

            async def track_writer(entity, value):
                if queued:
                    after_queue.append(asyncio.current_task())
                return await original_number(entity, value)

            async def pause_final(entities):
                if opt._confirmation_read is asyncio.current_task() and not queued:
                    queued.append(asyncio.create_task(opt.apply_manual_mode(opt.cfg.block_flow_option)))
                    try:
                        await clock.real_sleep(0)
                        self.fail("Block did not interrupt the outstanding confirmation read")
                    except asyncio.CancelledError:
                        interrupted.append(clock.elapsed)
                        raise
                return await original(entities)

            ha.get_state_report_metadata = pause_final
            ha.set_number = track_writer
            with clock.active():
                await opt._tick()
                self.assertTrue(queued)
                await queued[0]
            self.assertEqual(interrupted, [4.2])
            self.assertEqual(opt._manual_mode_override, opt.cfg.block_flow_option)
            self.assertIsNone(opt._confirmation_read)
            self.assertEqual(r.outcomes[-1][0], "superseded")
            # Block can itself request house-serving discharge under MSC.
            self.assertTrue(after_queue)
            self.assertEqual(set(after_queue), {queued[0]})

        asyncio.run(run())

    def test_transient_read_failure_or_reconnect_requires_restrictive_recheck(self):
        async def run(case):
            r = self.rig
            r.configure()
            ha, opt, clock = r.ha, r.opt, r.clock
            original = ha.bulk_states
            fired = []

            async def unstable(entities):
                if clock.elapsed >= 3 and not fired:
                    fired.append(clock.elapsed)
                    if case == "read":
                        raise TimeoutError
                    if case == "reconnect":
                        opt.on_ws_disconnect()
                        opt.on_ws_connect()
                    if case == "late":
                        await clock.sleep(3.1)
                return await original(entities)

            ha.bulk_states = unstable
            await r.tick()
            self.assertEqual(fired, [3.0])
            r.assert_closed(by=6.1 if case == "late" else 3.0)
            self.assertEqual(r.outcomes[-1][0], "expired" if case == "late" else "rejected")

        for case in ("read", "reconnect", "late"):
            with self.subTest(case=case):
                asyncio.run(run(case))

    def test_cancellation_never_spawns_a_future_dispatch(self):
        async def run():
            r = self.rig
            r.configure()
            ha, opt, clock = r.ha, r.opt, r.clock
            original = ha.bulk_states

            async def cancel(entities):
                if clock.elapsed >= 3:
                    raise asyncio.CancelledError
                return await original(entities)

            ha.bulk_states = cancel
            with self.assertRaises(asyncio.CancelledError):
                await r.tick()
            self.assertFalse(opt._control_lock.locked())
            self.assertFalse(opt._cycle_lock.locked())
            self.assertIsNone(opt._discharge_resume)
            self.assertIsNone(opt._discharge_watch)
            self.assertIsNone(opt.last_decision)
            self.assertFalse(ha.ess_dispatch_evidence)
            r.assert_single_target()

        asyncio.run(run())

    def test_recalculation_error_closes_and_preserves_pending_trace(self):
        r = self.rig
        r.configure()
        opt = r.opt
        fixed = opt._decide
        record = opt._record_application_trace

        def real_trace(*args, **kwargs):
            record(*args, **kwargs)
            type(opt)._record_application_trace(opt, *args, **kwargs)

        def fail_second(state):
            if r.decisions:
                raise ValueError("invalid refreshed input")
            return fixed(state)

        opt._record_application_trace = real_trace
        opt._decide = fail_second
        asyncio.run(r.tick())
        r.assert_closed(by=6.0)
        terminal, pending = list(opt._decision_trace)[:2]
        self.assertEqual(pending["values"]["discharge_confirmation"], "pending")
        self.assertEqual(pending["application"]["status"], "pending")
        self.assertEqual(terminal["values"]["discharge_confirmation"], "rejected")
        self.assertTrue(terminal["application"]["fallback_attempted"])

    def test_demand_report_retains_its_existing_age_limit(self):
        r = self.rig
        r.configure()
        r.ha.telemetry.discard(r.cfg.demand_window_sensor)
        r.set_before_request(r.cfg.demand_window_sensor, "on", at=-180.)
        asyncio.run(r.tick())
        self.assertEqual(r.outcomes[-1][0], "confirmed")
        r.assert_single_target()

    def test_newer_request_for_identical_target_supersedes_old_proof(self):
        r = self.rig
        r.configure()
        original = r.ha.bulk_states
        export = r.cfg.grid_export_limit

        async def replace_request(entities):
            if r.clock.elapsed >= 3.3:
                r.opt._number_settlement_requests[export] = (r.TARGET, r.clock.at(3.2).timestamp(), True)
            return await original(entities)

        r.ha.bulk_states = replace_request
        asyncio.run(r.tick())
        self.assertEqual(r.outcomes[-1][0], "superseded")
        self.assertFalse(r.ha.ess_dispatch_evidence)
        self.assertFalse([entry for entry in r.ha.requests if entry[0] >= 3.3])
        self.assertIsNone(r.opt.last_decision)
