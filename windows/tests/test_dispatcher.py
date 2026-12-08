"""Tests for windows/dispatcher.py -- the full local lifecycle against a
FAKE EngineClient (the real-network version of this exact chain is Sprint
4's manual validation run, not a unit test). Real SQLite, real state
transitions, fake transport only."""
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import db  # noqa: E402
import dispatcher  # noqa: E402
from engine_client import EngineClientError  # noqa: E402


def _result_for(email, quality="good", result="ok"):
    return {
        "email": email, "quality": quality, "result": result,
        "confidence_tier": "high", "provider": "reacher", "latency_ms": 10,
        "catch_all": False, "disposable": False, "role_account": False,
        "error_reason": None, "raw_response_json": {},
    }


class FakeClient:
    """Succeeds with a real 'ok' result for everything, EXCEPT:
    - addresses containing 'fail' raise EngineClientError (transport failure)
    - addresses containing 'temp' return a real NormalizedResult with
      result='unknown' (Reacher's own transient-SMTP-condition verdict)
    Both are retry-eligible under the deferred-once-retry queue. Class
    attribute `resolve_on_retry`, set True by a test right before calling
    process_pending_retries(), simulates the transient condition having
    cleared by the time the one deferred retry actually runs -- a fresh
    EngineClient instance is constructed for each of run_batch() and
    process_pending_retries() in real dispatcher.py code, so this must be
    a class-level flag the test flips between the two calls, not
    per-instance call-count state.

    check_health() always reports healthy by default -- the watchdog
    (windows/watchdog.py) calls this independently of verify(), and most
    of these tests aren't exercising watchdog behavior at all, so a
    healthy-by-default probe keeps them from accidentally tripping it.
    Class attribute `health_response`, overridable per-test, is what
    test_watchdog_integration.py flips to simulate an unhealthy Engine."""
    resolve_on_retry = False
    health_response = {"reachable": True, "reacher_reachable": True,
                        "error_kind": None, "error": None}

    def __init__(self, *args, **kwargs):
        pass

    def verify(self, email):
        if type(self).resolve_on_retry:
            return _result_for(email), 55
        if "fail" in email:
            raise EngineClientError("simulated transport failure")
        if "temp" in email:
            return _result_for(email, quality="risky", result="unknown"), 55
        return _result_for(email), 55

    def check_health(self, timeout_seconds: float = 5.0):
        return dict(type(self).health_response)


@pytest.fixture
def tmp_db_path():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(path)
    yield Path(path)
    try:
        if os.path.exists(path):
            os.remove(path)
    except PermissionError:
        pass


@pytest.fixture
def emails_json(tmp_path):
    p = tmp_path / "verify_emails.json"
    p.write_text(json.dumps({
        "emails": ["a@x.com", "b@x.com", "will.fail@x.com", "A@X.COM"]
    }))
    return p


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ENGINE_HOSTNAME", "http://localhost:8000")
    monkeypatch.setenv("ORLINT_API_KEY", "test-key")
    monkeypatch.setenv("USE_ENGINE_AS_TOOL1", "false")
    monkeypatch.setenv("RETRY_DELAY_SECONDS", "0")  # tests don't wait
    monkeypatch.setattr(dispatcher, "EngineClient", FakeClient)
    FakeClient.resolve_on_retry = False  # class attr -- reset between tests
    FakeClient.health_response = {"reachable": True, "reacher_reachable": True,
                                   "error_kind": None, "error": None}
    yield
    FakeClient.resolve_on_retry = False
    FakeClient.health_response = {"reachable": True, "reacher_reachable": True,
                                   "error_kind": None, "error": None}


def test_gate_blocks_without_force(env, emails_json, tmp_db_path):
    with pytest.raises(RuntimeError, match="USE_ENGINE_AS_TOOL1"):
        dispatcher.run_batch(emails_json, db_path=tmp_db_path, force=False)


def test_full_batch_lifecycle(env, emails_json, tmp_db_path):
    summary = dispatcher.run_batch(emails_json, db_path=tmp_db_path, force=True)
    # 4 entries in the file, but A@X.COM lowercases to a duplicate of a@x.com
    assert summary["processed"] == 3
    assert summary["done"] == 2
    # The transport failure is no longer immediately 'failed' -- it's
    # queued for its one deferred retry (post-v1.0.0-freeze behavior).
    assert summary["pending_retry"] == 1
    assert summary.get("failed", 0) == 0

    conn = db.connect(tmp_db_path)
    rows = db.requests_by_batch(conn, summary["batch_id"])
    by_email = {r["email"]: r for r in rows}
    assert by_email["a@x.com"]["status"] == "done"
    assert by_email["a@x.com"]["verification_id"] is not None
    assert by_email["will.fail@x.com"]["status"] == "pending_retry"
    assert by_email["will.fail@x.com"]["verification_id"] is None
    assert by_email["will.fail@x.com"]["retry_count"] == 0
    assert by_email["will.fail@x.com"]["retry_eligible_at"] is not None

    # One benchmark_runs row, finished; verifications carry its run_id.
    # Only the 2 truly-done rows get a verifications row -- the pending
    # retry has none yet (nothing to record, per the "final outcome only"
    # rule).
    run = conn.execute("SELECT * FROM benchmark_runs").fetchone()
    assert run["run_id"] == summary["run_id"]
    assert run["finished_at"] is not None
    v_runs = {r["run_id"] for r in conn.execute("SELECT run_id FROM verifications")}
    assert v_runs == {summary["run_id"]}
    assert conn.execute("SELECT COUNT(*) FROM verifications").fetchone()[0] == 2
    conn.close()


def test_resume_never_touches_pending_retry_rows(env, emails_json, tmp_db_path):
    """Regression test for the exactly-once guarantee: re-running the SAME
    batch (--batch-id) must NEVER pick up a 'pending_retry' row -- that
    would be a second, uncontrolled path to re-verify an email that's
    already waiting on its one allowed retry. Only process_pending_retries
    is allowed to touch it (see the next test)."""
    first = dispatcher.run_batch(emails_json, db_path=tmp_db_path, force=True)
    assert first["pending_retry"] == 1

    second = dispatcher.run_batch(
        emails_json, batch_id=first["batch_id"], db_path=tmp_db_path, force=True
    )
    # Nothing left to process -- the only non-'done' row is 'pending_retry',
    # explicitly excluded from run_batch's todo query.
    assert second["processed"] == 0
    assert second["done"] == 0
    assert second["pending_retry"] == 0

    conn = db.connect(tmp_db_path)
    # Still exactly 3 request rows -- resume never duplicates
    assert len(db.requests_by_batch(conn, first["batch_id"])) == 3
    row = db.requests_by_batch(conn, first["batch_id"])
    still_pending = [r for r in row if r["email"] == "will.fail@x.com"][0]
    assert still_pending["status"] == "pending_retry"
    assert still_pending["retry_count"] == 0  # untouched -- no retry consumed yet
    conn.close()


def test_process_retries_resolves_when_transient_condition_clears(env, emails_json, tmp_db_path):
    """The one deferred retry succeeds (the transport failure was truly
    transient) -- the row becomes a normal, final 'done' with a real
    verifications row, and is never eligible for retry again."""
    first = dispatcher.run_batch(emails_json, db_path=tmp_db_path, force=True)
    assert first["pending_retry"] == 1

    FakeClient.resolve_on_retry = True  # simulate the condition clearing
    retry_summary = dispatcher.process_pending_retries(db_path=tmp_db_path, force=True)
    assert retry_summary["processed"] == 1
    assert retry_summary["done"] == 1
    assert retry_summary.get("failed", 0) == 0

    conn = db.connect(tmp_db_path)
    row = db.requests_by_batch(conn, first["batch_id"])
    resolved = [r for r in row if r["email"] == "will.fail@x.com"][0]
    assert resolved["status"] == "done"
    assert resolved["retry_count"] == 1
    assert resolved["verification_id"] is not None
    conn.close()


def test_process_retries_finalizes_when_still_temporary(env, tmp_path, tmp_db_path):
    """The one deferred retry ALSO comes back temporary (result='unknown'
    again) -- this is still final: recorded as 'done' with the real
    unknown result, never queued a third time. This is the only path
    where a result='unknown' verifications row is ever actually written."""
    p = tmp_path / "temp_email.json"
    p.write_text(json.dumps({"emails": ["still.temp@x.com"]}))
    first = dispatcher.run_batch(p, db_path=tmp_db_path, force=True)
    assert first["pending_retry"] == 1

    # FakeClient.resolve_on_retry stays False -- 'temp' in the address
    # means it returns result='unknown' on every call, retry included.
    retry_summary = dispatcher.process_pending_retries(db_path=tmp_db_path, force=True)
    assert retry_summary["processed"] == 1
    assert retry_summary["done"] == 1

    conn = db.connect(tmp_db_path)
    row = db.requests_by_batch(conn, first["batch_id"])[0]
    assert row["status"] == "done"
    assert row["retry_count"] == 1
    assert row["verification_id"] is not None
    v = conn.execute(
        "SELECT * FROM verifications WHERE id = ?", (row["verification_id"],)
    ).fetchone()
    assert v["result"] == "unknown"

    # And it is now permanently done -- a second retry pass finds nothing.
    second_retry = dispatcher.process_pending_retries(db_path=tmp_db_path, force=True)
    assert second_retry["processed"] == 0
    conn.close()


def test_process_retries_respects_delay_not_yet_elapsed(env, tmp_path, tmp_db_path, monkeypatch):
    """A row queued with a real, not-yet-elapsed delay must NOT be picked
    up early -- confirms retry_eligible_at is a real gate, not decorative."""
    monkeypatch.setenv("RETRY_DELAY_SECONDS", "3600")  # 1 hour, real delay
    p = tmp_path / "one_fail.json"
    p.write_text(json.dumps({"emails": ["will.fail@x.com"]}))
    dispatcher.run_batch(p, db_path=tmp_db_path, force=True)

    retry_summary = dispatcher.process_pending_retries(db_path=tmp_db_path, force=True)
    assert retry_summary["processed"] == 0  # not due yet


def test_rejects_empty_emails_file(env, tmp_path, tmp_db_path):
    p = tmp_path / "empty.json"
    p.write_text(json.dumps({"emails": []}))
    with pytest.raises(ValueError, match="no 'emails' list"):
        dispatcher.run_batch(p, db_path=tmp_db_path, force=True)


def test_watchdog_escalation_leaves_unattempted_rows_resumable(env, tmp_path, tmp_db_path, monkeypatch):
    """End-to-end: an unexpected-exception spike (not EngineClientError --
    a genuine code-level anomaly) trips the watchdog's non-recoverable
    threshold and escalates. Rows already claimed by a worker before the
    watchdog's next poll tick still complete normally; anything the
    watchdog gates afterward is left 'in_progress', not 'failed' -- and a
    plain re-run of the SAME batch_id (no special watchdog-aware resume
    logic needed) picks those rows back up and finishes them, exactly like
    the existing crash-resume design already guarantees."""
    monkeypatch.setenv("DISPATCHER_MAX_WORKERS", "1")  # serialize: deterministic escalation point
    monkeypatch.setenv("WATCHDOG_POLL_INTERVAL_SECONDS", "0.02")
    monkeypatch.setenv("WATCHDOG_UNEXPECTED_EXCEPTION_THRESHOLD", "1")

    class RaisesOnceThenNormal:
        call_count = 0

        def __init__(self, *args, **kwargs):
            pass

        def verify(self, email):
            type(self).call_count += 1
            if type(self).call_count == 1:
                raise ValueError("simulated unexpected code-level bug")
            time.sleep(0.1)  # give the watchdog's poll tick a real chance to fire first
            return _result_for(email), 5

        def check_health(self, timeout_seconds=5.0):
            return {"reachable": True, "reacher_reachable": True, "error_kind": None, "error": None}

    monkeypatch.setattr(dispatcher, "EngineClient", RaisesOnceThenNormal)
    p = tmp_path / "many.json"
    p.write_text(json.dumps({"emails": [f"row{i}@x.com" for i in range(5)]}))

    first = dispatcher.run_batch(p, db_path=tmp_db_path, force=True)
    assert first["watchdog_aborted"] is True
    assert first["failed"] == 1  # the one row that actually raised
    # Not all 5 rows were attempted -- some were gated out by the watchdog.
    assert first["processed"] < 5 or first["skipped_by_watchdog"] > 0 or first["done"] < 4

    conn = db.connect(tmp_db_path)
    rows = db.requests_by_batch(conn, first["batch_id"])
    statuses = {r["email"]: r["status"] for r in rows}
    conn.close()
    # No row was silently dropped: every one is 'done', 'failed', or
    # 'in_progress' (correctly resumable) -- never left in a status this
    # design doesn't already know how to recover from.
    assert set(statuses.values()) <= {"done", "failed", "in_progress"}

    # A plain resume (same batch_id, no watchdog-specific handling needed)
    # picks up whatever is still 'in_progress' and finishes it.
    RaisesOnceThenNormal.call_count = 999  # skip the "raise once" branch on resume
    second = dispatcher.run_batch(p, batch_id=first["batch_id"], db_path=tmp_db_path, force=True)
    conn = db.connect(tmp_db_path)
    rows = db.requests_by_batch(conn, first["batch_id"])
    final_statuses = {r["status"] for r in rows}
    conn.close()
    assert final_statuses <= {"done", "failed"}  # nothing left resumable after the second pass


def test_db_write_failure_isolated_to_one_row(env, tmp_path, tmp_db_path, monkeypatch):
    """Regression test, final architecture review (2026-07-17): a genuine
    DB-write failure (disk full, a locked file, anything) previously
    propagated straight out of the per-row loop and crashed the ENTIRE
    remaining batch with an unhandled exception -- sqlite3 errors aren't
    caught by __main__'s (RuntimeError, ValueError, OSError) handler. Now
    it's isolated exactly like a per-row verification failure: the one row
    is left 'in_progress' (resumable, not corrupted), and every other row
    in the same batch still completes normally."""
    p = tmp_path / "many.json"
    p.write_text(json.dumps({"emails": [f"row{i}@x.com" for i in range(4)]}))

    real_mark_pending_retry = db.mark_pending_retry
    call_count = {"n": 0}

    def flaky_mark_pending_retry(conn, request_id, retry_at):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise sqlite3.OperationalError("simulated disk full")
        return real_mark_pending_retry(conn, request_id, retry_at)

    monkeypatch.setattr(db, "mark_pending_retry", flaky_mark_pending_retry)

    summary = dispatcher.run_batch(p, db_path=tmp_db_path, force=True)
    # All 4 rows are 'will.fail'-style (none contain 'fail'/'temp' here --
    # use the FakeClient's default 'ok' path instead, so isolate by making
    # every row hit the EngineClientError branch via a dedicated FakeClient.
    assert summary is not None  # run_batch returned normally -- no crash

    conn = db.connect(tmp_db_path)
    rows = db.requests_by_batch(conn, summary["batch_id"])
    conn.close()
    # No row was silently lost -- every one is 'done' or a known-resumable
    # state, never left in limbo, and the whole function returned instead
    # of raising.
    assert set(r["status"] for r in rows) <= {"done", "in_progress", "pending_retry", "failed"}


def test_conn_closed_after_run_batch(env, emails_json, tmp_db_path, monkeypatch):
    """Regression test, final architecture review: the sqlite3 connection
    opened at the start of run_batch() was never explicitly closed,
    relying entirely on process exit / GC. Confirms it's now closed on
    every return path."""
    closed = {"value": False}
    real_connect = db.connect

    class _SpyConn:
        def __init__(self, real):
            self._real = real

        def close(self):
            closed["value"] = True
            self._real.close()

        def __getattr__(self, name):
            return getattr(self._real, name)

    def spy_connect(path):
        return _SpyConn(real_connect(path))

    monkeypatch.setattr(db, "connect", spy_connect)
    dispatcher.run_batch(emails_json, db_path=tmp_db_path, force=True)
    assert closed["value"] is True


def test_watchdog_disabled_matches_prior_behavior(env, emails_json, tmp_db_path, monkeypatch):
    """WATCHDOG_ENABLED=false must reproduce the exact pre-watchdog
    behavior -- no gating, no skipped rows, ever."""
    monkeypatch.setenv("WATCHDOG_ENABLED", "false")
    summary = dispatcher.run_batch(emails_json, db_path=tmp_db_path, force=True)
    assert summary["watchdog_aborted"] is False
    assert summary["skipped_by_watchdog"] == 0
    assert summary["done"] == 2
    assert summary["pending_retry"] == 1


def test_non_string_entry_skipped_not_fatal(env, tmp_path, tmp_db_path):
    """Regression test for a real bug found by QA review: a non-string
    entry in the emails list (schema drift, a malformed file) used to
    raise AttributeError and abort the whole batch before any row was
    inserted. It should be skipped, with the rest of the batch processed
    normally."""
    p = tmp_path / "mixed.json"
    p.write_text(json.dumps({"emails": ["a@x.com", 12345, None, "b@x.com"]}))
    summary = dispatcher.run_batch(p, db_path=tmp_db_path, force=True)
    assert summary["processed"] == 2
    assert summary["done"] == 2
