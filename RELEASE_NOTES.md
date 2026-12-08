# Orlint Verification Engine — v1.0.0

**2026-07-17 — First production-validated release.**

## Post-freeze addendum (2026-07-17, same day): deferred exactly-once retry queue

A real behavioral change to the Windows-side dispatcher only — **no
Engine/VPS code changed, no redeploy needed.** `ENGINE_VERSION` stays
`1.0.0`.

Previously, a temporary result (Reacher's own `result="unknown"`, or a
transport-level failure reaching the Engine at all) became a final
`done`/`failed` row immediately, on the first attempt, with no automatic
follow-up. Now: such a result is queued as `pending_retry` instead, and
gets exactly one deferred re-attempt (delay configurable via
`RETRY_DELAY_SECONDS` in `windows/.env`, default 900s) via a new CLI mode,
`dispatcher.py --process-retries`. Whatever that one retry produces —
resolved (VALID/INVALID/CATCH_ALL) or still temporary — is final; the row
is never queued a third time. This is enforced structurally, not just by
code discipline: `verification_requests.retry_count` has a database-level
`CHECK (IN (0,1))` constraint, and `run_batch()`'s normal batch-processing
query explicitly excludes `pending_retry` rows, so there is exactly one
code path in (the original attempt) and one code path out (the dedicated
retry pass) with no way for a row to cycle between them more than once.

**Migration:** `windows/migrations/0002_retry_once_queue.sql` (schema
version 2). Purely additive — confirmed safe by running it against the
real, pre-existing local `verification.db` (30 real rows from earlier
validation runs survived intact, `retry_count` correctly defaulted to 0
for all of them).

**Operationally:** `dispatcher.py --process-retries` is meant to be
invoked some time after the original batch — a deliberate second
invocation (manual, or a simple scheduled task), never a background
daemon. If nothing is due yet, it's a fast no-op (one indexed query, zero
Engine calls).

All 45 windows tests pass (6 new: the exclusion of `pending_retry` from
batch resume, both retry outcomes — resolved and still-temporary — the
delay-not-elapsed case, and the `retry_count` CHECK constraint itself).

## Second post-freeze addendum (2026-07-17, same day): runtime resilience watchdog

Also Windows-side dispatcher only — **no Engine/VPS code changed, no
redeploy needed.** Built from an explicit "final review" request: document
what already exists before adding anything, implement only genuine gaps.

**Already real, not rebuilt:** Chrome/Reacher crash recovery is Docker's
own `restart: unless-stopped` + healthcheck on every container plus
Reacher's own internal Chrome-instance pool — this watchdog has no
visibility into or control over the VPS and doesn't try to. A worker
"hanging" past its timeout is already structurally impossible
(`engine_client.py`'s hard `urllib` timeout converts every failure mode to
`EngineClientError`); a worker "crashing" independently is already
structurally impossible (each thread does one pure function call, any
exception surfaces through `fut.result()`, already caught per-row).

**The real, found gap:** if the Engine went down entirely mid-batch, there
was no proactive detection — every remaining row would queue up and fail
one at a time, each after its own full timeout, silently becoming
`pending_retry` in a slow trickle a human might not notice for a long time.
There was also no live progress/stall detection, no resource-ceiling
awareness of the dispatcher process itself (RAM/disk/handles), and no
independent health probe running *during* a batch.

**What was built:** `windows/watchdog.py` (`BatchWatchdog`), started
alongside `run_batch()`/`process_pending_retries()`. A background thread
polls (default every 15s): an independent `/healthz` probe (new
`EngineClient.check_health()`), rolling transport-error rate, whole-batch
stall detection, dispatcher-process RSS and open-handle count (via the new
`psutil` dependency), and free disk space. On a recoverable problem
(Engine unreachable, stall, high error rate, high RSS/handles): pauses new
work (`gate()`, checked by each worker immediately before its network
call — already-in-flight calls finish naturally, they can't be safely
interrupted mid-request), attempts a bounded, safe recovery (re-probe
`/healthz` on backoff, or force a GC pass for a resource spike — the
honest ceiling of what's actually recoverable in a threaded Python
process without abandoning in-flight work), and either resumes or
escalates. On a non-recoverable problem (disk critically low, an
unexpected-exception count spike — a code-level signal, not transient
noise) it escalates immediately, no recovery attempted.

**Escalation needed zero new state:** a row the watchdog gates out before
its call starts is simply left `in_progress` — the exact same state a real
process crash already leaves a row in, which the pre-existing crash-resume
design already knows how to pick back up on a plain re-run of the same
`--batch-id`. Nothing new was invented for "safe stop and resume without
duplicate work"; this reuses what already existed.

**Config:** 13 new `WATCHDOG_*` variables in `windows/.env`, all with real
defaults — zero config required to get the behavior. `WATCHDOG_ENABLED=false`
reproduces the exact pre-watchdog behavior with no gating at all.

All 69 windows tests pass (24 new: 22 direct watchdog unit/integration
tests covering every detection category and the recovery/escalation paths,
plus 2 full dispatcher-level tests confirming a real escalated batch
leaves rows correctly resumable and that `WATCHDOG_ENABLED=false` is a
true no-op).

**Follow-up fixes from a subsequent production-guarantees review, same
day:** 3 real gaps found by reading the actual code, not speculation --
(1) the watchdog's monitor thread kept re-detecting and re-escalating the
same already-terminal condition on every poll tick after escalating once
(confirmed live in this project's own test log output as 3 duplicate
"escalating" lines in a single run) -- fixed, the loop now exits once
`abort_event` is set; (2) a genuine per-row DB-write failure (disk full, a
locked file) previously propagated straight out of the batch loop and
crashed the entire process with an unhandled exception (`sqlite3` errors
aren't among the types `__main__` catches) instead of being isolated like
every other per-row failure -- fixed with a `_safe_db_write()` wrapper at
every write site, feeding the failure into the watchdog's own
`unexpected`-outcome tracking; (3) the SQLite connection opened at the
start of each `run_batch()`/`process_pending_retries()` call was never
explicitly closed, relying on process exit -- low real impact given this
is always a one-shot CLI invocation today, but fixed anyway with a
`try/finally`. All 71 windows tests pass (2 more regression tests added).

This repo has no git history (`git status` confirms it isn't a git
repository), so this "tag" is the `ENGINE_VERSION` constant in
`engine/main.py` (bumped from the Sprint-2-era placeholder
`0.2.0-sprint2` to `1.0.0`) plus this file, not a git tag. `GET /version`
on the live service reports this string — the authoritative way to
confirm which build is actually running.

This release is the outcome of a 9-section production-validation pass
(`PRODUCTION_VALIDATION_REPORT.md`) run after infrastructure hardening
was already complete (`PRODUCTION_READINESS_REPORT.md`, Security 88/100,
Reliability 90/100). It is the first release considered for freezing as a
stable internal service — see that report's final recommendation.

## Changes

- Real benchmark suite (`ops/benchmark.py`) and long-run soak test
  (`ops/soak_test.sh`) added as permanent, reusable repo assets (both had
  previously only existed ad hoc on the VPS).
- `engine/main.py`: `ENGINE_VERSION` bumped `0.2.0-sprint2` → `1.0.0`.

## Bug fixes

All 11 fixes below shipped with new regression tests; full suites pass
(45 engine tests, 39 windows tests). See `PRODUCTION_VALIDATION_REPORT.md`
Sections 3/4/7/8 for the complete evidence and reasoning behind each.

| # | Component | Fix | Severity |
|---|---|---|---|
| 1 | `windows/engine_client.py` | Catch `http.client.HTTPException` (truncated/malformed HTTP responses) so one row's transient network hiccup can't crash an entire batch | Medium |
| 2 | `windows/dispatcher.py` | Broad `except Exception` fallback per-row, defense in depth alongside #1 | Medium |
| 3 | `windows/db.py` | `PRAGMA busy_timeout = 5000` — concurrent reads (e.g. `csv_export.py` mid-batch) wait briefly instead of hitting an immediate lock error | Low-Medium |
| 4 | `engine/providers/reacher.py` | Exponential backoff between retries (0.5s base, doubling, capped 10s) — previously zero backoff existed | Medium |
| 5 | `engine/config.py` + `engine/providers/reacher.py` | Negative `ENGINE_MAX_RETRIES` previously disabled all real verification calls silently while `/healthz` kept reporting healthy — now fails loud at boot, plus a defense-in-depth clamp in the provider | **Medium (highest-impact fix this release — silent total outage)** |
| 6 | `engine/main.py` | `email` field had no length limit; a 2MB payload reached Reacher, and — since Pydantic validates the body before the API-key check runs — this was reachable by an unauthenticated caller. Now capped at 320 chars (RFC 3696/5321's real max) | Medium |
| 7 | `engine/main.py` | `/api/v1/verify`'s provider call had no exception guard; an unexpected exception became a bare 500 with no structured logging, violating the endpoint's own documented contract. Now logged and converted to a well-formed transient result | Low-Medium |
| 8 | `engine/providers/reacher.py` | A 200 response with non-object JSON (e.g. a bare list) reached `_translate()` uncaught | Low |
| 9 | `engine/providers/reacher.py` | `bool(x)` on external SMTP/misc fields could silently invert on a future stringified value | Low |
| 10 | `windows/csv_export.py` | CSV/formula injection (OWASP-recognized) — email/didyoumean/error fields written unescaped | Low |
| 11 | `windows/engine_client.py` | Any explicit `http://` prefix on `ENGINE_HOSTNAME` was accepted verbatim, risking a cleartext API-key leak on a careless future cutover edit. Now refused for any non-loopback host | Medium |

## Breaking changes

- **`/api/v1/verify` behavior change (fix #7):** an unexpected exception
  from the provider previously returned a bare HTTP `500`. It now returns
  `200` with a well-formed `NormalizedResult` (`quality=risky`,
  `result=unknown`, `error_reason` populated with the real exception
  detail). Any caller that specifically branched on a `500` from this
  endpoint to detect "the provider crashed" will no longer see one —
  it will see the same shape it already gets for a genuine Reacher
  transport failure. `windows/dispatcher.py`/`engine_client.py` already
  treat this correctly (records a normal `done` row with the error
  detail preserved, not a `failed` row) — this is a behavior improvement
  for that caller, not a regression, but is a real, deliberate contract
  change worth naming explicitly for any other future caller.
- **`email` field now capped at 320 characters** (fix #6). Any caller
  submitting a longer string now gets `422` instead of the request
  reaching Reacher. No real email address is anywhere near this length
  (RFC 5321's actual limit is 254 for the full address); this should not
  affect any real traffic.
- **`ENGINE_HOSTNAME` with an explicit `http://` prefix now raises at
  client construction time unless the host is `localhost`/`127.0.0.1`**
  (fix #11). Only affects `windows/.env` if it's ever set to `http://`
  against a real hostname — the current local-dev value
  (`http://localhost:8000`) is explicitly exempted and unaffected.
- **`ENGINE_MAX_RETRIES` set to a negative value now fails loud at Engine
  boot** (fix #5) instead of silently starting with verification
  effectively disabled. No currently-deployed config uses a negative
  value (confirmed: production `.env` uses the default), so this should
  not affect the live service, but it is a stricter validation than
  before.

## Configuration changes

None required for this deployment — no new required environment
variables were introduced. `ENGINE_MAX_RETRIES`, `DISPATCHER_MAX_WORKERS`,
and all existing `.env` values keep their current production settings.

## Known limitations

- **Chrome-path concurrency ceiling below the configured worker count.**
  `DISPATCHER_MAX_WORKERS=20` exceeds Reacher's real Chrome-path memory
  ceiling (~6 concurrent instances before its 900MB container limit
  triggers an OOM-kill, per real measurement this pass). A burst of
  concurrent Chrome-path (Yahoo/Hotmail-B2C) requests specifically could
  trigger this and collaterally affect other in-flight verifications
  sharing that container. Low real-world frequency given this pipeline's
  near-zero consumer-webmail traffic share; not mitigated this release,
  flagged for an operator decision (lower worker count / raise Reacher's
  memory limit within the 1.6GB budget / accept as-is).
- **Headless-Chrome verification reliability against Yahoo/Hotmail-B2C**
  remains an open correctness question independent of this release —
  every real test this project has run against a Yahoo-domain address has
  shown high latency and occasional `WebDriverError` in earlier sessions.
  Unchanged by this release.
- **`dispatcher.py --batch-id` doesn't validate a resumed batch matches
  the input file** passed on that run. Requires operator error to
  trigger; the database's own uniqueness constraint prevents row-level
  corruption, it would just silently merge two logically distinct
  batches under one ID.
- **`dispatcher.py --force` gate has no safeguard beyond the flag
  itself** (carried forward from the Sprint 5 go/no-go report, unchanged
  this release).
- **The real `ORLINT_API_KEY` will eventually live in `windows/.env`**,
  which sits inside this machine's OneDrive sync scope with no
  OS-level protection equivalent to the VPS's `chmod 600`. Currently only
  a placeholder value is present; this needs a policy decision before the
  real production key is ever written there.
- **Sustained/monthly verification capacity is an extrapolation from real
  burst data (~1161 emails/min at concurrency 20), not an independently
  measured sustained figure** — deliberately, to avoid extra real-traffic
  volume against real mail providers (gmail.com, microsoft.com) beyond
  what this validation pass already ran. For this pipeline's real
  batch-driven usage pattern (tens to low hundreds of emails per run),
  this is not the binding constraint: the largest real batch this
  project has seen (500 rows) completes in an estimated ~26-52 seconds.
  Full reasoning in `PRODUCTION_VALIDATION_REPORT.md` Section 9.
- **Reacher's memory shows a real, slow, continuous climb** under
  sustained real traffic (+13MB over ~36 minutes in a 45-minute soak
  test, ending at 32% of its 900MB container limit) that this release's
  testing window could not resolve as a genuine slow leak vs. normal
  settling that a longer run would show plateauing. Low immediate risk
  given real headroom remaining; worth a longer (multi-hour) soak test
  before this becomes operationally relevant.
- **This repo has a placeholder `engine/deploy/.env`** (from earlier
  local Docker Desktop testing) that must never be synced to the VPS —
  a real near-incident during this release's own deployment (caught
  before any container used it, no impact, see
  `PRODUCTION_VALIDATION_REPORT.md` Section 8a). Any future manual
  deployment must exclude `deploy/.env` explicitly, as
  `DEPLOYMENT_PLAN.md` now documents.
- **No monitoring/alerting for the specific new failure classes this
  release addresses** (e.g. the silent-negative-retries condition) beyond
  the existing passive `monitor.sh` log — a misconfiguration of this
  specific kind would now fail loud at boot (the correct behavior) but
  there's no active paging if it does.

## Recommended production settings

**Finalized same day, under an explicit operator stability-over-throughput
directive — this supersedes this release's own earlier throughput-first
analysis.** Full reasoning: `FINAL_PROJECT_SUMMARY.md` Section 6.

- `DISPATCHER_MAX_WORKERS=5` (set in `windows/.env`). Concurrency 5/10/20
  were all benchmarked with zero errors, but 5 keeps a real margin under
  Reacher's ~6-instance Chrome-path memory ceiling instead of sitting at
  or above it — and the target workload (10,000-20,000/day) is covered
  with large headroom even at this deliberately conservative value.
  Absolute maximum if ever needed: 10 (also benchmarked clean).
- `ENGINE_MAX_RETRIES=2` (unchanged; now paired with real exponential
  backoff between attempts, previously missing).
- `DISPATCHER_TIMEOUT_SECONDS=120`: confirmed still safe against the real
  worst-case single-call time with the new backoff (30s x 3 attempts +
  backoff ≈ 91.5s).
- No batch-size ceiling is enforced by code today; operationally, keep
  single batches to 500-1,000 rows, run several per day rather than one
  large batch — see `FINAL_PROJECT_SUMMARY.md` Section 6/7 for the
  reasoning and capacity math.

## Deployment record

Deployed to the live VPS (`comacksverify`, 193.180.209.189) on
2026-07-17, following `DEPLOYMENT_PLAN.md`. Pre-deploy backup taken
(`2026-07-17_080653`), only the `orlint-verification-engine` container
rebuilt (Reacher and Caddy untouched throughout), 12/12 live smoke test
checks passed, zero new errors in post-deployment logs. Full record in
`PRODUCTION_VALIDATION_REPORT.md` Section 8a.

## Freeze status

Recommended for freeze as a stable internal service — no critical issues
remain. Full reasoning and the complete list of non-blocking open items
in `PRODUCTION_VALIDATION_REPORT.md`'s "Freeze recommendation" section.
This is distinct from, and does not itself recommend, cutting the real
campaign pipeline over to use this Engine as the live Tool-1 replacement
(`USE_ENGINE_AS_TOOL1`) — that Sprint 6 decision is out of scope for this
release.
