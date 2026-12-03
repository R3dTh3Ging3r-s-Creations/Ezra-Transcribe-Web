import sqlite3
import unittest

from public_admission import AdmissionError, PublicAdmission, PublicPolicy


class PublicAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.total = 30 * 1024**3
        self.free = 20 * 1024**3
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.admission = PublicAdmission(PublicPolicy(), clock=lambda: self.now,
                                         disk_snapshot=lambda: (self.total, self.free))
        self.db.execute("BEGIN IMMEDIATE")
        self.admission.init_schema(self.db)
        self.admission.set_intake_mode(self.db, "open")

    def reserve(self, name, size=123456):
        return self.admission.reserve_upload(self.db, name, "upload-" + name, size)

    def lease(self, name):
        return self.admission.claim_transfer(self.db, name, "upload-" + name)

    def test_open_requires_operator_action(self):
        self.db.execute("DELETE FROM admission_intake")
        self.admission.init_schema(self.db)
        with self.assertRaisesRegex(AdmissionError, "intake_paused"):
            self.reserve("a")

    def test_lease_count_and_exact_deadline(self):
        for name in "abcde":
            self.reserve(name)
        for name in "abcd":
            self.lease(name)
        self.now += 599
        with self.assertRaisesRegex(AdmissionError, "transfer_capacity"):
            self.lease("e")
        self.now += 1
        self.lease("e")

    def test_spool_count_does_not_evade_per_workspace_or_evict(self):
        self.reserve("a")
        with self.assertRaisesRegex(AdmissionError, "workspace_upload_capacity"):
            self.admission.reserve_upload(self.db, "a", "different", 50)
        for number in range(11):
            self.reserve(str(number))
        with self.assertRaisesRegex(AdmissionError, "upload_capacity"):
            self.reserve("z")
        self.lease("a")

    def test_only_new_committed_offset_renews_lease(self):
        self.reserve("a")
        self.lease("a")
        self.now += 200
        self.admission.mark_progress(self.db, "a", "upload-a", 123)
        self.now += 199
        self.admission.mark_progress(self.db, "a", "upload-a", 123)
        self.now += 401
        with self.assertRaisesRegex(AdmissionError, "transfer_required"):
            self.admission.mark_progress(self.db, "a", "upload-a", 200)
        self.lease("a")
        self.assertEqual(self.admission.upload_offset(self.db, "a", "upload-a"), 123)

    def test_drain_is_bounded_and_reopen_reacquires_exact_offset(self):
        for name in "abc":
            self.reserve(name)
        self.lease("a")
        self.admission.mark_progress(self.db, "a", "upload-a", 20)
        self.lease("b")
        drain = self.admission.set_intake_mode(self.db, "drain")
        self.now += 100
        self.assertEqual(self.admission.set_intake_mode(self.db, "drain"), drain)
        with self.assertRaisesRegex(AdmissionError, "intake_paused"):
            self.lease("c")
        self.admission.mark_progress(self.db, "b", "upload-b", 123456)
        self.admission.accept_work(self.db, "b", "upload-b", "job-b")
        self.now = drain
        with self.assertRaisesRegex(AdmissionError, "intake_paused"):
            self.lease("a")
        self.admission.set_intake_mode(self.db, "open")
        self.lease("a")
        self.assertEqual(self.admission.upload_offset(self.db, "a", "upload-a"), 20)
        with self.assertRaisesRegex(AdmissionError, "upload_not_found"):
            self.admission.claim_transfer(self.db, "different", "upload-a")
        self.admission.mark_progress(self.db, "a", "upload-a", 123456)
        expected = self.admission.accept_work(self.db, "a", "upload-a", "job-a")
        self.assertEqual(expected, self.admission.accept_work(self.db, "a", "upload-a", "job-a"))

    def test_full_work_preserves_spool_and_replay_does_not_consume_slot(self):
        for name in "abcde":
            self.reserve(name)
        for name in "abcd":
            self.lease(name)
            self.admission.mark_progress(self.db, name, "upload-" + name, 123456)
        for name in "abc":
            self.admission.accept_work(self.db, name, "upload-" + name, "job-" + name)
        with self.assertRaisesRegex(AdmissionError, "work_capacity"):
            self.admission.accept_work(self.db, "d", "upload-d", "job-d")
        self.assertEqual(self.admission.upload_offset(self.db, "d", "upload-d"), 123456)
        self.admission.release_work(self.db, "a", "job-a")
        self.admission.accept_work(self.db, "d", "upload-d", "job-d")
        self.lease("e")

    def test_disk_counts_remaining_reservations_and_checks_safe_free_floor(self):
        baseline = max(5 * 1024**3, self.total // 5)
        self.free = baseline + 876543
        self.reserve("a", 600000)
        with self.assertRaisesRegex(AdmissionError, "low_space"):
            self.reserve("b", 300000)
        with self.assertRaisesRegex(AdmissionError, "upload_size_limit"):
            self.reserve("c", self.admission.policy.max_upload_bytes + 1)

    def test_movie_profile_keeps_bounded_transport_and_global_upload_budget(self):
        policy = self.admission.policy
        gib = 1024**3
        self.assertEqual((policy.max_upload_bytes, policy.max_duration_seconds), (4 * gib, 10800))
        self.assertEqual(policy.chunk_bytes, 4 * 1024**2)
        self.assertGreater(policy.scratch_bytes_per_work, policy.max_duration_seconds * 32000 + 4096)
        self.reserve("first", 4 * gib)
        self.reserve("second", 4 * gib)
        with self.assertRaisesRegex(AdmissionError, "upload_capacity"):
            self.reserve("third", 1)
        self.admission.release_upload(self.db, "first", "upload-first")
        self.reserve("third", 4 * gib)
        with self.assertRaisesRegex(AdmissionError, "upload_size_limit"):
            self.reserve("oversize", 4 * gib + 1)

    def test_worker_deadlines_do_not_reset_on_replay(self):
        self.reserve("a")
        self.lease("a")
        self.admission.mark_progress(self.db, "a", "upload-a", 123456)
        self.admission.accept_work(self.db, "a", "upload-a", "job-a")
        self.now += 300
        first = self.admission.start_work(self.db, "job-a")
        self.now += 150
        self.assertEqual(self.admission.start_work(self.db, "job-a"), first)
        with self.assertRaisesRegex(AdmissionError, "work_deadline"):
            self.now = first.run_until
            self.admission.start_work(self.db, "job-a")

    def test_expired_partial_cannot_reacquire(self):
        self.reserve("a")
        self.now += 24 * 3600
        with self.assertRaisesRegex(AdmissionError, "upload_not_found"):
            self.lease("a")

    def test_finish_reacquires_for_fully_received_dormant_spool_only_after_reopen(self):
        self.reserve("a")
        self.lease("a")
        self.admission.mark_progress(self.db, "a", "upload-a", 123456)
        self.admission.set_intake_mode(self.db, "drain")
        self.now += 601
        with self.assertRaisesRegex(AdmissionError, "intake_paused"):
            self.admission.accept_work(self.db, "a", "upload-a", "job-a")
        self.admission.set_intake_mode(self.db, "open")
        one = self.admission.accept_work(self.db, "a", "upload-a", "job-a")
        self.assertEqual(self.admission.accept_work(self.db, "a", "upload-a", "job-a"), one)

    def test_policy_validation(self):
        for settings in ({"queue_seconds": 0}, {"max_upload_bytes": 0}, {"max_leases": 13},
                         {"partial_absolute_seconds": 1}, {"guest_idle_seconds": 1},
                         {"disk_reserve_percent": 99}, {"run_seconds": float("nan")}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                PublicPolicy(**settings)


if __name__ == "__main__":
    unittest.main()
