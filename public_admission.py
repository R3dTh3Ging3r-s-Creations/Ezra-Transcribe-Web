"""Public-only admission accounting; mutations share the scoped store's write transaction."""
from dataclasses import dataclass
import math
import time


_MIB = 1024**2
_GIB = 1024**3


@dataclass(frozen=True)
class PublicPolicy:
    max_upload_bytes: int = 4 * _GIB
    max_duration_seconds: int = 3 * 3600
    chunk_bytes: int = 4 * _MIB
    max_spools: int = 12
    max_leases: int = 4
    max_work: int = 3
    lease_seconds: int = 600
    queue_seconds: int = 600
    run_seconds: int = 3600
    drain_seconds: int = 600
    partial_idle_seconds: int = 86400
    partial_absolute_seconds: int = 172800
    result_seconds: int = 259200
    guest_idle_seconds: int = 604800
    disk_reserve_bytes: int = 5 * _GIB
    disk_reserve_percent: int = 20
    retained_byte_cap: int = 8 * _GIB
    scratch_bytes_per_work: int = 512 * _MIB

    def __post_init__(self):
        if any(type(value) is not int or value <= 0 for value in vars(self).values()):
            raise ValueError("public limits must be positive integers")
        if not (64 * 1024 <= self.chunk_bytes <= min(self.max_upload_bytes, 4 * _MIB)
                and self.max_upload_bytes <= self.retained_byte_cap
                and self.max_leases <= self.max_spools <= 64 and self.max_work <= 16
                and 1 <= self.disk_reserve_percent <= 90
                and self.lease_seconds <= self.partial_idle_seconds <= self.partial_absolute_seconds
                and self.guest_idle_seconds > (
                    self.partial_absolute_seconds + self.queue_seconds + self.run_seconds + self.result_seconds
                )):
            raise ValueError("public limits are inconsistent")


class AdmissionError(Exception):
    def __init__(self, status, code, retry_after=None):
        super().__init__(code)
        self.status, self.code, self.retry_after = status, code, retry_after


@dataclass(frozen=True)
class WorkDeadlines:
    queue_until: float
    run_until: float | None


class PublicAdmission:
    """Store scoped capacity in public DB; require caller's single BEGIN IMMEDIATE."""
    def __init__(self, policy, clock=time.time, disk_snapshot=None):
        if not isinstance(policy, PublicPolicy):
            raise TypeError("explicit public policy required")
        self.policy, self.clock, self.disk_snapshot = policy, clock, disk_snapshot

    @staticmethod
    def _transaction(db):
        if not db.in_transaction:
            raise RuntimeError("admission mutation requires caller's write transaction")

    def _now(self):
        now = self.clock()
        if type(now) not in (float, int) or not math.isfinite(now) or now < 0:
            raise RuntimeError("invalid admission clock")
        return now

    def init_schema(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS admission_intake (
            id INTEGER PRIMARY KEY CHECK(id=1),
            mode TEXT NOT NULL CHECK(mode IN ('open','drain')),
            drain_until REAL)""")
        db.execute("""INSERT OR IGNORE INTO admission_intake(id,mode,drain_until)
            VALUES (1,'drain',NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS admission_uploads (
            id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL UNIQUE, size INTEGER NOT NULL,
            committed INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
            progressed REAL NOT NULL, lease_until REAL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS admission_work (
            id TEXT PRIMARY KEY, upload_id TEXT NOT NULL UNIQUE, workspace_id TEXT NOT NULL UNIQUE,
            queue_until REAL NOT NULL, run_until REAL)""")

    def public_policy(self):
        return {
            "max_upload_bytes": self.policy.max_upload_bytes,
            "max_duration_seconds": self.policy.max_duration_seconds,
            "chunk_bytes": self.policy.chunk_bytes,
            "partial_idle_seconds": self.policy.partial_idle_seconds,
            "partial_absolute_seconds": self.policy.partial_absolute_seconds,
            "result_seconds": self.policy.result_seconds,
        }

    def intake_status(self, db):
        row = db.execute("SELECT mode,drain_until FROM admission_intake WHERE id=1").fetchone()
        return {"mode": row[0], "drain_until": row[1]} if row is not None else {"mode": "drain", "drain_until": None}

    def set_intake_mode(self, db, mode):
        self._transaction(db)
        if mode not in ("open", "drain"):
            raise ValueError("intake mode must be open or drain")
        current = self.intake_status(db)
        if current["mode"] == mode:
            return current["drain_until"]
        deadline = self._now() + self.policy.drain_seconds if mode == "drain" else None
        db.execute("UPDATE admission_intake SET mode=?,drain_until=? WHERE id=1", (mode, deadline))
        if deadline is not None:
            # Clamp existing leases persistently so a reopen cannot make an
            # already-cut-off lease active again. Progress during drain cannot
            # extend one past the same immutable cutoff.
            db.execute("UPDATE admission_uploads SET lease_until=? WHERE lease_until>?", (deadline, deadline))
        return deadline

    def _disk(self, db, *, new_upload=0, new_work=0):
        if self.disk_snapshot is None:
            raise AdmissionError(503, "storage_unavailable", 30)
        try:
            total, free = self.disk_snapshot()
        except (OSError, TypeError, ValueError):
            raise AdmissionError(503, "storage_unavailable", 30) from None
        if type(total) is not int or type(free) is not int or not 0 <= free <= total or total <= 0:
            raise AdmissionError(503, "storage_unavailable", 30)
        pending = db.execute("SELECT COALESCE(SUM(size-committed),0) FROM admission_uploads").fetchone()[0]
        existing_work = db.execute("SELECT COUNT(*) FROM admission_work").fetchone()[0]
        floor = max(self.policy.disk_reserve_bytes, (total * self.policy.disk_reserve_percent + 99) // 100)
        scratch = (existing_work + new_work) * self.policy.scratch_bytes_per_work
        # Pending staging bytes and future scratch are promises in addition
        # to physical usage already reflected by free bytes. Counting some
        # already-created scratch conservatively is preferable to overshoot.
        if free < floor + pending + new_upload + scratch:
            raise AdmissionError(507, "low_space", 30)

    def reserve_upload(self, db, workspace_id, upload_id, size):
        self._transaction(db)
        if type(size) is not int or not 0 < size <= self.policy.max_upload_bytes:
            raise AdmissionError(413, "upload_size_limit")
        prior = db.execute("SELECT workspace_id,size FROM admission_uploads WHERE id=?", (upload_id,)).fetchone()
        if prior is not None:
            if prior[0] != workspace_id:
                raise AdmissionError(404, "upload_not_found")
            if prior[1] != size:
                raise AdmissionError(409, "idempotency_conflict")
            self._owned_upload(db, workspace_id, upload_id)
            return
        if self.intake_status(db)["mode"] != "open":
            raise AdmissionError(503, "intake_paused", 30)
        if db.execute("SELECT 1 FROM admission_uploads WHERE workspace_id=?", (workspace_id,)).fetchone():
            raise AdmissionError(429, "workspace_upload_capacity", 30)
        count, reserved = db.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM admission_uploads").fetchone()
        if count >= self.policy.max_spools or reserved + size > self.policy.retained_byte_cap:
            raise AdmissionError(429, "upload_capacity", 30)
        self._disk(db, new_upload=size)
        now = self._now()
        db.execute("""INSERT INTO admission_uploads(id,workspace_id,size,created,progressed)
            VALUES(?,?,?,?,?)""", (upload_id, workspace_id, size, now, now))

    def _owned_upload(self, db, workspace_id, upload_id):
        row = db.execute("""SELECT size,committed,created,progressed,lease_until
            FROM admission_uploads WHERE id=? AND workspace_id=?""", (upload_id, workspace_id)).fetchone()
        now = self._now()
        if (row is None or now >= row[2] + self.policy.partial_absolute_seconds
                or now >= row[3] + self.policy.partial_idle_seconds):
            raise AdmissionError(404, "upload_not_found")
        return row

    def upload_offset(self, db, workspace_id, upload_id):
        return self._owned_upload(db, workspace_id, upload_id)[1]

    def _active_lease(self, db, row, now):
        mode = self.intake_status(db)
        lease = row[4]
        if mode["mode"] == "drain":
            cutoff = mode["drain_until"]
            if cutoff is None or now >= cutoff or lease is None or now >= lease:
                raise AdmissionError(503, "intake_paused", 30)
            return min(lease, cutoff)
        if lease is None or now >= lease:
            raise AdmissionError(429, "transfer_required", 1)
        return lease

    def claim_transfer(self, db, workspace_id, upload_id):
        self._transaction(db)
        row = self._owned_upload(db, workspace_id, upload_id)
        now = self._now()
        if row[4] is not None and now < row[4]:
            return self._active_lease(db, row, now)
        if self.intake_status(db)["mode"] != "open":
            raise AdmissionError(503, "intake_paused", 30)
        occupied = db.execute("""SELECT COUNT(*) FROM admission_uploads
            WHERE lease_until>? AND created>? AND progressed>?""",
            (now, now - self.policy.partial_absolute_seconds, now - self.policy.partial_idle_seconds)).fetchone()[0]
        if occupied >= self.policy.max_leases:
            raise AdmissionError(429, "transfer_capacity", 15)
        self._disk(db)
        until = min(now + self.policy.lease_seconds, row[2] + self.policy.partial_absolute_seconds,
                    row[3] + self.policy.partial_idle_seconds)
        db.execute("UPDATE admission_uploads SET lease_until=? WHERE id=? AND workspace_id=?",
                   (until, upload_id, workspace_id))
        return until

    def mark_progress(self, db, workspace_id, upload_id, offset):
        self._transaction(db)
        row = self._owned_upload(db, workspace_id, upload_id)
        now = self._now()
        self._active_lease(db, row, now)
        if type(offset) is not int or not row[1] <= offset <= row[0]:
            raise AdmissionError(409, "upload_offset_conflict")
        if offset == row[1]:
            return offset
        until = min(now + self.policy.lease_seconds, row[2] + self.policy.partial_absolute_seconds)
        mode = self.intake_status(db)
        if mode["mode"] == "drain":
            until = min(until, mode["drain_until"])
        db.execute("""UPDATE admission_uploads SET committed=?,progressed=?,lease_until=?
            WHERE id=? AND workspace_id=?""", (offset, now, until, upload_id, workspace_id))
        return offset

    def accept_work(self, db, workspace_id, upload_id, job_id):
        self._transaction(db)
        existing = db.execute("SELECT id,workspace_id,queue_until,run_until FROM admission_work WHERE upload_id=?", (upload_id,)).fetchone()
        if existing is not None:
            if existing[1] != workspace_id:
                raise AdmissionError(404, "upload_not_found")
            if existing[0] != job_id:
                raise AdmissionError(409, "idempotency_conflict")
            return WorkDeadlines(existing[2], existing[3])
        row = self._owned_upload(db, workspace_id, upload_id)
        now = self._now()
        if row[1] != row[0]:
            raise AdmissionError(409, "upload_incomplete")
        # A finished transfer can become dormant while waiting for work.
        # Reacquire atomically when open without making the browser resend a byte.
        self.claim_transfer(db, workspace_id, upload_id)
        if db.execute("SELECT 1 FROM admission_work WHERE workspace_id=?", (workspace_id,)).fetchone():
            raise AdmissionError(429, "workspace_work_capacity", 30)
        if db.execute("SELECT COUNT(*) FROM admission_work").fetchone()[0] >= self.policy.max_work:
            raise AdmissionError(429, "work_capacity", 15)
        self._disk(db, new_work=1)
        deadline = now + self.policy.queue_seconds
        db.execute("""INSERT INTO admission_work(id,upload_id,workspace_id,queue_until)
            VALUES(?,?,?,?)""", (job_id, upload_id, workspace_id, deadline))
        self.release_upload(db, workspace_id, upload_id)
        return WorkDeadlines(deadline, None)

    def release_upload(self, db, workspace_id, upload_id):
        self._transaction(db)
        return db.execute("DELETE FROM admission_uploads WHERE id=? AND workspace_id=?", (upload_id, workspace_id)).rowcount == 1

    def release_work(self, db, workspace_id, job_id):
        self._transaction(db)
        return db.execute("DELETE FROM admission_work WHERE id=? AND workspace_id=?", (job_id, workspace_id)).rowcount == 1

    def work_deadlines(self, db, job_id):
        row = db.execute("SELECT queue_until,run_until FROM admission_work WHERE id=?", (job_id,)).fetchone()
        return WorkDeadlines(*row) if row is not None else None

    def start_work(self, db, job_id):
        self._transaction(db)
        record = self.work_deadlines(db, job_id)
        if record is None:
            raise AdmissionError(404, "work_not_found")
        now = self._now()
        if now >= (record.run_until if record.run_until is not None else record.queue_until):
            raise AdmissionError(409, "work_deadline")
        if record.run_until is not None:
            return record
        if db.execute("SELECT 1 FROM admission_work WHERE run_until IS NOT NULL").fetchone():
            raise AdmissionError(429, "work_running", 15)
        until = now + self.policy.run_seconds
        db.execute("UPDATE admission_work SET run_until=? WHERE id=?", (until, job_id))
        return WorkDeadlines(record.queue_until, until)
