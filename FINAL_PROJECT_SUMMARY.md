# Orlint Verification Engine — Final Project Summary

**v1.0.0, frozen 2026-07-17.** This is the closing document for the
build-through-validation arc: Sprints 1-4 (software), Sprint 5 (VPS
deployment + hardening), and the post-hardening production validation
pass. Read this first for the complete picture; it links out to the
detailed reports rather than repeating them verbatim.

---

## 1. Architecture Overview

A self-hosted email-verification service wrapping the open-source
**Reacher** tool, built to reduce Orlint's dependency on commercial
verification services for the campaign pipeline's Tool-1 step. Two
halves:

- **`engine/`** — a FastAPI service (`main.py`) that wraps Reacher
  (`providers/reacher.py`), normalizes its output into one canonical
  `NormalizedResult` shape (`models.py`), and scores
  quality/result/confidence (`confidence.py`). Deployed via Docker
  Compose on a Webdock VPS (`comacksverify`, 193.180.209.189) alongside
  the Reacher container itself and Caddy for TLS termination. Reacher's
  port is never exposed to the host — only reachable over the internal
  Docker network, only from the Engine.
- **`windows/`** — the Windows-side batch client
  (`dispatcher.py`/`engine_client.py`/`logger.py`/`csv_export.py`) that
  reads a batch of emails from JSON, calls the Engine's `/api/v1/verify`
  over HTTP with an API key, records results in SQLite (the system of
  record — the VPS itself is deliberately stateless), and projects a
  Tool-1-shaped CSV export on demand.

Full design rationale: `ARCHITECTURE.md`. Real Reacher internals,
confirmed from source: `REACHER_TECHNICAL_REFERENCE.md`.

## 2. Major Features

- `/healthz` and `/version` — real liveness/readiness signals, including
  live Reacher version reporting (not a stub).
- `/api/v1/verify` — the one canonical contract: constant-time API-key
  auth, request validation (including a length bound added this pass),
  thread-pool-offloaded Reacher calls with retry + exponential backoff,
  and a normalized response that's never a silent wrong answer or a bare
  crash.
- Full Windows-side batch pipeline: ingest → dispatch (concurrent,
  bounded) → SQLite record → CSV export, with crash-resume support
  (`--batch-id`) and a real single-writer SQLite discipline (no DB write
  ever crosses into a worker thread).
- Production infrastructure: firewall, Fail2Ban, automatic security
  patching, per-container memory limits, health checks, daily automated
  backups with off-box copies, lightweight monitoring — all real,
  reboot-tested, not just configured.

## 3. Bugs Found and Fixed (chronological across the whole project)

**Sprint 1 review:** migration mechanism silently skipped malformed
filenames/duplicate versions (now raises `MigrationError`); missing
DB-level `CHECK` on `verification_requests.status`; missing `pytest` in
requirements; a doc/config path-resolution mismatch; `main.py` didn't
fail loud at boot on a missing `ORLINT_API_KEY`.

**Sprint 2-4 combined review (5 bugs):** Reacher's `unknown` verdict
mapped to `quality="bad"`, silently dropping transient failures from the
retry pool; the identical bug class in `csv_export.py`'s `_subresult()`;
a non-atomic two-transaction DB write that could orphan a row on crash;
`/version` never actually calling Reacher's real version endpoint;
`dispatcher.py` crashing an entire batch on one malformed JSON entry.

**Production validation pass (11 bugs, this document's primary subject):**

| # | Component | Bug | Severity |
|---|---|---|---|
| 1 | `windows/engine_client.py` | Uncaught `http.client.HTTPException` could crash an entire batch run | Medium |
| 2 | `windows/dispatcher.py` | Missing broad exception fallback per-row | Medium |
| 3 | `windows/db.py` | No `PRAGMA busy_timeout` — concurrent reads could hit immediate lock errors | Low-Medium |
| 4 | `engine/providers/reacher.py` | Zero backoff between retries | Medium |
| 5 | `engine/config.py` + `providers/reacher.py` | **Negative `ENGINE_MAX_RETRIES` silently disabled all verification while `/healthz` stayed green** — the single scariest finding across the whole project: a total, invisible outage condition | **Medium (highest real-world impact)** |
| 6 | `engine/main.py` | No length limit on `email`; reachable pre-auth due to Pydantic-before-auth ordering (confirmed live: a 2MB payload reached Reacher with a 200) | Medium |
| 7 | `engine/main.py` | No exception guard around the provider call; violated the endpoint's own documented error contract | Low-Medium |
| 8 | `engine/providers/reacher.py` | Non-object 200 JSON response uncaught | Low |
| 9 | `engine/providers/reacher.py` | `bool()` on external fields could silently invert on type drift | Low |
| 10 | `windows/csv_export.py` | CSV/formula injection (OWASP-recognized) | Low |
| 11 | `windows/engine_client.py` | `http://` accepted for any host, risking cleartext API-key exposure on a careless future edit | Medium |

Every one of the 11 shipped with a new regression test; all deployed
live and confirmed via a 12/12-check smoke test against real mail
servers. Full detail: `PRODUCTION_VALIDATION_REPORT.md`.

**A real near-incident during deployment (not a code bug, an operational
one):** a leftover placeholder `engine/deploy/.env` from earlier local
testing nearly overwrote the VPS's real production secrets during the
first sync of this pass. Caught within minutes, before any container
used the bad file; zero downtime; permanently excluded from all future
syncs. Full account in `PRODUCTION_VALIDATION_REPORT.md` Section 8a —
included here because it's a genuine lesson, not swept under the rug.

## 4. Performance Summary

Real, measured (not estimated) data across three concurrency tiers:

| Concurrency | Requests | Throughput (burst) | P50 | P95 | P99 | Errors |
|---|---|---|---|---|---|---|
| 5 | 30 | 378.5/min | 1.083s | 1.596s | 1.682s | 0 |
| 10 | 40 | 703.9/min | 1.068s | 1.525s | 1.634s | 0 |
| 20 | 60 | 1161/min | 0.786s | 1.566s | 1.584s | 0 |

Zero errors at every tier. Resource usage stayed low and flat at every
tier tested — this system is never close to CPU/RAM-bound at any
concurrency validated; the real constraint on worker count is the
Chrome-path memory ceiling (Section 6), not throughput or resource
exhaustion. A full 45-minute soak test (250 real calls, 0 errors)
confirmed engine memory, file descriptors, and process counts all stable
over time. See `PRODUCTION_VALIDATION_REPORT.md` Sections 1-2 for full
detail, including the one open stability question (Reacher's own slow
memory climb, Section 12 below).

## 5. Security Improvements

From the infrastructure hardening pass (`PRODUCTION_READINESS_REPORT.md`,
Security 88/100): key-only SSH, Fail2Ban, automatic security patching,
UFW locked to exactly 22/80/443, all secrets 256-bit random and
`chmod 600`, no privileged containers, Reacher/Engine unreachable except
via Caddy, digest-pinned third-party image.

From this pass's dedicated security review (`PRODUCTION_VALIDATION_REPORT.md`
Section 8): confirmed clean on secret leakage, path traversal, injection,
SSRF, unsafe file handling, and error-response information exposure.
Two real fixes: CSV/formula injection (bug #10 above) and the HTTP-
downgrade cleartext-key risk (bug #11 above, closed out ahead of its
originally-planned Sprint 6 deadline).

## 6. Production Configuration

**Determined this pass, under an explicit stability-over-throughput
mandate**, using real benchmark data at concurrency 5/10/20 (Section 4
above) plus the real Chrome-path memory math established earlier in this
project (Reacher's 900MB container limit ÷ ~150MB per concurrent
headless-Chrome instance ≈ 6 concurrent Chrome-path verifications before
an OOM-kill risk).

| Setting | Value | Why |
|---|---|---|
| **Recommended worker count** (`DISPATCHER_MAX_WORKERS`) | **5** | Real-tested, 0 errors. Keeps a genuine margin under the ~6-instance Chrome-OOM ceiling (5×150MB=750MB vs. the 900MB cap) instead of sitting at it. The target workload is covered many times over even at this deliberately conservative value (Section 7). |
| **Absolute maximum worker count** | **10** | Also real-tested, 0 errors — but sits with less margin under the Chrome-OOM ceiling and is not recommended as the steady-state value under the new stability-first priority. Never exceed 10 without new evidence; 20 was tested clean too but is explicitly demoted given the Chrome-path risk math, not recommended at any point going forward. |
| **Recommended Chrome-path concurrency** | **≤5 simultaneous** | No independent lever exists in this architecture — Reacher decides internally whether a domain needs headless-Chrome verification, and our own concurrency control (`DISPATCHER_MAX_WORKERS`) is the only real throttle. Capping the worker count at 5 achieves this structurally, for all traffic, not just the Chrome-path portion. |
| **Maximum safe queue size** | Not hard-enforced by code; operationally keep single-batch submissions to **≤2,000 rows** | `ThreadPoolExecutor`'s queue bounds concurrent *work* (via `max_workers`), not queued Future count — a very large batch creates one Future + one DB write per row up front. 2,000 is a comfortable multiple of every real batch this project has run (tens to low hundreds) with room for the new target workload split across a handful of batches. |
| **Recommended batch size** | **500-1,000 rows per batch**, several batches per day rather than one giant run | Matches real historical batch sizes; at the recommended worker count, a 1,000-row batch completes in an estimated 5-6 minutes (Section 7) — fast enough that splitting a day's volume into several batches costs nothing operationally and gives cleaner crash-resume granularity. |

**CPU/RAM at the recommended configuration (concurrency 5), real
measurement:** Engine 0.26% CPU, 40MB/256MB (15.7% of limit); Reacher
0% CPU (idle between calls), 287MB/900MB (31.9% of limit); Caddy 0% CPU,
19MB/200MB (9.4% of limit). Host RAM: ~586MB/1.6GB used, 1.1GB available.
Essentially idle-level resource usage — enormous headroom remains at
this configuration.

**Why this is the best balance:** the target workload
(10,000-20,000/day) requires, at the conservative sustained-throughput
estimate below, roughly 1.75 hours of continuous processing time in the
worst case — and real usage is batch-driven, not continuous, so actual
wall-clock demand is a small fraction of even that. There is no
throughput pressure justifying a higher worker count. Meanwhile, the one
real structural risk this whole validation pass identified (Reacher's
Chrome-path memory ceiling) scales directly with worker count. Choosing
5 over 10 or 20 costs nothing in practice — every real batch still
completes in minutes — while removing a real risk category entirely
rather than just accepting a low-probability version of it. This is
exactly the tradeoff the operator's stability-first mandate asks for.

## 7. Capacity Estimates

**Explicitly an extrapolation from real burst data, not an independently
measured sustained figure** — by deliberate choice (confirmed with the
operator during this pass), to avoid the real-traffic volume a genuine
10+ minute sustained-load test would require against a small set of real
mail providers.

- Real measured burst at the recommended concurrency (5): **378.5
  emails/min**.
- Applying a 50% conservative safety discount (the same methodology used
  throughout this pass, accounting for real-world SMTP variance and
  backoff delays not present in a tight burst): **~189 emails/min
  reasoned sustained estimate.**
- **Expected daily capacity: the target (10,000-20,000) is covered with
  large headroom.** At the conservative 189/min estimate, clearing
  20,000 emails end-to-end (if run as one continuous stream, which real
  usage never does) would take **~106 minutes**. Split into the
  recommended 500-1,000-row batches across a day, each batch completes
  in single-digit minutes.
- **Expected monthly capacity:** at the target rate (10,000-20,000/day ×
  30), **300,000-600,000/month** is the real expected volume — well
  within the system's real headroom (the conservative theoretical
  ceiling at this configuration is over 270,000/day if ever run
  continuously, which is not this pipeline's usage pattern and not a
  claim this document makes as a real operational figure).

## 8. Operational Limits

- No hard code-level cap on batch size or queue depth — see Section 6's
  recommended operational guideline (≤2,000/batch).
- `DISPATCHER_TIMEOUT_SECONDS=120` — confirmed still safe against the
  real worst-case single-call time with the new backoff
  (30s × 3 attempts + backoff ≈ 91.5s, comfortably under 120s).
- Reacher's own SMTP timeout: 30s per attempt (`REACHER_SMTP_TIMEOUT`).
- `ENGINE_MAX_RETRIES=2` (3 total attempts), with exponential backoff
  (0.5s base, doubling, capped 10s) — added this pass, previously
  missing entirely.

## 9. Monitoring Recommendations

Current state (from the hardening pass): lightweight cron-based
monitoring (`~/monitor.sh`, every 15 minutes) writing to a log file —
passive, no active paging. **Recommended additions, not yet built** (out
of this freeze's scope, a candidate for a future version): a real
notification channel (webhook/ntfy.sh) wired to the existing
`monitor.sh` output so a disk-fill or unhealthy-container condition
actually pages someone instead of waiting to be discovered; active
alerting specifically on `/healthz` returning `reacher_reachable: false`
for more than one check interval (the exact failure mode the negative-
retries bug, #5 above, could have hidden even after this fix, if some
future config error produces a different silent failure).

## 10. Backup & Recovery Summary

Full procedure: `RESTORE.md`. Summary: daily automated backups on the
VPS (`~/backup.sh`, 2am cron) covering the deployed engine code +
secrets and Caddy's TLS state; last 7 retained locally, pruned
automatically; a manual off-box pull to this Windows machine has been
run and verified restorable (including a real restore-into-a-throwaway-
volume test for Caddy's TLS state). **This pass added a second, real
verification of the restore path under pressure**: the `.env`-overwrite
near-incident (Section 3) was resolved by actually restoring from a
fresh backup taken moments earlier — a real, unplanned, successful use of
this exact recovery mechanism, not just a documented procedure that's
never been exercised.

## 11. Remaining Technical Debt

Ranked by severity, none blocking (full detail with reasoning:
`PRODUCTION_VALIDATION_REPORT.md`'s "Remaining technical debt" section):

1. Reacher's slow memory climb — real, small, not yet resolved as leak
   vs. slow settling; low risk given real headroom (32% of cap at test's
   end); needs a longer soak test, not a code change.
2. Production API key will eventually live in an OneDrive-synced path
   with no OS-level protection — a policy decision, not a bug, made more
   concrete by the real near-incident this pass surfaced.
3. `dispatcher.py --force` gate has no safeguard beyond itself — carried
   forward, operator's explicit call.
4. `dispatcher.py --batch-id` doesn't validate a resumed batch matches
   the input file — operator-error-only trigger, no data corruption
   risk, needs a product decision on the right failure mode.
5. No code-level max-batch-size enforcement — real but low-urgency at
   both current and target-workload scale (Section 6's operational
   guideline covers it without a code change).
6. Headless-Chrome (Yahoo/Hotmail-B2C) verification reliability — a
   pre-existing, independent open question, low real-world impact given
   this pipeline's near-zero consumer-webmail traffic share.

## 12. Future Improvements (candidates for a future version — NOT this freeze)

- A longer (multi-hour) soak test to resolve the Reacher memory question.
- Active alerting/paging wired to the existing monitoring.
- A max-batch-size guard in `dispatcher.py`, if real usage ever
  approaches the operational ceiling this document recommends.
- A dedicated investigation into headless-Chrome reliability.
- The Sprint 9-style side-by-side comparison against real campaign data,
  which is the actual prerequisite for deciding whether to flip
  `USE_ENGINE_AS_TOOL1` and route real campaign traffic through this
  service — **explicitly not part of this freeze's scope.** This
  document freezes the *service* as stable; it does not decide the
  separate question of whether/when to make it the live Tool-1 provider.

---

See `OPERATIONS_RUNBOOK.md` for day-to-day operating procedures.
