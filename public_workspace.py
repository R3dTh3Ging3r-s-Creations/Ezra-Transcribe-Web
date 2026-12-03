"""Isolated anonymous workspace identity. Never imported by the owner app.

The cookie token is a credential; the generation marker only binds browser UI
requests to the workspace the browser actually observed.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import hashlib
import math
import re
import secrets
import sqlite3

COOKIE_NAME = "__Host-ezra_guest"
GUEST_TTL_SECONDS = 7 * 86400
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\Z")


class WorkspaceCapacity(RuntimeError):
    status, code = 429, "workspace_busy"
    def __init__(self, message, retry_after=60):
        super().__init__(message)
        self.retry_after = retry_after


class WorkspaceUnavailable(RuntimeError):
    """A trusted clock sample was not available."""


@dataclass(frozen=True)
class Workspace:
    id: str
    generation: str


def read_cookie(headers) -> str | None:
    # Session cookies have a fixed alphabet; never decode or merge ambiguous
    # occurrences. Other site cookies are ignored rather than copied/logged.
    values = []
    for line in headers.get_all("Cookie", ()):
        for field in line.split(";"):
            key, sep, content = field.strip().partition("=")
            if key == COOKIE_NAME:
                values.append(content if sep else "")
    if len(values) != 1 or not TOKEN.fullmatch(values[0]):
        return None
    return values[0]


def cookie_header(token: str, max_age: int) -> str:
    if not TOKEN.fullmatch(token) or type(max_age) is not int or max_age <= 0:
        raise ValueError("invalid workspace cookie parameters")
    return f"{COOKIE_NAME}={token}; Max-Age={max_age}; Path=/; Secure; HttpOnly; SameSite=Lax"


class WorkspaceStore:
    def __init__(self, db_path: Path, now_utc, ttl_seconds: int = GUEST_TTL_SECONDS, *, population_cap: int = 10000,
                 mint_limit: int = 24, mint_window_seconds: int = 60):
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise ValueError("workspace TTL must be a positive integer")
        if type(population_cap) is not int or population_cap <= 0:
            raise ValueError("workspace population cap must be a positive integer")
        if (type(mint_limit) is not int or not 0 < mint_limit <= 1024 or
                type(mint_window_seconds) is not int or not 0 < mint_window_seconds <= 3600):
            raise ValueError("invalid workspace mint budget")
        self.mint_limit, self.mint_window_seconds = mint_limit, mint_window_seconds
        self.db_path = Path(db_path)
        if self.db_path.is_symlink():
            raise ValueError("unsafe workspace database path")
        self.population_cap = population_cap
        self.ttl_seconds = ttl_seconds
        self._clock = now_utc
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS guest_workspaces(
                id TEXT PRIMARY KEY, generation TEXT NOT NULL UNIQUE,
                token_digest BLOB NOT NULL UNIQUE,
                last_seen REAL NOT NULL, expires_at REAL NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS guest_workspace_expiry ON guest_workspaces(expires_at)")
            db.execute("CREATE TABLE IF NOT EXISTS guest_mint_attempts(attempted_at REAL NOT NULL)")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def now(self) -> float:
        try:
            value = self._clock()
        except RuntimeError as exc:
            raise WorkspaceUnavailable("trusted UTC unavailable") from exc
        if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
            raise WorkspaceUnavailable("trusted UTC unavailable")
        return float(value)

    @staticmethod
    def _digest(token):
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            return None
        return hashlib.sha256(token.encode("ascii")).digest()

    @staticmethod
    def _identity(row):
        return Workspace(row["id"], row["generation"]) if row is not None else None

    def resolve(self, token: str | None) -> Workspace | None:
        digest = self._digest(token)
        if digest is None:
            return None
        now = self.now()
        with self._connect() as db:
            return self._identity(db.execute(
                "SELECT id,generation FROM guest_workspaces WHERE token_digest=? AND expires_at>?",
                (digest, now)).fetchone())

    def bootstrap(self, token: str | None) -> tuple[Workspace, str | None]:
        """Return the eligible identity; new identities return a fresh cookie token."""
        now = self.now()
        digest = self._digest(token)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            identity = self._identity(db.execute(
                "SELECT id,generation FROM guest_workspaces WHERE token_digest=? AND expires_at>?",
                (digest, now)).fetchone()) if digest is not None else None
            if identity is not None:
                return identity, None
            # Charge only new-workspace attempts; valid existing identities
            # continue to work at the global cap. SQLite serializes mint
            # decisions across concurrent requests and process restarts.
            db.execute("DELETE FROM guest_mint_attempts WHERE attempted_at<=?",
                       (now - self.mint_window_seconds,))
            count, oldest = db.execute("SELECT COUNT(*), MIN(attempted_at) FROM guest_mint_attempts").fetchone()
            if count >= self.mint_limit:
                delay = max(1, min(self.mint_window_seconds,
                                   math.ceil(oldest + self.mint_window_seconds - now)))
                raise WorkspaceCapacity("workspace mint budget exhausted", delay)
            db.execute("INSERT INTO guest_mint_attempts VALUES(?)", (now,))
            if db.execute("SELECT COUNT(*) FROM guest_workspaces").fetchone()[0] >= self.population_cap:
                db.commit()  # Population-denied issuance still uses the short budget.
                raise WorkspaceCapacity("workspace capacity reached")
            identity = Workspace(secrets.token_hex(16), secrets.token_hex(16))
            fresh = secrets.token_urlsafe(32)
            db.execute("INSERT INTO guest_workspaces VALUES(?,?,?,?,?)",
                       (identity.id, identity.generation, self._digest(fresh), now, now + self.ttl_seconds))
            return identity, fresh

    def refresh(self, workspace: Workspace) -> bool:
        """Extend a still-live workspace; return true only if renewal is needed."""
        now = self.now()
        threshold = min(86400, self.ttl_seconds / 2)
        with self._connect() as db:
            return db.execute("""UPDATE guest_workspaces SET last_seen=?, expires_at=?
                WHERE id=? AND generation=? AND expires_at>? AND expires_at<=?""",
                (now, now + self.ttl_seconds, workspace.id, workspace.generation,
                 now, now + threshold)).rowcount == 1

    def prune_expired(self, limit: int = 64) -> int:
        """Remove only expired, object-free identities from the shared guest DB."""
        if not 0 < limit <= 1024:
            raise ValueError("workspace prune batch outside range")
        now = self.now()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # No authority to guess owner activity when a separate identity DB
            # is supplied; production integrates with the dedicated guest DB.
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='guest_objects'").fetchone():
                return 0
            return db.execute("""DELETE FROM guest_workspaces WHERE id IN (
                SELECT w.id FROM guest_workspaces AS w WHERE w.expires_at<=?
                AND NOT EXISTS (SELECT 1 FROM guest_objects AS obj WHERE obj.owner=w.id)
                ORDER BY w.expires_at, w.id LIMIT ?)""", (now, limit)).rowcount
