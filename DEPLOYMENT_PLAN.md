# Deployment Plan — Production Validation Fixes → Live VPS

Scope: deploy the 8 `engine/`-side fixes from
`PRODUCTION_VALIDATION_REPORT.md` to the live VPS (`comacksverify`,
193.180.209.189). The `windows/`-side fixes (engine_client.py,
dispatcher.py, db.py, csv_export.py) run locally on the Windows machine
and need no VPS deployment — they're already live simply by being on
disk here.

**Explicitly OUT of scope for this deployment, per the operator's
standing instruction:** DNS, Caddy config, TLS/cert state. This plan
touches only the `orlint-verification-engine` container's code. `reacher`
and `caddy` containers are not rebuilt, not restarted, not reconfigured.

## Why this is low-risk right now

- No public HTTPS traffic exists yet (DNS for `verify.comacksgrow.com`
  still unresolved) — there is no live production traffic to interrupt.
- Only the `orlint-verification-engine` container needs to change;
  `reacher` and `caddy` stay untouched and running throughout.
- A same-day backup already exists (`2026-07-17_070529`, taken during the
  hardening pass, before any of today's fixes) as a rollback floor; this
  plan takes one more backup immediately before the change for a
  post-fix-but-pre-deploy rollback point.
- All 45 engine tests pass locally against the exact code being shipped.

## Steps

1. **Fresh pre-deploy backup.** Run `~/backup.sh` on the VPS manually
   (don't wait for its 2am cron slot) so there's a rollback point that
   reflects the exact moment right before this deploy, not just this
   morning's hardening-pass state.
2. **Sync code.** `rsync` the local `engine/` tree to `~/engine/` on the
   VPS, same exclude pattern as the original deployment
   (`tests/`, `__pycache__/`, `.pytest_cache/` excluded — this VPS never
   needs the test suite, only the application code).
3. **Rebuild and restart ONLY the engine container:**
   `docker compose -f ~/engine/deploy/docker-compose.yml up -d --build orlint-verification-engine`.
   This does not touch `reacher` or `caddy` — they keep running.
   Real downtime window: the few seconds between the old engine
   container stopping and the new one passing its first healthcheck
   (`start_period: 10s`, `interval: 30s` — worst case ~10-40s where
   `/healthz` would read unhealthy if hit at exactly the wrong moment;
   `reacher` itself has zero downtime since it's never touched).
4. **Verify the new code is actually running:** hit `/version` and
   confirm `engine_version` reads `1.0.0` (bumped from `0.2.0-sprint2`
   specifically so this check is meaningful — a stale container would
   still report the old string).
5. **Smoke test** (see checklist in `PRODUCTION_VALIDATION_REPORT.md`'s
   deployment-verification section): health check, a real end-to-end
   verify call per category (valid/invalid/disposable/catch-all/role),
   the specific black-box edge cases fixed this pass (oversized email now
   422, non-dict/malformed defensive paths), container health status,
   CPU/RAM snapshot, a log scan for any new error signature.
6. **Bounded sustained-load check** against the newly deployed code
   (concurrency ~15-20, ~10 minutes, same safe curated domain set used
   throughout this pass) — this is what actually produces a real,
   measured sustained-capacity number for Section 9, run against the
   exact code that will handle real traffic, not the pre-fix version.
7. **If anything in steps 4-6 fails:** roll back by re-running step 2/3
   against the pre-deploy backup's `engine-code.tar.gz` (see
   `RESTORE.md`'s existing procedure) — the fresh backup from step 1
   makes this a clean, fast revert, not a scramble.

## Rollback trigger conditions

Roll back immediately if any of: `/healthz` doesn't return `200`+
`reacher_reachable: true` within 60s of the restart; any smoke-test
category returns an unexpected error (not a graceful `unknown`/
`error_reason`, an actual crash/500); container `docker compose ps` shows
anything other than 3x healthy; real error-rate in the post-deploy log
scan exceeds what pre-deploy traffic showed (i.e. a new failure class
appears, not just the same categories already expected).
