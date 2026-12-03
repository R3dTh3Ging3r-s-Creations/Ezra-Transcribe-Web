import tempfile
import unittest
from pathlib import Path

from public_store import PublicStore, StoreError


class PublicStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.time = 1000
        self.store = PublicStore(Path(self.tmp.name), lambda: self.time)

    def upload(self, owner="guest-a", key="same-request"):
        return self.store.create_upload(owner, {
            "filename": "sample.wav", "size": 3, "language": "auto", "request_id": key
        })["id"]

    def ready(self):
        uid = self.upload()
        self.store.append_upload("guest-a", uid, 0, b"wav")
        self.store.finish_upload("guest-a", uid)
        work = self.store.claim()
        self.store.finish(work["id"], work["attempt"], "ready", result={"segments": [], "language": "en"})
        return uid

    def test_scope_replay_and_offset(self):
        a = self.upload()
        b = self.upload("guest-b")
        self.assertNotEqual(a, b)
        self.assertEqual(a, self.upload())
        self.assertIsNone(self.store.get_upload("guest-b", a))
        self.assertIsNone(self.store.append_upload("guest-b", a, 0, b"bad"))
        with self.assertRaises(StoreError):
            self.store.append_upload("guest-a", a, 1, b"wav")
        self.assertEqual(3, self.store.append_upload("guest-a", a, 0, b"wav")["offset"])
        self.assertEqual(a, self.store.finish_upload("guest-a", a)["job_id"])
        self.assertEqual(a, self.store.finish_upload("guest-a", a)["job_id"])
        self.assertIsNone(self.store.get_job("guest-b", a))
        self.assertEqual([], self.store.list_jobs("guest-b"))

    def test_result_hidden_at_cutoff_without_sweep(self):
        uid = self.ready()
        self.assertFalse((self.store.path(uid) / "input.media").exists())
        self.assertEqual(1000 + 259200, self.store.get_job("guest-a", uid)["expires_at"])
        self.time += 259200
        self.assertIsNone(self.store.get_job("guest-a", uid))
        self.assertIsNone(self.store.finish_upload("guest-a", uid))
        self.store.sweep(self.time)
        self.assertEqual([], self.store.list_jobs("guest-a"))

    def test_partial_age_ignores_reads(self):
        uid = self.upload()
        self.time += 86399
        self.assertIsNotNone(self.store.get_upload("guest-a", uid))
        self.time += 1
        self.assertIsNone(self.store.get_upload("guest-a", uid))
        self.store.sweep(self.time)
        self.assertFalse(self.store.path(uid).exists())

    def test_fenced_attempt_does_not_publish_after_cancel(self):
        uid = self.upload()
        self.store.append_upload("guest-a", uid, 0, b"wav")
        self.store.finish_upload("guest-a", uid)
        work = self.store.claim()
        self.assertEqual("canceling", self.store.cancel_job("guest-a", uid)["state"])
        self.assertTrue(self.store.path(uid).exists())
        self.assertTrue(self.store.canceled(uid, work["attempt"]))
        self.store.finish(uid, work["attempt"], "ready", result={"segments": []})
        self.assertEqual("canceled", self.store.get_job("guest-a", uid)["state"])
        self.assertIsNone(self.store.get_job("guest-a", uid).get("result"))
    def test_capacity_hygiene_pauses_resume_and_promotion(self):
        uid = self.upload()
        self.store.intake_hold = lambda: True
        for operation in (
                lambda: self.store.prepare_append("guest-a", uid, 0),
                lambda: self.store.append_upload("guest-a", uid, 0, b"wav"),
                lambda: self.store.finish_upload("guest-a", uid)):
            with self.assertRaises(StoreError) as exc:
                operation()
            self.assertEqual(503, exc.exception.status)
        self.assertEqual(0, self.store.get_upload("guest-a", uid)["offset"])
        self.store.intake_hold = lambda: False
        self.store.append_upload("guest-a", uid, 0, b"wav")
        self.assertEqual(uid, self.store.finish_upload("guest-a", uid)["job_id"])

    def test_caption_review_retains_source_and_rejects_stale_edit(self):
        uid = self.store.create_upload("guest-a", {
            "filename":"sample.wav", "size":3, "request_id":"caption-job", "caption":("en",1)
        })["id"]
        self.store.append_upload("guest-a",uid,0,b"wav")
        self.store.finish_upload("guest-a",uid)
        work = self.store.claim()
        self.store.finish(uid,work["attempt"],"ready",result={
            "language":"en","duration_ms":1000,"segments":[],
            "caption_cues":[{"id":"s","start":100,"end":900,"kind":"speech","source":"source",
                             "translation":"translated","speaker":"","language":"ru","flags":["language_switch"]}]})
        self.assertIsNone(self.store.get_caption("guest-b",uid))
        with self.assertRaises(StoreError):
            self.store.get_caption("guest-a",uid,export=True)
        _,draft=self.store.get_caption("guest-a",uid)
        draft["reviewed"]=True
        draft["cues"][0].update(choice="label",text="[speaking Russian]",reviewed=True)
        self.assertEqual(1,self.store.save_caption("guest-a",uid,draft)["revision"])
        with self.assertRaises(Exception) as exc:
            self.store.save_caption("guest-a",uid,draft)
        self.assertEqual("caption_revision_conflict",exc.exception.code)
        self.assertEqual("source",self.store.get_caption("guest-a",uid,export=True)[1]["cues"][0]["source"])
