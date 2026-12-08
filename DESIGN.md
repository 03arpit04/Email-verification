# Orlint Verification Service — Design Doc (Pre-Phase 0)

Status: **DRAFT** — this document is the design-before-code deliverable for Pre-Phase 0.
Two sections (Confidence Scoring, Catch-All Workflow) are explicitly marked as
hypotheses to be confirmed or overturned by Phase 4/7's real benchmark data,
not settled decisions. Everything else is a real commitment for Pre-Phase 2 onward.

No code is written against this doc yet — that starts at Pre-Phase 3 (mocked
build) per the agreed phase order.

---

## 1. What this is, in one sentence

A self-hosted Reacher instance on a VPS, wrapped by a thin Python service that
speaks the same input/output contract the existing pipeline already trusts, so
that swapping in self-hosted verification is invisible to every downstream
stage until we deliberately decide to wire it in.

## 2. Architecture diagram (target state, end of Phase 8)

```
                        WINDOWS PIPELINE (unchanged)
  ┌──────────────────────────────────────────────────────────────────┐
  │  stage4b_export_verify_json.py                                   │
  │        │                                                         │
  │        ▼                                                         │
  │  verify_emails.json                                              │
  │        │                                                         │
  │        ▼                                                         │
  │  dispatcher.py  ──────────────────────────────┐                  │
  │  (ThreadPoolExecutor, same proven pattern      │                  │
  │   as today's stage5c cascade)                  │                  │
  │        │                                       │                  │
  │        ▼                                       ▼                  │
  │  reacher_client.py                    (existing Tool1→ListClean→ │
  │  (HTTPS call to VPS)                   MillionVerifier cascade,  │
  │        │                               UNCHANGED, still runs)    │
  │        ▼                                       │                  │
  │  adapter.py                                    │                  │
  │  (Reacher JSON -> Tool-1 CSV schema)            │                  │
  │        │                                       │                  │
  │        ▼                                       ▼                  │
  │  confidence.py + catchall.py    ──────►  same CSV schema either  │
  │        │                                  way -- stage5c never   │
  │        ▼                                  knows which tool ran   │
  │  csv_writer.py  ──►  Tool-1-shaped CSV  ──►  stage5c_cascade_    │
  │        │                                     verify.py (UNCHANGED)│
  │        ▼                                                          │
  │  logger.py  ──►  SQLite benchmark log (every verification, every  │
  │                   field in §7, for later Reacher-vs-MillionVerifier│
  │                   comparison)                                     │
  └──────────────────────────────────────────────────────────────────┘
                                  │
                                  │ HTTPS, restricted to Windows
                                  │ pipeline's IP only (never public)
                                  ▼
  ┌──────────────────────────────────────────────────────────────────┐
  │                    WEBDOCK VPS (Ubuntu, Docker)                   │
  │  ┌────────────────────────────────────────────────────────────┐  │
  │  │  docker-compose.yml                                        │  │
  │  │    reacher_backend  (built from source, worker disabled)   │  │
  │  │    -- SMTP proxy: NONE until Phase 5 says otherwise --      │  │
  │  └────────────────────────────────────────────────────────────┘  │
  └──────────────────────────────────────────────────────────────────┘
```

**What's explicitly NOT in this diagram**: RabbitMQ, Kafka, Kubernetes, Redis,
Postgres, a second VPS. None are justified by anything measured yet. If Phase
4/7 data justifies one of these, it gets added then, with its own written
justification — not before.

## 3. Folder structure

```
production_pipeline/verification_service/
├── DESIGN.md              <- this file
├── docker-compose.yml     <- Phase 2 deliverable, lives with the VPS deploy
├── config.py              <- env-driven config, one source of truth
├── reacher_client.py      <- raw HTTP calls to the Reacher API, nothing else
├── adapter.py             <- Reacher JSON -> Tool-1 CSV row, the translation layer
├── confidence.py          <- DRAFT scoring logic (see §9)
├── catchall.py            <- DRAFT catch-all decision chain (see §10)
├── logger.py              <- structured per-verification logging (see §7)
├── csv_writer.py          <- writes the final Tool-1-shaped CSV
├── dispatcher.py          <- ThreadPoolExecutor orchestration, the entry point
└── tests/
    └── test_adapter.py    <- Pre-Phase 3's mocked-Reacher tests live here first
```

`history.py`, `models.py`, `utils.py` are deliberately not created yet (see
the pushback above) — `history.py` arrives at Phase 6 when `contact_db`
integration is real; the other two only if real duplicated content demands them.

## 4. API contract — what we actually call

Reacher's real, documented endpoint (confirmed live against the actual repo
this session, not assumed):

```
POST http://<vps-host>:8080/v1/check_email
Content-Type: application/json

{ "to_email": "person@example.com" }
```

Response (real fields, from Reacher's own `is-reachable.md` docs, read in full
this session):

```json
{
  "input": "person@example.com",
  "is_reachable": "safe | invalid | risky | unknown",
  "misc": { "is_disposable": bool, "is_role_account": bool },
  "mx": { "accepts_mail": bool },
  "smtp": {
    "can_connect_smtp": bool,
    "has_full_inbox": bool,
    "is_catch_all": bool,
    "is_deliverable": bool,
    "is_disabled": bool
  },
  "syntax": { "is_valid_syntax": bool, "normalized_email": "..." }
}
```

`reacher_client.py`'s only job: make this call, with our own tight
timeout/retry policy (see §8), and return the raw JSON or a typed error. It
does not interpret the response — that's `adapter.py`'s job, kept separate on
purpose so the HTTP-plumbing code and the business-logic code can be tested
independently.

## 5. Request/response schema — the translation `adapter.py` owns

Target output must be byte-for-byte compatible with what Tool 1's CSVs
already look like, since `stage5c_cascade_verify.py` reads this shape
unchanged:

| Reacher field | Our Tool-1-shaped output |
|---|---|
| `is_reachable == "safe"` | `quality=good, result=ok` |
| `is_reachable == "invalid"` | `quality=bad, result=invalid` |
| `smtp.is_catch_all == true` | `quality=risky, result=catch_all` (regardless of `is_reachable`) |
| `is_reachable == "unknown"` | `quality=risky, result=unknown` |
| `misc.is_disposable == true` | `quality=bad, result=invalid, subresult=disposable` |
| `misc.is_role_account == true` | folded into confidence scoring (§9), not an auto-reject |

## 6. Configuration strategy

Env-driven, one file, matching this codebase's existing `.env` convention
(same pattern `production_pipeline/.env` already uses):

```
REACHER_HOST=<vps-ip-or-domain>
REACHER_PORT=8080
REACHER_TIMEOUT_SECONDS=8
REACHER_MAX_RETRIES=2
DISPATCHER_MAX_WORKERS=20
BENCHMARK_LOG_DB=verification_service/runs/benchmark.db
```

No hardcoded hosts/ports/timeouts anywhere in the code — every phase's
benchmark changes at least one of these, so they all live in one place from
day one.

## 7. Logging strategy — the benchmark dataset itself

SQLite, not JSONL — this becomes the dataset Phase 4/6/7 query against for
real comparisons, and this codebase already has a proven, working pattern for
exactly this (`contact_db.py`'s schema/connection approach). One row per
verification attempt:

```sql
CREATE TABLE verifications (
  id INTEGER PRIMARY KEY,
  email TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  latency_ms INTEGER,
  reachability TEXT,       -- safe/invalid/risky/unknown
  catch_all INTEGER,
  disposable INTEGER,
  role_account INTEGER,
  smtp_response TEXT,      -- raw detail if Reacher surfaces it, else null
  source TEXT NOT NULL,    -- 'reacher' | 'millionverifier' | 'listclean' -- the whole point
  error_reason TEXT        -- timeout / connection_refused / dns_fail / etc, null if clean
);
```

`source` is the field that makes Phase 7's side-by-side comparison possible
at all — every tool writes to the same table.

## 8. Error handling & retry strategy

Same lesson already learned live in production this week, applied on purpose:
**fail fast, don't hammer one slow target.** Client-side timeout starts at 8s
with 2 retries (not Reacher's own internal 45s/5-retry defaults, which are
tuned for Reacher's own accuracy, not our latency budget) — every failure
still gets logged with a real `error_reason`, never silently dropped. A
timeout is not the same as `is_reachable: "invalid"` and must never be
recorded as one — that distinction is exactly what §7's schema exists to
preserve.

## 9. Confidence scoring — DRAFT, pending Phase 4 data

Starting hypothesis: extend the same High/Medium/Low-quality-tier framework
already proven this week with ListClean, using Reacher's own fields as
additional inputs rather than inventing a new scoring system:

- `is_reachable=="safe"` and not catch-all/disposable/role → **High**
- `smtp.is_catch_all==true` → **Medium at best**, never auto-High regardless
  of other fields (matches the operator's own "only High Quality counts"
  standard from the existing cascade)
- `is_reachable=="unknown"` → treated as unresolved, eligible for retry/escalation,
  never scored directly
- `is_reachable=="invalid"` → hard reject, never escalated

This is a starting point, not a commitment — Phase 4's real data on Reacher's
actual false-positive/negative rates (a real, documented concern from the
infrastructure review) may require tightening or loosening any of the above.

## 10. Catch-all workflow — DRAFT, pending Phase 4/7 data

Cost-ordered chain, cheapest and most-truthful signal first (carried over
from the infrastructure review, `history.py` deferred to Phase 6 per the
pushback above):

1. Own send/bounce/reply history (free, definitive) — **Phase 6+, not yet**
2. Domain pattern-hint, if any person at this domain already has a
   confirmed-good pattern — **Phase 6+, not yet**
3. Reacher's own catch-all-aware SMTP probe — **this is what Phase 2-4 actually build and test**
4. Cross-verifier consensus (existing ListClean/MillionVerifier cascade) —
   **already exists, Phase 7 is where we compare against it, not replace it**

Until Phase 6, `catchall.py`'s only real job is step 3 — correctly reading
`smtp.is_catch_all` off Reacher's response and applying §9's scoring rule.
Steps 1-2 are designed for now, built later.

## 11. Concurrency strategy

`dispatcher.py` uses the same `ThreadPoolExecutor` pattern already proven in
`stage5c_cascade_verify.py` this week — start at `DISPATCHER_MAX_WORKERS=20`
(not the eventual 100 mentioned in the original architecture review; that
number was never benchmarked against anything, so we start conservative and
raise it only if Phase 4's data shows headroom). Every worker's result is
applied back on the main thread only (SQLite writes, the same discipline
already applied to `contact_db` this week) — no shared mutable state touched
from a worker thread.

## 12. What "done" looks like for Pre-Phase 0

This document exists, every deliverable it was asked to cover is addressed
above, and you've reviewed it. Nothing here is final except the folder
structure, config strategy, logging schema, and error-handling rule — those
are real commitments starting Pre-Phase 2. The scoring and catch-all sections
are drafts by design, expected to change once real data exists.

**Waiting for your review before starting Pre-Phase 1.**
