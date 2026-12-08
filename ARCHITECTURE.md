# Orlint Verification Engine — Architecture Design Document (v3)

**Status:** DRAFT, now hardened by a line-by-line implementation-readiness
review (v2 → v3). v1 and v2 are preserved in git history. This pass fixed
5 Critical and 2 Medium gaps found by reading the document as the engineer
who has to build it tomorrow, not as the architect who wrote it.

---

## 0. Revision History

**v1 → v2** (architectural changes, full justification in §19):

| # | Change | Why |
|---|---|---|
| 1 | Windows talks to a permanent hostname, never a raw VPS IP | Decouples the pipeline from any specific box; also a real prerequisite, not just a preference — Let's Encrypt (§13) cannot issue a TLS cert for a bare IP at all |
| 2 | New "Orlint Verification Engine" app sits between Caddy and Reacher; Windows calls `/api/v1/verify`, never Reacher's API directly | Makes Reacher swappable without touching the pipeline; enables §16's provider architecture |
| 3 | `raw_response_json` column added to `verifications` | Never lose data a future confidence model might want |
| 4 + 5 | New `benchmark_runs` table; `verifications.run_id` foreign key | Reproducibility — a benchmark is meaningless months later without knowing exactly what produced it |
| 6 | Health endpoint redesigned as a wrapper-level check, not a real verification | A real verification as a health check wastes a check and pollutes benchmark data with synthetic rows |
| 7 | Renamed throughout: "Reacher service" → "Orlint Verification Engine" | The document was still speaking as though Reacher was the product; the product is the engine, Reacher is a provider inside it |
| 8 | `providers/` abstraction added, one interface, one implementation | Future providers (MillionVerifier, ListClean, history, an internal confidence model) slot in without changing the external contract |

**v2 → v3** (implementation-readiness fixes — no new architecture, no new
components, per the review's own constraint):

| # | Gap found | Severity | Fix |
|---|---|---|---|
| C1 | "Deploy subset of this repo" (§13) was vague enough that a naive reading clones the whole monorepo's secrets onto an internet-facing box | Critical | Explicit `rsync` of only `engine/`, never a git checkout of this repo on the VPS |
| C2 | `Provider.verify()`'s sync/async contract was unstated — a naive FastAPI implementation would serialize all concurrent requests | Critical | §16 now specifies blocking call + mandatory thread-pool offload in `main.py` |
| C3 | `NormalizedResult` was described three different, disagreeing ways across §2/§6/§8 | Critical | §6 is now the single canonical definition; other sections reference it |
| C4 | Retry ownership was ambiguous between the Windows client and the Engine — risk of multiplicative real retries | Critical | §6 now states the Engine owns all retries; the Windows client does not retry |
| C5 | One flat env-var list didn't match the two-`config.py` folder structure | Critical | §9 now shows two explicit `.env` files with no overlap except the shared API key |
| M1 | `/healthz`'s status code on a degraded state was unspecified | Medium | §6/§7 now specify 200/503 |
| M2 | API-key comparison method and failure status code were unspecified | Medium | §6 now specifies constant-time compare, 401 |
| M3 | `confidence_tier` vocabulary doesn't match the existing `contact_db.quality_tier` strings | Medium | Named explicitly in §11 as a Phase 6/7 integration point, not silently left to be discovered as a bug |
| M4 | Unclear whether retried attempts get their own benchmark row | Medium | §8 now states one row per email (final outcome), not per attempt |
| M5 | `latency_ms`'s clock (Engine-internal vs. Windows-measured) was ambiguous | Medium | §8 now specifies Windows-measured as the primary figure, Engine's own reading kept for comparison |
| M6 | The `/healthz`-is-safe-without-auth reasoning was scattered across two documents | Medium | §7 now states the full chain (Caddy port + firewall IP-restriction + no key) in one place |

---

## 1. System Context

**What this is:** the **Orlint Verification Engine** — an internal service
that answers "is this email deliverable?" for Orlint's own pipeline, hosted
behind a permanent hostname, backed today by one provider (self-hosted
Reacher) but designed so that provider is an implementation detail, not the
contract.

**What it replaces:** the manual Tool-1 step (uploading a CSV to a
third-party web tool up to 3 times). Everything downstream —
`stage5c_cascade_verify.py`, ListClean, MillionVerifier, campaign assembly —
is unchanged. The Engine's output still lands as a Tool-1-shaped CSV.

**What changed from v1:** v1 had Windows calling Reacher's own API almost
directly (through a thin auth-only proxy). v2 interposes a real, small
application — the Engine — that owns the contract Windows depends on.
Reacher becomes the first (and for now, only) thing the Engine calls
internally.

```
Signal Intelligence → ... → verify_emails.json
    → [ Orlint Verification Engine occupies the Tool-1 slot ] → stage5c_cascade_verify.py
    → Campaign Assembly → Smartlead
```

---

## 2. C4 Architecture

### Level 1 — System Context

```
┌──────────────────┐   POST verify.orlint.com/api/v1/verify   ┌───────────────────────┐
│  Orlint Pipeline  │ ─────────────────────────────────────►  │  Orlint Verification  │
│  (Windows)        │ ◄─────────────────────────────────────  │  Engine                │
│                    │      normalized JSON response            │  (self-hosted)         │
└─────────┬──────────┘                                          └───────────┬───────────┘
          │                                                                 │
          ▼                                                                 ▼
┌──────────────────┐                                          ┌───────────────────────┐
│ ListClean /       │◄── still called directly, unchanged ────│  Providers (today:    │
│ MillionVerifier    │                                          │  Reacher only)         │
│ (existing, kept)  │                                          └───────────┬───────────┘
└──────────────────┘                                                       │
                                                                            ▼
                                                                ┌───────────────────────┐
                                                                │  Target mail servers   │
                                                                └───────────────────────┘
```

**The one hard rule this diagram encodes:** Windows never knows Reacher
exists. It knows the Engine's hostname and its `/api/v1/verify` contract.
Everything to the right of the Engine can change without the pipeline
noticing.

### Level 2 — Container Diagram

```
WINDOWS SIDE                      DNS: verify.orlint.com  →  VPS SIDE (Ubuntu, Docker)
┌───────────────────────┐                                  ┌─────────────────────────────┐
│ dispatcher.py           │        HTTPS + API key           │ docker-compose.yml manages:  │
│  (ThreadPoolExecutor)   │ ────────────────────────────────►│                              │
│         │               │                                  │ ┌──────────────────────────┐│
│         ▼               │                                  │ │ caddy (TLS termination     ││
│ engine_client.py        │                                  │ │  only — auto HTTPS via     ││
│  (calls OUR API,         │                                  │ │  Let's Encrypt, needs a    ││
│   not Reacher's)        │                                  │ │  real hostname to work)    ││
│         │               │                                  │ └──────────┬───────────────┘│
│         ▼               │                                  │            │                 │
│ csv_writer.py            │                                  │            ▼                 │
│  ──► Tool-1 CSV          │                                  │ ┌──────────────────────────┐│
│         │               │                                  │ │ orlint-verification-engine││
│         ▼               │                                  │ │ (FastAPI, owns             ││
│ logger.py                │                                  │ │  /api/v1/verify,           ││
│  ──► benchmark.db        │                                  │ │  /healthz, /version;       ││
│  (schema in §8)          │                                  │ │  API-key auth check here,  ││
│         │               │                                  │ │  not in Caddy — the Engine ││
│         ▼               │                                  │ │  owns its own security)    ││
│ stage5c_cascade_verify.py│                                  │ └──────────┬───────────────┘│
│ (existing, UNCHANGED)   │                                  │            │  internal Docker  │
└───────────────────────┘                                  │            │  network only     │
                                                              │            ▼                 │
                                                              │ ┌──────────────────────────┐│
                                                              │ │ reacher container          ││
                                                              │ │ (NO port published to the  ││
                                                              │ │  host at all — only the    ││
                                                              │ │  Engine can reach it)      ││
                                                              │ └──────────────────────────┘│
                                                              │  [ SMTP proxy: still none —  │
                                                              │    Phase 5 decides ]         │
                                                              └─────────────────────────────┘
```

**Real security improvement this revision adds, beyond what was asked:**
moving the API-key check into the Engine (rather than Caddy) and never
publishing Reacher's own port to the host at all means Reacher is
unreachable from outside the Docker network under any circumstance — not
just "protected by a proxy," genuinely inaccessible except via the Engine.

### Level 3 — Component Diagram

**Orlint Verification Engine (VPS-side, new):**

```
POST /api/v1/verify {"email": "..."}
        │
        ▼
main.py — auth check (API key), request validation
        │
        ▼
providers/base.py — Provider interface:
   verify(email: str) -> NormalizedResult
        │
        ▼
providers/reacher.py — the ONLY concrete implementation today
   - calls Reacher's internal /v1/check_email
   - translates Reacher's raw JSON into NormalizedResult
   - retains the raw JSON alongside the normalized fields
        │
        ▼
confidence.py — quality tier (draft rule, §11)
catchall.py — catch-all decision (draft rule, §12)
        │
        ▼
NormalizedResult { email, quality, result, confidence_tier,
                   provider="reacher", raw_response_json }
        │
        ▼
Response to Windows
```

**Reacher's own internals** (unchanged from v1 — still real, still read
directly from source this session): `EmailProvider` routing by mail host →
Gmail/Yahoo/Hotmail-B2B/Hotmail-B2C/Mimecast/Proofpoint/EverythingElse
branches → SMTP connect + random-address catch-all probe → `rules.json`
domain-quirk overrides → `SmtpDetails` result. Full diagram unchanged from
v1, omitted here for space — see git history if needed.

---

## 3. Component Responsibilities

| Component | Location | Purpose | Input | Output |
|---|---|---|---|---|
| `dispatcher.py` | Windows | Batch orchestration, concurrency | `verify_emails.json` | calls `engine_client` per email |
| `engine_client.py` | Windows | HTTP transport to **our** API only | one email | `NormalizedResult` JSON |
| `csv_writer.py` | Windows | Tool-1 CSV shape, unchanged responsibility | scored `NormalizedResult` rows | CSV file |
| `logger.py` | Windows | Writes benchmark rows (§8), including `raw_response_json` | every attempt | SQLite rows |
| `main.py` | VPS (Engine) | Owns `/api/v1/verify`, `/healthz`, `/version`; auth | HTTPS requests | `NormalizedResult` JSON |
| `providers/base.py` | VPS (Engine) | Abstract contract every provider implements | — | interface only |
| `providers/reacher.py` | VPS (Engine) | Today's only concrete provider | email | `NormalizedResult` + raw JSON |
| `confidence.py` | VPS (Engine) | Quality-tier scoring (draft, §11) | `NormalizedResult` (pre-tier) | tiered result |
| `catchall.py` | VPS (Engine) | Catch-all decision (draft, §12) | `NormalizedResult` | pass/escalate flag |

**Note on where logic lives now vs. v1:** `confidence.py`/`catchall.py`
moved from the Windows side to the Engine side in this revision — this is
what "Reacher becomes an internal implementation detail" actually requires;
scoring logic that depends on provider-specific fields (like Reacher's
`is_catch_all`) has to live next to the provider translating those fields,
not on the client that's no longer supposed to know they exist. Named and
discussed honestly as a trade-off in §19, not just asserted.

---

## 4. Data Flow

**Updated per Sprint 0 planning: SQLite is the system of record, CSV is a
derived, temporary export — not a second parallel write path.** The
sequence below reflects this; full schema and lifecycle detail lives in
`IMPLEMENTATION_ROADMAP.md` §3-4, this section stays the one-paragraph
summary.

```
1. stage4b_export_verify_json.py writes verify_emails.json          [UNCHANGED]
2. dispatcher.py reads it, writes one `pending` row per email into SQLite
      (windows/db.py) — this is the FIRST write, before any provider call
3. dispatcher.py fans out via ThreadPoolExecutor
4. engine_client.py POSTs to https://verify.orlint.com/api/v1/verify
      (hostname, never an IP; API key in header)
5. Caddy terminates TLS, forwards internally to the Engine container
6. main.py validates the API key, calls providers/reacher.py
7. providers/reacher.py calls Reacher internally (Docker-network-only,
      never exposed to the host), gets raw JSON back
8. confidence.py + catchall.py score the result
9. Engine returns NormalizedResult (including raw_response_json) to Windows
10. logger.py writes the result INTO the SAME SQLite row from step 2
      (status -> done/failed, plus every NormalizedResult field) — this is
      the ONLY place verification results are recorded; there is no
      separate benchmark log to keep in sync with it
11. csv_export.py reads FROM SQLite (`WHERE status='done'`) and PROJECTS
      the Tool-1 CSV shape stage5c already expects — a read-only view of
      SQLite, not an independent write
12. stage5c_cascade_verify.py runs UNCHANGED on the resulting CSV          [UNCHANGED]
```

---

## 5. Folder Structure

**Relocated:** this entire project now lives at `Orlint/email_verification/`
(a top-level folder, a sibling of `systems/`), not nested inside
`systems/opportunity-engine/production_pipeline/`. The internal structure
below is unchanged in shape, just no longer prefixed with a redundant
`verification_service/` — `email_verification/` itself is that root now.
Full sprint-by-sprint build order for everything below is in
`IMPLEMENTATION_ROADMAP.md`.

Split cleanly along the new Windows/VPS boundary from §2:

```
email_verification/
├── ARCHITECTURE.md
├── DESIGN.md                     <- v1 pre-phase-0 draft, kept for history
├── REACHER_TECHNICAL_REFERENCE.md
├── IMPLEMENTATION_ROADMAP.md      <- Sprint 0 output, the sprint-by-sprint build plan
├── windows/
│   ├── db.py                      <- SQLite is the system of record, see roadmap §3
│   ├── dispatcher.py
│   ├── engine_client.py
│   ├── csv_export.py               <- renamed from csv_writer.py: reads FROM SQLite,
│   │                                   never writes independently — a projection,
│   │                                   not a parallel write path (roadmap §4)
│   ├── logger.py                   <- writes verification results INTO SQLite
│   ├── config.py
│   └── tests/
│       └── test_engine_client.py  <- Pre-Phase 3 mocked tests live here
├── engine/                        <- what actually deploys to the VPS
│   ├── main.py
│   ├── config.py
│   ├── providers/
│   │   ├── base.py
│   │   └── reacher.py
│   ├── confidence.py
│   ├── catchall.py
│   ├── models.py                  <- NormalizedResult now genuinely justified:
│   │                                   a real shared type used by main.py,
│   │                                   every providers/*.py, confidence.py,
│   │                                   and catchall.py — earns its file
│   ├── deploy/
│   │   ├── docker-compose.yml     <- caddy + engine + reacher, 3 services
│   │   └── Caddyfile
│   └── tests/
│       └── test_reacher_provider.py
└── runs/
    └── verification.db            <- SQLite, the system of record — see roadmap §3
```

**Why `models.py` is back:** in v1 I deliberately dropped it as premature
scaffolding. It's justified now because `NormalizedResult` is a real type
shared across five files on the Engine side — that's the "real duplicated
content" threshold I said would justify creating it. `history.py`,
`millionverifier.py`, `listclean.py` (future providers) still don't exist
yet — they get added under `providers/` only when actually built, per §8.

---

## 6. API Design — the Orlint contract

**This is the one contract Windows depends on. Everything behind it can
change.**

```
POST /api/v1/verify
Headers: X-Orlint-Key: <shared secret>
Body: { "email": "person@example.com" }

Response 200:
{
  "email": "person@example.com",
  "quality": "good | risky | bad",
  "result": "ok | catch_all | invalid | unknown",
  "confidence_tier": "high | medium | low",
  "provider": "reacher",
  "latency_ms": 842,
  "catch_all": false,
  "disposable": false,
  "role_account": false,
  "error_reason": null,
  "raw_response_json": { ...whatever the provider actually returned... }
}
```

**This is the one canonical definition of `NormalizedResult` — every other
section (§2's diagram, §8's DB schema, `models.py`) refers back to this list
rather than re-describing it.** Fixed post-implementation-review: earlier
drafts of this document listed different subsets of these fields in
different sections (§2's diagram omitted `latency_ms`/`error_reason`; the DB
schema in §8 had `catch_all`/`disposable`/`role_account`/`error_reason` with
no corresponding source). This is now the single source of truth.

This is intentionally the same `quality`/`result` vocabulary the existing
Tool-1 CSV already uses — `csv_writer.py` on the Windows side barely has to
transform anything, and the Engine, not the client, is what absorbs any
future change in which provider produced the answer.

**`GET /healthz`** — redesigned per point 6, see §7. Returns HTTP `200` with
`{"engine":"ok", "reacher_reachable": true, ...}` when healthy, and HTTP
`503` with the same JSON shape (booleans reflecting what actually failed)
when Reacher is unreachable or config failed to load — callers (a future
monitoring script, or a pre-flight check in `dispatcher.py`) can check the
status code alone without parsing the body if they just want up/down.

**`GET /version`** — returns the Engine's own version plus
`provider_versions: {"reacher": "<git commit or image tag>"}`, so a
benchmark run (§8) can always be tied back to exactly what was running.

**Auth:** the Engine compares `X-Orlint-Key` using a constant-time comparison
(e.g. Python's `hmac.compare_digest`, never a plain `==`) — timing attacks
against a shared secret are a real, cheap-to-avoid risk. A missing or wrong
key returns `401 Unauthorized` (not `403` — there's no notion of "authenticated
but forbidden" here, only "proved you have the key or didn't").

**Retry ownership — resolves an internal inconsistency found in
implementation review:** the Engine owns all retries against Reacher, per
`ENGINE_MAX_RETRIES` (§9, Engine-side config). `engine_client.py` on the
Windows side does **not** retry — it makes one call with its own timeout
(`DISPATCHER_TIMEOUT_SECONDS`, §9, Windows-side config) and logs a failure if
it doesn't get a response in time. Without this split, a slow Reacher
response could trigger retries at both hops independently, multiplying the
real number of Reacher calls beyond what either config value implies.

---

## 7. Health Endpoint — redesigned per point 6

**Resolved in Pre-Phase 1 (`REACHER_TECHNICAL_REFERENCE.md` §10):** Reacher
has no dedicated `/health`, `/ready`, `/live`, or `/metrics` endpoint —
confirmed by reading the complete route list in `backend/src/http/mod.rs`.
`GET /version` is the only real, side-effect-free endpoint available, and
is what the design below calls. This is no longer an open assumption.

**The design, now confirmed final rather than hedged:**

```
GET /healthz  (Engine-level; see the note below on whether auth applies)

Response, HTTP 200 when healthy / HTTP 503 when not (status code carries the
up/down signal, so a caller never has to parse the body just to know that):
{
  "engine": "ok",
  "config_loaded": true,
  "reacher_reachable": true,
  "reacher_check_method": "version_endpoint"
}
```

- `engine: "ok"` — trivially true if the process answers at all.
- `config_loaded` — checked at startup: required env vars present and
  non-empty (§9).
- `reacher_reachable` — calls Reacher's real `GET /version` internally
  (Docker-network-only). Confirmed real, always `200`, no auth required,
  zero side effects — never touches `/v1/check_email`, so a health check
  can never silently consume a real verification or pollute SQLite (§8)
  with a synthetic row.

**On auth and public reachability, tying together three previously
separate facts:** Caddy publishes port 443 to the host (§13), the Ubuntu
firewall additionally restricts inbound 443 to your Windows pipeline's
egress IP (§17, carried from v1), and `/healthz` itself requires no API key.
The net effect: `/healthz` is reachable only from your Windows IP, never
from the open internet, via the firewall rule alone — the "no auth" design
is safe specifically because network-level restriction is doing that job
instead. If the firewall rule is ever removed or the Windows IP changes
without updating it, that assumption breaks silently — worth a note in
Phase 1's runbook to re-check this rule whenever the pipeline's egress IP
changes.

---

## 8. Database Design

**Still SQLite — and per Sprint 0 planning, now the explicit system of
record for the whole pipeline, not just a benchmark log.** The two tables
below remain the analytics/reproducibility layer (a completed attempt's
full result). `IMPLEMENTATION_ROADMAP.md` §3 adds one more table,
`verification_requests`, that tracks an email's lifecycle from the moment
`verify_emails.json` is read (`pending`) through `in_progress` to
`done`/`failed` — the thing CSV export actually reads from. The two
documents together, not either alone, are the full schema.

```sql
CREATE TABLE benchmark_runs (
  run_id TEXT PRIMARY KEY,          -- UUID, matches the correlation ID from v1 §9
  started_at TEXT NOT NULL,
  finished_at TEXT,
  workers INTEGER NOT NULL,
  timeout_seconds INTEGER NOT NULL,
  max_retries INTEGER NOT NULL,
  proxy_enabled INTEGER NOT NULL,   -- 0/1, Phase 5's decision made explicit per run
  reacher_version TEXT,             -- git commit or image tag, from /version
  git_commit TEXT NOT NULL,         -- captured Windows-side (`git rev-parse HEAD`
                                     -- against the main Orlint repo, where dispatcher.py
                                     -- actually runs) -- the VPS itself holds no git
                                     -- checkout at all post-§13's deploy-mechanism fix,
                                     -- just an rsynced copy of engine/, so it cannot be
                                     -- the source of this value
  vps_provider TEXT,                -- 'webdock', etc — future-proofs a provider switch
  os_version TEXT,
  notes TEXT
);

CREATE TABLE verifications (
  id INTEGER PRIMARY KEY,
  run_id TEXT NOT NULL REFERENCES benchmark_runs(run_id),
  email TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  latency_ms INTEGER,
  quality TEXT,                     -- good/risky/bad, from the Engine's response
  result TEXT,                      -- ok/catch_all/invalid/unknown
  confidence_tier TEXT,
  provider TEXT NOT NULL,           -- 'reacher' today; 'millionverifier'/'listclean' when Phase 7 compares
  catch_all INTEGER,
  disposable INTEGER,
  role_account INTEGER,
  raw_response_json TEXT,           -- the FULL original provider response, point 3
  error_reason TEXT
);
CREATE INDEX idx_verifications_run ON verifications(run_id);
CREATE INDEX idx_verifications_provider ON verifications(provider);
CREATE INDEX idx_verifications_email ON verifications(email);
```

**Why this is worth the extra table, concretely:** without `benchmark_runs`,
answering "was that 10,000-email run in early Phase 4 using 20 workers or
50, and was the proxy on?" months later means archaeology through log files.
With it, it's one row. This is exactly the reproducibility point 4 asked for,
made concrete rather than promised abstractly.

**Two clarifications added post-implementation-review:**
- **One row per email, not per attempt.** Since the Engine (not Windows) now
  owns retries (§6), a single `verifications` row represents the final
  outcome of however many internal retry attempts the Engine made — those
  attempts are not separately logged as rows. If per-attempt granularity
  ever becomes useful, that's an argument for a future `attempts` child
  table, not for this table's success/timeout-rate math to double-count.
- **`latency_ms` is Windows-measured, end to end** (`engine_client.py`'s own
  request-sent to response-received clock), not the Engine's internal
  processing time — this is the number that actually matters for real
  batch-throughput planning (§10 in the earlier review, still true), since
  it includes network transit that a pure server-side timer would miss. The
  Engine's own `/api/v1/verify` response also includes its self-measured
  `latency_ms` (§6) for comparison — if the two ever diverge significantly,
  that gap is itself a useful signal (network overhead vs. processing time).

---

## 9. Configuration Strategy

**Two separate `.env` files, matching §5's two separate `config.py`
modules — fixed post-implementation-review; a single flat list (as an
earlier draft of this section had) left it ambiguous which side loads
which variable, and two of these settings are meaningless on the side that
isn't theirs.**

**`windows/.env`** (loaded by `windows/config.py`, read by `dispatcher.py`,
`engine_client.py`, `logger.py`):
```
ENGINE_HOSTNAME=verify.orlint.com     # never an IP, anywhere, per point 1
ORLINT_API_KEY=<shared secret>         # shared with the Engine side below
DISPATCHER_TIMEOUT_SECONDS=8           # engine_client.py's own timeout; it does NOT retry, see §6
DISPATCHER_MAX_WORKERS=20
VERIFICATION_DB=runs/verification.db   # relative to email_verification/ itself (windows/config.py resolves
                                        # it against that root) -- do NOT repeat the folder name here, a
                                        # real bug found in Sprint 1 review: the earlier example value
                                        # (email_verification/runs/verification.db) doubled the path segment
                                        # when actually resolved, since config.py already anchors at that root
USE_ENGINE_AS_TOOL1=false              # checked by dispatcher.py before it will call the Engine at all
```

**`engine/.env`** (loaded by `engine/config.py`, deployed to the VPS,
read by `main.py` and `providers/reacher.py`):
```
ORLINT_API_KEY=<same shared secret as above>
REACHER_INTERNAL_HOST=reacher          # Docker service name, not published to host
REACHER_INTERNAL_PORT=8080
ENGINE_MAX_RETRIES=2                   # the Engine owns retries against Reacher, see §6
```

`config_loaded` in `/healthz` (§7) means: every variable in `engine/.env`
above is present and non-empty at Engine startup — fail loud at boot, not
silently at the first real request. The equivalent check on the Windows
side is a simple assertion at `dispatcher.py` startup, not exposed over
HTTP since nothing external needs to query it.

---

## 10. Logging Architecture

Unchanged in principle from v1 §9 (what's logged, what's never logged,
retention, log levels) — the only change is the schema itself (§8 above)
now includes `raw_response_json` and `run_id`. Re-stating the one rule worth
repeating: **never log `ORLINT_API_KEY`**, and now also never log it inside
`raw_response_json` either — if a future provider's raw response ever
echoes back request headers (unlikely with Reacher, worth checking for any
future provider), strip it before storage.

---

## 11. Confidence Scoring — still DRAFT, now living in the Engine

Unchanged reasoning from v1 §9, relocated per §3's component table. Still
explicitly a hypothesis pending Phase 4 data, not a decision — moving its
location doesn't make it more final.

**Vocabulary note flagged in implementation review, not yet resolved —
deliberately left open rather than decided here:** this design uses
lowercase `high`/`medium`/`low` for `confidence_tier`, but the existing,
already-proven system stores the literal string `"High Quality"` in
`contact_db.quality_tier`. These don't need to match for Phases 1-4 (the
Engine's output doesn't touch `contact_db` at all until Phase 6). But Phase
6/7 integration work should not silently compare `"high"` against
`"High Quality"` and get a false mismatch — whoever writes that integration
needs to explicitly map one vocabulary onto the other. Named now so it
isn't discovered as a bug later.

## 12. Catch-All Workflow — still DRAFT, now living in the Engine

Unchanged from v1 §10 — steps 1-2 (own history, pattern-hint) still
deferred to Phase 6, when real `contact_db` integration happens. Worth
naming: those two steps, when built, will need to call back into the
Windows-side data (`contact_db` lives there today) — meaning a future phase
may need the Engine to query Windows-side data, or that logic may need to
move to the Windows side after all. **Flagged honestly now, not solved
prematurely** — this is exactly the kind of decision that should wait for
Phase 6, not be architected in the abstract today.

---

## 13. Deployment

**Docker Compose, now three services, still one command — with one real
decision made explicit per implementation review:** the VPS never clones
this repository. This repo contains every other Orlint system's secrets
(Serper keys, the Smartlead API key, `contact_verification.db`, real
campaign data) — cloning it onto an internet-facing box would expose all of
that, not just this service. Only `email_verification/engine/` (§5) is
ever copied to the VPS, via a plain `rsync` of that one directory (or a
dedicated, minimal deploy-only repo containing nothing else, if that proves
easier to automate later — either way, `engine/` never sits inside a
checkout of the full monorepo on that box):

```bash
rsync -avz --exclude='.git' email_verification/engine/ orlint-deploy@verify.orlint.com:~/engine/
ssh orlint-deploy@verify.orlint.com "cd ~/engine/deploy && docker compose up -d"
```

`docker-compose.yml` defines `caddy`, `orlint-verification-engine`, and
`reacher` — only `caddy` publishes a port to the host (443); `reacher` and
the engine communicate over the internal Docker network only.

**Why the hostname (point 1) is a hard requirement, not a preference:**
Caddy's automatic HTTPS needs a real DNS name to request a Let's Encrypt
certificate against — it cannot get a valid public cert for a bare IP. This
was going to break regardless of whether hostname-independence was asked
for; point 1 makes explicit something the TLS design already silently
depended on. Given Orlint already owns `orlint.com` (real sending accounts
like `jared.parker@orlint.com` already exist on it per this week's Smartlead
work), a subdomain like `verify.orlint.com` is available today — and an API
hostname carries no SMTP sending-reputation risk to the existing outreach
domain; they're unrelated reputation systems.

**Rollback/backup/DR:** unchanged from v1 §13 — the Engine is as stateless
as Reacher, DNS just needs to keep pointing at whichever box is current.

---

## 14. Benchmark Strategy

Unchanged goals from v1 §14 (real data, staged 1k/5k/10k, explicit abort
checkpoint), now made reproducible by §8's `benchmark_runs` table — every
run this produces a permanent, queryable record of exactly what configuration
produced which numbers, satisfying point 4's actual goal ("reproduce any
benchmark months later") rather than just promising it in prose.

---

## 15. Scaling Strategy

Unchanged conclusion from v1 §15 — the pushback on "you won't plausibly
need 10 VPS for compute" still stands, and adding the Engine layer doesn't
change it: the Engine is exactly as stateless and horizontally scalable as
Reacher itself. Scaling now means N VPS each running the same 3-container
Compose stack, with `dispatcher.py` round-robining across N hostnames (or,
more likely at this volume, one hostname with DNS round-robin — a detail to
decide with real data, not now).

---

## 16. Future Provider Architecture (point 8)

```python
# engine/providers/base.py
class Provider(Protocol):
    def verify(self, email: str) -> NormalizedResult: ...  # BLOCKING/synchronous — see note below
```

**Fixed post-implementation-review — this was a real gap, not a style
choice:** `verify()` is deliberately a plain blocking call, because Reacher's
own SMTP work is inherently blocking I/O with no async client available.
The danger this creates: if `main.py` calls it directly inside a FastAPI
`async def` route handler, that call blocks FastAPI's single event loop for
the full duration of the SMTP conversation (up to Reacher's own 45s
default) — every other concurrent request queues behind it, silently
defeating `DISPATCHER_MAX_WORKERS=20`'s entire purpose regardless of how
many workers Windows sends. **`main.py` must offload every `verify()` call
to a thread-pool executor** (FastAPI's `run_in_threadpool`, or an explicit
`concurrent.futures.ThreadPoolExecutor` sized to a sane bound — a value to
pick empirically in Phase 4, not guessed here) rather than awaiting it
directly. This is exactly the kind of thing worth nailing down before a
line of `main.py` is written, since finding it via a production concurrency
bug would be a much more expensive way to learn it.

`providers/reacher.py` is the only implementation that exists today. Adding
MillionVerifier or ListClean later means writing `providers/millionverifier.py`
implementing the same interface — `main.py`'s routing logic (today: "always
call Reacher") becomes a real decision point only once a second provider
exists, and not before. **Explicitly not building today:** provider
selection config, fallback chains, a plugin registry — none of that has a
second provider to justify it yet. Building it now would be exactly the
"unnecessary infrastructure" principle #7 warns against, applied to code
structure instead of servers.

---

## 17. Security

Unchanged from v1 §12, with one addition: the API-key check now lives in
the Engine (§2), and Reacher's port is never published to the host at all
(§2) — strictly stronger than v1's "Caddy checks the key, Reacher's port is
firewalled" design, since there's now no path to Reacher that doesn't go
through the Engine's own auth check, container-network-enforced rather than
firewall-enforced.

---

## 18. Risk Register

Carrying forward every risk from v1 §16 (still all real, unchanged), plus:

| Risk | Category | Probability | Impact | Mitigation |
|---|---|---|---|---|
| Engine becomes a second thing to keep running (vs. just Reacher+proxy) | Operational | Certain (by design) | Low-Medium | Named honestly in §19; kept deliberately tiny (one FastAPI app, one provider) rather than allowed to sprawl |
| `raw_response_json` grows the DB faster than the extracted-fields-only design | Maintenance | Low at this volume | Low | 300k rows/month of JSON blobs is genuinely small for SQLite; revisit only if it isn't |
| Provider abstraction is speculative until a second provider actually exists | Technical | Certain | Low if kept minimal (§16) | Explicitly build only the interface + one implementation now, nothing else, per §16 |
| DNS misconfiguration breaks the hostname the whole design now depends on | Infrastructure | Low | Medium (blocks all verification until fixed) | Standard DNS, no exotic setup; `/healthz` at a known hostname makes this immediately diagnosable |

---

## 19. Self-Critique (point 9 — required, not optional)

**Where this revision genuinely adds justified value:** points 1, 3, 4/5,
and 6 are unambiguous improvements with no real downside — a hostname over
an IP, keeping raw data, reproducible benchmarks, and a cheaper health check
are all strictly better than v1 at effectively zero added cost.

**Where I want to be honest about real trade-offs, not just approve
everything:**

- **Points 2 + 7 + 8 together add a real, new deployable application** (the
  Engine) that didn't exist in v1 — v1's "thin auth proxy in front of
  Reacher" becomes "a small but real service with its own routing, scoring,
  and provider logic." That's more code to write, test, and maintain than
  v1 had. **I think this is justified** specifically because points 2 and 8
  are explicit, stated long-term requirements (Reacher replaceable, future
  providers) — building toward them now, while the system is still small,
  is cheaper than retrofitting a provider abstraction after Reacher-specific
  assumptions have leaked into the Windows pipeline. But it's real added
  surface, and I'd rather say so than let it pass as free.
- **Hidden coupling risk, named directly:** `confidence.py`/`catchall.py`
  moved into the Engine (§3) because "Reacher is an implementation detail"
  requires it — but this means Orlint-specific business rules (what counts
  as "good enough" confidence) now live inside the same deployable unit as
  generic provider-integration code. For a system that's explicitly
  internal-only and will likely never be extracted or reused elsewhere,
  this coupling is acceptable — but it's a real trade-off, not a non-issue,
  and worth revisiting if this project's scope ever changes.
- **Three containers instead of two is a genuine, if small, operational
  cost** — one more process that can crash, one more set of logs to check.
  Accepted because the alternative (business logic split across the
  network boundary, or Reacher-specific assumptions baked into the Windows
  client) is worse, but not free.
- **What I would NOT add, and want to name explicitly as a boundary I'm
  holding:** a provider registry/plugin-loading system, config-driven
  provider routing, or a fallback chain between providers. All three are
  natural next questions once a second provider exists — building them now,
  for one provider, would be solving a problem this project doesn't have
  yet. This is the same "no unnecessary infrastructure" principle from the
  original mandate, applied to software structure rather than servers, and
  I think it's the most important thing this self-critique should hold the
  line on.
- **What I checked and found genuinely fine:** the scaling story (§15),
  security model (§17), and deployment/rollback story (§13) all hold up
  under the added Engine layer without needing further change — none of
  points 1-8 introduce a new scaling ceiling, a new attack surface beyond
  what's already accounted for, or a new recovery-time problem.

---

## 20. Assumptions Still Requiring Validation (Pre-Phase 1)

1. Whether Reacher has a native health/ping endpoint (§7) — unresolved,
   design works either way, but the actual answer changes one line of
   `providers/reacher.py`.
2. Exact error-response shape from Reacher for malformed input (carried over
   from v1, still unconfirmed).
3. Real per-verification latency and resource cost of the headless-Chrome
   fallback path (Yahoo/Hotmail) — still no published benchmark anywhere,
   ours will be the first real data.
4. Whether `docker compose up -d` cleanly brings up all three services
   (Caddy, Engine, Reacher) with correct internal networking on the first
   try, or needs iteration — assume iteration, verify in Phase 2.

---

**Waiting for your review and approval before Pre-Phase 1 begins.**
