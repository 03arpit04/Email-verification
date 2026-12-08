"""
Orlint Verification Engine -- Windows-side SQLite access.

SQLite is the system of record (IMPLEMENTATION_ROADMAP.md's stated
philosophy, ARCHITECTURE.md v3 SS8 + roadmap SS3) -- every verification's
full lifecycle lives here. CSV (csv_export.py, Sprint 1 of the roadmap but
not this response -- roadmap sequencing puts it alongside db.py, this
sprint's actual scope per the user's restated Development Progression is
narrower: skeleton + config + schema + logging + health endpoint only) is
never a second source of truth, only ever a read-only projection built on
top of what's in this file.

Migrations: numbered SQL files in migrations/, applied in order, tracked
via a single-row schema_version table. Deliberately not a framework
(Alembic etc.) -- one developer, one SQLite file, this is the right amount
of machinery for that, per the roadmap's own "no unnecessary abstractions"
critical-review conclusion.
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path
from typing import Optional

_BASE = Path(__file__).parent
MIGRATIONS_DIR = _BASE / "migrations"
DEFAULT_DB_PATH = _BASE.parent / "runs" / "verification.db"

_SCHEMA_VERSION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_version (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  version INTEGER NOT NULL
);
"""

_MIGRATION_FILENAME_RE = re.compile(r"^(\d{4})_.*\.sql$")


class MigrationError(RuntimeError):
    """Raised for anything that would otherwise silently corrupt migration
    state -- a typo'd filename or a reused version number. Both were found
    live by independent review (Sprint 1): a non-conforming filename was
    previously skipped with no error at all, and a version number reused by
    a later file would never run once the stored version had already moved
    past it, with no error either. Both are now loud failures instead."""


def _migration_files() -> list[tuple[int, Path]]:
    """Every migrations/NNNN_*.sql file, sorted by its numeric prefix.
    Raises MigrationError -- does not silently skip -- for a non-conforming
    filename or a duplicate numeric prefix, since either one is exactly the
    kind of mistake that should be caught at the next connect(), not
    discovered later as a missing or silently-skipped migration."""
    found = []
    seen_versions: dict[int, Path] = {}
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        m = _MIGRATION_FILENAME_RE.match(path.name)
        if not m:
            raise MigrationError(
                f"Migration file {path.name!r} doesn't match the required "
                f"NNNN_description.sql naming convention -- rename it, "
                f"don't let it silently not apply."
            )
        version = int(m.group(1))
        if version in seen_versions:
            raise MigrationError(
                f"Duplicate migration version {version}: "
                f"{seen_versions[version].name!r} and {path.name!r} both "
                f"claim it. Renumber one -- a reused version number would "
                f"silently never run once the stored version has passed it."
            )
        seen_versions[version] = path
        found.append((version, path))
    return sorted(found, key=lambda pair: pair[0])


def _current_version(conn: sqlite3.Connection) -> int:
    conn.execute(_SCHEMA_VERSION_TABLE)
    row = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()
    return row[0] if row else 0


def _apply_migrations(conn: sqlite3.Connection) -> int:
    """Applies every migration newer than the stored version, in order.

    Real, honest guarantee (corrected post-review -- the previous docstring
    claimed "one transaction per migration file," which `conn.executescript`
    does not actually provide): each statement within a migration file's
    script auto-commits as it runs, so a migration that fails partway
    through leaves whatever ran before the failure in place, uncommitted-as-
    a-unit but not rolled back either. `0001_init.sql` is safe under this
    because every statement is `IF NOT EXISTS` DDL -- re-running from
    scratch after a partial failure is a no-op for what already applied.
    Any future migration that is NOT purely idempotent DDL (an ALTER TABLE,
    a data-migrating UPDATE) does not get this same safety for free and
    needs its own idempotency or an explicit surrounding transaction."""
    current = _current_version(conn)
    applied = 0
    for version, path in _migration_files():
        if version <= current:
            continue
        sql = path.read_text(encoding="utf-8")
        conn.executescript(sql)
        conn.execute(
            "INSERT INTO schema_version (id, version) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET version = excluded.version",
            (version,),
        )
        conn.commit()
        applied += 1
    return applied


def connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Opens (creating if needed) the verification database and brings its
    schema up to date. Safe to call repeatedly -- idempotent, matches the
    already-proven contact_db.py convention elsewhere in this codebase."""
    path = Path(db_path) if db_path else DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # A real, previously-flagged gap: without this, a concurrent
    # csv_export.py read while dispatcher.py has a batch in flight can hit
    # an immediate "database is locked" error (SQLite's default
    # busy_timeout is 0) instead of waiting briefly for the writer's short,
    # already-fast transactions to release. 5s is generous relative to
    # every write in this codebase being a single short UPDATE/INSERT, not
    # a long-held transaction spanning a network call.
    conn.execute("PRAGMA busy_timeout = 5000")
    _apply_migrations(conn)
    return conn


# ---------------------------------------------------------------------------
# verification_requests -- the lifecycle table. Minimal CRUD for Sprint 1's
# scope (prove the schema is real and usable); dispatcher.py (Sprint 4 of
# the roadmap) is what actually drives these transitions in production.
# ---------------------------------------------------------------------------

def insert_request(
    conn: sqlite3.Connection,
    batch_id: str,
    email: str,
    company_name: str = "",
    first_name: str = "",
    last_name: str = "",
    title: str = "",
) -> int:
    """Inserts one pending request. (batch_id, email) is unique -- calling
    this twice for the same pair raises sqlite3.IntegrityError rather than
    silently creating a duplicate, since verification_requests is meant to
    answer "what still needs to happen," not accumulate repeats."""
    now = _now_iso()
    cur = conn.execute(
        "INSERT INTO verification_requests "
        "(batch_id, email, company_name, first_name, last_name, title, "
        " status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
        (batch_id, email, company_name, first_name, last_name, title, now, now),
    )
    conn.commit()
    return cur.lastrowid


def update_request_status(
    conn: sqlite3.Connection,
    request_id: int,
    status: str,
    verification_id: Optional[int] = None,
    commit: bool = True,
) -> None:
    """One state transition. Commits by default -- pass commit=False when
    the caller needs to fold this into a larger transaction (logger.py's
    record_result does exactly this: the verifications INSERT and this
    UPDATE must land atomically, or a crash between two separate commits
    leaves an orphaned verifications row with no request pointing at it,
    and a resumed run would then write a second verifications row for the
    same email -- a real bug found by independent review, fixed here)."""
    if status not in ("pending", "in_progress", "done", "failed", "pending_retry"):
        raise ValueError(f"Invalid status: {status!r}")
    conn.execute(
        "UPDATE verification_requests SET status = ?, updated_at = ?, "
        "verification_id = COALESCE(?, verification_id) WHERE id = ?",
        (status, _now_iso(), verification_id, request_id),
    )
    if commit:
        conn.commit()


def mark_pending_retry(conn: sqlite3.Connection, request_id: int, retry_eligible_at: str) -> None:
    """A temporary/unknown result on the ORIGINAL attempt (retry_count still
    0) -- not a final outcome. No verifications row is written here (the
    interim result is discarded, same established precedent as the
    Engine's own internal retries: "verifications is one row per email,
    final outcome only" -- logger.py's docstring). The row waits here
    until retry_eligible_at, then process_pending_retries() runs the one
    allowed retry."""
    conn.execute(
        "UPDATE verification_requests SET status = 'pending_retry', "
        "retry_eligible_at = ?, updated_at = ? WHERE id = ?",
        (retry_eligible_at, _now_iso(), request_id),
    )
    conn.commit()


def mark_retry_in_progress(conn: sqlite3.Connection, request_id: int) -> None:
    """Transitions a 'pending_retry' row into its one allowed retry attempt.
    retry_count goes to 1 HERE, before the network call -- not after it
    succeeds -- so a crash mid-retry leaves retry_count=1 on resume (the
    row is picked up by ordinary crash-resume as 'in_progress', not
    re-queued as a fresh 'pending_retry' -- the CHECK constraint
    (retry_count IN (0,1)) would reject a second increment even if some
    future bug tried)."""
    conn.execute(
        "UPDATE verification_requests SET status = 'in_progress', "
        "retry_count = 1, updated_at = ? WHERE id = ?",
        (_now_iso(), request_id),
    )
    conn.commit()


def requests_eligible_for_retry(conn: sqlite3.Connection, now_iso: str) -> list[sqlite3.Row]:
    """Rows whose one deferred retry is due. The partial index on
    (retry_eligible_at) WHERE status='pending_retry' keeps this a real
    index seek, not a table scan, regardless of how large the table
    grows relative to how few rows are ever actually pending_retry at
    once."""
    return conn.execute(
        "SELECT * FROM verification_requests "
        "WHERE status = 'pending_retry' AND retry_eligible_at <= ? "
        "ORDER BY id",
        (now_iso,),
    ).fetchall()


def get_request(conn: sqlite3.Connection, request_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM verification_requests WHERE id = ?", (request_id,)
    ).fetchone()


def requests_by_batch(conn: sqlite3.Connection, batch_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM verification_requests WHERE batch_id = ? ORDER BY id",
        (batch_id,),
    ).fetchall()


def requests_by_status(conn: sqlite3.Connection, status: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM verification_requests WHERE status = ? ORDER BY id",
        (status,),
    ).fetchall()


def _now_iso() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


if __name__ == "__main__":
    # Manual smoke check -- not a substitute for tests/test_db.py, just a
    # quick way to confirm `python db.py` initializes a real file cleanly.
    conn = connect()
    print(f"Connected: {DEFAULT_DB_PATH}")
    print(f"Schema version: {_current_version(conn)}")
    tables = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    print("Tables:", [t["name"] for t in tables])
