"""Tests for windows/logger.py -- real SQLite, real schema, real state
transitions (roadmap SS7: DB-level tests in the same sprint the DB use is
introduced)."""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import db  # noqa: E402
import logger as result_logger  # noqa: E402

RESULT = {
    "email": "a@b.com", "quality": "risky", "result": "catch_all",
    "confidence_tier": "medium", "provider": "reacher", "latency_ms": 900,
    "catch_all": True, "disposable": False, "role_account": False,
    "error_reason": None,
    "raw_response_json": {"is_reachable": "risky", "smtp": {"is_catch_all": True}},
}


@pytest.fixture
def conn():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(path)
    c = db.connect(Path(path))
    yield c
    c.close()
    try:
        os.remove(path)
    except PermissionError:
        pass


def _start_run(conn, run_id="run-1"):
    result_logger.start_run(
        conn, run_id, workers=10, timeout_seconds=120, max_retries=0,
        git_commit="no-git", notes="test",
    )
    return run_id


def test_start_and_finish_run(conn):
    run_id = _start_run(conn)
    row = conn.execute(
        "SELECT * FROM benchmark_runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    assert row["workers"] == 10
    assert row["proxy_enabled"] == 0
    assert row["finished_at"] is None
    result_logger.finish_run(conn, run_id)
    row = conn.execute(
        "SELECT * FROM benchmark_runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    assert row["finished_at"] is not None


def test_record_result_inserts_verification_and_marks_done(conn):
    run_id = _start_run(conn)
    request_id = db.insert_request(conn, "batch-1", "a@b.com")
    vid = result_logger.record_result(
        conn, request_id, run_id, RESULT,
        windows_latency_ms=1234, started_at="2026-07-17T00:00:00+00:00",
    )

    v = conn.execute("SELECT * FROM verifications WHERE id = ?", (vid,)).fetchone()
    assert v["run_id"] == run_id
    assert v["email"] == "a@b.com"
    assert v["quality"] == "risky"
    assert v["result"] == "catch_all"
    assert v["catch_all"] == 1
    assert v["disposable"] == 0
    # Windows-measured latency is what's stored (ARCHITECTURE.md SS8), not
    # the Engine's self-measured 900
    assert v["latency_ms"] == 1234
    assert json.loads(v["raw_response_json"])["is_reachable"] == "risky"

    r = db.get_request(conn, request_id)
    assert r["status"] == "done"
    assert r["verification_id"] == vid


def test_record_failure_marks_failed_with_no_verification_row(conn):
    _start_run(conn)
    request_id = db.insert_request(conn, "batch-1", "a@b.com")
    result_logger.record_failure(conn, request_id)

    r = db.get_request(conn, request_id)
    assert r["status"] == "failed"
    assert r["verification_id"] is None
    assert conn.execute("SELECT COUNT(*) FROM verifications").fetchone()[0] == 0


def test_record_result_requires_real_run_row(conn):
    """verifications.run_id is a NOT NULL foreign key -- writing a result
    against a run that was never started must fail loudly, not silently
    orphan analytics data."""
    import sqlite3
    request_id = db.insert_request(conn, "batch-1", "a@b.com")
    with pytest.raises(sqlite3.IntegrityError):
        result_logger.record_result(
            conn, request_id, "never-started-run", RESULT,
            windows_latency_ms=1, started_at="2026-07-17T00:00:00+00:00",
        )
