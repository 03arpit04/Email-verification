"""Tests for windows/watchdog.py -- the runtime resilience layer added
2026-07-17. Detection/recovery/escalation logic is tested by calling
_detect()/_handle() directly (deterministic, no reliance on the real
background thread's wall-clock poll interval); one true end-to-end test
at the bottom exercises the real thread via start()/stop() with tiny,
fast intervals to confirm the wiring itself works, not just the logic."""
import tempfile
import threading
import time
from pathlib import Path

import pytest

import sys
sys.path.insert(0, str(Path(__file__).parent.parent))
from watchdog import BatchWatchdog, WatchdogThresholds  # noqa: E402


HEALTHY = {"reachable": True, "reacher_reachable": True, "error_kind": None, "error": None}
UNREACHABLE = {"reachable": False, "reacher_reachable": None, "error_kind": "network", "error": "connection refused"}


def _healthy_check():
    return dict(HEALTHY)


def _wd(tmp_path, thresholds=None, health_check=_healthy_check, sleep=lambda s: None):
    return BatchWatchdog(
        health_check=health_check,
        db_path=tmp_path,
        thresholds=thresholds or WatchdogThresholds(),
        sleep=sleep,
    )


# ---- _detect() ----

def test_detect_none_when_healthy(tmp_path):
    wd = _wd(tmp_path)
    wd.record_outcome("done")
    assert wd._detect() is None


def test_detect_unexpected_exception_spike(tmp_path):
    wd = _wd(tmp_path, WatchdogThresholds(unexpected_exception_threshold=2))
    wd.record_outcome("unexpected")
    wd.record_outcome("unexpected")
    problem = wd._detect()
    assert problem["category"] == "unexpected_exception_spike"
    assert problem["auto_recoverable"] is False


def test_detect_disk_low(tmp_path):
    # An impossibly high threshold guarantees this fires regardless of the
    # test machine's real free disk space -- deterministic across machines.
    wd = _wd(tmp_path, WatchdogThresholds(disk_free_mb_threshold=10**12))
    problem = wd._detect()
    assert problem["category"] == "disk_low"
    assert problem["auto_recoverable"] is False


def test_detect_engine_unreachable_requires_consecutive_failures(tmp_path):
    wd = _wd(tmp_path, WatchdogThresholds(consecutive_unhealthy_threshold=2),
              health_check=lambda: dict(UNREACHABLE))
    assert wd._detect() is None  # 1st failure: not yet at threshold
    problem = wd._detect()  # 2nd failure: threshold met
    assert problem["category"] == "engine_unreachable"
    assert problem["auto_recoverable"] is True


def test_detect_engine_unreachable_resets_on_healthy_probe(tmp_path):
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        return dict(UNREACHABLE) if calls["n"] == 1 else dict(HEALTHY)

    wd = _wd(tmp_path, WatchdogThresholds(consecutive_unhealthy_threshold=2), health_check=flaky)
    assert wd._detect() is None  # 1 failure
    assert wd._detect() is None  # healthy probe resets the counter to 0
    assert wd._consecutive_unhealthy == 0


def test_detect_error_rate_high(tmp_path):
    wd = _wd(tmp_path, WatchdogThresholds(error_rate_threshold_pct=50, error_rate_min_samples=4))
    for _ in range(3):
        wd.record_outcome("transport_error")
    wd.record_outcome("done")
    problem = wd._detect()
    assert problem["category"] == "error_rate_high"
    assert problem["auto_recoverable"] is True


def test_detect_error_rate_ignores_temporary_results(tmp_path):
    """'temporary' (Reacher's own result='unknown') means the Engine
    answered normally -- it must never count toward the infra error-rate
    detector, only 'transport_error' does."""
    wd = _wd(tmp_path, WatchdogThresholds(error_rate_threshold_pct=50, error_rate_min_samples=4))
    for _ in range(4):
        wd.record_outcome("temporary")
    assert wd._detect() is None


def test_detect_below_min_samples_does_not_trigger(tmp_path):
    wd = _wd(tmp_path, WatchdogThresholds(error_rate_threshold_pct=50, error_rate_min_samples=10))
    for _ in range(5):
        wd.record_outcome("transport_error")
    assert wd._detect() is None


def test_detect_stall(tmp_path):
    wd = _wd(tmp_path, WatchdogThresholds(stall_seconds=0.01))
    wd.record_outcome("done")
    time.sleep(0.05)
    problem = wd._detect()
    assert problem["category"] == "stall"
    assert problem["auto_recoverable"] is True


def test_detect_no_stall_without_outstanding_progress_marker(tmp_path):
    """No outcomes recorded yet -- an idle-before-first-result watchdog
    must not immediately flag a stall just because time has passed with an
    empty outcomes deque."""
    wd = _wd(tmp_path, WatchdogThresholds(stall_seconds=0.01))
    time.sleep(0.05)
    assert wd._detect() is None


def test_detect_rss_high(tmp_path):
    # 0.001MB is below any real running process's RSS -- deterministic.
    wd = _wd(tmp_path, WatchdogThresholds(rss_mb_threshold=0.001))
    problem = wd._detect()
    assert problem["category"] == "rss_high"
    assert problem["auto_recoverable"] is True


def test_detect_handle_count_high(tmp_path):
    wd = _wd(tmp_path, WatchdogThresholds(handle_count_threshold=0))
    problem = wd._detect()
    assert problem["category"] in ("handle_count_high", "rss_high")  # rss check runs first


# ---- _handle() / _attempt_recovery() / _escalate() ----

def test_handle_non_recoverable_escalates_without_pausing(tmp_path):
    wd = _wd(tmp_path)
    wd._handle({"category": "disk_low", "diagnosis": "x", "auto_recoverable": False})
    assert wd.aborted is True
    assert wd._resume_event.is_set() is True  # never paused -- nothing to resume from


def test_handle_recoverable_resumes_when_health_returns(tmp_path):
    calls = {"n": 0}

    def recovers_on_second_probe():
        calls["n"] += 1
        return dict(HEALTHY) if calls["n"] >= 2 else dict(UNREACHABLE)

    wd = _wd(tmp_path, WatchdogThresholds(recovery_attempts=5, max_recovery_seconds=10),
              health_check=recovers_on_second_probe, sleep=lambda s: None)
    wd._handle({"category": "engine_unreachable", "diagnosis": "x", "auto_recoverable": True})
    assert wd.aborted is False
    assert wd._resume_event.is_set() is True


def test_handle_recoverable_escalates_after_exhausting_attempts(tmp_path):
    wd = _wd(tmp_path, WatchdogThresholds(recovery_attempts=2, max_recovery_seconds=10),
              health_check=lambda: dict(UNREACHABLE), sleep=lambda s: None)
    wd._handle({"category": "engine_unreachable", "diagnosis": "x", "auto_recoverable": True})
    assert wd.aborted is True
    assert wd._resume_event.is_set() is True  # unblocked so waiting workers can exit


def test_handle_rss_high_recovers_via_gc_when_threshold_satisfiable(tmp_path):
    # A generous threshold any real process satisfies after gc.collect().
    wd = _wd(tmp_path, WatchdogThresholds(rss_mb_threshold=10**6, recovery_attempts=2),
              sleep=lambda s: None)
    wd._handle({"category": "rss_high", "diagnosis": "x", "auto_recoverable": True})
    assert wd.aborted is False


def test_handle_rss_high_escalates_when_threshold_impossible(tmp_path):
    wd = _wd(tmp_path, WatchdogThresholds(rss_mb_threshold=0.001, recovery_attempts=2),
              sleep=lambda s: None)
    wd._handle({"category": "rss_high", "diagnosis": "x", "auto_recoverable": True})
    assert wd.aborted is True


# ---- gate() / record_outcome() ----

def test_gate_returns_true_immediately_when_not_paused(tmp_path):
    wd = _wd(tmp_path)
    assert wd.gate() is True
    assert wd.skipped_by_watchdog == 0


def test_gate_returns_false_after_abort(tmp_path):
    wd = _wd(tmp_path)
    wd._abort_event.set()
    assert wd.gate() is False
    assert wd.skipped_by_watchdog == 1


def test_gate_blocks_while_paused_then_unblocks_on_resume(tmp_path):
    wd = _wd(tmp_path)
    wd._resume_event.clear()
    result = {}

    def waiter():
        result["gate"] = wd.gate()

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.05)
    assert t.is_alive()  # still blocked
    wd._resume_event.set()
    t.join(timeout=2)
    assert result["gate"] is True


# ---- start()/stop(): the real background thread, tiny intervals ----

def test_monitor_thread_detects_and_escalates_end_to_end(tmp_path):
    thresholds = WatchdogThresholds(
        poll_interval_seconds=0.02,
        unexpected_exception_threshold=1,
    )
    wd = BatchWatchdog(health_check=_healthy_check, db_path=tmp_path, thresholds=thresholds)
    wd.start()
    try:
        wd.record_outcome("unexpected")  # 1 is already >= threshold of 1
        deadline = time.monotonic() + 2
        while not wd.aborted and time.monotonic() < deadline:
            time.sleep(0.02)
        assert wd.aborted is True
        assert wd.gate() is False
    finally:
        wd.stop()


def test_monitor_thread_stop_unblocks_any_waiting_gate(tmp_path):
    wd = BatchWatchdog(health_check=_healthy_check, db_path=tmp_path,
                        thresholds=WatchdogThresholds(poll_interval_seconds=10))
    wd.start()
    wd._resume_event.clear()
    result = {}

    def waiter():
        result["gate"] = wd.gate()

    t = threading.Thread(target=waiter)
    t.start()
    time.sleep(0.05)
    wd.stop()
    t.join(timeout=2)
    assert "gate" in result  # stop() must not leave a worker blocked forever
