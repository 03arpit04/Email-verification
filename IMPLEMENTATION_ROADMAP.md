# Orlint Verification Engine — Implementation Roadmap (Sprint 0)

**Status:** Planning complete, pending approval. Converts the approved
`ARCHITECTURE.md` (v3) and `REACHER_TECHNICAL_REFERENCE.md` into a
sprint-by-sprint build plan. No production code exists yet — this document
is what makes writing it "almost mechanical," per the brief.

**The one philosophy that runs through every section below:** SQLite is the
system of record from Sprint 1 onward. CSV is a temporary, read-only
projection of SQLite for the existing pipeline to consume — it is never
written to independently, and it is not where any real state lives. Every
sprint that touches storage is built and tested against this rule
explicitly, not left implicit.

```
verify_emails.json → SQLite (system of record) → CSV export (temporary) → existing pipeline
```

---

## 1. Sprint Breakdown

Twelve sprints map the approved architecture's 8 phases onto small,
independently-testable increments — mostly by splitting the original
Phase 1-3 into finer steps that isolate *logic risk* from *infrastructure
risk*, the same discipline Pre-Phase 3's "mocked build" already established.

### Sprint 1 — SQLite Foundation (no provider, no network at all)

- **Objective:** Prove the "SQLite is the system of record, CSV is a
  derived export" discipline mechanically, before any verification logic
  exists to obscure a storage bug.
- **Files created:** `windows/db.py` (schema init, connection, CRUD),
  `windows/csv_export.py` (SQLite → Tool-1 CSV), `windows/config.py`,
  `windows/tests/test_db.py`, `windows/tests/test_csv_export.py`.
- **Components affected:** none yet (greenfield).
- **Dependencies:** none — this sprint has zero external dependencies by
  design, which is exactly why it's first.
- **Risks:** low. The main risk is under-specifying the schema now and
  needing a migration later — mitigated by §3's schema being final before
  Sprint 1 starts, not discovered mid-sprint.
- **Estimated effort:** 1-2 days.
- **Validation:** insert synthetic rows directly via `db.py` (no real
  verification involved), run `csv_export.py`, diff the output against a
  real historical Tool-1 CSV's column headers — must match exactly, since
  `stage5c_cascade_verify.py` is not being changed to accommodate us.
- **Definition of done:** a hand-inserted batch of fake "done" rows in
  SQLite exports to a CSV that `stage5c_cascade_verify.py` accepts without
  modification, end to end, on real (if synthetic) data.

### Sprint 2 — Mocked Engine (Pre-Phase 3's build, now numbered)

- **Objective:** Build the Engine's real logic — provider interface,
  Reacher provider, confidence scoring, catch-all handling — fully tested
  against **mocked** Reacher HTTP responses. Zero real infrastructure.
- **Files created:** `engine/main.py`, `engine/config.py`,
  `engine/models.py` (`NormalizedResult`, now including `syntax.suggestion`
  and `misc.is_b2c` per the Pre-Phase 1 research), `engine/providers/base.py`,
  `engine/providers/reacher.py`, `engine/confidence.py`, `engine/catchall.py`,
  `engine/tests/test_reacher_provider.py`, `engine/tests/test_confidence.py`.
- **Components affected:** none real yet — this is the Engine's internal
  logic only, run via `pytest` with an HTTP mock (`httpx`'s `MockTransport`
  or `respx`), never touching a real socket.
- **Dependencies:** Sprint 1's `models.py`-equivalent thinking (the
  `NormalizedResult` schema) must be settled before this sprint, but no
  file dependency — these are separate codebases (Windows vs. Engine).
- **Risks:** the main real risk is under-covering the mocked response
  matrix — mitigated by testing every branch `REACHER_TECHNICAL_REFERENCE.md`
  §6 documents (`safe`/`invalid`/`risky`/`unknown`, catch-all, disposable,
  role-account, malformed-JSON-shaped error) explicitly, not just the happy
  path.
- **Estimated effort:** 2-3 days.
- **Validation:** `pytest engine/tests/` — 100% of the branches above
  covered, each asserted against the exact `NormalizedResult` fields it
  should produce.
- **Definition of done:** the Engine's logic is provably correct in
  isolation, with no VPS, no Docker, no network required to prove it.

### Sprint 3 — Real Reacher, Locally (Docker Desktop, same machine)

- **Objective:** Prove the Engine talks to a *real* Reacher correctly,
  isolating "is our code right" (Sprints 1-2) from "does the real network
  path work" (Sprint 5+) by removing the VPS/DNS/TLS variables entirely —
  everything runs on `localhost` via Docker Desktop.
- **Files created:** `engine/deploy/docker-compose.yml` (first real
  version — `reacher` + `orlint-verification-engine`, no Caddy yet, no
  TLS yet — that's Sprint 5's concern), `engine/deploy/.env.example`.
- **Components affected:** `engine/providers/reacher.py` now makes a real
  HTTP call for the first time.
- **Dependencies:** Sprint 2 complete and passing.
- **Risks:** this is where `REACHER_TECHNICAL_REFERENCE.md`'s open
  questions (§14) get real answers — real risk that `RCH__SMTP_TIMEOUT`,
  the thread-pool-offload requirement (ARCHITECTURE.md §16), or the
  malformed-JSON response shape behave subtly differently than documented.
  That's the point of doing this before the VPS is involved.
- **Estimated effort:** 1-2 days.
- **Validation:** `docker compose up`, then a manual `curl` against
  `localhost:8080/v1/check_email` directly (bypassing our Engine) to
  confirm Reacher itself behaves as documented, *then* the same call
  through our Engine's `/api/v1/verify` to confirm the translation layer
  is correct against a real response, not a mock.
- **Definition of done:** a real email, run through the real local stack,
  produces a `NormalizedResult` that matches what Sprint 2's mocks assumed
  Reacher would return — closing the loop between assumption and reality.

### Sprint 4 — Full Local Pipeline (Windows code + local Engine)

- **Objective:** Prove the entire chain — `verify_emails.json` → SQLite →
  Engine (local) → SQLite update → CSV export → `stage5c` — end to end, on
  one machine, before any remote infrastructure exists at all.
- **Files created:** `windows/dispatcher.py`, `windows/engine_client.py`
  (pointed at `localhost` for now), `windows/logger.py` (writes results
  into Sprint 1's SQLite schema).
- **Components affected:** `windows/db.py` (Sprint 1) and
  `engine/providers/reacher.py` (Sprint 2-3) are now exercised together
  for the first time.
- **Dependencies:** Sprints 1-3 complete.
- **Risks:** integration surprises between two codebases that were tested
  independently — exactly why this sprint exists as its own step rather
  than being folded into Sprint 3.
- **Estimated effort:** 2 days.
- **Validation:** run a real (small, 10-20 email) batch from an actual
  `verify_emails.json` through the full local chain; confirm SQLite has
  correct `pending → done` transitions per email and the exported CSV is
  byte-compatible with what `stage5c_cascade_verify.py` expects.
- **Definition of done:** a real small batch runs end to end on one machine
  with zero remote infrastructure, and its CSV output is accepted by the
  unmodified existing pipeline.

### Sprint 5 — VPS Provisioning + Remote Deployment (Phase 1-2 from ARCHITECTURE.md)

- **Objective:** Take the already-proven-locally stack and deploy it for
  real, isolating "is the VPS/DNS/TLS/network right" as the only new risk,
  since application logic is already proven.
- **Files created:** none new — `engine/deploy/docker-compose.yml` gains
  the `caddy` service and `Caddyfile` (ARCHITECTURE.md §13).
- **Components affected:** deployment only.
- **Dependencies:** DNS record for `verify.orlint.com` pointed at the VPS;
  Sprint 4 complete.
- **Risks:** real-world VPS/DNS/firewall issues (ARCHITECTURE.md §18's
  risk register already covers these) — this sprint exists specifically
  to surface them in isolation from application-logic risk.
- **Estimated effort:** 1 day, assuming DNS propagation doesn't stall it.
- **Validation:** `GET https://verify.orlint.com/healthz` returns `200`
  from an external client; the firewall genuinely blocks access from an
  IP outside the allowlist (test this negatively, not just positively).
- **Definition of done:** the real remote Engine answers real HTTPS
  requests correctly, with TLS and auth both verified working.

### Sprint 6 — Point Windows at the Real Hostname

- **Objective:** The single-config-value cutover — `engine_client.py` now
  points at `verify.orlint.com` instead of `localhost`.
- **Files created:** none — this is a config change plus a validation pass.
- **Dependencies:** Sprint 5.
- **Risks:** low, by design — this is deliberately the smallest possible
  sprint, isolating "does the exact same code work against the real
  network path" as its own checkable step.
- **Estimated effort:** half a day.
- **Validation:** re-run Sprint 4's exact same small batch, now against
  the real remote Engine, confirm identical results.
- **Definition of done:** the full pipeline (Sprint 4's chain) works
  identically against the real remote Engine as it did locally.

### Sprint 7 — Benchmark (Phase 4)

- **Objective:** Real 1,000 / 5,000 / 10,000-email runs, per
  ARCHITECTURE.md §14, with the explicit 1,000-email abort checkpoint.
- **Files created:** `windows/benchmark_runner.py` (orchestrates a labeled
  run, populates `benchmark_runs`).
- **Dependencies:** Sprint 6.
- **Risks:** the real unknowns from `REACHER_TECHNICAL_REFERENCE.md` §14
  (memory under load, headless-Chrome cost) surface here for the first
  time at volume.
- **Estimated effort:** 2-3 days, including analysis.
- **Validation:** every metric in ARCHITECTURE.md §10, queried from
  `verification_requests`/`verifications` directly.
- **Definition of done:** a real, reproducible benchmark report exists,
  tied to an exact `benchmark_runs` row.

### Sprint 8 — SMTP Proxy Decision (Phase 5)

- **Objective:** A written, data-backed yes/no on the proxy, per Sprint 7's
  actual timeout/unknown-rate trend across the three volume steps.
- **Files created:** none unless the answer is yes, in which case
  `engine/.env`'s proxy fields (already in the Reacher config surface per
  `REACHER_TECHNICAL_REFERENCE.md` §4) get populated — no new code.
- **Dependencies:** Sprint 7's data.
- **Risks:** the previously-flagged open GitHub issue against
  Proxy4Smtp/Proxy25's connectivity (infrastructure review) — test live
  before committing spend, same guidance as before, now with real
  Reacher-side data to justify (or not justify) spending at all.
- **Estimated effort:** 1 day plus however long a proxy trial takes.
- **Definition of done:** a decision, in writing, citing the exact metrics
  that drove it.

### Sprint 9 — Adapter Integration + CSV Retirement Path Begins (Phase 6)

- **Objective:** Confirm `csv_export.py`'s output is truly interchangeable
  with a real Tool-1 CSV by running both through `stage5c_cascade_verify.py`
  and diffing behavior — **and** start the §11 migration conversation for
  real, since SQLite has been the system of record since Sprint 1.
- **Files created:** none new, but `verification_requests`/`verifications`
  get their first real production data (not benchmark data) written to
  them.
- **Dependencies:** Sprint 8's decision applied if it was yes.
- **Risks:** this is where the `confidence_tier` vocabulary mismatch
  flagged in ARCHITECTURE.md §11 (`high`/`medium`/`low` vs. `contact_db`'s
  `"High Quality"`) has to actually get resolved, not just named.
- **Estimated effort:** 2 days.
- **Validation:** a real day's `verify_emails.json` run through the whole
  chain, its CSV fed into the unmodified `stage5c_cascade_verify.py`,
  output compared against what Tool 1 would have produced for the same
  input where overlap exists.
- **Definition of done:** the Engine is a proven, interchangeable
  replacement for the manual Tool-1 step, with zero changes to anything
  downstream of the CSV.

### Sprint 10 — Side-by-Side Benchmark vs. Existing Cascade (Phase 7)

- **Objective:** ARCHITECTURE.md §14's second comparison — Reacher vs.
  ListClean/MillionVerifier on the same real emails, `provider` column
  making the join trivial.
- **Files created:** `windows/comparison_report.py` (a query script, not
  application logic).
- **Dependencies:** Sprint 9.
- **Estimated effort:** 2 days.
- **Validation:** a real agreement-rate number between Reacher's `safe`
  verdicts and the existing cascade's "High Quality" verdicts.
- **Definition of done:** a real, cited comparison table exists.

### Sprint 11 — Production Rollout Decision (Phase 8)

- **Objective:** The `USE_ENGINE_AS_TOOL1` flag gets flipped, or doesn't,
  based on Sprints 7-10's actual evidence — full adoption, pre-filter-only,
  or hold.
- **Files created:** none — this is a decision, not code.
- **Dependencies:** everything above.
- **Definition of done:** a written decision, and if adopted, the manual
  Tool-1 upload step is retired for the first time.

### Sprint 12 — Stage 5 Reads SQLite Directly, CSV Retired (§11's Phase 2)

- **Objective:** Only once Sprint 11 has run in production long enough to
  trust it — modify `stage5c_cascade_verify.py` (the one, deliberate,
  planned change to existing code in this entire project) to read
  `verification_requests`/`verifications` directly, retiring `csv_export.py`.
- **Files created:** none new; one existing file modified.
- **Dependencies:** sustained, trusted Sprint 11 operation — no fixed time
  bound, gated on trust, not a calendar date.
- **Definition of done:** CSV no longer exists anywhere in this pipeline;
  SQLite is the system of record in practice, not just in name.

---

## 2. Build Order — why this order, specifically

**SQLite before anything else (Sprint 1), because:** every later sprint
writes to or reads from it. Getting the schema right before the Engine,
before Reacher, before the VPS, means no later sprint has to guess at a
storage contract that doesn't exist yet.

**Mocked Engine (Sprint 2) before real Reacher (Sprint 3), because:** this
isolates "is our translation/scoring logic correct" from "does the real
network path work" — the exact same reasoning Pre-Phase 3 already
established, now applied as real sprint sequencing rather than a one-off
phase.

**Local Docker (Sprint 3-4) before the VPS (Sprint 5), because:** DNS, TLS,
firewalls, and a remote box are a whole category of risk that has nothing
to do with whether our code is correct. Proving correctness locally first
means Sprint 5's failures, if any, are unambiguously infrastructure
failures, not application bugs wearing an infrastructure costume.

**Benchmark (Sprint 7) before the proxy decision (Sprint 8), because:**
spending money on a proxy without first measuring whether one is actually
needed is exactly the premature optimization the whole architecture phase
was built to avoid.

**CSV retirement (Sprint 12) last, deliberately far from everything else,
because:** it's the one sprint that touches already-existing, already-proven
production code (`stage5c_cascade_verify.py`). Every other sprint is
additive — new files, new folders, zero risk to what already works. This
is the one exception, and it's sequenced to happen only after months of
implicit trust have been earned by everything before it, not on a fixed
schedule.

---

## 3. Local Database Design

**One SQLite file, `runs/verification.db`, three tables** (extending, not
duplicating, `ARCHITECTURE.md` §8's `benchmark_runs`/`verifications`):

```sql
-- NEW, Sprint 1: the actual system of record for pipeline state.
-- benchmark_runs and verifications (ARCHITECTURE.md §8) remain the
-- analytics/reproducibility layer; this table is what tracks "what still
-- needs to happen" and is what csv_export.py actually reads from.
CREATE TABLE verification_requests (
  id INTEGER PRIMARY KEY,
  batch_id TEXT NOT NULL,           -- one per verify_emails.json ingestion
  email TEXT NOT NULL,
  company_name TEXT,
  first_name TEXT,
  last_name TEXT,
  title TEXT,
  status TEXT NOT NULL DEFAULT 'pending',  -- pending | in_progress | done | failed
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  verification_id INTEGER REFERENCES verifications(id)  -- NULL until done
);
CREATE INDEX idx_requests_batch ON verification_requests(batch_id);
CREATE INDEX idx_requests_status ON verification_requests(status);
CREATE UNIQUE INDEX idx_requests_batch_email ON verification_requests(batch_id, email);
```

**Initialization:** `windows/db.py` runs `CREATE TABLE IF NOT EXISTS` for
all three tables on every startup — idempotent, no separate "first run"
step to forget. Matches the existing, already-proven `contact_db.py`
convention in this same codebase.

**Migrations:** a `schema_version` table (single row, single column) plus
a `windows/migrations/NNNN_description.sql` folder, applied in numeric
order at `db.py` startup if the stored version is behind the latest file
found. This is deliberately the simplest possible real migration
mechanism — no Alembic, no ORM — appropriate for a single-writer SQLite
file on one developer's machine, not a multi-environment production
database.

**Indexes:** covered above — `batch_id` and `status` are the two real
query patterns (`csv_export.py` filters by `status='done'`;
`dispatcher.py` filters by `status='pending'` on resume after a crash).

**Relationships:** `verification_requests.verification_id` →
`verifications.id` is the one real foreign key connecting the lifecycle
table to the analytics table — a request becomes queryable for its full
result only once this is populated.

**Transaction strategy:** every state transition (`pending` → `in_progress`
→ `done`/`failed`) is a single `UPDATE ... WHERE id = ?` inside its own
transaction — no long-held transactions spanning a network call. This
matters specifically because a Reacher call can take many seconds; holding
a SQLite transaction open for that whole duration would block every other
writer needlessly.

**Concurrency:** unchanged reasoning from `ARCHITECTURE.md` §8 — one
writer (the Windows dispatcher process), never true multi-process
concurrent writes, so SQLite's single-writer model is a non-issue by
construction, not despite a real constraint. `ThreadPoolExecutor` workers
each write only their own row's status transitions, merged onto the main
thread exactly like the already-proven `contact_db.py` pattern.

**Backup strategy:** the same file (`runs/verification.db`) already lives
on the Windows machine that's already backed up (unchanged from
ARCHITECTURE.md §13's reasoning) — no new backup mechanism needed.

---

## 4. Data Lifecycle

```
verify_emails.json
     │
     ▼
dispatcher.py reads it, INSERTs one verification_requests row per email,
     status='pending', batch_id=<new UUID>
     │
     ▼
dispatcher.py fans out via ThreadPoolExecutor; per email:
     UPDATE verification_requests SET status='in_progress'
     │
     ▼
engine_client.py calls the Engine -> NormalizedResult (or a timeout/error)
     │
     ▼
logger.py:
     INSERT INTO verifications (the full NormalizedResult + raw_response_json)
     UPDATE verification_requests SET status='done' (or 'failed'),
            verification_id=<the new verifications.id>
     │
     ▼
confidence.py / catchall.py's scoring already happened Engine-side (§11/§12
     of ARCHITECTURE.md) -- the tier is already part of the NormalizedResult
     being written above, not a separate later step
     │
     ▼
csv_export.py: SELECT ... FROM verification_requests JOIN verifications
     WHERE status='done' -- a read-only projection, run on demand
     │
     ▼
stage5c_cascade_verify.py reads the exported CSV               [UNCHANGED]
```

Every arrow above is a real state transition recorded in SQLite — a crash
mid-batch leaves `in_progress` rows behind, which is itself useful
diagnostic information (unlike a CSV-only design, where a crash mid-write
just leaves a truncated or missing file with no record of what was
attempted).

---

## 5. File Creation Plan

| File | Responsibility | Sprint | Depends on |
|---|---|---|---|
| `windows/db.py` | Schema init, connection, CRUD for all 3 tables | 1 | — |
| `windows/csv_export.py` | SQLite → Tool-1 CSV (read-only projection) | 1 | `db.py` |
| `windows/config.py` | Windows-side `.env` loading | 1 | — |
| `engine/models.py` | `NormalizedResult` (canonical, per ARCHITECTURE.md §6) | 2 | — |
| `engine/providers/base.py` | `Provider` interface | 2 | `models.py` |
| `engine/providers/reacher.py` | Real Reacher integration | 2 (mocked), 3 (real) | `base.py`, `models.py` |
| `engine/confidence.py` | Quality-tier scoring | 2 | `models.py` |
| `engine/catchall.py` | Catch-all decision | 2 | `models.py` |
| `engine/main.py` | FastAPI app, `/api/v1/verify`, `/healthz`, `/version` | 2 | all of the above |
| `engine/config.py` | Engine-side `.env` loading | 2 | — |
| `engine/deploy/docker-compose.yml` | Reacher + Engine (local), + Caddy (Sprint 5) | 3, 5 | — |
| `engine/deploy/Caddyfile` | TLS + routing | 5 | — |
| `windows/dispatcher.py` | Batch orchestration, `ThreadPoolExecutor` | 4 | `db.py`, `engine_client.py` |
| `windows/engine_client.py` | HTTP calls to the Engine | 4 (local), 6 (remote) | `config.py` |
| `windows/logger.py` | Writes results into SQLite | 4 | `db.py` |
| `windows/benchmark_runner.py` | Labeled benchmark runs | 7 | `dispatcher.py` |
| `windows/comparison_report.py` | Reacher-vs-cascade query script | 10 | `db.py` |
| `windows/migrations/0001_init.sql` | Initial schema | 1 | — |

---

## 6. Component Dependencies

```
db.py ──────────────┬──────────────► csv_export.py
                     │
                     ├──────────────► logger.py ──► dispatcher.py
                     │
config.py (Windows) ─┴──────────────► engine_client.py ──► dispatcher.py

models.py ──► providers/base.py ──► providers/reacher.py ──► main.py
   │                                                            ▲
   ├──► confidence.py ─────────────────────────────────────────┤
   └──► catchall.py ───────────────────────────────────────────┘

config.py (Engine) ──────────────────────────────────────────► main.py

dispatcher.py ──► [ Sprint 5+: real network call to main.py ] ──► reacher (Docker-internal)
```

**Critical path:** `db.py` → `dispatcher.py`/`engine_client.py`/`logger.py`
→ Sprint 4's integration → Sprint 5's deployment → Sprint 7's benchmark.
Everything downstream of Sprint 7 depends on it; nothing before Sprint 4
depends on anything Engine-side being real yet.

**Independent modules, testable in total isolation:** `models.py`,
`confidence.py`, `catchall.py` (pure functions, no I/O at all — the
easiest, cheapest things to get right early). `csv_export.py` (testable
against hand-inserted SQLite rows, no Engine needed).

**What can be built in parallel, if ever more than one person works on
this:** Sprint 1 (SQLite/Windows) and Sprint 2 (Engine logic, mocked) have
zero file-level dependency on each other — they only need to agree on the
`NormalizedResult` shape in advance, which ARCHITECTURE.md §6 already
fixes.

---

## 7. Testing Strategy

| Sprint | Unit | Integration | Mock | DB | Benchmark | Manual |
|---|---|---|---|---|---|---|
| 1 | `db.py` CRUD, `csv_export.py` mapping | — | — | Real SQLite file, real schema | — | Diff exported CSV against a real historical Tool-1 CSV |
| 2 | `confidence.py`, `catchall.py`, `models.py` | — | Every `REACHER_TECHNICAL_REFERENCE.md` §6 response branch | — | — | — |
| 3 | — | Engine ↔ real local Reacher | — | — | — | Manual `curl` against both Reacher directly and the Engine |
| 4 | — | Full local chain | — | Real SQLite, real state transitions | — | Run a real 10-20 email batch, inspect SQLite by hand |
| 5 | — | Remote Engine reachable | — | — | — | External `curl` test (positive and negative — confirm the firewall actually blocks disallowed IPs) |
| 6 | — | Same batch, remote vs. local comparison | — | — | — | — |
| 7 | — | — | — | Query `verification_requests`/`verifications` directly | 1k/5k/10k real runs | Review the abort-checkpoint decision live |
| 9 | — | `stage5c_cascade_verify.py` against real Engine-produced CSV | — | Production data starts flowing | — | Diff behavior against a known-good historical Tool-1 run |
| 10 | — | — | — | Cross-`provider` query | Reacher vs. cascade agreement rate | — |

**SQLite behavior validated from Sprint 1 onward**, per the brief — not
deferred to an "integration testing phase" later. Every sprint that
touches the database includes a DB-level test in the same sprint it's
introduced, not retrofitted afterward.

---

## 8. Development Environment

| Environment | Used for | Sprints |
|---|---|---|
| Windows, local SQLite, no network | Schema/CRUD/CSV-export logic | 1 |
| Windows, mocked Reacher (no Docker at all) | Engine logic correctness | 2 |
| Windows, Docker Desktop, real Reacher, `localhost` | Proving the real integration without VPS risk | 3-4 |
| Real Webdock VPS | Everything from deployment onward | 5+ |
| Windows, pointed at the real VPS hostname | Production operation | 6+ |

**Why Docker Desktop locally before the VPS at all:** removes DNS, TLS,
and firewall configuration entirely from the set of things that can go
wrong while proving the Engine/Reacher integration itself is correct —
the same "isolate risk layers" discipline used throughout this whole
project, applied one level deeper than the original phase list did.

---

## 9. Validation Gates

Each sprint's "Definition of done" above **is** its go/no-go gate — no
sprint begins until the previous one's stated validation has actually been
run and passed, not just written down as a plan. Concretely:

- Sprint 1 → 2: gate is the CSV diff passing; Sprint 2 doesn't need this to
  literally be true first (they're independent), but Sprint 4 can't start
  until both are done.
- Sprint 3 → 4: gate is a real (not mocked) `NormalizedResult` matching
  what Sprint 2's mocks assumed — if it doesn't match, Sprint 2's mocks get
  corrected before Sprint 4 starts, not patched over silently later.
- Sprint 5 → 6: gate is the negative firewall test passing (an
  disallowed IP genuinely gets refused) — a security gate, not just a
  functional one.
- Sprint 7 → 8: gate is having real numbers to decide with, not a time
  elapsed.
- Sprint 11 → 12: gate is sustained trust, explicitly not a calendar date
  — this is the one gate that's deliberately open-ended rather than a
  fixed criterion, because retiring CSV touches already-proven production
  code and shouldn't happen on a schedule.

---

## 10. Rollback Strategy

**Sprints 1-4 (all local, no remote infrastructure):** rollback is `git
checkout` to the previous commit — nothing external to undo.

**Sprint 5+ (real VPS):** the VPS holds no durable state (Reacher is
stateless, per its own docs, confirmed in `REACHER_TECHNICAL_REFERENCE.md`
§2) — rollback is tearing down and re-running `docker compose up -d` from
a previous commit of `engine/`, or simply not pointing DNS at it. Nothing
about a failed VPS deployment can corrupt the Windows-side SQLite system
of record, since the VPS never touches it directly.

**Sprint 6+ (production traffic flowing):** the `USE_ENGINE_AS_TOOL1` flag
(ARCHITECTURE.md §9) is the real, fast rollback lever — flipping it to
`false` reverts to the manual Tool-1 process instantly, with zero code
change, at any point after Sprint 6.

**Sprint 12 (CSV retirement, the one risky sprint):** this is the only
sprint that touches already-proven code. Rollback here specifically means
reverting `stage5c_cascade_verify.py`'s one change and re-enabling
`csv_export.py` — which is why Sprint 12 is deliberately last and
deliberately not time-boxed.

---

## 11. Migration Strategy

**Phase 1 (Sprints 1-11):** SQLite → `csv_export.py` → unmodified
`stage5c_cascade_verify.py`. This is the state for the entire implementation
project — CSV is never removed until Sprint 12 explicitly decides to.

**Phase 2 (Sprint 12 only):** `stage5c_cascade_verify.py` is modified to
read `verification_requests`/`verifications` directly; `csv_export.py` is
deleted, not just deprecated.

**Exactly when the compatibility layer can be retired:** not on a fixed
date — only once Sprint 11's production rollout has run long enough that
trusting it feels unremarkable, the same judgment call already established
for the `USE_ENGINE_AS_TOOL1` flag's own history. Retiring CSV before that
point would mean the one already-proven, production-critical file in this
whole project (`stage5c_cascade_verify.py`) gets modified before the thing
feeding it has earned trust — exactly backwards from "keep the existing
pipeline intact wherever possible."

---

## 12. Deliverables Per Sprint

| Sprint | What exists at the end |
|---|---|
| 1 | Working SQLite database, real schema, CSV export proven against synthetic data |
| 2 | Engine logic proven correct against every real Reacher response shape, zero infrastructure |
| 3 | Real Reacher running locally, Engine talking to it correctly |
| 4 | Full pipeline working end to end, locally, on real (small) data |
| 5 | Real VPS deployment, reachable, secured, TLS working |
| 6 | Production hostname cutover, identical behavior confirmed |
| 7 | Real benchmark report, reproducible via `benchmark_runs` |
| 8 | Written SMTP proxy decision |
| 9 | Confirmed drop-in Tool-1 replacement, production data flowing into SQLite |
| 10 | Real Reacher-vs-cascade comparison report |
| 11 | Production rollout decision, `USE_ENGINE_AS_TOOL1` flipped or not |
| 12 | CSV retired; SQLite is the system of record in fact, not just in name |

---

## 13. Critical Review

**Hidden complexity found:** none new — every sprint here is a
decomposition of an already-approved architecture phase, not new scope.
The one place complexity could silently creep in is the migration
mechanism (§3) — kept deliberately to a single `schema_version` table and
numbered SQL files specifically to avoid reaching for a full migration
framework this project's scale doesn't need.

**Duplicated work, checked for and avoided:** `verification_requests` was
designed as an *addition* to ARCHITECTURE.md's existing
`benchmark_runs`/`verifications` tables, not a replacement — duplicating
that schema in a new shape would have been real, avoidable rework. The two
documents' schemas are complementary by design, cross-referenced rather
than restated.

**Unnecessary abstractions, checked for:** the sprint list resists the
temptation to introduce a queue, a job scheduler, or a Postgres-backed
state store to track `pending`/`in_progress`/`done` — a single SQLite table
with a `status` column does this correctly at this volume, per the
already-approved "no unnecessary infrastructure" mandate.

**Implementation risks, most significant:** Sprint 4 (first real
integration between two independently-built codebases) and Sprint 7 (where
every genuinely unconfirmed unknown from the Reacher research converges at
real volume for the first time). Both are already isolated as their own
sprints specifically because they're the highest-risk points, not buried
inside a larger sprint where a failure would be harder to attribute.

**Database design issues, checked for:** the one real judgment call is
`verification_requests.verification_id` being nullable until `done` —
this is correct (a `pending` row genuinely has no result yet), not an
oversight, but worth flagging explicitly since a nullable foreign key is
sometimes a code smell; here it's the accurate representation of a real
state, not a workaround.

**Future maintenance problems, checked for:** Sprint 12 is the one point
where this plan deliberately trades a small amount of near-term
CSV-compatibility comfort for a real reduction in long-term duplicate
storage (SQLite and CSV both claiming to be authoritative would be the
actual maintenance problem — this plan never lets that ambiguity exist,
CSV is a projection from Sprint 1 onward, never a second source of truth).

**Where this roadmap simplifies rather than adds, relative to a naive
reading of the brief:** the brief's own example data-lifecycle diagram
listed a `Confidence Engine` as a distinct pipeline stage after SQLite —
this roadmap keeps confidence scoring where ARCHITECTURE.md §11 already
placed it (inside the Engine, before the result ever reaches SQLite), since
introducing a *second* place scoring could happen would be exactly the kind
of hidden-coupling risk ARCHITECTURE.md §19 already flagged and chose to
avoiding duplicating.

---

**Waiting for approval. Sprint 1 begins, and the first production code gets
written, only after this roadmap is confirmed.**
