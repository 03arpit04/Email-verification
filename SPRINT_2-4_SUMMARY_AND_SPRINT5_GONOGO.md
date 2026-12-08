# Sprints 2-4 — Combined Summary + Sprint 5 Go/No-Go

Status: **Sprints 2, 3, and 4 complete, specialist-reviewed, all findings
incorporated.** This covers the combined push the operator asked for
(implement through Sprint 4, then stop for an explicit go/no-go on Sprint
5). Sprint 5 (VPS deployment) has **not** started — see the recommendation
at the end.

---

## 1. What was built and validated this pass

**Sprint 2 (mocked Engine):** `engine/models.py`, `engine/providers/base.py`,
`engine/providers/reacher.py`, `engine/confidence.py`, `engine/catchall.py`,
`engine/main.py`'s `/api/v1/verify`. Fully tested against mocked Reacher
HTTP responses — every branch REACHER_TECHNICAL_REFERENCE.md documents
(safe/invalid/risky/unknown, catch-all, disposable, role-account,
malformed JSON, retryable/non-retryable statuses).

**Sprint 3 (real Reacher, locally):** `engine/deploy/docker-compose.yml`,
`Dockerfile`, `.env`. **Live-validated, not just built** — WSL2/Docker
Desktop blocker (see prior memory) resolved, full stack (`reacher` +
`orlint-verification-engine`) built and started successfully via
`docker compose up -d --build`. Confirmed live:
- `GET /healthz` → `200`, `reacher_reachable: true`
- `POST /api/v1/verify` against `test@gmail.com` → real
  `is_reachable: "risky"`, `role_account: true`, correctly translated to
  `NormalizedResult`, real latency ~1.6s
- A nonexistent-domain address → `quality: bad, result: invalid`, correct
- Wrong `X-Orlint-Key` → `401`, correct (constant-time comparison confirmed
  live, not just by reading the code)
- `GET /version` → now reports the real Reacher build (`0.11.6`), fixed
  this pass (see bugs below)

**Sprint 4 (full local pipeline):** `windows/engine_client.py`,
`windows/logger.py`, `windows/dispatcher.py`, `windows/csv_export.py`.
**Live-validated against a real 15-email batch** drawn from a real
production `verify_emails.json` (`regulatory_daily_2026-07-16`) — the full
chain (`verify_emails.json` → SQLite `pending` rows → real Docker
Engine/Reacher → SQLite `done` rows with populated `verification_id` → CSV
export) ran end to end. Output CSV header is byte-identical to a real
historical Tool-1 export
(`regulatory_daily_2026-07-13_epa/verifier_export.csv`):
```
email,quality,result,resultcode,subresult,free,role,didyoumean,error
```

**Test counts, both green:** `windows/tests` — 36 passed. `engine/tests` —
40 passed. (Run as two separate `pytest` invocations, per the known
`test_config.py` basename collision.)

---

## 2. Combined specialist review (Reacher Technical Specialist, Database &
Performance Engineer, QA Engineer — adversarial) — all three run in
parallel across the whole Sprint 2-4 increment, as the operator asked.

### Real bugs found and fixed this pass

1. **`confidence.py` / `providers/reacher.py`: Reacher's `unknown` verdict
   was mapped to `quality="bad"`.** Found live during Sprint 3/4 validation,
   not by review. This is a transient condition (the SMTP check itself
   errored — greylisting/timeout/block), not a mailbox verdict, but the
   existing downstream pipeline (`stage5c_cascade_verify.py`) drops
   `quality=="bad"` rows before ever checking for transience. The bug would
   have silently removed every transient failure from the retry/escalation
   pool. Fixed to `quality="risky", result="unknown"` in both files; the
   same transport-failure branch in `providers/reacher.py` fixed
   identically. Independently confirmed correct by all three specialist
   reviews.

2. **`csv_export.py`'s `_subresult()`: same bug class, one file over.**
   Found by the QA adversarial review. Any `result` value that wasn't
   exactly `"ok"`/`"catch_all"`/`"unknown"` (schema drift, a future Engine
   change, an empty string) fell through to the `invalid`/`no_mailbox`
   branch — silently mislabeling a possibly-good address as a final,
   non-retryable verdict. Fixed: only `"invalid"` explicitly reaches the
   `dns_error`/`no_mailbox` split; everything else (including `"unknown"`
   and any unrecognized value) now maps to `"unknown"`, matching
   `stage5c_cascade_verify.py`'s own `classify_tool1_row()` rule
   ("unrecognized/missing shape -- treat as retry-worthy, never silently
   drop a row"). Regression test added.

3. **`logger.record_result()`: non-atomic two-transaction write.** Found
   by the Database & Performance Engineer, independently confirmed by QA.
   The `verifications` INSERT and the matching `verification_requests`
   UPDATE were committed separately. A crash in the narrow window between
   them would leave an orphaned `verifications` row (no request pointing at
   it) while the request stayed `in_progress` — which the crash-resume path
   correctly retries, producing a *second* `verifications` row for the same
   email. This violated ARCHITECTURE.md §8's "one row per email, final
   outcome" invariant under a crash. Fixed: `db.update_request_status()`
   gained a `commit: bool = True` parameter; `record_result()` now performs
   both writes and commits once, atomically.

4. **`main.py`'s `/version` endpoint: `provider_versions` was a permanent,
   hardcoded `{}`.** Found by the Reacher Technical Specialist. Nothing
   ever called Reacher's real `/version` from this endpoint, despite
   ARCHITECTURE.md §8 stating `benchmark_runs.reacher_version` should be
   sourced from exactly this field — a real reproducibility hole that
   would only have surfaced once Sprint 7's benchmarking started. Fixed:
   added `_fetch_reacher_version()`, now returns the real Reacher build
   string. Verified live (`0.11.6`) after rebuilding the container, not
   just via test.

5. **`dispatcher.py`'s `load_emails()`: crashed the entire batch on one
   malformed entry.** Found by QA. A non-string entry in the `emails` array
   (plausible given upstream schema drift) raised `AttributeError` before a
   single row was inserted. Fixed: non-string entries are now skipped and
   logged, not fatal. Regression test added.

### Real findings, deliberately NOT fixed this pass — flagged for a decision, not silently deferred

- **`dispatcher.py --force` has no safeguard beyond the flag itself
  (QA, medium-high severity).** It's the only thing standing between "Sprint
  11 hasn't approved production rollout yet" and treating Engine output as
  authoritative — a `--force` run writes into the same `runs/verification.db`
  Sprint 11+ will use, with no distinguishing marker afterward. This is a
  process-safety question, not a pure code bug — **recommend the operator
  weigh in** on whether a stronger gate (a distinct validation-run marker,
  a confirmation step) is worth adding before Sprint 6, since Sprint 4/6 by
  design rely on this exact flag for legitimate validation runs.
- **`engine_client.py`'s scheme handling has no guard against a real
  hostname downgrading to plaintext HTTP (QA, medium, not yet live).**
  `windows/.env` currently reads `ENGINE_HOSTNAME=http://localhost:8000`
  (correct for local Sprint 4). Sprint 6's cutover needs to become a bare
  hostname (`https://` implied) — if that edit only swaps the host and
  leaves the `http://` prefix, the real `ORLINT_API_KEY` would go out in
  plaintext with zero error raised. No TLS/Caddy exists yet (that's Sprint
  5), so this isn't reachable today, but it's worth a one-line assertion
  before Sprint 6, not forgotten.
- **`engine_client.py`'s response validation is weak; `logger.py` writes
  whatever it's given (QA, medium).** Only `email`/`quality` keys are
  checked; a partial/malformed-but-valid response would write a
  self-contradictory row (e.g. `quality=good`, `result=NULL`) rather than
  raising loudly. Worth hardening before Sprint 9's real production data
  starts flowing, not before Sprint 5.
- **Two Reacher-specific test gaps (Reacher Technical Specialist):** no
  test for a non-200 response that's valid JSON but not shaped
  `{"error": ...}` (an explicitly-unconfirmed scenario per
  REACHER_TECHNICAL_REFERENCE.md §14 Q5); no regression test locking in the
  short-circuited (invalid-syntax/no-MX) response shape, though it was
  live-verified once. Low urgency, cheap to add later.
- **No enforcement of the single-dispatcher-process assumption (QA,
  low-medium).** Two concurrent `dispatcher.py` runs against the same
  `batch_id` would race. Matches a documented design assumption
  ("never true multi-process concurrent writes"), not violated by anything
  built so far, but nothing stops a future mistake.
- **Minor, non-blocking:** `started_at` captured at submit time not
  execution time (skews Sprint 7 benchmark timing slightly); no
  `busy_timeout`/WAL (a concurrent `csv_export.py` run during a live batch
  could hit an immediate lock error); one redundant index; `conn` never
  explicitly closed in `run_batch` (harmless for today's one-shot CLI use).
  `hmac.compare_digest` would raise on a non-ASCII key (real keys are
  ASCII in practice). Unicode-normalization edge cases in email dedup.

### Confirmed genuinely correct (not just assumed) by at least one specialist

- The worker-thread/main-thread SQLite discipline in `dispatcher.py` — no
  DB write ever crosses into a worker thread, verified by tracing.
- The migration mechanism's `MigrationError` logic (though currently
  untested — a real gap, not a bug).
- `verification_requests.verification_id`'s nullable-FK lifecycle through
  every real state transition.
- `catchall.py`'s `decide()` is genuinely unwired dead code, matching
  ARCHITECTURE.md §12's own honest disclosure — not a hidden bug.
- Retry-eligibility classification (500/502/503/504 retried; 429/400 not).
- `hmac.compare_digest` auth, thread-pool offload of the blocking Reacher
  call, fail-loud-at-boot — all confirmed correct, including one live
  re-verification this pass after main.py changed.
- Dockerfile/`.dockerignore` correctly exclude secrets from build context.
- `engine_client.py` truly never retries (one call, confirmed via test).

---

## 3. Sprint 5 Go/No-Go Recommendation

**GO**, with two items to resolve before or during Sprint 5 rather than
after:

1. **Decide on the `--force` gate hardening** (flagged above) — this is
   the one item that's a judgment call for the operator, not something to
   silently pick a default for.
2. **Add the `ENGINE_HOSTNAME` scheme assertion** before Sprint 6's cutover
   specifically (can be done as part of Sprint 5's work, doesn't block
   starting Sprint 5 itself).

Everything else flagged above is real but genuinely lower-urgency —
appropriately timed for Sprint 7 (benchmark accuracy), Sprint 9 (production
data hardening), or "cheap to add whenever," not blockers to provisioning a
VPS and deploying the already-proven-locally stack. The core correctness
of the Engine/Reacher integration, the SQLite lifecycle, and the
Windows-side dispatch chain has been proven three ways: live validation
against a real Reacher container, a real 15-email production batch run
end-to-end, and three independent adversarial specialist reviews — with
every genuine bug found either fixed and verified, or explicitly named
with a reason it's not blocking.

DevOps & Deployment specialist agent should now be activated for Sprint 5
per the standing execution model (it was required to stay inactive until
this point).
