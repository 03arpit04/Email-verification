"""
Orlint Verification Engine -- batch orchestration (roadmap Sprint 4).

The full lifecycle (roadmap SS4), driven from here:

    verify_emails.json -> one 'pending' verification_requests row per email
    (the FIRST write, before any provider call) -> ThreadPoolExecutor fans
    out engine_client calls -> results land back on the MAIN thread only,
    where logger.py writes verifications rows + status transitions ->
    csv_export.py projects the Tool-1 CSV afterward, on demand.

Concurrency discipline (roadmap SS3, and the same pattern
stage5c_cascade_verify.py already proved in this codebase): worker threads
do ONLY the network call -- pure, no shared state. Every SQLite write
happens on the main thread as futures complete, single-writer by
construction. sqlite3 connections are not shared across threads at all.

USE_ENGINE_AS_TOOL1 (ARCHITECTURE.md SS9) is checked before any Engine
call is made -- this is the standing production rollback lever (Sprint 11
flips it for real); running with it false requires the explicit
--force flag so a Sprint 4/6 validation run is always a deliberate act,
never a silent default.

Crash resume: re-running with the same --batch-id skips already-'done'
rows and re-processes pending/in_progress/failed ones. A fresh run gets a
fresh UUID batch_id. 'in_progress' rows left behind by a crash are exactly
the diagnostic the roadmap says they are -- and they get retried on resume,
since their work provably never completed.

Deferred exactly-once retry queue (added post-v1.0.0-freeze): a temporary
result (Reacher's own result="unknown", or a transport-level failure
reaching the Engine at all) does NOT become a final 'done'/'failed' row on
its first attempt here in run_batch() -- it becomes 'pending_retry'
instead, picked up later by process_pending_retries(), which is the ONLY
code path allowed to touch 'pending_retry' rows. This split is deliberate,
not incidental: run_batch()'s `todo` query explicitly excludes
'pending_retry' (see below), so re-running a batch with the same
--batch-id can NEVER re-verify a row that's already waiting on its one
allowed retry -- there is exactly one door in (run_batch, retry_count
always 0) and one door out (process_pending_retries, retry_count goes to
1 and the outcome is always final), and no path connects them a second
time. retry_count's DB-level CHECK (IN (0,1)) backs this up structurally,
the same way verification_requests.status has always had a CHECK, not
just application discipline.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import logging
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import config as windows_config
import db
import logger as result_logger
import logging_config
from engine_client import EngineClient, EngineClientError
from watchdog import BatchWatchdog, WatchdogAborted, WatchdogThresholds

log = logging.getLogger("orlint.verification.dispatcher")


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _retry_eligible_at(delay_seconds: int) -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=delay_seconds)
    ).isoformat()


# The one temporary/retryable result value Reacher's real vocabulary
# produces (REACHER_TECHNICAL_REFERENCE.md SS6/SS8; confidence.py maps
# every transient SMTP condition -- greylisting, timeout, a target
# server's own transient failure -- to this single value, never to
# 'invalid'). VALID/INVALID/CATCH_ALL (result in "ok"/"invalid"/
# "catch_all") are always definitive, stored once, never auto-requeued.
_TEMPORARY_RESULT = "unknown"


def _git_commit() -> str:
    """benchmark_runs.git_commit is NOT NULL by schema; ARCHITECTURE.md SS8
    says capture it Windows-side against the main Orlint repo. This machine's
    Orlint folder is not currently a git repository at all -- so 'no-git' is
    the honest recorded value when rev-parse fails, not a fabricated hash."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
            cwd=Path(__file__).parent,
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "no-git"


class _NullWatchdog:
    """Used when WATCHDOG_ENABLED=false -- keeps run_batch()/
    process_pending_retries() free of an `if cfg.watchdog_enabled` branch
    at every call site by making the disabled case a real no-op object
    with the same interface, not a special case threaded through the loop."""

    def gate(self) -> bool:
        return True

    def record_outcome(self, kind: str) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    @property
    def aborted(self) -> bool:
        return False

    @property
    def skipped_by_watchdog(self) -> int:
        return 0


def _make_watchdog(cfg: windows_config.WindowsConfig, client: EngineClient, db_path: Path):
    if not cfg.watchdog_enabled:
        return _NullWatchdog()
    return BatchWatchdog(
        health_check=client.check_health,
        db_path=db_path,
        thresholds=WatchdogThresholds.from_config(cfg),
    )


def _safe_db_write(action: str, email: str, wd, write_fn) -> bool:
    """Wraps a per-row DB write (record_result/record_failure/
    mark_pending_retry/mark_retry_in_progress) so a genuine write failure
    (disk full, a locked/corrupted DB file) can never propagate out of the
    per-row loop and take down every other row still queued behind it --
    found by review: previously an exception here would escape
    run_batch()/process_pending_retries() entirely, which is not one of
    the (RuntimeError, ValueError, OSError) types __main__ catches, so it
    would have crashed the whole process with a raw traceback mid-batch.

    The row's status is left exactly as it already was (still
    'in_progress' from submit time) -- correctly resumable, same as a
    watchdog-aborted row, no special handling needed. Fed to the
    watchdog's own 'unexpected' outcome tracking: repeated write failures
    are exactly the kind of code/environment-level signal
    WATCHDOG_UNEXPECTED_EXCEPTION_THRESHOLD exists to catch and escalate
    on, rather than the batch grinding through every remaining row with
    the same failure."""
    try:
        write_fn()
        return True
    except Exception as e:
        log.error(f"DB write failed while recording {action} -- row left "
                  f"'in_progress', correctly resumable, not corrupted",
                  extra={"email": email, "error": f"{type(e).__name__}: {e}"})
        wd.record_outcome("unexpected")
        return False


def _guarded_verify(client: EngineClient, wd, email: str):
    """Submitted to the pool instead of client.verify directly -- checks
    the watchdog's gate immediately before the real network call starts.
    See watchdog.py's module docstring for why this is the correct, and
    only safe, place to pause."""
    if not wd.gate():
        raise WatchdogAborted(f"watchdog escalated before {email!r} was attempted")
    return client.verify(email)


def load_emails(json_path: Path) -> list[str]:
    """verify_emails.json is a flat {"emails": [...]} list (confirmed
    against real stage4b output, e.g. runs/regulatory_daily_2026-07-16).
    Deduped preserving order -- the file itself can contain near-duplicates
    across pattern variants but never should the same exact address get two
    rows in one batch (the DB's unique index would reject the second
    anyway; cheaper to not attempt it)."""
    # utf-8-sig: tolerates a UTF-8 BOM (Notepad and PowerShell 5.1 both
    # write one) and is byte-identical to utf-8 when no BOM is present --
    # the same defensive choice stage5c's load_pass() already makes.
    with open(json_path, encoding="utf-8-sig") as f:
        data = json.load(f)
    emails = data.get("emails")
    if not isinstance(emails, list) or not emails:
        raise ValueError(f"{json_path} has no 'emails' list")
    seen: set[str] = set()
    out: list[str] = []
    for e in emails:
        # A non-string entry (schema drift upstream in stage4b's output, or
        # a malformed hand-edited file) used to raise AttributeError here
        # and abort the ENTIRE batch before a single row was inserted --
        # found by QA review. One bad entry should be skipped and logged,
        # not take down every other real email in the file.
        if not isinstance(e, str):
            log.warning("Skipping non-string entry in emails list", extra={"entry": repr(e)})
            continue
        e = e.strip().lower()
        if e and e not in seen:
            seen.add(e)
            out.append(e)
    return out


def ingest(conn: sqlite3.Connection, batch_id: str, emails: list[str]) -> int:
    """One 'pending' row per email -- the FIRST write, before any network
    call (roadmap SS4's explicit ordering). Re-ingesting the same batch_id
    skips rows that already exist rather than failing the whole batch."""
    inserted = 0
    for email in emails:
        try:
            db.insert_request(conn, batch_id, email)
            inserted += 1
        except sqlite3.IntegrityError:
            pass  # already ingested in a previous run of this same batch
    return inserted


def run_batch(
    json_path: Path,
    batch_id: str | None = None,
    db_path: Path | None = None,
    force: bool = False,
) -> dict:
    cfg = windows_config.load_config(require_engine_settings=True)
    if not cfg.use_engine_as_tool1 and not force:
        raise RuntimeError(
            "USE_ENGINE_AS_TOOL1 is false (windows/.env) -- the Engine is "
            "not the live Tool-1 path. Pass --force for a deliberate "
            "validation run against it anyway."
        )

    resolved_db_path = Path(db_path) if db_path else cfg.verification_db
    conn = db.connect(resolved_db_path)
    try:
        return _run_batch_with_connection(conn, resolved_db_path, batch_id, json_path, cfg)
    finally:
        # Found by review: previously never closed, relying on process exit
        # (this is always a one-shot CLI invocation today, so not a real
        # leak in practice, but "database connections close" shouldn't rest
        # on that assumption holding forever -- e.g. a future scheduled-task
        # wrapper that calls this in a loop without exiting between calls).
        conn.close()


def _run_batch_with_connection(conn, resolved_db_path, batch_id, json_path, cfg) -> dict:
    batch_id = batch_id or str(uuid.uuid4())
    emails = load_emails(Path(json_path))
    inserted = ingest(conn, batch_id, emails)

    todo = [
        r for r in db.requests_by_batch(conn, batch_id)
        # 'pending_retry' is deliberately excluded here, not just 'done' --
        # those rows are waiting on their one allowed deferred retry and
        # must only ever be touched by process_pending_retries(). Picking
        # them up here too (e.g. on a --batch-id resume) would let the
        # same email be re-verified through a second, uncontrolled path,
        # defeating the exactly-once guarantee.
        if r["status"] not in ("done", "pending_retry")
    ]
    log.info(
        "Batch ingested",
        extra={"batch_id": batch_id, "emails_in_file": len(emails),
               "newly_inserted": inserted, "to_process": len(todo)},
    )

    run_id = str(uuid.uuid4())
    result_logger.start_run(
        conn, run_id,
        workers=cfg.dispatcher_max_workers,
        timeout_seconds=cfg.dispatcher_timeout_seconds,
        max_retries=0,  # the WINDOWS client never retries (SS6); the
                        # Engine's own ENGINE_MAX_RETRIES is Engine-side
                        # config this process can't see, so recording it
                        # here would be a guess, not a fact
        git_commit=_git_commit(),
        notes=f"dispatcher batch {batch_id} from {json_path}",
    )

    client = EngineClient(
        cfg.engine_hostname, cfg.orlint_api_key, cfg.dispatcher_timeout_seconds
    )
    wd = _make_watchdog(cfg, client, resolved_db_path)
    wd.start()

    counts = {"done": 0, "failed": 0, "pending_retry": 0}
    try:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=cfg.dispatcher_max_workers
        ) as pool:
            futures = {}
            for row in todo:
                # Transition to in_progress on the main thread, at submit
                # time. For a batch smaller than the worker count these all
                # genuinely are in progress at once; for a larger batch this
                # marks "handed to the pool", which is still the true
                # statement a crash investigator needs (work was started,
                # never finished). This is also exactly what makes a
                # watchdog-escalated row correctly resumable: it's already
                # 'in_progress' here, and nothing below ever advances it to
                # 'done'/'pending_retry'/'failed' if the watchdog aborts it
                # before its network call starts.
                db.update_request_status(conn, row["id"], "in_progress")
                started_at = _now_iso()
                fut = pool.submit(_guarded_verify, client, wd, row["email"])
                futures[fut] = (row["id"], row["email"], started_at)

            for fut in concurrent.futures.as_completed(futures):
                request_id, email, started_at = futures[fut]
                try:
                    result, windows_latency_ms = fut.result()
                except WatchdogAborted:
                    # Never attempted -- row stays 'in_progress', picked up
                    # correctly by the same crash-resume path a real process
                    # crash would trigger. No count, no DB write: this row
                    # simply didn't run this pass.
                    log.info("Row skipped: watchdog escalated", extra={"email": email})
                    continue
                except EngineClientError as e:
                    # A transport-level failure on the ORIGINAL attempt
                    # (retry_count is always 0 here -- 'pending_retry' rows
                    # never reach run_batch, see the todo filter above) is
                    # exactly the kind of transient condition the operator
                    # asked to get one deferred retry, not an immediate
                    # permanent 'failed'. process_pending_retries() is the
                    # only place a second failure here becomes truly final.
                    retry_at = _retry_eligible_at(cfg.retry_delay_seconds)
                    if not _safe_db_write("mark_pending_retry", email, wd,
                                           lambda: db.mark_pending_retry(conn, request_id, retry_at)):
                        continue
                    counts["pending_retry"] += 1
                    wd.record_outcome("transport_error")
                    log.warning("Verification failed, queued for one retry",
                                extra={"email": email, "error": str(e),
                                       "retry_eligible_at": retry_at})
                    continue
                except Exception as e:
                    # Defense-in-depth, found by audit: EngineClientError is
                    # meant to be the only exception client.verify() raises, but
                    # a batch processing thousands of unattended real emails
                    # should never let ONE row's unanticipated failure abort
                    # every other row still queued behind it. Left as an
                    # immediate 'failed', NOT retry-queued -- the retry queue is
                    # deliberately scoped to known, named transient conditions
                    # (EngineClientError, result="unknown"), not arbitrary
                    # unanticipated exceptions, which deserve investigation
                    # rather than an automatic second attempt. Also fed to the
                    # watchdog's own separate, non-auto-recoverable threshold
                    # (WATCHDOG_UNEXPECTED_EXCEPTION_THRESHOLD) -- a spike here
                    # is a code-level signal, distinct from transport_error's
                    # infra-level one.
                    if not _safe_db_write("record_failure", email, wd,
                                           lambda: result_logger.record_failure(conn, request_id)):
                        continue
                    counts["failed"] += 1
                    wd.record_outcome("unexpected")
                    log.error("Verification failed with unexpected exception",
                              extra={"email": email, "error": f"{type(e).__name__}: {e}"})
                    continue

                if result.get("result") == _TEMPORARY_RESULT:
                    # A real NormalizedResult, but a transient one -- Reacher's
                    # own "unknown" verdict, on the ORIGINAL attempt. Not
                    # recorded as a verifications row (discarded, same
                    # established precedent as the Engine's own internal
                    # retries not being separately logged -- see logger.py):
                    # the ONE row that matters is whichever attempt (this one,
                    # if the deferred retry never runs for some reason and the
                    # row is manually resolved, or the retry itself) produces
                    # the real final outcome.
                    retry_at = _retry_eligible_at(cfg.retry_delay_seconds)
                    if not _safe_db_write("mark_pending_retry", email, wd,
                                           lambda: db.mark_pending_retry(conn, request_id, retry_at)):
                        continue
                    counts["pending_retry"] += 1
                    wd.record_outcome("temporary")
                    log.info("Temporary result, queued for one retry",
                             extra={"email": email, "result": result.get("result"),
                                    "retry_eligible_at": retry_at})
                    continue

                if not _safe_db_write("record_result", email, wd, lambda: result_logger.record_result(
                        conn, request_id, run_id, result, windows_latency_ms, started_at
                )):
                    continue
                counts["done"] += 1
                wd.record_outcome("done")
                log.info("Verified",
                         extra={"email": email, "quality": result.get("quality"),
                                "result": result.get("result"),
                                "windows_latency_ms": windows_latency_ms})
    finally:
        wd.stop()

    result_logger.finish_run(conn, run_id)
    summary = {
        "batch_id": batch_id, "run_id": run_id,
        "processed": len(todo), **counts,
        "watchdog_aborted": wd.aborted,
        "skipped_by_watchdog": wd.skipped_by_watchdog,
    }
    log.info("Batch complete", extra=summary)
    return summary


def process_pending_retries(db_path: Path | None = None, force: bool = False) -> dict:
    """Runs the one allowed retry for every 'pending_retry' row whose
    retry_eligible_at has passed, across ALL batches (not scoped to one
    --batch-id -- a retry pass is meant to sweep up whatever's due,
    regardless of which original batch queued it).

    Whatever each retry produces -- resolved (VALID/INVALID/CATCH_ALL) or
    still temporary (UNKNOWN again) -- is recorded as final via the normal
    record_result()/record_failure() paths and the row never becomes
    'pending_retry' again: mark_retry_in_progress() sets retry_count=1
    before the network call, and retry_count's CHECK (IN (0,1)) makes a
    second increment impossible even if a future bug tried.

    Meant to be invoked some time after the original run_batch() call --
    a operator re-running this deliberately, or a simple scheduled task
    (Windows Task Scheduler, run every RETRY_DELAY_SECONDS or so) -- never
    a background daemon, never self-scheduling, never recursive. If
    nothing is due yet, this is a fast no-op (one indexed query, zero
    Engine calls)."""
    cfg = windows_config.load_config(require_engine_settings=True)
    if not cfg.use_engine_as_tool1 and not force:
        raise RuntimeError(
            "USE_ENGINE_AS_TOOL1 is false (windows/.env) -- the Engine is "
            "not the live Tool-1 path. Pass --force for a deliberate "
            "validation run against it anyway."
        )

    resolved_db_path = Path(db_path) if db_path else cfg.verification_db
    conn = db.connect(resolved_db_path)
    try:
        return _process_pending_retries_with_connection(conn, resolved_db_path, cfg)
    finally:
        conn.close()


def _process_pending_retries_with_connection(conn, resolved_db_path, cfg) -> dict:
    due = db.requests_eligible_for_retry(conn, _now_iso())
    log.info("Retry pass starting", extra={"due": len(due)})
    if not due:
        return {"processed": 0, "done": 0, "failed": 0}

    run_id = str(uuid.uuid4())
    result_logger.start_run(
        conn, run_id,
        workers=cfg.dispatcher_max_workers,
        timeout_seconds=cfg.dispatcher_timeout_seconds,
        max_retries=0,
        git_commit=_git_commit(),
        notes=f"retry pass, {len(due)} due",
    )
    client = EngineClient(
        cfg.engine_hostname, cfg.orlint_api_key, cfg.dispatcher_timeout_seconds
    )
    wd = _make_watchdog(cfg, client, resolved_db_path)
    wd.start()

    counts = {"done": 0, "failed": 0}
    try:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=cfg.dispatcher_max_workers
        ) as pool:
            futures = {}
            for row in due:
                # mark_retry_in_progress() sets status='in_progress',
                # retry_count=1 BEFORE the call (db.py's own docstring). If
                # the watchdog aborts this row before _guarded_verify's gate
                # lets it through, it's left in exactly that same state --
                # identical to a real crash mid-retry, which db.py already
                # documents as safely resumable via ordinary crash-resume,
                # not something new this watchdog had to invent.
                db.mark_retry_in_progress(conn, row["id"])
                started_at = _now_iso()
                fut = pool.submit(_guarded_verify, client, wd, row["email"])
                futures[fut] = (row["id"], row["email"], started_at)

            for fut in concurrent.futures.as_completed(futures):
                request_id, email, started_at = futures[fut]
                try:
                    result, windows_latency_ms = fut.result()
                except WatchdogAborted:
                    log.info("Retry row skipped: watchdog escalated", extra={"email": email})
                    continue
                except Exception as e:
                    # The one retry is used now, no matter what happened --
                    # this is always terminal, never re-queued.
                    outcome_kind = "transport_error" if isinstance(e, EngineClientError) else "unexpected"
                    if not _safe_db_write("record_failure", email, wd,
                                           lambda: result_logger.record_failure(conn, request_id)):
                        continue
                    counts["failed"] += 1
                    wd.record_outcome(outcome_kind)
                    log.warning("Retry failed, no further automatic retries",
                                extra={"email": email, "error": f"{type(e).__name__}: {e}"})
                    continue
                # ANY real result -- resolved or still "unknown" -- is final
                # now. This is the only place a result="unknown" row is ever
                # actually recorded to `verifications`.
                if not _safe_db_write("record_result", email, wd, lambda: result_logger.record_result(
                        conn, request_id, run_id, result, windows_latency_ms, started_at
                )):
                    continue
                counts["done"] += 1
                wd.record_outcome("done")
                log.info("Retry complete",
                         extra={"email": email, "quality": result.get("quality"),
                                "result": result.get("result")})
    finally:
        wd.stop()

    result_logger.finish_run(conn, run_id)
    summary = {
        "run_id": run_id, "processed": len(due), **counts,
        "watchdog_aborted": wd.aborted,
        "skipped_by_watchdog": wd.skipped_by_watchdog,
    }
    log.info("Retry pass complete", extra=summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run a verify_emails.json batch through the Engine.")
    parser.add_argument("json_path", nargs="?", default=None,
                        help="Path to verify_emails.json (omit with --process-retries)")
    parser.add_argument("--batch-id", default=None, help="Resume an existing batch")
    parser.add_argument("--force", action="store_true",
                        help="Run even with USE_ENGINE_AS_TOOL1=false (deliberate validation runs)")
    parser.add_argument("--process-retries", action="store_true",
                        help="Run the one allowed deferred retry for every "
                             "'pending_retry' row whose delay has elapsed, "
                             "across all batches. Takes no json_path.")
    args = parser.parse_args()

    logging_config.configure_logging()
    try:
        if args.process_retries:
            summary = process_pending_retries(force=args.force)
        else:
            if not args.json_path:
                print("ERROR: json_path is required unless --process-retries is given", file=sys.stderr)
                sys.exit(1)
            summary = run_batch(Path(args.json_path), batch_id=args.batch_id, force=args.force)
    except (RuntimeError, ValueError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(summary, indent=2))
