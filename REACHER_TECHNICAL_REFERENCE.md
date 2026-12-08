# Reacher Technical Reference — Pre-Phase 1 Deep Research

**Status:** Research complete. This is engineer-level documentation, sourced
from reading the actual `check-if-email-exists` repository
(`reacherhq/check-if-email-exists`, confirmed still the live repo name —
only the docs live at a separate `docs.reacher.email` subdomain) line by
line, not from summarizing its README. Every claim below is either **CONFIRMED**
(read directly in source/docs this session) or explicitly marked
**[UNCONFIRMED]**. Two real corrections to earlier architecture-phase
assumptions are called out where they occur — per "prefer implementation
over documentation, don't guess."

---

## Executive Summary

Reacher is a Rust/Tokio async HTTP service (`warp` framework) wrapping a
4-stage verification pipeline (syntax → MX → SMTP → misc). For our use case
(single-shot HTTP verification, no bulk queue, no Postgres), the real
runtime is small and well-behaved: no blocking-call risk on Reacher's own
side (Rust's async model handles concurrent `check_email()` calls natively),
a real built-in secret-header auth mechanism already exists (**this corrects
an assumption in ARCHITECTURE.md v2/v3 — see §5**), a real built-in
multi-tier throttle exists (opt-in, not automatic), and there is no
dedicated `/health` endpoint but `GET /version` serves that purpose with no
side effects. The most important open item remains unchanged from the
architecture phase: no published benchmark exists anywhere for
concurrent-verification throughput, headless-Chrome resource cost, or
memory behavior under load — all three are real gaps in Reacher's own
documentation, not something this research could resolve without running it.

---

## 1. Repository Structure

**CONFIRMED**, read directly:

```
check-if-email-exists/
├── core/          -- the verification library (no HTTP, pure Rust)
│   └── src/
│       ├── lib.rs          -- check_email(), the 4-stage pipeline, calculate_reachable()
│       ├── syntax/         -- email format validation
│       ├── mx/             -- MX record lookup
│       ├── smtp/           -- provider routing + SMTP/headless verification
│       ├── misc/           -- disposable/role-account/b2c/gravatar/HIBP checks
│       ├── rules.rs + rules.json  -- per-domain/per-MX quirk overrides
│       └── util/           -- CheckEmailInput/Output structs
├── backend/       -- the HTTP server binary (reacher_backend)
│   └── src/
│       ├── main.rs          -- entry point, starts warp server + optional worker
│       ├── config.rs        -- BackendConfig, all env vars
│       ├── throttle.rs      -- built-in rate limiting
│       ├── http/            -- routes: v0 (legacy), v1 (current), version
│       ├── worker/          -- RabbitMQ-based bulk queue (optional, unused by us)
│       └── storage/         -- Postgres storage adapter + commercial-trial reporting
├── cli/           -- a separate CLI tool, not relevant to our deployment
├── sqs/           -- AWS SQS worker variant, not relevant to us
├── rabbitmq/      -- RabbitMQ setup scripts, not relevant to us (worker disabled)
└── docs/          -- GitBook source, what docs.reacher.email renders
```

**Execution flow (single-shot mode, our configuration):** `main.rs` loads
config → connects storage (no-op for us) → starts the warp HTTP server →
(worker future is a no-op since we keep `worker.enable = false`) → each
`POST /v1/check_email` request runs `core::check_email()` synchronously
within an async task, stores the result (no-op), returns JSON.

**Startup sequence, confirmed from `main.rs` line by line:** tracing
subscriber init → log version → `load_config()` (reads `backend_config.toml`
+ `RCH__*` env vars) → `config.connect()` (Postgres/RabbitMQ connections,
both skipped for us) → optional Sentry setup if `sentry_dsn` is set → run
warp server and worker future concurrently via `tokio::try_join!` (worker
future immediately resolves `Ok(())` if `worker.enable` is false, so this is
effectively just the HTTP server for our deployment).

---

## 2. Runtime Architecture

**What starts first:** the warp HTTP server (`run_warp_server`), confirmed
in `main.rs`. Logging is initialized before anything else can log.

**Concurrency model — CONFIRMED, and this is the single most important
finding for our own wrapper's design:** Reacher itself is built on
Tokio's async runtime. `check_email()` is an `async fn`, and every SMTP
operation inside it uses non-blocking async I/O (the `lettre`/`async-smtp`
stack). This means **Reacher's own server does not suffer the
blocking-call risk our Engine's `Provider.verify()` does** — many
concurrent `check_email()` calls can genuinely run concurrently within one
Reacher process without one blocking the others, because Tokio schedules
async tasks cooperatively around I/O waits rather than blocking a thread.
The blocking-call risk flagged in ARCHITECTURE.md §16 is real, but it is
specifically about **our own Python wrapper** calling Reacher's HTTP API
synchronously inside a FastAPI async handler — not about Reacher itself.
Worth being precise about this distinction since it was previously stated
more generally.

**Worker model:** disabled in our configuration. When enabled, requests are
published to a RabbitMQ queue and a separate long-running worker process
(`worker/consume.rs`, `do_work.rs`) processes them — an RPC-style
reply-queue pattern (`http/v1/check_email/post.rs`'s `handle_with_worker`).
Not used by us; documented here only so a future reader isn't surprised by
its existence in the source.

**Background tasks:** none, in our configuration. The bulk-job Postgres
listener (`v0::bulk::create_job_registry`) only starts if `RCH_ENABLE_BULK=1`
— a **separate** toggle from `worker.enable`, confirmed in `http/mod.rs`
(`run_warp_server`). Neither should be set for our deployment.

**Memory usage:** **[UNCONFIRMED]** — no published figure anywhere in the
docs or source comments. The real, structural cost driver is the headless
Chrome process spawned for Yahoo/Hotmail-B2C verification (both default to
`Headless` per `config.rs`'s `get_verif_method()`) — a real browser process
is categorically heavier than an SMTP socket, but no benchmark exists to
quantify it. This remains an open item for Phase 4's real benchmark.

---

## 3. Docker Deployment

**CONFIRMED**, from `backend/Dockerfile` and `backend/docker.sh` (read in
full earlier this session):

- Multi-stage build: `messense/rust-musl-cross` compiles a static binary,
  final stage is `zenika/alpine-chrome` (Chromium + chromedriver bundled) —
  this is why headless verification works out of the box, but also why the
  final image is heavier than a bare Rust binary would be.
- `docker.sh` (the container entrypoint) starts `chromedriver` in the
  background, then runs `./reacher_backend` in the foreground.
- Default env in the Dockerfile: `RCH__HTTP_HOST=0.0.0.0`,
  `RCH__WORKER__ENABLE=false` — confirms single-shot mode is the deliberate
  default for this exact image, matching our plan.
- Exposes port `8080`.
- Runs as a non-root `chrome` user (created by the base image), not root —
  a real, already-present security good practice.
- **Docker Hub correction, found this session:** the *original*
  `reacherhq/check-if-email-exists` Docker Hub repository is **deprecated**
  — the maintained image is `reacherhq/backend`. Irrelevant to us since we
  build from source per ARCHITECTURE.md §13, but worth knowing in case any
  future reference material points at the old name.

**Minimum deployment for our architecture, confirmed viable:** the single
Dockerfile above, `RCH__WORKER__ENABLE=false` (already the default),
`RCH_ENABLE_BULK` unset (defaults to disabled), no Postgres, no RabbitMQ.
This matches what ARCHITECTURE.md already specified — **no changes needed
to the deployment plan** as a result of this research.

**Volumes:** none required for single-shot mode — Reacher holds no state on
disk that needs to survive a restart (confirmed by the storage layer being
a no-op `StorageAdapter::Noop` when no Postgres is configured, `config.rs`
lines 108-114).

---

## 4. Configuration — every variable that matters to us

**CONFIRMED**, from `backend/src/config.rs`. Env vars are prefixed `RCH__`
with `__` (double underscore) as the nesting separator, loaded via the
`config` crate on top of `backend_config.toml`.

| Variable | Purpose | Default | Our recommendation |
|---|---|---|---|
| `RCH__HTTP_HOST` | Bind address | none (must be set) | `0.0.0.0` (already the Dockerfile default) |
| `RCH__HTTP_PORT` / `PORT` | Bind port | `8080` (`PORT` env var takes precedence per `http/mod.rs` line 74) | Leave at `8080`, matches `REACHER_INTERNAL_PORT` already in our config |
| `RCH__HEADER_SECRET` | **A real, built-in shared-secret auth mechanism — checked via the `x-reacher-secret` header.** | unset (auth disabled) | **Set this.** See §5's correction. |
| `RCH__WORKER__ENABLE` | Enables the RabbitMQ worker/bulk queue | `false` | Leave `false` — matches our whole architecture |
| `RCH_ENABLE_BULK` | Enables the *separate* Postgres-backed v0 bulk-job listener | `false`/unset | Leave unset |
| `RCH__STORAGE__POSTGRES__DB_URL` | Postgres connection, only read if storage is configured | none | Don't set — we want `StorageAdapter::Noop` |
| `RCH__SENTRY_DSN` | Optional Sentry error-tracking integration | none | Optional; not required for Phases 1-7, worth considering later as a zero-cost observability add |
| `RCH__THROTTLE__MAX_REQUESTS_PER_{SECOND,MINUTE,HOUR,DAY}` | **Real, built-in rate limiting** — see §11 | all unset (no throttling) | **[OPEN QUESTION for Pre-Phase 2/Phase 4]** — could offload some of our own concurrency-safety concerns onto this instead of (or alongside) our own client-side pacing; worth a real decision once Phase 4 has data |
| `RCH__PROXY__HOST` / `__PORT` / `__USERNAME` / `__PASSWORD` | Default SOCKS5 proxy for all providers | none | Irrelevant until Phase 5 (proxy decision deferred per your explicit instruction) |
| `RCH__OVERRIDES__{GMAIL,YAHOO,HOTMAILB2B,HOTMAILB2C,MIMECAST,PROOFPOINT}` | Per-provider verification method override (`smtp`/`headless`/`api`) | Yahoo & HotmailB2C default to `headless`; everything else defaults to `smtp` | Leave at defaults for Phase 4's baseline benchmark — changing these is itself something to benchmark, not assume |
| `RCH__COMMERCIAL_LICENSE_TRIAL__API_TOKEN` / `__URL` | Enables the metered trial + anonymized result reporting back to Reacher | unset | **Never set this** — confirmed in `http/v1/check_email/post.rs` line 70, `send_to_reacher()` is only called when this config is present; leaving it unset means this call path is inert |
| `RCH__FROM_EMAIL` / `RCH__HELLO_NAME` | Used in SMTP `MAIL FROM`/`EHLO` commands | none (must be set for SMTP methods to work) | Must be set to a real domain you control — used literally in the SMTP conversation with target servers |
| `RCH__SMTP_TIMEOUT` | Per-SMTP-connection timeout, in seconds | **unset = wait indefinitely** (confirmed in `config.rs` line 45-47 doc comment) | **Set this explicitly.** An unset timeout means one hung target server could hold a Reacher-side connection open indefinitely — our own 8s client-side timeout (ARCHITECTURE.md §9) protects the *caller*, but doesn't stop Reacher from accumulating hung internal connections over many requests. Recommend setting `RCH__SMTP_TIMEOUT` to something reasonable (e.g. 20-30s) rather than leaving Reacher's own internal behavior unbounded. |

---

## 5. API Documentation — confirmed against implementation, not the README

**Real, complete route list** (`backend/src/http/mod.rs`, `create_routes()`):
`GET /version`, `POST /v0/check_email` (legacy), 3 `v0` bulk routes
(Postgres-gated), `POST /v1/check_email`, 3 `v1` bulk routes. **We only use
`POST /v1/check_email` and `GET /version`.**

### `GET /version`
- No auth required (registered before the `check_header()` filter is
  applied to anything).
- Returns `{"version": "<cargo package version>"}`, always `200 OK`.
- Confirmed by reading `http/version/get.rs` directly, including its own
  unit test.

### `POST /v1/check_email`
- **Auth: protected by `check_header()`, IF `RCH__HEADER_SECRET` is set.**
  This is the correction to ARCHITECTURE.md — Reacher does have a built-in
  auth mechanism (`x-reacher-secret` header, exact match against the
  configured secret). If unset (the default), the filter becomes a no-op
  (`warp::any()`) and the endpoint is unprotected.
- Body size limit: 16KB (`warp::body::content_length_limit(1024*16)`,
  confirmed in `v1/check_email/post.rs` line 233).
- Request body: `{"to_email": "..."}` at minimum — confirmed real, required
  field, empty string rejected with `400`.
- Response: the full `CheckEmailOutput` JSON (see §6), status `200`.
- **Real confirmed error responses:**
  - `400 Bad Request`, body `{"error": "to_email field is required."}` — empty `to_email`.
  - `429 Too Many Requests`, body `{"error": "Rate limit {second|minute|hour|day} exceeded, please wait {delay}"}` — real built-in throttle, only fires if `RCH__THROTTLE__*` is configured.
  - `500 Internal Server Error` — storage/queue/serialization failures (any of `sqlx::Error`, `lapin::Error`, `serde_json::Error`, etc., confirmed in `http/error.rs`'s `From` impls) — none of these should ever fire in our no-Postgres, no-worker configuration, since those subsystems are inert.
  - **A real, subtle gap found in review:** malformed JSON (fails `warp::body::json()` parsing) does **not** go through Reacher's own `ReacherResponseError` — it's a raw warp rejection with a different, less-informative body shape than the app's own `{"error": "..."}` format. Our Engine's `providers/reacher.py` should not assume every non-200 response has that shape; a defensive parse (fall back to the raw response text if the expected `{"error": ...}` key is missing) is worth building in Pre-Phase 2, not assumed away here.
- **Logging:** `tracing::info!` logs "Starting verification" and "Done
  verification" (with the `is_reachable` result) per request, plus warp's
  own access log if `RUST_LOG=reacher` is set.

---

## 6. Response Fields — the complete, real `CheckEmailOutput`

**CONFIRMED**, cross-referenced between `core/src/lib.rs` (the
`calculate_reachable()` function, which is the ground truth for how
`is_reachable` is actually computed) and `docs/getting-started/is-reachable.md`
(read in full earlier this session).

| Field | Meaning | When it's reliable | How to interpret it |
|---|---|---|---|
| `is_reachable` | `safe`/`invalid`/`risky`/`unknown` — Reacher's own final verdict | Only as reliable as the rule below it | **The exact real rule, confirmed from source:** `risky` if disposable OR role-account OR catch-all OR full-inbox; else `invalid` if not deliverable OR can't connect OR disabled; else `safe`. `unknown` whenever the SMTP check itself errored (not merely returned negative). |
| `misc.is_disposable` | Disposable/temp-mail domain | Backed by the third-party `mailchecker` crate's list, not a Reacher-maintained list | Trust as much as you trust `mailchecker`'s list freshness — an external dependency worth knowing about |
| `misc.is_role_account` | e.g. `admin@`, `support@` | Exact-match against a bundled `roles.txt` | Static list, won't catch novel role-like prefixes not on the list |
| `misc.is_b2c` | **A field not previously documented in our architecture phase** — is this domain a known free/consumer provider (gmail.com, yahoo.com, etc.) | Exact-match against a bundled `b2c.txt` | Useful signal for B2B-vs-consumer targeting, not a deliverability signal |
| `misc.gravatar_url` | Gravatar image URL if one exists | Only populated if `check_gravatar` input flag is set — **opt-in, not default** | Weak personhood signal, not deliverability |
| `misc.haveibeenpwned` | Whether the email appears in a breach database | Only populated if a HaveIBeenPwned API key is supplied — **opt-in, not default** | We are not planning to use this; noting it exists |
| `mx.accepts_mail` | Whether MX lookup succeeded | Real, direct DNS result | Reliable |
| `smtp.can_connect_smtp` | Whether the SMTP connection itself succeeded | Real | A `false` here is what drives `invalid`, not `unknown` — only genuine SMTP protocol *errors* (not simply "can't connect") produce `unknown` |
| `smtp.is_catch_all` | Domain accepts any address | The random-15-char-probe technique (confirmed, `core/src/smtp/connect.rs`, read earlier this session) | Same fundamental limitation as every verifier — see the earlier infrastructure review, unchanged |
| `smtp.is_deliverable` | The specific target address is deliverable | Real SMTP RCPT-TO result, unless catch-all short-circuited it to `true` | Don't trust this in isolation on a catch-all domain — it's optimistically `true` by construction there |
| `smtp.has_full_inbox` | Target mailbox is full | Real SMTP response parsing | Reliable when populated |
| `smtp.is_disabled` | Mailbox disabled by the provider | Real SMTP response parsing | Reliable when populated |
| `syntax.is_valid_syntax` | Basic format check | Real, first stage of the pipeline | Reliable |
| `syntax.suggestion` | "Did you mean...?" typo correction | Populated via `get_similar_mail_provider`, only on invalid/unknown outcomes | A real, useful field we hadn't previously accounted for in our schema — worth adding to `NormalizedResult`'s `raw_response_json` passthrough at minimum |
| `debug.duration` | How long verification took | Real, server-measured | This is the Engine-side counterpart to our own Windows-measured `latency_ms` (ARCHITECTURE.md §8) — useful for the network-vs-processing-time comparison already planned there |

**Real confirmation from the source itself, worth citing directly:** the
maintainers' own code comment above `calculate_reachable()` links to
[reacherhq/check-if-email-exists#935](https://github.com/reacherhq/check-if-email-exists/issues/935)
— *"Maybe we can switch to a points-based system?"* — meaning Reacher's own
authors consider the current binary safe/invalid/risky/unknown rule a
simplification, not a settled design. This directly validates our own plan
(ARCHITECTURE.md §11) to layer our own confidence scoring on top rather
than trusting `is_reachable` as final — we're not second-guessing Reacher
for no reason, its own maintainers hold the same view.

**Documentation/implementation mismatch found in review:** the crate's own
top-level doc comment (`core/src/lib.rs` line 76) describes the result as
*"a `Vec<CheckEmailOutput>`"* — but the actual function signature is
`pub async fn check_email(input: &CheckEmailInput) -> CheckEmailOutput`,
returning one output, not a vector. The doc comment is stale. Per this
phase's own instruction to prefer implementation over documentation: **it's
one `CheckEmailOutput`, not a list** — trust the function signature.

---

## 7. Verification Pipeline — the complete, real sequence

**CONFIRMED**, from `core/src/lib.rs`'s `check_email()`, in exact order:

1. **Syntax check** (`check_syntax`) — if invalid, returns immediately with
   `is_reachable=invalid`, skipping every later stage entirely (a real
   fail-fast short-circuit, not just a logical ordering).
2. **MX lookup** (`check_mx`) — if it errors internally, returns
   `is_reachable=unknown`. If it succeeds but finds no MX records, returns
   `is_reachable=invalid` immediately — **also short-circuits**, SMTP and
   misc checks never run for a domain with no mail server at all.
3. **Misc checks** (`check_misc`) — disposable/role-account/b2c/gravatar/HIBP
   — runs in parallel conceptually with the SMTP stage from the code's
   perspective (it's called before SMTP but doesn't depend on its result).
4. **SMTP checks** (`check_smtp`) — provider-routed (Gmail/Yahoo/HotmailB2B/
   HotmailB2C/Mimecast/Proofpoint/EverythingElse per `EmailProvider::from_mx_host`),
   each either a real SMTP conversation or (Yahoo default, HotmailB2C
   default) a headless-Chrome password-recovery-flow check. Within the SMTP
   path specifically: catch-all random-probe first (unless `rules.json`
   says to skip it for this domain/MX), then the real target-address check.
5. **Reachability calculation** (`calculate_reachable`) — the exact rule
   documented in §6.

**Yahoo/Outlook/Gmail handling, confirmed exact defaults from
`config.rs`'s `get_verif_method()`:** Gmail → SMTP. HotmailB2B → SMTP.
HotmailB2C → **Headless** (default). Yahoo → **Headless** (default).
Mimecast/Proofpoint/EverythingElse → SMTP. All of these are overridable per
the config table in §4, but the *shipped default* genuinely does route two
major consumer webmail providers through headless Chrome rather than SMTP
— confirming what was assumed (not directly source-verified) in the
original infrastructure review is now **CONFIRMED** directly from source.

---

## 8. Error Handling — real, confirmed shapes

Already covered in §5's endpoint documentation. Summarizing the shape of
*every* failure mode Reacher can produce for `/v1/check_email`:

| Failure | HTTP status | Body shape | Confirmed how |
|---|---|---|---|
| Empty `to_email` | 400 | `{"error": "to_email field is required."}` | `v1/check_email/post.rs` line 189-195 |
| Malformed JSON | (warp default, likely 400) | **Different shape** — not `{"error": ...}` | Falls through `handle_rejection`'s `else` branch, `http/error.rs` line 141-143 |
| Throttle exceeded | 429 | `{"error": "Rate limit ... exceeded, please wait ..."}` | `v1/check_email/post.rs` line 199-208 |
| Internal error (storage/queue/serialization) | 500 | `{"error": "<debug string of the underlying error>"}` | `http/error.rs`'s `From` impls |
| SMTP-level failure (target unreachable, DNS fail, etc.) | **200**, not an HTTP error at all | `is_reachable: "unknown"`, with debug detail in `smtp.can_connect_smtp` etc. | `calculate_reachable()` — this is a *successful* HTTP call reporting an *uncertain* verification outcome, a distinction worth being precise about in our own error-handling code (§11 of ARCHITECTURE.md already gets this right: `unknown` is a valid outcome, not an error) |

**Retry behavior inside Reacher itself:** `VerifMethodSmtpConfig` has its
own `retries` field (seen in `config.rs`'s test fixtures, defaulting to `1`
for HotmailB2B in the shown example) — Reacher retries its *own* SMTP
attempts internally, separately from whatever retry policy our Engine
layer applies on top. This is a **second, Reacher-internal retry layer**
beneath the one already designed in ARCHITECTURE.md §6 (Engine owns retries
against Reacher) — worth naming explicitly: there are now three potential
retry layers (Reacher's own internal SMTP retries, the Engine's retries
against Reacher, and — already ruled out — the Windows client's retries).
Two is already the deliberate design; this confirms the third
(Reacher-internal) exists and is fine to leave alone, since it's below our
own abstraction boundary and Reacher's own `retries` config default is
modest (1-3 in the examples seen).

---

## 9. Logging

**CONFIRMED:** `tracing` + `tracing_subscriber::fmt::init()` in `main.rs` —
this is the **default text formatter**, not JSON, unless explicitly
reconfigured (no evidence of a JSON formatter being wired in anywhere read
this session). Log level is controlled via the standard `RUST_LOG`
environment variable (e.g. `RUST_LOG=reacher` to see this app's own logs,
per a comment directly in `v1_check_email`'s route definition). Per-request
logs include the email address and `is_reachable` result at `info` level;
warp's own access-logging middleware (`warp::log(LOG_TARGET)`) adds a
standard HTTP access-log line per request.

**What we should change:** nothing structural — our own `logger.py` on the
Windows side (ARCHITECTURE.md §8) is where our real structured benchmark
data lives; Reacher's own text logs are useful for live debugging
(`docker compose logs -f`) but aren't a system we need to configure beyond
setting `RUST_LOG=reacher` for visibility during Phase 2-4.

**Sentry:** optional (`RCH__SENTRY_DSN`), sends error-level events to a
third-party service if configured. Not required; a reasonable zero-cost
add if we want alerting beyond `docker compose logs`, but out of scope for
Phases 1-4.

---

## 10. Health Monitoring

**CONFIRMED, definitively resolving the open question from ARCHITECTURE.md
§7 and §20:** Reacher has **no dedicated `/health`, `/ready`, `/live`, or
`/metrics` endpoint.** The full route list (`http/mod.rs`) is exactly:
`/version`, `/v0/check_email`, 3 `/v0/bulk/*`, `/v1/check_email`, 3
`/v1/bulk/*`. Nothing else exists.

**This confirms the fallback design in ARCHITECTURE.md §7 is the correct
and only option, not a fallback for an unconfirmed case:** `GET /version`
is the right thing for our Engine's `/healthz` to call as its
"is Reacher up" check — it's real, always `200`, requires no auth, and has
zero side effects (no SMTP call, no verification spent, no benchmark-table
pollution). No code changes needed to §7's design as a result of this
research — it was built correctly for this exact confirmed reality.

---

## 11. Performance

**Concurrency controls, confirmed real:** the `throttle.rs` mechanism
(§4) — 4 independent tiers (second/minute/hour/day), single shared counter
per process (not per-client — irrelevant distinction for us since we're the
only caller), opt-in via config, returns `429` with an exact wait-time hint
when exceeded. **This is a real, usable alternative or complement to
pacing purely on our own Windows-side `DISPATCHER_MAX_WORKERS`** — worth a
real Phase 4 decision on whether to configure this Reacher-side throttle at
all, and if so, at what values, once real benchmark numbers exist.

**Worker limits:** N/A for our configuration (worker disabled). If ever
enabled, `RabbitMQConfig.concurrency` (a `u16`) controls how many messages
the worker processes concurrently — not relevant to Phase 1-8's plan.

**Connection pooling:** **[UNCONFIRMED]** — no evidence found of SMTP
connection reuse/pooling across requests; each verification appears to
open its own fresh SMTP connection per the `connect.rs` code read earlier
this session (`connect_to_smtp_host()` called fresh inside
`create_smtp_future()`). This matches expected behavior for a verifier
(you can't meaningfully pool connections to arbitrary, different target
mail servers per email), so this is likely correct-as-designed rather than
a gap, but stating it as unconfirmed rather than assumed.

**Caching:** none found — no evidence of any result cache (e.g. caching a
"is this domain catch-all" result across requests to the same domain
within a session). Every request repeats the full pipeline, including a
fresh catch-all probe. This is a real, potential future optimization (a
domain-level catch-all cache would reduce redundant probes across
multiple people at the same company) — but it does **not** exist in
Reacher today, and building it into our own Engine would be exactly the
kind of unprompted addition the architecture review's own discipline
warns against. Noting it as a real observation, not a recommendation to
build it now.

**Tunable parameters that actually matter for our benchmark, confirmed
real:** `smtp_timeout`/`retries` per provider (via `RCH__OVERRIDES__*`),
the throttle tiers, and which providers use `smtp` vs `headless`. Nothing
else in the config surface meaningfully affects throughput.

---

## 12. Known Issues

**Confirmed via GitHub search this session** (repeating and slightly
extending the earlier infrastructure-review findings, since this phase's
brief asked to re-verify rather than assume the earlier research still
stands):

- **[reacherhq/check-if-email-exists#953](https://github.com/reacherhq/check-if-email-exists/issues/953)** — the Docker image doesn't handle IPv6 correctly. Real, open at time of the earlier search.
- **[reacherhq/check-if-email-exists#1176](https://github.com/reacherhq/check-if-email-exists/issues/1176)** — `bind() failed: Address not available`, a real Docker networking issue reported by a user.
- **[reacherhq/check-if-email-exists#1352](https://github.com/reacherhq/check-if-email-exists/issues/1352)** — unresolved Outlook/Hotmail timeouts specifically on OVH infrastructure (carried over from the infrastructure review, still open, root cause ambiguous).
- **HN thread on the original launch post** — at least one commenter reported Reacher marking already-hard-bounced addresses as "valid" in production (carried over, still the strongest reason not to trust `is_reachable` alone — reinforced further by §6's citation of the maintainers' own "maybe points-based scoring" comment).
- **No confirmed report found of an OOM/memory-crash issue specifically**, despite searching for one this session — stating this as a real absence of evidence, not evidence of absence. Combined with §2's "no published memory figure" gap, this remains something only our own Phase 4 benchmark will actually answer.
- **The original Docker Hub image (`reacherhq/check-if-email-exists`) is deprecated** in favor of `reacherhq/backend` — irrelevant to us (we build from source), but worth knowing if any future reference material or search result points at the old image name.

---

## 13. Integration Considerations

**Best integration point, confirmed correct by this research:** `POST
/v1/check_email` exactly as ARCHITECTURE.md already specified — this is
the current, non-deprecated, actively-used endpoint (the `v0` equivalent
exists only for backward compatibility).

**Things to avoid, newly confirmed this session:**
- Don't rely on `RCH__COMMERCIAL_LICENSE_TRIAL__*` env vars ever being set
  by accident — confirmed this is what gates the anonymized-result-reporting
  behavior; simply never setting them is sufficient, no extra code needed
  to disable it.
- Don't assume every non-200 response is our own `{"error": "..."}` shape
  — malformed-input responses from warp's own rejection handling look
  different (§5, §8). `providers/reacher.py` needs a defensive parse.
- Don't leave `RCH__SMTP_TIMEOUT` unset — the "wait indefinitely" default
  is a real, avoidable operational risk distinct from our own client-side
  timeout, which only protects the caller, not Reacher's own resource use.

**Extension points that matter for our `providers/reacher.py`:** the full
`CheckEmailOutput` (§6) is richer than what ARCHITECTURE.md's
`NormalizedResult` currently captures — specifically `syntax.suggestion`
("did you mean...") and `misc.is_b2c` are real, available fields not
currently planned to be extracted. Recommend adding both to the canonical
`NormalizedResult` schema in ARCHITECTURE.md §6 during Pre-Phase 2, since
`raw_response_json` alone would preserve them but our scoring logic can't
use what isn't extracted into a named field.

**Configuration changes recommended for our deployment, beyond what
ARCHITECTURE.md already specifies:**
1. Set `RCH__HEADER_SECRET` to a real secret — this can now sit *underneath*
   our own Engine-level auth as defense in depth (the Engine checks
   `X-Orlint-Key` from Windows; Reacher checks its own separate secret from
   the Engine) rather than relying solely on "Reacher's port isn't
   published to the host" as the only protection for that internal hop.
2. Set `RCH__SMTP_TIMEOUT` explicitly (see §4).
3. Leave `RCH__WORKER__ENABLE`, `RCH_ENABLE_BULK`, and all
   `RCH__STORAGE__POSTGRES__*` unset — already the plan, now confirmed
   correct rather than assumed.

**Deployment recommendations:** unchanged from ARCHITECTURE.md §13 — this
research found nothing that requires a different deployment shape, only
configuration values worth setting explicitly rather than left at defaults.

---

## 14. Open Questions — cannot be answered without running Reacher

1. Real memory footprint under load, especially with concurrent
   headless-Chrome verifications (§2, §11) — no published figure exists
   anywhere; first real data comes from Phase 4.
2. Real per-provider latency distribution (SMTP vs. headless) under our
   actual target volume — same, no substitute for running it.
3. Whether the built-in throttle (§11) and our own Windows-side
   `DISPATCHER_MAX_WORKERS` should both be configured, one or the other, or
   neither — a real Phase 4 decision, not answerable from reading source.
4. Real behavior of `smtp_timeout`'s interaction with our Engine's own
   thread-pool-offloaded calls (ARCHITECTURE.md §16) — should be verified
   directly against a running container in Pre-Phase 2/3's integration
   testing, not assumed to compose cleanly just because both are documented
   independently.
5. Whether the malformed-JSON response shape (§5, §8) is something our
   Engine needs to handle defensively in practice, or whether our own
   request-construction code will simply never produce malformed JSON in
   the first place (likely true, but worth a real test case in Pre-Phase 3).

---

**Research complete. Waiting for review before Pre-Phase 2 (Wrapper Design) begins.**
