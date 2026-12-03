"""Linux operator CLI for the existing isolated public database. No network calls."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from public_admission import PublicAdmission, PublicPolicy


def _validate_existing(root):
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("an existing absolute public data root is required")
    if any(os.path.lexists(root / (name + suffix))
           for name in ("jobs.sqlite3",) for suffix in ("", "-wal", "-shm", "-journal")):
        raise ValueError("owner store detected")
    marker, db_file = root / ".ezra-public-root", root / "guest.sqlite3"
    for path, is_dir in ((root, True), (marker, False), (db_file, False)):
        try:
            details = path.lstat()
        except FileNotFoundError:
            raise ValueError("existing public marker and initialized DB required") from None
        if not (stat.S_ISDIR(details.st_mode) if is_dir else stat.S_ISREG(details.st_mode)):
            raise ValueError("unsafe public control path")
        if os.name == "posix" and (details.st_uid != os.getuid() or details.st_mode & 0o077):
            raise ValueError("use the isolated service account and its private data root")
        if not is_dir and details.st_nlink != 1:
            raise ValueError("unsafe public control file")
    if marker.read_bytes() != b"ezra-public-v1\n":
        raise ValueError("public storage marker not recognized")
    return db_file


def control(root, action):
    if action not in ("status", "freeze", "reopen"):
        raise ValueError("invalid action")
    root = Path(root)
    if not root.exists():
        raise ValueError("existing public data root required")
    db_file = _validate_existing(root)
    suffix = "ro" if action == "status" else "rw"
    with closing(sqlite3.connect(db_file.as_uri() + "?mode=" + suffix, uri=True, timeout=3)) as db:
        needed = {"guest_objects", "admission_intake", "admission_uploads", "admission_work"}
        available = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not needed.issubset(available):
            raise ValueError("public admission schema not initialized")
        ctl = PublicAdmission(PublicPolicy())
        if action == "status":
            return ctl.intake_status(db)
        with db:
            db.execute("BEGIN IMMEDIATE")
            ctl.set_intake_mode(db, "open" if action == "reopen" else "drain")
            return ctl.intake_status(db)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("action", choices=("status", "freeze", "reopen"))
    arguments = parser.parse_args()
    try:
        result = control(arguments.data, arguments.action)
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(1, "Control refused: invalid or unavailable initialized public data root.\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
