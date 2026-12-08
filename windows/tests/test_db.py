"""Tests for windows/db.py -- SQLite schema init, migrations, basic CRUD.
Real SQLite (a temp file per test), no mocking -- per the roadmap's
"SQLite behavior validated from the beginning" testing philosophy."""
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import db  # noqa: E402


@pytest.fixture
def tmp_db_path():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(path)  # db.connect() must create it fresh
    yield Path(path)
    # Windows won't let a temp file be deleted while any sqlite3 connection
    # to it is still open -- a test that fails partway through (before its
    # own conn.close()) shouldn't also fail on cleanup for an unrelated
    # reason. Best-effort delete, not a second assertion.
    try:
        if os.path.exists(path):
            os.remove(path)
    except PermissionError:
        pass


def test_connect_creates_file_and_schema(tmp_db_path):
    conn = db.connect(tmp_db_path)
    assert tmp_db_path.exists()
    tables = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert {"benchmark_runs", "verifications", "verification_requests", "schema_version"} <= tables
    conn.close()


def test_connect_is_idempotent(tmp_db_path):
    conn1 = db.connect(tmp_db_path)
    conn1.close()
    # Second connect must not error, and must not re-run migrations that
    # already applied (schema_version should stay at the latest, not reset).
    conn2 = db.connect(tmp_db_path)
    version = conn2.execute("SELECT version FROM schema_version WHERE id=1").fetchone()
    assert version["version"] == 2  # 0001_init.sql + 0002_retry_once_queue.sql
    conn2.close()


def test_retry_count_cannot_exceed_one(tmp_db_path):
    """Regression/structural-guarantee test: retry_count's CHECK (IN (0,1))
    must reject a second increment at the DB layer, not just rely on
    dispatcher.py's own code discipline -- the same belt-and-suspenders
    pattern verification_requests.status has always used."""
    conn = db.connect(tmp_db_path)
    rid = db.insert_request(conn, batch_id="batch-retry", email="r@example.com")
    with pytest.raises(Exception):  # sqlite3.IntegrityError, the CHECK constraint
        conn.execute("UPDATE verification_requests SET retry_count = 2 WHERE id = ?", (rid,))
        conn.commit()
    conn.close()


def test_mark_pending_retry_and_query_eligible(tmp_db_path):
    conn = db.connect(tmp_db_path)
    rid = db.insert_request(conn, batch_id="batch-retry2", email="p@example.com")
    db.mark_pending_retry(conn, rid, "2020-01-01T00:00:00+00:00")  # already past
    row = db.get_request(conn, rid)
    assert row["status"] == "pending_retry"
    assert row["retry_eligible_at"] == "2020-01-01T00:00:00+00:00"
    assert row["retry_count"] == 0

    due = db.requests_eligible_for_retry(conn, "2026-01-01T00:00:00+00:00")
    assert len(due) == 1
    assert due[0]["id"] == rid

    # Not yet eligible if retry_eligible_at is in the future
    not_due = db.requests_eligible_for_retry(conn, "2019-01-01T00:00:00+00:00")
    assert len(not_due) == 0
    conn.close()


def test_mark_retry_in_progress_sets_retry_count(tmp_db_path):
    conn = db.connect(tmp_db_path)
    rid = db.insert_request(conn, batch_id="batch-retry3", email="q@example.com")
    db.mark_pending_retry(conn, rid, "2020-01-01T00:00:00+00:00")
    db.mark_retry_in_progress(conn, rid)
    row = db.get_request(conn, rid)
    assert row["status"] == "in_progress"
    assert row["retry_count"] == 1
    conn.close()


def test_insert_and_get_request(tmp_db_path):
    conn = db.connect(tmp_db_path)
    rid = db.insert_request(conn, batch_id="batch-1", email="test@example.com",
                             company_name="Acme", first_name="Jane", last_name="Doe")
    row = db.get_request(conn, rid)
    assert row["email"] == "test@example.com"
    assert row["status"] == "pending"
    assert row["batch_id"] == "batch-1"
    conn.close()


def test_duplicate_batch_email_rejected(tmp_db_path):
    conn = db.connect(tmp_db_path)
    db.insert_request(conn, batch_id="batch-1", email="dup@example.com")
    with pytest.raises(Exception):  # sqlite3.IntegrityError, the unique index
        db.insert_request(conn, batch_id="batch-1", email="dup@example.com")
    conn.close()


def test_update_request_status_transitions(tmp_db_path):
    conn = db.connect(tmp_db_path)
    rid = db.insert_request(conn, batch_id="batch-2", email="a@example.com")
    db.update_request_status(conn, rid, "in_progress")
    assert db.get_request(conn, rid)["status"] == "in_progress"

    # verification_id is a real foreign key (correctly enforced -- this
    # test found that out the hard way on the first run) -- a real parent
    # row must exist before referencing it, matching how logger.py will
    # really use this in Sprint 4 (insert the verification, then update
    # the request to point at it).
    conn.execute(
        "INSERT INTO benchmark_runs (run_id, started_at, workers, "
        "timeout_seconds, max_retries, proxy_enabled, git_commit) "
        "VALUES ('run-x', '2026-01-01', 1, 8, 2, 0, 'abc123')"
    )
    conn.execute(
        "INSERT INTO verifications (id, run_id, email, started_at, provider) "
        "VALUES (42, 'run-x', 'a@example.com', '2026-01-01', 'reacher')"
    )
    conn.commit()

    db.update_request_status(conn, rid, "done", verification_id=42)
    row = db.get_request(conn, rid)
    assert row["status"] == "done"
    assert row["verification_id"] == 42
    conn.close()


def test_update_request_status_rejects_invalid_status(tmp_db_path):
    conn = db.connect(tmp_db_path)
    rid = db.insert_request(conn, batch_id="batch-3", email="b@example.com")
    with pytest.raises(ValueError):
        db.update_request_status(conn, rid, "not_a_real_status")
    conn.close()


def test_requests_by_batch_and_status(tmp_db_path):
    conn = db.connect(tmp_db_path)
    db.insert_request(conn, batch_id="batch-4", email="c1@example.com")
    db.insert_request(conn, batch_id="batch-4", email="c2@example.com")
    db.insert_request(conn, batch_id="batch-5", email="d1@example.com")

    batch4 = db.requests_by_batch(conn, "batch-4")
    assert len(batch4) == 2

    pending = db.requests_by_status(conn, "pending")
    assert len(pending) == 3
    conn.close()


def test_foreign_key_to_verifications_is_enforced(tmp_db_path):
    conn = db.connect(tmp_db_path)
    # Insert a real verifications row first (needs a benchmark_runs parent).
    conn.execute(
        "INSERT INTO benchmark_runs (run_id, started_at, workers, "
        "timeout_seconds, max_retries, proxy_enabled, git_commit) "
        "VALUES ('run-1', '2026-01-01', 1, 8, 2, 0, 'abc123')"
    )
    conn.execute(
        "INSERT INTO verifications (id, run_id, email, started_at, provider) "
        "VALUES (1, 'run-1', 'x@example.com', '2026-01-01', 'reacher')"
    )
    conn.commit()

    rid = db.insert_request(conn, batch_id="batch-6", email="x@example.com")
    db.update_request_status(conn, rid, "done", verification_id=1)
    assert db.get_request(conn, rid)["verification_id"] == 1

    with pytest.raises(Exception):  # a non-existent verification_id must fail
        conn.execute(
            "UPDATE verification_requests SET verification_id = 999 WHERE id = ?",
            (rid,),
        )
        conn.commit()
    conn.close()
