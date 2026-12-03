import unittest

import public_retention as retention


class ManualClock:
    def __init__(self, wall=10_000, monotonic=80, floor=None):
        self.wall = wall
        self.monotonic = monotonic
        self.synced = True
        self.floor = floor
        self.writes = []

    def save(self, value):
        self.writes.append(value)
        if self.floor is None or value > self.floor:
            self.floor = value

    def clock(self):
        return retention.TrustedClock(
            now_wall=lambda: self.wall,
            now_monotonic=lambda: self.monotonic,
            is_synchronized=lambda: self.synced,
            read_floor=lambda: self.floor,
            save_floor=self.save,
        )


class RetentionPolicyTests(unittest.TestCase):
    def test_result_deadline_does_not_depend_on_last_access(self):
        rule = retention.RetentionPolicy(result_ttl_seconds=300)
        deadline = rule.deadline(1200)
        self.assertEqual(deadline, 1500)
        self.assertFalse(rule.result_expired(deadline, 1499))
        self.assertTrue(rule.result_expired(deadline, 1500))
        self.assertTrue(rule.result_expired(deadline, 1501))
        self.assertFalse(rule.result_expired(None, 1501))

    def test_partial_cutoff_uses_durable_progress_and_absolute_cap(self):
        rule = retention.RetentionPolicy(partial_idle_seconds=90, partial_max_seconds=200)
        self.assertEqual(rule.partial_deadline(2000, 2010), 2100)
        self.assertFalse(rule.partial_expired(2000, 2010, 2099))
        self.assertTrue(rule.partial_expired(2000, 2010, 2100))
        self.assertEqual(rule.partial_deadline(2000, 2190), 2200)
        self.assertTrue(rule.partial_expired(2000, 2199, 2200))

    def test_policy_values_reach_existing_store_setting_names(self):
        rule = retention.RetentionPolicy(partial_idle_seconds=90, partial_max_seconds=200, result_ttl_seconds=50)
        self.assertEqual(rule.partial_absolute_seconds, 200)
        self.assertEqual(rule.result_seconds, 50)

    def test_bad_settings_cannot_be_applied(self):
        for kwargs in ({"partial_idle_seconds":0},
                       {"result_ttl_seconds":True},
                       {"partial_idle_seconds":300,"partial_max_seconds":200},
                       {"sweep_seconds":301,"overdue_seconds":300}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                retention.RetentionPolicy(**kwargs)


class TrustedClockTests(unittest.TestCase):
    def test_backward_restart_stays_closed_until_persisted_floor(self):
        time = ManualClock(wall=10_000, floor=10_002)
        clock = time.clock()
        with self.assertRaises(retention.ClockUnavailable):
            clock.now_utc()
        self.assertEqual(time.writes, [])
        time.wall = 10_002
        time.monotonic += 2
        self.assertEqual(clock.now_utc(), 10_002)

    def test_unsynchronized_forward_samples_do_not_poison_floor(self):
        time = ManualClock()
        clock = time.clock()
        self.assertEqual(clock.now_utc(), 10_000)
        time.wall = 45_000
        time.monotonic += 1
        time.synced = False
        with self.assertRaises(retention.ClockUnavailable):
            clock.now_utc()
        self.assertEqual(time.writes, [10_000])
        time.wall = 10_002
        time.monotonic += 1
        time.synced = True
        self.assertEqual(clock.now_utc(), 10_002)

    def test_synchronized_single_forward_jump_still_needs_revalidation(self):
        time = ManualClock()
        clock = time.clock()
        clock.now_utc()
        time.wall = 45_000
        time.monotonic += 1
        with self.assertRaises(retention.ClockUnavailable):
            clock.now_utc()
        self.assertEqual(time.floor, 10_000)
        clock = time.clock()  # fresh process with a new host sync check
        self.assertEqual(clock.now_utc(), 45_000)

    def test_backward_even_within_skew_is_never_returned(self):
        time = ManualClock()
        clock = time.clock()
        clock.now_utc()
        time.wall -= .1
        time.monotonic += .1
        with self.assertRaises(retention.ClockUnavailable):
            clock.now_utc()
        self.assertEqual(time.floor, 10_000)

    def test_long_uptime_does_not_hide_a_sudden_forward_step(self):
        time = ManualClock()
        clock = time.clock()
        clock.now_utc()
        time.wall += 604_800
        time.monotonic += 604_800
        clock.now_utc()
        time.wall += 31
        time.monotonic += 1
        with self.assertRaises(retention.ClockUnavailable):
            clock.now_utc()
        self.assertEqual(time.floor, 614800)

    def test_bad_samples_and_persistence_failure_fail_closed(self):
        time = ManualClock()
        time.wall = float("inf")
        with self.assertRaises(retention.ClockUnavailable):
            time.clock().now_utc()
        def broken(_):
            raise OSError("unavailable store")
        time.wall = 10_000
        clock = retention.TrustedClock(
            now_wall=lambda: time.wall, now_monotonic=lambda: time.monotonic,
            is_synchronized=lambda: True, read_floor=lambda: None, save_floor=broken,
        )
        with self.assertRaises(retention.ClockUnavailable):
            clock.now_utc()


class SweepFixture:
    def __init__(self):
        self.calls = []
        self.response = {"pending": 0}
        self.error = None

    def sweep(self, now_utc, limit=32):
        self.calls.append((now_utc, limit))
        if self.error:
            raise self.error
        return self.response


class CleanupDispatcherTests(unittest.TestCase):
    def test_unsafe_time_does_not_touch_store(self):
        time = ManualClock()
        time.synced = False
        store = SweepFixture()
        dispatcher = retention.CleanupDispatcher(store, time.clock())
        report = dispatcher.run_once()
        self.assertEqual(report["status"], "clock_unavailable")
        self.assertTrue(report["hold_intake"])
        self.assertEqual(store.calls, [])

    def test_retention_overdue_and_dispatch_recovery_without_guest_io(self):
        time = ManualClock()
        store = SweepFixture()
        store.response = {"pending": 1, "oldest_pending_at": 9100}
        dispatcher = retention.CleanupDispatcher(store, time.clock(), batch_limit=7)
        report = dispatcher.run_once()
        self.assertEqual(store.calls, [(10000, 7)])
        self.assertEqual(report["status"], "overdue")
        self.assertTrue(report["hold_intake"])
        store.error = OSError("synthetic retry")
        self.assertEqual(dispatcher.run_once()["status"], "store_unavailable")
        self.assertTrue(dispatcher.hold_intake)
        store.error = None
        store.response = {"pending": 0}
        report = dispatcher.run_once()
        self.assertEqual(report["status"], "ok")
        self.assertFalse(report["hold_intake"])

    def test_busy_wal_cannot_report_cleanup_complete(self):
        time, store = ManualClock(), SweepFixture()
        store.response = {"pending": 0, "checkpoint_busy": True}
        dispatcher = retention.CleanupDispatcher(store, time.clock())
        self.assertEqual(dispatcher.run_once()["status"], "storage_hygiene_pending")
        self.assertTrue(dispatcher.hold_intake)
        store.response = {"pending": 0, "checkpoint_busy": False}
        self.assertEqual(dispatcher.run_once()["status"], "ok")
        self.assertFalse(dispatcher.hold_intake)

    def test_service_loop_sweeps_at_start_and_each_scheduled_tick(self):
        time, store = ManualClock(), SweepFixture()

        class TwoTicks:
            def __init__(self):
                self.waits = []
            def is_set(self):
                return False
            def wait(self, seconds):
                self.waits.append(seconds)
                time.wall += seconds
                time.monotonic += seconds
                return len(self.waits) == 2

        stop = TwoTicks()
        retention.CleanupDispatcher(store, time.clock()).serve(stop)
        self.assertEqual(stop.waits, [300, 300])
        self.assertEqual(store.calls, [(10000, 32), (10300, 32)])


if __name__ == "__main__":
    unittest.main()
