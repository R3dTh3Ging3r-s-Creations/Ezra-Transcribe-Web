import tempfile
import unittest
from pathlib import Path

from public_launch import load_settings, validate_marker


class PublicLaunchTests(unittest.TestCase):
    def test_production_refuses_missing_identity_and_non_https_origin(self):
        with self.assertRaises(ValueError):
            load_settings({})
        with self.assertRaises(ValueError):
            load_settings({"EZRA_PUBLIC_ORIGIN":"http://example.test"})

    def test_public_marker_requires_explicit_new_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                validate_marker(root)
            (root / ".ezra-public-root").write_bytes(b"ezra-public-v1\n")
            validate_marker(root)
            (root / "jobs.sqlite3").touch()
            with self.assertRaises(ValueError):
                validate_marker(root)

    def test_policy_uses_explicit_bounded_operator_overrides(self):
        from public_launch import load_policy
        p = load_policy({"EZRA_PUBLIC_MAX_UPLOAD_BYTES":"104857600",
                         "EZRA_PUBLIC_MAX_DURATION_SECONDS":"900",
                         "EZRA_PUBLIC_RESULT_SECONDS":"172800"})
        self.assertEqual((p.max_upload_bytes,p.max_duration_seconds,p.result_seconds),(104857600,900,172800))
        with self.assertRaises(ValueError):
            load_policy({"EZRA_PUBLIC_CHUNK_BYTES":"16777216"})
        with self.assertRaises(ValueError):
            load_policy({"EZRA_PUBLIC_RESULT_SECONDS":"-1"})
    def test_clock_loss_reconciles_owned_attempt_before_next_job(self):
        import threading
        from unittest.mock import Mock, patch
        from public_launch import run_worker
        from public_retention import ClockUnavailable
        stop,error=threading.Event(),threading.Event()
        order=[]
        store=Mock()
        store.recover.side_effect=lambda:order.append("recover")
        def process(*_):
            order.append("process")
            if order==["process"]:
                raise ClockUnavailable("fixture")
            stop.set()
            return True
        with patch("public_launch.process_one",side_effect=process):
            run_worker(store,None,stop,error,retry_seconds=0)
        self.assertEqual(["process","recover","process"], order)
        self.assertFalse(error.is_set())

    def test_critical_worker_fault_requests_supervised_restart(self):
        import threading
        from unittest.mock import Mock, patch
        from public_launch import run_worker
        stop,error=threading.Event(),threading.Event()
        with patch("public_launch.process_one",side_effect=RuntimeError("fixture")):
            run_worker(Mock(),None,stop,error,retry_seconds=0)
        self.assertTrue(stop.is_set() and error.is_set())

    def test_worker_preserves_actionable_media_rejection_without_internal_details(self):
        import threading
        from unittest.mock import Mock, patch
        from media import MediaError
        from public_launch import process_one
        store=Mock()
        store.claim.return_value={"id":"job","attempt":"try","filename":"sample.wav","caption":None}
        with patch("public_launch.gpu_idle",return_value=True):
            with patch("public_launch.extract",side_effect=MediaError("duration_limit")):
                self.assertTrue(process_one(store,None,threading.Event()))
            store.finish.assert_called_once_with("job","try","failed","duration_limit")
            store.reset_mock()
            with patch("public_launch.extract",side_effect=MediaError("arbitrary private host detail")):
                process_one(store,None,threading.Event())
            store.finish.assert_called_once_with("job","try","failed","media_processing_failed")
