from contextlib import closing
import http.client
import http.server
import json
import tempfile
import sqlite3
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from public_http import RequestError, make_production_handler, make_public_handler, read_body_before_deadline
from public_store import PublicStore
from public_workspace import WorkspaceCapacity, WorkspaceStore




class DeadlineTests(unittest.TestCase):
    def test_partial_progress_cannot_extend_absolute_body_budget(self):
        class Clock:
            value = 0
            def read(self):
                return self.value

        class Stream:
            def read1(self, amount):
                self.amounts.append(amount)
                clock.value += self.advance
                return b"x"

        clock = Clock()
        stream = Stream()
        stream.amounts, stream.advance = [], 0.26
        timeouts = []
        with self.assertRaises(RequestError) as failure:
            read_body_before_deadline(stream, 6, 1, timeouts.append, clock.read)
        self.assertEqual((failure.exception.status, failure.exception.code), (408, "upload_timeout"))
        self.assertLess(clock.value, 1.3)
        self.assertEqual(len(stream.amounts), 4)
        self.assertGreater(timeouts[0], timeouts[-1])

    def test_body_reads_are_bounded_and_accept_normal_partial_reads(self):
        class Stream:
            requested = []
            def read1(self, amount):
                self.requested.append(amount)
                return b"a" * amount

        stream = Stream()
        result = read_body_before_deadline(stream, 70000, 1, lambda _: None, lambda: 0)
        self.assertEqual(len(result), 70000)
        self.assertEqual(stream.requested, [65536, 4464])
class GuestIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "workspaces.sqlite3"
        self.now = 1900000000.0
        self.sessions = WorkspaceStore(self.path, lambda: self.now, ttl_seconds=120)

    def test_production_factory_refuses(self):
        with self.assertRaisesRegex(RuntimeError, "not qualified"):
            make_production_handler()

    def test_restore_and_expire_workspace(self):
        identity, token = self.sessions.bootstrap(None)
        self.assertEqual(len(token), 43)
        self.assertEqual(
            WorkspaceStore(self.path, lambda: self.now, ttl_seconds=120).resolve(token),
            identity)
        self.assertNotIn(token.encode(), self.path.read_bytes())
        self.now += 120
        self.assertIsNone(self.sessions.resolve(token))
        fresh, _ = self.sessions.bootstrap(token)
        self.assertNotEqual(fresh.id, identity.id)

    def test_cap_prunes_only_expired_empty_workspaces_in_shared_db(self):
        cap = WorkspaceStore(self.path, lambda: self.now, ttl_seconds=120, population_cap=2)
        retained, _ = cap.bootstrap(None)
        cap.bootstrap(None)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE guest_objects(owner TEXT NOT NULL)")
            db.execute("INSERT INTO guest_objects VALUES(?)", (retained.id,))
        self.assertEqual(cap.prune_expired(), 0)
        with self.assertRaises(WorkspaceCapacity):
            cap.bootstrap(None)
        self.now += 120
        self.assertEqual(cap.prune_expired(), 1)
        cap.bootstrap(None)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guest_workspaces WHERE id=?", (retained.id,)).fetchone()[0], 1)

    def test_issuance_is_bounded_across_reopen_without_blocking_valid_cookie(self):
        sessions = WorkspaceStore(self.path, lambda: self.now, mint_limit=2, mint_window_seconds=10)
        identity, token = sessions.bootstrap(None)
        sessions.bootstrap(None)
        reopened = WorkspaceStore(self.path, lambda: self.now, mint_limit=2, mint_window_seconds=10)
        with self.assertRaises(WorkspaceCapacity):
            reopened.bootstrap(None)
        self.assertEqual(reopened.bootstrap(token), (identity, None))
        self.now += 9
        with self.assertRaises(WorkspaceCapacity):
            reopened.bootstrap(None)
        self.now += 1
        self.assertNotEqual(reopened.bootstrap(None)[0].id, identity.id)

    def test_cookie_round_trip_then_sliding_renewal(self):
        identity, token = self.sessions.bootstrap(None)
        again, replacement = self.sessions.bootstrap(token)
        self.assertEqual(again, identity)
        self.assertIsNone(replacement)
        self.now += 119
        self.assertTrue(self.sessions.refresh(identity))
        self.now += 2
        self.assertEqual(self.sessions.resolve(token), identity)


class StoreFixture:
    def __init__(self):
        self.jobs = {}
        self.owners = []
        self.deleted = []
        self.now = 1900000000.0

    def list_jobs(self, owner):
        self.owners.append(owner)
        return [row for (job_owner, _), row in self.jobs.items() if job_owner == owner]

    def get_job(self, owner, job):
        return self.jobs.get((owner, job))

    def delete_job(self, owner, job):
        if (owner, job) not in self.jobs:
            return None
        self.deleted.append((owner, job))
        return True


class PublicRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = 1900000000.0
        self.store = self.make_store()
        self.workspace = WorkspaceStore(Path(self.tmp.name) / "identity.sqlite3", lambda: self.now)
        self.origin = "https://guest.test"
        self.write = {"Origin": self.origin, "X-Ezra-Write": "1"}
        self.job = "a" * 32
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), make_public_handler(
                origin=self.origin, workspaces=self.workspace, store=self.store,
                policy={"max_resumable_upload_bytes": 1024, "upload_chunk_bytes": 64},
                asset_root=Path(__file__).parent / "public_web"))
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def make_store(self):
        return StoreFixture()

    def call(self, verb, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            conn.request(verb, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def guest(self):
        status, headers, body = self.call("POST", "/api/workspace", self.write, b"")
        self.assertEqual(status, 201)
        raw_cookie = headers["Set-Cookie"]
        for attr in ("__Host-ezra_guest=", "Secure", "HttpOnly", "Path=/", "SameSite=Lax"):
            self.assertIn(attr, raw_cookie)
        self.assertNotIn("Domain=", raw_cookie)
        cookie = raw_cookie.split(";", 1)[0]
        fields = json.loads(body)
        status, headers, body = self.call("GET", "/api/workspace", {"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertEqual(fields["generation"], json.loads(body)["generation"])
        self.assertNotIn(cookie.split("=", 1)[1], body.decode())
        return {"Cookie": cookie, "X-Ezra-Workspace": fields["generation"]}

    def test_guard_bootstrap_and_unknown_generation(self):
        self.assertEqual(self.call("POST", "/api/workspace", {"X-Ezra-Write": "1"}, b"")[0], 403)
        self.assertEqual(self.call("GET", "/api/jobs")[0], 401)
        guest = self.guest()
        self.assertEqual(self.call("GET", "/api/jobs", {"Cookie": guest["Cookie"]})[0], 409)
        st, headers, body = self.call("GET", "/api/jobs", guest)
        self.assertEqual(st, 200)
        self.assertEqual(headers["X-Ezra-Workspace"], guest["X-Ezra-Workspace"])
        self.assertEqual(json.loads(body)["server_now"], self.now)
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_workspace_budget_rejects_new_only_and_rejects_nonempty_before_mint(self):
        self.workspace.mint_limit = 1
        self.assertEqual(self.call("POST", "/api/workspace", self.write, b"unexpected")[0], 413)
        guest = self.guest()
        status, headers, body = self.call("POST", "/api/workspace", self.write, b"")
        self.assertEqual((status, json.loads(body)["error"]), (429, "workspace_busy"))
        self.assertEqual(headers["Retry-After"], "60")
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(self.call("POST", "/api/workspace", {**self.write, "Cookie": guest["Cookie"]},
                                   b"")[0], 200)
        self.assertEqual(self.call("GET", "/api/jobs", guest)[0], 200)

    def test_native_attachment_does_not_require_generation_but_must_own_job(self):
        guest_a = self.guest()
        guest_b = self.guest()
        owner = self.workspace.resolve(guest_a["Cookie"].split("=", 1)[1]).id
        self.store.jobs[(owner, self.job)] = {
            "id": self.job, "filename": "fixture.wav", "state": "ready",
            "expires_at": self.now + 10,
            "result": {"segments": [{"start_ms": 0, "end_ms": 1000, "text": "hello"}]},
        }
        path = "/api/jobs/" + self.job + "/download/txt"
        status, headers, body = self.call("GET", path, {"Cookie": guest_a["Cookie"]})
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn(b"hello", body)
        st, headers, body = self.call("GET", path, {"Cookie": guest_b["Cookie"]})
        self.assertEqual((st, json.loads(body)), (404, {"error": "not_found"}))
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(self.call("GET", path)[0], 401)
        self.now += 10
        self.assertEqual(self.call("GET", path, {"Cookie": guest_a["Cookie"]})[0], 404)
        self.assertEqual(self.call("HEAD", path, {"Cookie": guest_a["Cookie"]})[0], 501)

    def test_other_profile_delete_and_disabled_raw_path(self):
        a, b = self.guest(), self.guest()
        owner = self.workspace.resolve(a["Cookie"].split("=", 1)[1]).id
        self.store.jobs[(owner, self.job)] = {"id": self.job, "state": "ready"}
        self.assertEqual(self.call("DELETE", "/api/jobs/" + self.job, {**b, **self.write})[0], 404)
        self.assertEqual(self.call("POST", "/api/jobs", {**a, **self.write}, b"media")[0], 404)
        self.assertEqual(self.store.deleted, [])



class PublicStoreHttpTests(unittest.TestCase):
    # Reuse test hooks without inheriting fake-store assertions.
    setUp = PublicRouteTests.setUp
    call = PublicRouteTests.call
    guest = PublicRouteTests.guest

    def make_store(self):
        policy = SimpleNamespace(max_upload_bytes=1024, chunk_bytes=64, result_seconds=20)
        return PublicStore(Path(self.tmp.name) / "guests", lambda: self.now, policy=policy)

    def test_distinct_workspaces_upload_resume_finalize_and_delete(self):
        a, b = self.guest(), self.guest()
        aw, bw = {**a, **self.write}, {**b, **self.write}
        body = json.dumps({"size": 3, "request_id": str(uuid4())}).encode()
        endpoint = "/api/uploads?name=fixture.wav&language=auto"
        sa, _, first = self.call("POST", endpoint, aw, body)
        sb, _, second = self.call("POST", endpoint, bw, body)
        self.assertEqual((sa, sb), (201, 201))
        first, second = json.loads(first), json.loads(second)
        self.assertNotEqual(first["id"], second["id"])
        path = "/api/uploads/" + first["id"]
        for method, route, headers, data in [
            ("GET", path, bw, None),
            ("PATCH", path, {**bw, "Upload-Offset": "0"}, b"bad"),
            ("POST", path + "/finish", bw, b""),
            ("DELETE", path, bw, None),
        ]:
            status, _, reply = self.call(method, route, headers, data)
            self.assertEqual((status, json.loads(reply)), (404, {"error": "not_found"}))
        status, _, data = self.call("PATCH", path, {**aw, "Upload-Offset": "0"}, b"abc")
        self.assertEqual((status, json.loads(data)["offset"]), (200, 3))
        status, _, data = self.call("POST", path + "/finish", aw, b"")
        self.assertEqual((status, json.loads(data)["job_id"]), (202, first["id"]))
        self.assertEqual(json.loads(self.call("GET", "/api/jobs", b)[2])["jobs"], [])
        claim = self.store.claim()
        self.assertEqual(claim["id"], first["id"])
        self.assertTrue(self.store.finish(first["id"], claim["attempt"], "ready", result={
            "segments": [{"start_ms": 0, "end_ms": 1000, "text": "first guest"}]}))
        export = "/api/jobs/" + first["id"] + "/download/srt"
        self.assertIn(b"first guest", self.call("GET", export, {"Cookie": a["Cookie"]})[2])
        self.assertEqual(self.call("GET", export, {"Cookie": b["Cookie"]})[0], 404)
        self.assertEqual(self.call("DELETE", "/api/jobs/" + first["id"], aw)[0], 204)
        self.assertEqual(self.call("GET", export, {"Cookie": a["Cookie"]})[0], 404)

    def test_local_host_alias_does_not_accept_unconfigured_hosts(self):
        self.assertEqual(self.call("GET", "/", {"Host": "unknown.invalid"})[0], 400)
        self.assertEqual(self.call("GET", "/", {"Host": self.origin.removeprefix("https://")})[0], 200)
