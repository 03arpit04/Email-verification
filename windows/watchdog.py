"""
Orlint Verification Engine -- Windows-side runtime resilience watchdog.

Runtime resilience, not code modification (the operator's explicit framing,
2026-07-17 request): this module watches a running batch (dispatcher.py's
run_batch() / process_pending_retries()) WHILE it executes. If something
abnormal happens, it pauses new work, diagnoses the cause, attempts one
bounded, safe, idempotent recovery action, and either resumes automatically
or escalates (stops the batch safely). It never touches source code, config,
.env, deployment files, or business logic at runtime -- every action here is
a process-local pause/probe/resume/exit, nothing more.

Scope note (the "final review" this was built from -- see
RELEASE_NOTES.md's addendum for the full gap analysis): Chrome/Reacher
process-level supervision (crashes, hung Chrome instances, restart) is
already handled by Docker's own `restart: unless-stopped` + healthcheck on
every container (engine/deploy/docker-compose.yml) and by Reacher's own
internal Chrome-instance pool -- this module has no visibility into or
control over the VPS at all, by design (the operator's explicit "never touch
deployment" boundary). Its job is entirely the Windows-side dispatcher
process: is the Engine reachable, is the batch making progress, and is this
process itself staying within safe resource bounds. A worker thread in this
architecture does one pure, isolated network call (dispatcher.py's own
module docstring) -- it cannot "crash" independently or hang past
DISPATCHER_TIMEOUT_SECONDS (engine_client.py's hard urllib timeout already
converts every failure mode to EngineClientError); this watchdog's stall
detector exists as defense-in-depth for a whole-batch-level anomaly, not
because individual calls are believed to hang today.

"Pausing" concretely means: BatchWatchdog.gate() is called by each worker
just before it would start a real network call. While paused, gate() blocks
(the worker thread sits idle, not making a call); already-in-flight calls
that started before the pause finish naturally -- an in-progress HTTP
request cannot be safely interrupted mid-call, so this is the honest, only
safe option, not a shortcut. "Resuming" un-blocks gate(); "escalating" makes
gate() return False, so any still-waiting worker exits without ever calling
the Engine for that row.

No new "safe stop" state is needed: a row whose worker is still waiting on
gate() when escalation happens was already marked 'in_progress' in the DB
at submit time (dispatcher.py's existing design), and dispatcher.py never
calls result_logger for a row the watchdog aborted -- so it's left exactly
in the same resumable 'in_progress' state a real process crash would leave
it in, which the pre-existing crash-resume logic already knows how to pick
back up on the next run. This module reuses that guarantee; it doesn't
reinvent it.
"""
from __future__ import annotations

import gc
import logging
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import psutil

log = logging.getLogger("orlint.verification.watchdog")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class WatchdogAborted(RuntimeError):
    """Raised by a worker wrapper when gate() returns False -- the watchdog
    escalated before this row's network call ever started. dispatcher.py
    catches this specifically: no DB write happens, the row stays
    'in_progress', correctly resumable on the next run."""


@dataclass(frozen=True)
class WatchdogThresholds:
    poll_interval_seconds: float = 15.0
    stall_seconds: float = 300.0
    error_rate_threshold_pct: int = 50
    error_rate_min_samples: int = 10
    recovery_attempts: int = 3
    recovery_backoff_seconds: float = 30.0
    max_recovery_seconds: float = 300.0
    disk_free_mb_threshold: float = 500.0
    rss_mb_threshold: float = 1024.0
    handle_count_threshold: int = 2000
    unexpected_exception_threshold: int = 3
    consecutive_unhealthy_threshold: int = 2

    @classmethod
    def from_config(cls, cfg: Any) -> "WatchdogThresholds":
        """cfg is a windows_config.WindowsConfig -- kept as a separate
        constructor (not the dataclass's own field defaults) so tests can
        build a WatchdogThresholds directly with tight values without
        needing a full WindowsConfig fixture."""
        return cls(
            poll_interval_seconds=cfg.watchdog_poll_interval_seconds,
            stall_seconds=cfg.watchdog_stall_seconds,
            error_rate_threshold_pct=cfg.watchdog_error_rate_threshold_pct,
            error_rate_min_samples=cfg.watchdog_error_rate_min_samples,
            recovery_attempts=cfg.watchdog_recovery_attempts,
            recovery_backoff_seconds=cfg.watchdog_recovery_backoff_seconds,
            max_recovery_seconds=cfg.watchdog_max_recovery_seconds,
            disk_free_mb_threshold=cfg.watchdog_disk_free_mb_threshold,
            rss_mb_threshold=cfg.watchdog_rss_mb_threshold,
            handle_count_threshold=cfg.watchdog_handle_count_threshold,
            unexpected_exception_threshold=cfg.watchdog_unexpected_exception_threshold,
            consecutive_unhealthy_threshold=cfg.watchdog_consecutive_unhealthy_threshold,
        )


def _open_handle_count(proc: "psutil.Process") -> Optional[int]:
    """Windows uses num_handles(); POSIX uses num_fds(). Neither is
    guaranteed present on every platform/psutil build -- None means "skip
    this check," never a fabricated 0."""
    for attr in ("num_handles", "num_fds"):
        fn = getattr(proc, attr, None)
        if fn is not None:
            try:
                return fn()
            except (psutil.Error, NotImplementedError):
                return None
    return None


class BatchWatchdog:
    """One instance per run_batch()/process_pending_retries() call -- not
    reusable across runs, its counters and background thread always start
    clean. See the module docstring for the pause/recover/escalate model."""

    def __init__(
        self,
        health_check: Callable[[], dict[str, Any]],
        db_path: Path,
        thresholds: Optional[WatchdogThresholds] = None,
        logger: logging.Logger = log,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._health_check = health_check
        self._db_path = Path(db_path)
        self._t = thresholds or WatchdogThresholds()
        self._log = logger
        self._sleep = sleep  # injectable for tests -- real recovery backoff sleeps for real

        self._lock = threading.Lock()
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._abort_event = threading.Event()
        self._stop_event = threading.Event()

        self._last_progress = time.monotonic()
        self._outcomes: deque[str] = deque(maxlen=200)
        self._unexpected_exceptions = 0
        self._consecutive_unhealthy = 0
        self._skipped_by_watchdog = 0

        self._thread: Optional[threading.Thread] = None
        try:
            self._process: Optional["psutil.Process"] = psutil.Process()
            self._process.cpu_percent(interval=None)  # prime the baseline (first call is always 0.0)
        except psutil.Error:
            self._process = None  # a real-but-rare psutil failure shouldn't crash a whole batch

    # ---- called from the main run_batch()/process_pending_retries() loop ----

    def gate(self) -> bool:
        """Call immediately before starting a real Engine network call.
        Blocks while paused. Returns False if the watchdog has escalated --
        the caller must not call the Engine for this row."""
        self._resume_event.wait()
        if self._abort_event.is_set():
            with self._lock:
                self._skipped_by_watchdog += 1
            return False
        return True

    def record_outcome(self, kind: str) -> None:
        """kind in {'done', 'transport_error', 'temporary', 'unexpected'}.
        'temporary' (Reacher's own result='unknown') is NOT counted as an
        infra error -- the Engine answered normally, it just doesn't yet
        know the real verdict. Only 'transport_error' (EngineClientError --
        the Engine/network itself failed) feeds the error-rate detector."""
        with self._lock:
            self._last_progress = time.monotonic()
            self._outcomes.append(kind)
            if kind == "unexpected":
                self._unexpected_exceptions += 1

    @property
    def skipped_by_watchdog(self) -> int:
        return self._skipped_by_watchdog

    @property
    def aborted(self) -> bool:
        return self._abort_event.is_set()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._monitor_loop, name="watchdog", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._resume_event.set()  # never let stop() itself deadlock a waiting worker
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ---- internal monitor loop ----

    def _monitor_loop(self) -> None:
        while not self._stop_event.wait(self._t.poll_interval_seconds):
            if self._abort_event.is_set():
                # Terminal state for this instance -- escalation already
                # happened once. Found by review: without this check, every
                # remaining poll tick kept re-detecting the same (still
                # unresolved) problem and re-running the full pause/recover/
                # escalate cycle, producing repeated duplicate "escalating"
                # log lines and wasted /healthz probes for the rest of the
                # batch's drain time, confirmed live in this project's own
                # test output. gate() already permanently returns False once
                # abort_event is set (it's never cleared), so nothing more
                # for this loop to do.
                return
            try:
                problem = self._detect()
                if problem is not None:
                    self._handle(problem)
            except Exception:
                # The watchdog itself must never take the batch down -- a
                # bug here should be loud in the logs, never fatal.
                self._log.exception("Watchdog internal error -- continuing without acting")

    def _detect(self) -> Optional[dict[str, Any]]:
        """Returns the first real problem found, most-actionable-first, or
        None. Order matters for diagnosis quality: engine reachability
        explains most stalls, so it's checked before the stall symptom
        itself."""
        if self._unexpected_exceptions >= self._t.unexpected_exception_threshold:
            return {
                "category": "unexpected_exception_spike",
                "diagnosis": (
                    f"{self._unexpected_exceptions} unexpected (non-EngineClientError) "
                    f"exceptions this run -- a code-level signal, not transient network "
                    f"noise. Not auto-recoverable; needs investigation."
                ),
                "auto_recoverable": False,
            }

        free_mb = shutil.disk_usage(self._db_path.parent).free / 1_000_000
        if free_mb < self._t.disk_free_mb_threshold:
            return {
                "category": "disk_low",
                "diagnosis": f"{free_mb:.0f}MB free on {self._db_path.parent}, below "
                              f"the {self._t.disk_free_mb_threshold:.0f}MB threshold.",
                "auto_recoverable": False,
            }

        health = self._health_check()
        if not health.get("reachable") or health.get("reacher_reachable") is False:
            self._consecutive_unhealthy += 1
        else:
            self._consecutive_unhealthy = 0
        if self._consecutive_unhealthy >= self._t.consecutive_unhealthy_threshold:
            return {
                "category": "engine_unreachable",
                "diagnosis": f"Engine unhealthy on {self._consecutive_unhealthy} consecutive "
                              f"probes: error_kind={health.get('error_kind')}, "
                              f"error={health.get('error')}, "
                              f"reacher_reachable={health.get('reacher_reachable')}.",
                "auto_recoverable": True,
            }

        with self._lock:
            outcomes = list(self._outcomes)
            since_progress = time.monotonic() - self._last_progress
        if outcomes and since_progress >= self._t.stall_seconds:
            return {
                "category": "stall",
                "diagnosis": f"No progress in {since_progress:.0f}s (threshold "
                              f"{self._t.stall_seconds:.0f}s) despite outstanding work.",
                "auto_recoverable": True,
            }

        if len(outcomes) >= self._t.error_rate_min_samples:
            errors = outcomes.count("transport_error")
            rate_pct = 100 * errors / len(outcomes)
            if rate_pct >= self._t.error_rate_threshold_pct:
                return {
                    "category": "error_rate_high",
                    "diagnosis": f"{errors}/{len(outcomes)} recent outcomes ({rate_pct:.0f}%) "
                                  f"were transport errors, at/above the "
                                  f"{self._t.error_rate_threshold_pct}% threshold.",
                    "auto_recoverable": True,
                }

        if self._process is not None:
            rss_mb = self._process.memory_info().rss / 1_000_000
            if rss_mb >= self._t.rss_mb_threshold:
                return {
                    "category": "rss_high",
                    "diagnosis": f"Dispatcher process RSS {rss_mb:.0f}MB, at/above the "
                                  f"{self._t.rss_mb_threshold:.0f}MB threshold.",
                    "auto_recoverable": True,
                }
            handles = _open_handle_count(self._process)
            if handles is not None and handles >= self._t.handle_count_threshold:
                return {
                    "category": "handle_count_high",
                    "diagnosis": f"Dispatcher process has {handles} open handles/fds, "
                                  f"at/above the {self._t.handle_count_threshold} threshold.",
                    "auto_recoverable": True,
                }

        return None

    def _handle(self, problem: dict[str, Any]) -> None:
        detected_at = _now_iso()
        self._log.warning(
            "Watchdog detected abnormal condition",
            extra={"watchdog_category": problem["category"], "diagnosis": problem["diagnosis"],
                   "detected_at": detected_at},
        )

        if not problem["auto_recoverable"]:
            self._escalate(problem, detected_at, recovery_attempted=False, recovery_duration_s=0.0)
            return

        self._resume_event.clear()  # pause: new gate() calls now block
        recovery_started = time.monotonic()
        recovered = self._attempt_recovery(problem)
        recovery_duration_s = time.monotonic() - recovery_started

        if recovered:
            # Reset the counters this problem was measured from so an
            # already-resolved condition can't immediately re-trigger on
            # stale evidence from before the recovery.
            with self._lock:
                self._outcomes.clear()
                self._last_progress = time.monotonic()
            self._consecutive_unhealthy = 0
            self._resume_event.set()
            self._log.info(
                "Watchdog recovery succeeded, resuming",
                extra={"watchdog_category": problem["category"], "detected_at": detected_at,
                       "recovery_action": problem.get("recovery_action", "reconnect_and_reprobe"),
                       "recovery_duration_s": round(recovery_duration_s, 1),
                       "recovery_succeeded": True, "resumed": True},
            )
        else:
            self._escalate(problem, detected_at, recovery_attempted=True,
                            recovery_duration_s=recovery_duration_s)

    def _attempt_recovery(self, problem: dict[str, Any]) -> bool:
        """Real, safe, idempotent recovery actions only, bounded by both an
        attempt count and a total time budget:
          - engine_unreachable / stall / error_rate_high: re-probe /healthz
            on a backoff ("reconnect to Engine"). No source, config, or
            deployment file is touched -- this is a read-only HTTP probe.
          - rss_high / handle_count_high: force a GC pass and re-measure
            ("reinitialize component"). A threaded Python process has no
            other safe mid-batch "restart" available without abandoning
            in-flight work, which the operator's own requirements forbid --
            this is the honest ceiling of what's actually recoverable here,
            not a fabricated action.
        """
        category = problem["category"]
        deadline = time.monotonic() + self._t.max_recovery_seconds
        attempt = 0
        while attempt < self._t.recovery_attempts and time.monotonic() < deadline:
            attempt += 1
            remaining = deadline - time.monotonic()
            self._sleep(max(0.0, min(self._t.recovery_backoff_seconds, remaining)))

            if category in ("rss_high", "handle_count_high"):
                gc.collect()
                if self._process is None:
                    return True  # can't re-measure; a forced GC pass is the whole action
                still_high = (
                    self._process.memory_info().rss / 1_000_000 >= self._t.rss_mb_threshold
                    if category == "rss_high"
                    else (_open_handle_count(self._process) or 0) >= self._t.handle_count_threshold
                )
                self._log.info("Watchdog recovery attempt", extra={
                    "watchdog_category": category, "attempt": attempt, "action": "gc_collect",
                    "still_high": still_high,
                })
                if not still_high:
                    return True
                continue

            health = self._health_check()
            self._log.info("Watchdog recovery attempt", extra={
                "watchdog_category": category, "attempt": attempt, "action": "reconnect_and_reprobe",
                "health": health,
            })
            if health.get("reachable") and health.get("reacher_reachable") is not False:
                return True

        return False

    def _escalate(
        self, problem: dict[str, Any], detected_at: str,
        recovery_attempted: bool, recovery_duration_s: float,
    ) -> None:
        self._abort_event.set()
        self._resume_event.set()  # unblock any waiting worker so it exits via gate() -> False
        self._log.error(
            "Watchdog escalating: stopping batch safely, unattempted rows remain resumable",
            extra={
                "watchdog_category": problem["category"], "diagnosis": problem["diagnosis"],
                "detected_at": detected_at, "recovery_attempted": recovery_attempted,
                "recovery_duration_s": round(recovery_duration_s, 1),
                "recovery_succeeded": False, "resumed": False,
            },
        )
