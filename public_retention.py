"""Public-only retention policy, trusted time, and scheduled cleanup orchestration.

The store must own transactions, attempt fencing and the contained filesystem.
The dispatcher never interprets guest paths or visitor identifiers.
"""

from dataclasses import dataclass
import logging
import math
import sqlite3
import threading
import time


class ClockUnavailable(RuntimeError):
    """Trusted UTC is not usable. Do not serve TTL reads or remove artifacts."""


def _finite_seconds(value):
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


@dataclass(frozen=True, slots=True)
class RetentionPolicy:
    partial_idle_seconds: int = 86_400
    partial_max_seconds: int = 172_800
    result_ttl_seconds: int = 259_200
    sweep_seconds: int = 300
    overdue_seconds: int = 900

    def __post_init__(self):
        values = (self.partial_idle_seconds, self.partial_max_seconds,
                  self.result_ttl_seconds, self.sweep_seconds, self.overdue_seconds)
        if any(type(value) is not int or value < 1 for value in values):
            raise ValueError("invalid retention duration")
        if self.partial_idle_seconds > self.partial_max_seconds or self.sweep_seconds > self.overdue_seconds:
            raise ValueError("invalid retention ordering")

    @property
    def partial_absolute_seconds(self):
        return self.partial_max_seconds

    @property
    def result_seconds(self):
        return self.result_ttl_seconds

    def deadline(self, finished_at):
        return finished_at + self.result_ttl_seconds

    def partial_deadline(self, created_at, progress_at):
        return min(created_at + self.partial_max_seconds,
                   progress_at + self.partial_idle_seconds)

    def partial_expired(self, created_at, progress_at, now_utc):
        return now_utc >= self.partial_deadline(created_at, progress_at)

    @staticmethod
    def result_expired(expires_at, now_utc):
        return expires_at is not None and now_utc >= expires_at


class TrustedClock:
    """Validate UTC against fresh host time health, monotonic time, and a durable floor.

    Use one clock for one public service. Callbacks store the floor durably,
    never lowering its persisted value. Sample before entering store writes;
    the callbacks can take their own transaction. After an in-process large
    step only a return to the predicted range or an operator-controlled
    restart with a fresh successful host synchronization check is accepted.
    """

    def __init__(self, *, is_synchronized, read_floor, save_floor,
                 now_wall=time.time, now_monotonic=time.monotonic,
                 skew_seconds=2.0):
        if not _finite_seconds(skew_seconds) or skew_seconds <= 0:
            raise ValueError("invalid clock skew threshold")
        self._probe = is_synchronized
        self._read_floor = read_floor
        self._save_floor = save_floor
        self._wall = now_wall
        self._monotonic = now_monotonic
        self._skew = skew_seconds
        self._lock = threading.Lock()
        self._anchor = None
        self._last = None

    def now_monotonic(self):
        return self._monotonic()

    def now_utc(self):
        with self._lock:
            try:
                if self._probe() is not True:
                    raise ClockUnavailable("time_health")
                mono = self.now_monotonic()
                wall = self._wall()
                floor = self._read_floor()
                if not _finite_seconds(mono) or not _finite_seconds(wall):
                    raise ClockUnavailable("invalid_clock_sample")
                if floor is not None and (not _finite_seconds(floor) or wall < floor):
                    raise ClockUnavailable("wall_before_persisted_floor")
                if self._last is not None and (wall < self._last[0] or mono < self._last[1]):
                    raise ClockUnavailable("clock_reversed")
                for reference in (self._anchor, self._last):
                    if reference is None:
                        continue
                    previous_wall, previous_mono = reference
                    elapsed = mono - previous_mono
                    # Permit small NTP slews without accepting a sudden wall step.
                    if abs(wall - previous_wall - elapsed) > self._skew + elapsed * 0.0005:
                        raise ClockUnavailable("wall_monotonic_disagree")
                if floor is None or wall > floor:
                    self._save_floor(wall)
            except (OSError, sqlite3.Error, ValueError, OverflowError) as exc:
                raise ClockUnavailable("time_health_unavailable") from exc
            if self._anchor is None:
                self._anchor = (wall, mono)
            self._last = (wall, mono)
            return wall


class CleanupDispatcher:
    """Drive bounded, idempotent public cleanup without browser traffic.

    store.sweep(utc, limit=...) returns aggregate-only pending count and
    oldest_pending_at (UTC). A failed/overdue pass holds *new* intake; the
    caller still decides about valid owned operations and current leases.
    """

    def __init__(self, store, clock, policy=None, *, batch_limit=32, report=None):
        if type(batch_limit) is not int or not 1 <= batch_limit <= 1024:
            raise ValueError("invalid cleanup limit")
        self.store = store
        self.clock = clock
        self.policy = RetentionPolicy() if policy is None else policy
        self.batch_limit = batch_limit
        self._report = report
        self._lock = threading.Lock()
        self.hold_intake = True

    def run_once(self):
        with self._lock:
            try:
                now = self.clock.now_utc()
                if not _finite_seconds(now):
                    raise ClockUnavailable("invalid_clock_sample")
            except ClockUnavailable:
                summary = {"status": "clock_unavailable"}
            else:
                try:
                    outcome = self.store.sweep(now, limit=self.batch_limit)
                    pending = outcome["pending"]
                    oldest = outcome.get("oldest_pending_at")
                    if (type(pending) is not int or pending < 0
                            or pending and (not _finite_seconds(oldest) or oldest > now)):
                        raise ValueError("invalid_cleanup_summary")
                    age = now - oldest if pending else 0
                    busy = outcome.get("checkpoint_busy", False)
                    if type(busy) is not bool:
                        raise ValueError("invalid_checkpoint_summary")
                    status = ("overdue" if age >= self.policy.overdue_seconds
                              else "storage_hygiene_pending" if busy else "ok")
                    summary = {"status": status, "pending": pending,
                               "oldest_pending_age_seconds": age, "checkpoint_busy": busy}
                except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
                    summary = {"status": "store_unavailable"}
            self.hold_intake = summary["status"] != "ok"
            summary["hold_intake"] = self.hold_intake
        if self._report is not None:
            try:
                self._report(summary.copy())
            except Exception:
                logging.warning("public_retention_report_failure")
        return summary

    def serve(self, stop):
        """Run a startup catch-up batch, then future sweeps until stopped."""
        while not stop.is_set():
            self.run_once()
            if stop.wait(self.policy.sweep_seconds):
                break
