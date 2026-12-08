"""
Orlint Verification Engine -- writes verification results into SQLite.

Distinct from logging_config.py on purpose (see that file's docstring):
this module records verification *results* -- the roadmap SS4 lifecycle's
"logger.py" step. It is the ONLY place results are recorded; CSV export is
a read-only projection of what this module wrote, never a second write
path.

Per ARCHITECTURE.md SS8:
- One verifications row per email, final outcome only -- the Engine's
  internal retries are not separately logged.
- latency_ms stored is the WINDOWS-measured end-to-end figure (the number
  that matters for batch-throughput planning); the Engine's self-measured
  latency stays available inside raw_response_json for comparison.
- A transport-level failure (Engine unreachable, client timeout, non-200)
  produces NO verifications row -- there is no NormalizedResult to record.
  The request row just goes to 'failed' with verification_id still NULL,
  which is the honest representation: nothing was verified. (An SMTP-level
  failure inside Reacher is different -- the Engine still returns a real
  NormalizedResult with result='unknown'/error_reason set, and that IS
  recorded normally as 'done'.)

Thread-safety: every function here takes the caller's connection and is
meant to be called from ONE thread only (the dispatcher's main thread) --
the same single-writer discipline stage5c_cascade_verify.py already proved
in this codebase, restated in roadmap SS3.
"""
from __future__ import annotations

import datetime
import json
import sqlite3
from typing import Any, Optional

import db


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def start_run(
    conn: sqlite3.Connection,
    run_id: str,
    workers: int,
    timeout_seconds: int,
    max_retries: int,
    git_commit: str,
    notes: str = "",
) -> None:
    """One benchmark_runs row per dispatch -- verifications.run_id is NOT
    NULL by schema, so every batch needs one even before Sprint 7's formal
    benchmark_runner.py exists. proxy_enabled is 0 until Sprint 8 decides
    otherwise; reacher_version gets filled when known (the Engine's /version
    doesn't expose it yet -- an honest NULL, not a guess)."""
    conn.execute(
        "INSERT INTO benchmark_runs (run_id, started_at, workers, "
        "timeout_seconds, max_retries, proxy_enabled, git_commit, notes) "
        "VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
        (run_id, _now_iso(), workers, timeout_seconds, max_retries, git_commit, notes),
    )
    conn.commit()


def finish_run(conn: sqlite3.Connection, run_id: str) -> None:
    conn.execute(
        "UPDATE benchmark_runs SET finished_at = ? WHERE run_id = ?",
        (_now_iso(), run_id),
    )
    conn.commit()


def record_result(
    conn: sqlite3.Connection,
    request_id: int,
    run_id: str,
    result: dict[str, Any],
    windows_latency_ms: int,
    started_at: str,
) -> int:
    """Records a real NormalizedResult: INSERT INTO verifications, then the
    request row -> 'done' with verification_id pointing at it -- as ONE
    transaction (fixed post-review: an earlier version committed these as
    two separate transactions, so a crash between them could leave a
    verifications row orphaned -- no request pointing at it -- while the
    request stayed 'in_progress' and got re-verified on resume, producing a
    second verifications row for the same email. Not holding this open
    across a network call is still honored: both statements execute after
    the Engine has already responded)."""
    cur = conn.execute(
        "INSERT INTO verifications (run_id, email, started_at, finished_at, "
        "latency_ms, quality, result, confidence_tier, provider, catch_all, "
        "disposable, role_account, raw_response_json, error_reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            result.get("email", ""),
            started_at,
            _now_iso(),
            windows_latency_ms,
            result.get("quality"),
            result.get("result"),
            result.get("confidence_tier"),
            result.get("provider", "reacher"),
            int(bool(result.get("catch_all"))),
            int(bool(result.get("disposable"))),
            int(bool(result.get("role_account"))),
            json.dumps(result.get("raw_response_json") or {}),
            result.get("error_reason"),
        ),
    )
    verification_id = cur.lastrowid
    db.update_request_status(conn, request_id, "done", verification_id, commit=False)
    conn.commit()
    return verification_id


def record_failure(conn: sqlite3.Connection, request_id: int) -> None:
    """Transport-level failure: no NormalizedResult exists, so no
    verifications row -- just the honest 'failed' transition. The error text
    goes to the operational log (the dispatcher logs it), not the DB; if
    per-failure DB detail ever becomes useful that's an argument for a
    column, made then, not silently smuggled into a misfit field now."""
    db.update_request_status(conn, request_id, "failed")
