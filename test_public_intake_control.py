import importlib.util
from pathlib import Path
import sqlite3
import tempfile
import unittest

from public_admission import PublicAdmission, PublicPolicy


def _control_module():
    location = Path(__file__).parent / "ops" / "public" / "control_intake.py"
    spec = importlib.util.spec_from_file_location("control_intake", location)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class IntakeControlTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.control = _control_module()

    def setup_public(self):
        (self.root / ".ezra-public-root").write_bytes(b"ezra-public-v1\n")
        (self.root / ".ezra-public-root").chmod(0o600)
        db = self.root / "guest.sqlite3"
        with sqlite3.connect(db) as conn:
            PublicAdmission(PublicPolicy()).init_schema(conn)
            conn.execute("CREATE TABLE guest_objects(id TEXT PRIMARY KEY)")
        conn.close()
        db.chmod(0o600)

    def test_does_not_create_or_use_other_roots(self):
        with self.assertRaises(ValueError):
            self.control.control(self.root, "reopen")
        self.assertFalse((self.root / "guest.sqlite3").exists())
        self.setup_public()
        (self.root / "jobs.sqlite3").touch()
        with self.assertRaises(ValueError):
            self.control.control(self.root, "reopen")

    def test_reports_and_persists_idempotent_drain(self):
        self.setup_public()
        self.assertEqual(self.control.control(self.root, "status")["mode"], "drain")
        self.assertEqual(self.control.control(self.root, "reopen")["mode"], "open")
        first = self.control.control(self.root, "freeze")
        self.assertEqual(first["mode"], "drain")
        self.assertIsNotNone(first["drain_until"])
        self.assertEqual(first, self.control.control(self.root, "freeze"))

    def test_rejects_fake_or_uninitialized_db(self):
        (self.root / ".ezra-public-root").write_bytes(b"ezra-public-v1\n")
        (self.root / ".ezra-public-root").chmod(0o600)
        db = self.root / "guest.sqlite3"
        db.touch(mode=0o600)
        with self.assertRaises(ValueError):
            self.control.control(self.root, "reopen")
        self.assertEqual(db.stat().st_size, 0)
