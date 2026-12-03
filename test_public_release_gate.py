import unittest
from datetime import datetime, timezone

from ops.public.check_release import blockers


class ReleaseGate(unittest.TestCase):
    def sample(self):
        return {"hostname":"transcribe.r3dth3ging3rlabs.com",
                "candidate_sha":"a"*64, "qualified_sha":"a"*64,
                "qualification_completed_utc":"2026-12-03T05:00:00Z",
                "gpu_profile":"isolated-tested", "mixed_soak_minutes":60,
                "mixed_repeats":3,"p95_observation_count":20,
                "gates":dict.fromkeys(("browser","isolation","retention","restore","mixed_load",
                  "operator_freeze","emergency_unroute","trusted_ingress","mobile","approval"),True)}

    def test_missing_and_underqualified_evidence_fail_closed(self):
        self.assertTrue(blockers({}))
        info=self.sample()
        info.update(mixed_soak_minutes=59,p95_observation_count=2,qualified_sha="b"*64)
        self.assertEqual({"mixed_soak","sampling","artifact_mismatch"},set(blockers(info)))

    def test_complete_matching_manifest(self):
        self.assertEqual([],blockers(self.sample()))

    def test_strings_are_not_approvals(self):
        info=self.sample()
        info["gates"]["approval"]="yes"
        self.assertIn("gate_approval",blockers(info))