"""Public-only storage. No private database, route, or owner credential is used."""
import json
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from caption_review import CaptionError, attach_evidence, compact_cues, draft_from_result, normalize_draft
from media import FORMATS, LANGUAGES, source_basename
from public_admission import PublicPolicy

IDENT = re.compile(r"[a-f0-9]{32}\Z")
CLIENT_KEY = re.compile(r"[A-Za-z0-9_-]{4,128}\Z")
TERMINAL = {"ready", "failed", "interrupted", "canceled"}


class StoreError(Exception):
    def __init__(self, status, code, **details):
        super().__init__(code)
        self.status, self.code, self.details = status, code, details


class PublicStore:
    def __init__(self, root, now, policy=None, admission=None):
        self.root, self.now = Path(root).resolve(), now
        self.policy, self.admission = PublicPolicy() if policy is None else policy, admission
        self.intake_hold = lambda: False
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if (self.root / "jobs.sqlite3").exists():
            raise ValueError("public store cannot use an owner database")
        self.data = self.root / "objects"
        self.data.mkdir(exist_ok=True, mode=0o700)
        if self.data.is_symlink() or self.data.resolve() != self.data:
            raise ValueError("unsafe public object directory")
        self.db = self.root / "guest.sqlite3"
        if self.db.is_symlink() or self.db.resolve() != self.db:
            raise ValueError("unsafe public database path")
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS guest_objects (
                  id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_key TEXT NOT NULL,
                  filename TEXT NOT NULL, language TEXT NOT NULL, size INTEGER NOT NULL,
                  byte_offset INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
                  progressed REAL NOT NULL, state TEXT NOT NULL, expires_at REAL,
                  attempt TEXT, started REAL, result TEXT, error TEXT,
                  revision INTEGER NOT NULL DEFAULT 0, reviewed INTEGER NOT NULL DEFAULT 0, draft TEXT, caption TEXT,
                  UNIQUE(owner,request_key));
                CREATE INDEX IF NOT EXISTS guest_by_owner ON guest_objects(owner,state,expires_at);
                CREATE TABLE IF NOT EXISTS guest_gc(id TEXT PRIMARY KEY, queued REAL NOT NULL);
            """)
            if self.admission is not None:
                self.admission.init_schema(db)

    def setting(self, key, default):
        return getattr(self.policy, key, default)

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.db, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA secure_delete=ON")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def path(self, uid):
        if not isinstance(uid, str) or not IDENT.fullmatch(uid):
            raise ValueError("invalid internal path")
        return self.data / uid

    def _owned(self, db, owner, uid, now):
        if not isinstance(uid, str) or not IDENT.fullmatch(uid):
            return None
        row = db.execute("SELECT * FROM guest_objects WHERE id=? AND owner=?", (uid, owner)).fetchone()
        if not row:
            return None
        if row["state"] == "upload":
            if now >= min(row["progressed"] + self.setting("partial_idle_seconds", 86400),
                          row["created"] + self.setting("partial_absolute_seconds", 172800)):
                return None
        if row["expires_at"] is not None and now >= row["expires_at"]:
            return None
        return row

    def _upload_view(self, row):
        finished = row["state"] != "upload"
        return {"id": row["id"], "size": row["size"], "total": row["size"],
                "offset": row["byte_offset"], "chunk_bytes": self.setting("chunk_bytes", 4194304),
                "finished": finished, "job_id": row["id"] if finished else None,
                "expires_at": row["expires_at"]}

    def create_upload(self, owner, attrs):
        size, key = attrs.get("size"), attrs.get("request_id")
        filename = source_basename(attrs.get("filename") or "")
        language = attrs.get("language") or "auto"
        if type(size) is not int or not 0 < size <= self.policy.max_upload_bytes:
            raise StoreError(413, "invalid_upload_size")
        if (not isinstance(key, str) or not CLIENT_KEY.fullmatch(key)
                or Path(filename).suffix.lower().lstrip(".") not in FORMATS or (language != "auto" and language not in LANGUAGES)):
            raise StoreError(400, "invalid_upload")
        caption = attrs.get("caption")
        if isinstance(caption, (tuple, list)):
            caption = dict(zip(("output", "audio_track"), caption))
        if caption:
            output = caption.get("caption_output", caption.get("output", "source"))
            track = caption.get("audio_track", 0)
            output = {"source":"original","english":"en"}.get(output,output)
            if output not in ("en", "original") or type(track) is not int or not 0 <= track <= 63:
                raise StoreError(400, "invalid_caption_options")
            caption = json.dumps({"output": output, "audio_track": track}, sort_keys=True)
        now, uid = self.now(), uuid.uuid4().hex
        with self.connect(write=True) as db:
            existing = db.execute("SELECT id FROM guest_objects WHERE owner=? AND request_key=?", (owner, key)).fetchone()
            if existing:
                row = self._owned(db, owner, existing["id"], now)
                if not row:
                    raise StoreError(409, "upload_expired")
                if (row["size"], row["filename"], row["language"], row["caption"]) != (size, filename, language, caption):
                    raise StoreError(409, "request_conflict")
                return self._upload_view(row)
            if self.intake_hold():
                raise StoreError(503,"storage_unavailable")
            if self.admission is not None:
                self.admission.reserve_upload(db, owner, uid, size)
            db.execute("""INSERT INTO guest_objects
              (id,owner,request_key,filename,language,size,created,progressed,state,caption)
              VALUES(?,?,?,?,?,?,?,?,'upload',?)""", (uid,owner,key,filename,language,size,now,now,caption))
            d = self.path(uid)
            d.mkdir(mode=0o700)
            with (d / "input.media").open("xb"):
                pass
            return self._upload_view(self._owned(db, owner, uid, now))

    def get_upload(self, owner, uid):
        with self.connect() as db:
            row = self._owned(db, owner, uid, self.now())
            return self._upload_view(row) if row else None

    def intake_status(self):
        with self.connect() as db:
            if self.intake_hold():
                return {"mode":"drain","drain_until":None}
            return self.admission.intake_status(db) if self.admission is not None else {"mode":"open","drain_until":None}

    def prepare_append(self, owner, uid, offset):
        now = self.now()
        with self.connect(write=True) as db:
            row = self._owned(db, owner, uid, now)
            if not row:
                return None
            if row["state"] != "upload" or offset != row["byte_offset"]:
                raise StoreError(409,"offset_conflict",offset=row["byte_offset"])
            if self.intake_hold():
                raise StoreError(503,"storage_unavailable")
            if self.admission is not None:
                self.admission.claim_transfer(db, owner, uid)
            return True

    def has_queued(self):
        with self.connect() as db:
            return db.execute("SELECT 1 FROM guest_objects WHERE state='queued' LIMIT 1").fetchone() is not None

    def expire_waiting(self):
        now = self.now()
        with self.connect(write=True) as db:
            queued = db.execute("SELECT * FROM guest_objects WHERE state='queued' AND progressed+?<=?",
                                (self.setting("queue_seconds",600),now)).fetchall()
            for row in queued:
                self._terminal(db,row,now,"failed","queue_timeout")

    def append_upload(self, owner, uid, offset, data):
        now = self.now()
        with self.connect(write=True) as db:
            row = self._owned(db, owner, uid, now)
            if not row:
                return None
            if row["state"] != "upload" or offset != row["byte_offset"]:
                raise StoreError(409, "offset_conflict", offset=row["byte_offset"])
            if self.intake_hold():
                raise StoreError(503,"storage_unavailable")
            if not data or len(data) > self.setting("chunk_bytes", 4194304) or offset + len(data) > row["size"]:
                raise StoreError(413, "chunk_too_large")
            if self.admission is not None:
                self.admission.claim_transfer(db, owner, uid)
            path = self.path(uid) / "input.media"
            if path.is_symlink() or path.parent.is_symlink():
                raise StoreError(503, "storage_unavailable")
            with path.open("r+b") as out:
                out.seek(0, 2)
                if out.tell() < offset:
                    raise StoreError(503, "storage_unavailable")
                # Roll back any bytes left by a crash after write but before DB commit.
                out.truncate(offset)
                out.seek(offset)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            db.execute("UPDATE guest_objects SET byte_offset=?,progressed=? WHERE id=?", (offset+len(data),now,uid))
            if self.admission is not None:
                self.admission.mark_progress(db, owner, uid, offset+len(data))
            return self._upload_view(self._owned(db, owner, uid, now))

    def finish_upload(self, owner, uid):
        now = self.now()
        with self.connect(write=True) as db:
            row = self._owned(db, owner, uid, now)
            if not row:
                return None
            if row["state"] == "upload":
                if self.intake_hold():
                    raise StoreError(503,"storage_unavailable")
                if row["byte_offset"] != row["size"]:
                    raise StoreError(409, "upload_incomplete", offset=row["byte_offset"])
                if self.admission is not None:
                    self.admission.accept_work(db, owner, uid, uid)
                db.execute("UPDATE guest_objects SET state='queued',progressed=? WHERE id=?", (now,uid))
            return self._upload_view(self._owned(db, owner, uid, now))

    @staticmethod
    def _view(row, detail=False):
        result = {"id":row["id"], "filename":row["filename"], "state":row["state"],
                  "language":row["language"], "started":row["started"], "created":row["created"],
                  "expires_at":row["expires_at"], "error":row["error"],
                  "mode":"captions" if row["caption"] else "transcribe"}
        if detail and row["result"]:
            result["result"] = json.loads(row["result"])
        return result

    def list_jobs(self, owner):
        now = self.now()
        with self.connect() as db:
            return [self._view(r) for r in db.execute("""SELECT * FROM guest_objects
                WHERE owner=? AND state!='upload' AND (expires_at IS NULL OR expires_at>?)
                ORDER BY created DESC,id DESC LIMIT 100""", (owner,now))]

    def get_job(self, owner, uid):
        with self.connect() as db:
            row = self._owned(db, owner, uid, self.now())
            return self._view(row, True) if row and row["state"] != "upload" else None

    @staticmethod
    def _draft(row):
        if not row["caption"] or row["state"] != "ready" or not row["result"]:
            return None
        result = json.loads(row["result"])
        opts = json.loads(row["caption"])
        cues = draft_from_result(result, opts["output"])
        if row["draft"]:
            cues = attach_evidence(json.loads(row["draft"]), cues)
        return {"cues":cues,"revision":row["revision"],"reviewed":bool(row["reviewed"]),
                "duration_ms":result["duration_ms"],"caption_output":opts["output"],"audio_track":opts["audio_track"]}

    def get_caption(self, owner, uid, export=False):
        now = self.now()
        with self.connect() as db:
            row = self._owned(db, owner, uid, now)
            draft = self._draft(row) if row else None
            if draft is None:
                return None
            if export and not draft["reviewed"]:
                raise StoreError(409, "caption_review_required")
            return row["filename"], draft

    def save_caption(self, owner, uid, body):
        now = self.now()
        with self.connect(write=True) as db:
            row = self._owned(db, owner, uid, now)
            draft = self._draft(row) if row else None
            if draft is None:
                return None
            seed = draft_from_result(json.loads(row["result"]), draft["caption_output"])
            revision, reviewed, cues = normalize_draft(body, seed, draft["duration_ms"])
            if revision != row["revision"]:
                raise StoreError(409, "caption_revision_conflict")
            db.execute("UPDATE guest_objects SET draft=?,reviewed=?,revision=revision+1 WHERE id=?",
                       (json.dumps(compact_cues(cues),ensure_ascii=False),reviewed,uid))
            return self._draft(self._owned(db, owner, uid, now))

    def _gc(self, db, uid, now):
        db.execute("INSERT OR IGNORE INTO guest_gc(id,queued) VALUES(?,?)", (uid,now))

    def _terminal(self, db, row, now, state, error=None, result=None):
        db.execute("""UPDATE guest_objects SET state=?,attempt=NULL,expires_at=?,error=?,result=?
            WHERE id=?""", (state,now+self.setting("result_seconds",259200),error,
            json.dumps(result,ensure_ascii=False) if result is not None else None,row["id"]))
        self._gc(db, row["id"], now)
        if self.admission is not None:
            self.admission.release_work(db, row["owner"], row["id"])

    def _revoke(self, db, row, now):
        if self.admission is not None and row["state"] == "upload":
            self.admission.release_upload(db, row["owner"], row["id"])
        db.execute("DELETE FROM guest_objects WHERE id=?", (row["id"],))
        self._gc(db, row["id"], now)

    def delete_upload(self, owner, uid):
        return self._delete(owner, uid, {"upload"})

    def delete_job(self, owner, uid):
        return self._delete(owner, uid, TERMINAL)

    def _delete(self, owner, uid, states):
        now = self.now()
        with self.connect(write=True) as db:
            row = self._owned(db, owner, uid, now)
            if not row:
                return None
            if row["state"] not in states:
                raise StoreError(409, "action_unavailable")
            self._revoke(db, row, now)
        self.purge_pending(uid)
        return {"id":uid, "deleted":True}

    def cancel_job(self, owner, uid):
        now = self.now()
        with self.connect(write=True) as db:
            row = self._owned(db, owner, uid, now)
            if not row or row["state"] == "upload":
                return None
            if row["state"] == "queued":
                self._terminal(db,row,now,"canceled")
            elif row["state"] in {"extracting", "transcribing", "canceling"}:
                db.execute("UPDATE guest_objects SET state='canceling' WHERE id=?", (uid,))
            return self._view(self._owned(db,owner,uid,now))

    def claim(self):
        now = self.now()
        with self.connect(write=True) as db:
            for row in db.execute("SELECT * FROM guest_objects WHERE state='queued' ORDER BY progressed,id").fetchall():
                if now >= row["progressed"] + self.setting("queue_seconds",600):
                    self._terminal(db,row,now,"failed","queue_timeout")
                    continue
                attempt = uuid.uuid4().hex
                if self.admission is not None:
                    self.admission.start_work(db,row["id"])
                db.execute("UPDATE guest_objects SET state='extracting',attempt=?,started=? WHERE id=?", (attempt,now,row["id"]))
                return {**dict(row), "attempt":attempt, "started":now,
                        "caption":json.loads(row["caption"]) if row["caption"] else None}
            return None

    def canceled(self, uid, attempt):
        now = self.now()
        with self.connect() as db:
            row=db.execute("SELECT state,started FROM guest_objects WHERE id=? AND attempt=?", (uid,attempt)).fetchone()
            return not row or row["state"]=="canceling" or now>=row["started"]+self.setting("run_seconds",1200)

    def mark_transcribing(self, uid, attempt):
        with self.connect(write=True) as db:
            return bool(db.execute("UPDATE guest_objects SET state='transcribing' WHERE id=? AND attempt=? AND state='extracting'", (uid,attempt)).rowcount)

    def finish(self, uid, attempt, state, error=None, result=None):
        if state not in TERMINAL or (state == "ready") != (result is not None):
            raise ValueError("invalid worker result")
        now = self.now()
        with self.connect(write=True) as db:
            row = db.execute("SELECT * FROM guest_objects WHERE id=? AND attempt=?", (uid,attempt)).fetchone()
            if not row:
                return False
            if row["state"] == "canceling":
                state, error, result = "canceled", None, None
            elif now >= row["started"] + self.setting("run_seconds",1200):
                state, error, result = "failed", "processing_timeout", None
            self._terminal(db,row,now,state,error,result)
        self.purge_pending(uid)
        return True

    def recover(self):
        """Invoke only after exclusive worker ownership has been acquired."""
        now=self.now()
        with self.connect(write=True) as db:
            for row in db.execute("SELECT * FROM guest_objects WHERE attempt IS NOT NULL").fetchall():
                self._terminal(db,row,now,"interrupted","restart")

    def purge_pending(self, uid):
        path = self.path(uid)
        try:
            if path.is_symlink():
                path.unlink()
            else:
                shutil.rmtree(path)
        except FileNotFoundError:
            pass
        except OSError:
            return False
        with self.connect(write=True) as db:
            db.execute("DELETE FROM guest_gc WHERE id=?", (uid,))
        return True

    def sweep(self, now, limit=32):
        with self.connect(write=True) as db:
            rows = db.execute("""SELECT * FROM guest_objects WHERE
              (expires_at IS NOT NULL AND expires_at<=?) OR
              (state='upload' AND (progressed+?<=? OR created+?<=?)) LIMIT ?""",
              (now,self.setting("partial_idle_seconds",86400),now,self.setting("partial_absolute_seconds",172800),now,limit)).fetchall()
            for row in rows:
                self._revoke(db,row,now)
            pending = db.execute("SELECT id FROM guest_gc ORDER BY queued LIMIT ?", (limit,)).fetchall()
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='guest_workspaces'").fetchone():
                db.execute("DELETE FROM guest_workspaces WHERE expires_at<=? AND id NOT IN (SELECT owner FROM guest_objects)",(now,))
            known = {r[0] for r in db.execute("SELECT id FROM guest_objects UNION SELECT id FROM guest_gc")}
            # Only scan this dedicated object root. Serialize discovery with creation.
            for p in self.data.iterdir():
                if IDENT.fullmatch(p.name) and p.name not in known and p.lstat().st_mtime < now-300:
                    self._gc(db,p.name,now)
        removed = sum(self.purge_pending(row["id"]) for row in pending)
        with self.connect() as db:
            first = db.execute("SELECT COUNT(*),MIN(queued) FROM guest_gc").fetchone()
            checkpoint_busy = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        return {"revoked":len(rows),"purged":removed,"oldest_pending_seconds":max(0,now-first[1]) if first[1] is not None else 0,
                "pending":first[0],"oldest_pending_at":first[1],"checkpoint_busy":bool(checkpoint_busy)}
