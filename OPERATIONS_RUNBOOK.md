# Orlint Verification Engine — Operations Runbook

Practical, command-level reference for operating the live service.
Companion to `FINAL_PROJECT_SUMMARY.md` (what it is and why it's
configured this way) and `RESTORE.md` (the detailed backup/restore
procedure this document summarizes).

**Server:** `comacksverify`, `193.180.209.189`, Ubuntu 24.04. **SSH:**
key-only, via WSL as the relay (the key lives in WSL Ubuntu, not the
Windows filesystem directly):
```bash
wsl -d Ubuntu -- bash -c "ssh -i ~/.ssh/orlint_verify_vps admin@193.180.209.189 '<command>'"
```
For anything needing `sudo`, prime the credential cache once per SSH
connection with the Webdock panel's sudo password, then plain `sudo` works
for the rest of that connection (each new connection needs re-priming).

---

## Start / Stop / Restart

All commands run from `~/engine/deploy/` on the VPS.

**Start everything (e.g. after a reboot that didn't auto-recover — should
not normally be needed, `restart: unless-stopped` handles this):**
```bash
cd ~/engine/deploy && docker compose up -d
```

**Stop everything:**
```bash
cd ~/engine/deploy && docker compose down
```
This stops all 3 containers. Named volumes (`caddy_data`, `caddy_config`)
persist. Do not run this without a real reason — it takes the whole
service down, including Caddy.

**Restart just one service** (the normal case — e.g. after a config
change to only that service):
```bash
docker compose -f ~/engine/deploy/docker-compose.yml restart orlint-verification-engine
# or: reacher / caddy
```

**Rebuild and restart the Engine after a code change** (this is what a
real deploy does — see "Upgrade procedure" below):
```bash
cd ~/engine/deploy && docker compose up -d --build orlint-verification-engine
```
This never touches `reacher` or `caddy` — only rebuild those if their own
image/config actually changed (rare; `reacher` is digest-pinned, `caddy`'s
config is under a separate change-freeze per standing operator
instruction).

---

## Health Checks

**Container-level** (Docker's own healthcheck, runs automatically every
30s):
```bash
docker compose -f ~/engine/deploy/docker-compose.yml ps
```
All 3 should read `healthy`. `starting` for up to the `start_period`
after a restart is normal; anything else warrants investigation.

**Application-level, from inside the Docker network** (works even
without public DNS/TLS):
```bash
docker exec deploy-orlint-verification-engine-1 python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/healthz').read())"
```
Expect `{"engine": "ok", "config_loaded": true, "reacher_reachable": true, ...}`
with a `200`. `reacher_reachable: false` with the Engine itself still
`config_loaded: true` means Reacher is down or unreachable — check
`docker compose ps` and Reacher's own logs first.

**External** (live since 2026-07-17 — DNS switched from the originally-planned
`verify.comacksgrow.com` to `verify.plorder.com`, a domain the operator has
direct DNS control over at BigRock; real Let's Encrypt cert obtained
automatically by Caddy): `curl https://verify.plorder.com/healthz`.

**A real end-to-end verify call** (needs the real `ORLINT_API_KEY`, kept
at `~/.orlint_api_key_reference` on the VPS):
```bash
KEY=$(cat ~/.orlint_api_key_reference)
docker exec deploy-orlint-verification-engine-1 python3 -c "
import urllib.request, json
req = urllib.request.Request('http://127.0.0.1:8000/api/v1/verify',
    data=json.dumps({'email': 'test@gmail.com'}).encode(),
    headers={'Content-Type': 'application/json', 'X-Orlint-Key': '$KEY'}, method='POST')
print(json.loads(urllib.request.urlopen(req).read()))
"
```

**The full smoke test** (`ops/smoke_test.py`, 12 checks — health,
version, 4 real verify categories, both this release's fixed edge cases,
auth rejection): copy it to the VPS and into the container, then run:
```bash
scp -i ~/.ssh/orlint_verify_vps ops/smoke_test.py admin@193.180.209.189:~/smoke_test.py
ssh -i ~/.ssh/orlint_verify_vps admin@193.180.209.189 "docker cp ~/smoke_test.py deploy-orlint-verification-engine-1:/tmp/ && docker exec deploy-orlint-verification-engine-1 python3 /tmp/smoke_test.py"
```
Run this after every deploy. Expect `12/12 checks passed`.

---

## Backup & Restore

Full detail: `RESTORE.md`. Summary:

**Automatic:** `~/backup.sh` runs daily at 2am via cron, writes to
`~/backups/<timestamp>/` (engine code + secrets, Caddy's TLS state), last
7 retained locally.

**Manual backup** (always do this before any deploy or risky change):
```bash
wsl -d Ubuntu -- bash -c "ssh -i ~/.ssh/orlint_verify_vps admin@193.180.209.189 '~/backup.sh'"
```

**Off-box copy** (not automated — a manual pull; run periodically):
```bash
wsl -d Ubuntu -- bash -c "rsync -avz -e 'ssh -i ~/.ssh/orlint_verify_vps' admin@193.180.209.189:~/backups/ email_verification/vps_backups/"
```

**Restore code + secrets from a backup:**
```bash
mkdir -p ~/engine && tar xzf ~/backups/<timestamp>/engine-code.tar.gz -C ~/
cd ~/engine/deploy && docker compose up -d --build
```

**Restore Caddy's TLS state** (avoids re-issuing a cert, which has real
rate limits): see `RESTORE.md`'s exact `docker volume`/`tar` sequence —
do this before `docker compose up`, or recreate the `caddy` service
afterward.

**A real precedent to know about:** during the 2026-07-17 production
validation deploy, a sync accidentally overwrote the live `.env` with a
local placeholder file. It was fixed by restoring `deploy/.env` alone
from a backup taken moments before:
```bash
tar xzf ~/backups/<timestamp>/engine-code.tar.gz -C /tmp/restore_check
cp /tmp/restore_check/engine/deploy/.env ~/engine/deploy/.env && chmod 600 ~/engine/deploy/.env
rm -rf /tmp/restore_check
```
Verify the restored key matches the reference before trusting it:
```bash
diff <(cat ~/.orlint_api_key_reference) <(grep ORLINT_API_KEY ~/engine/deploy/.env | cut -d= -f2)
```

---

## Upgrade Procedure

Full step-by-step with rollback triggers: `DEPLOYMENT_PLAN.md`. Summary:

1. Run the full local test suite (`py -3 -m pytest -q` in both `engine/`
   and `windows/`) — do not deploy on a red suite.
2. Take a fresh backup (see above).
3. Sync code — **always exclude `deploy/.env`** (see the incident above;
   this repo has a placeholder `.env` in `engine/deploy/` from local
   testing that must never reach the VPS):
   ```bash
   wsl -d Ubuntu -- bash -c "rsync -avz --exclude=tests --exclude=__pycache__ --exclude=.pytest_cache --exclude='deploy/.env' -e 'ssh -i ~/.ssh/orlint_verify_vps' /mnt/c/Users/03arp/OneDrive/Desktop/Orlint/email_verification/engine/ admin@193.180.209.189:~/engine/"
   ```
4. Rebuild only the Engine container (see "Start / Stop / Restart"
   above) — never `docker compose up -d --build` with no service name,
   which would also touch `caddy` and its TLS config.
5. Wait ~10-20s for the healthcheck's `start_period`, then confirm
   `docker compose ps` shows `healthy`.
6. Run the smoke test (above). All 12 checks must pass.
7. Check resource usage (`docker stats --no-stream`) and scan recent
   logs for anything new (`docker logs deploy-orlint-verification-engine-1
   --since 5m | grep -iE "error|exception|traceback|critical"`).
8. If deploying a new version, bump `ENGINE_VERSION` in `engine/main.py`
   *before* step 3, so step 6's `/version` check actually confirms the
   new code is live (a stale container would report the old string).

---

## Rollback Procedure

If any upgrade step fails or the rollback triggers in
`DEPLOYMENT_PLAN.md` fire:

1. Restore `~/engine/` from the pre-deploy backup taken in step 2 above:
   ```bash
   tar xzf ~/backups/<pre-deploy-timestamp>/engine-code.tar.gz -C ~/
   cd ~/engine/deploy && docker compose up -d --build orlint-verification-engine
   ```
2. Re-run the health check + smoke test to confirm the rollback itself
   is healthy.
3. Do not delete the failed deploy's artifacts — investigate the failure
   with the broken code still available locally before retrying.

---

## Log Locations

| What | Where |
|---|---|
| Engine application logs (structured JSON) | `docker logs deploy-orlint-verification-engine-1` |
| Reacher logs | `docker logs deploy-reacher-1` |
| Caddy logs | `docker logs deploy-caddy-1` |
| Passive resource monitoring (every 15 min, cron) | `~/logs/monitor.log` on the VPS |
| Daily backup log | `~/backups/backup.log` on the VPS |
| Windows-side dispatcher logs (structured JSON) | Wherever `windows/logging_config.py` is configured to write locally (check `windows/.env`) |
| Watchdog events (pause/recover/escalate, same JSON stream, `logger: orlint.verification.watchdog`) | Same place as dispatcher logs — filter on `"logger":"orlint.verification.watchdog"` |
| SQLite system of record | `windows/runs/verification.db` (Windows machine, not the VPS — the VPS is stateless by design) |

---

## Troubleshooting

**`/healthz` returns 503, `reacher_reachable: false`:**
Check `docker compose ps` — is `reacher` actually `healthy`? If it's
down, check `docker logs deploy-reacher-1` for a crash. If it's healthy
but the Engine still can't reach it, confirm `REACHER_INTERNAL_HOST`/
`REACHER_INTERNAL_PORT` in `~/engine/deploy/.env` match the compose
service name (`reacher`) and port (`8080`).

**Every `/api/v1/verify` call returns a generic `risky`/`unknown` result
with no real Reacher data, but `/healthz` says everything is fine:**
This is the exact failure mode bug #5 (this pass's highest-impact fix)
used to produce — a misconfigured `ENGINE_MAX_RETRIES`. This specific
cause is now impossible (the config loader rejects a negative value at
boot), but if a similar-shaped silent failure ever recurs, check
`ENGINE_MAX_RETRIES` in `~/engine/deploy/.env` first.

**A batch seems stuck / dispatcher.py hangs:**
Check `DISPATCHER_TIMEOUT_SECONDS` in `windows/.env` (should be 120) —
if a network partition or a VPS-side outage occurs, every in-flight
request will wait the full timeout before failing, not hang forever. As of
the 2026-07-17 runtime-resilience addendum, this scenario should now be
handled automatically: the watchdog (`windows/watchdog.py`) detects a
stalled batch or an unreachable Engine within `WATCHDOG_STALL_SECONDS`
(default 300s), pauses new work, and either recovers on its own or stops
the batch safely, logging `"logger":"orlint.verification.watchdog"` events
throughout. Check those log lines first — they name the exact detected
condition and whether recovery succeeded. If the watchdog escalated,
nothing is lost: just re-run the same `--batch-id`, which picks up
whatever it left `in_progress`. If it's been longer than
`WATCHDOG_STALL_SECONDS` with no watchdog log activity at all, the process
itself may be stuck (not just the batch) — check it's actually still
running before assuming the watchdog will handle it.

**`docker compose up -d --build` fails to build:**
Check disk space (`df -h /` — should be well under the 14GB limit) and
that `~/engine/requirements.txt` wasn't corrupted by a bad sync.

**A container is `unhealthy`:**
`docker logs <container>` first. If it's a healthcheck-only symptom (the
process is actually fine), remember the known gotcha: these minimal
Alpine images resolve `localhost` to `::1` first, but Reacher/Caddy's
admin API only bind IPv4 — any custom healthcheck must use `127.0.0.1`,
never `localhost`.

**Suspect the deployed code doesn't match the local repo:**
```bash
sha256sum engine/main.py engine/config.py engine/providers/reacher.py
ssh -i ~/.ssh/orlint_verify_vps admin@193.180.209.189 'sha256sum ~/engine/main.py ~/engine/config.py ~/engine/providers/reacher.py'
```
Compare the hashes directly (ignore the differing file paths).

---

## Incident Recovery Checklist

For anything more serious than the troubleshooting cases above:

1. **Don't panic-restart everything.** `docker compose ps` and
   `docker logs` first — understand what actually broke before acting.
2. **Take a backup of the current (possibly broken) state before
   changing anything**, even if it's broken — you may need to compare
   against it later: `~/backup.sh` (it's safe to run even mid-incident,
   it only reads).
3. **If a container is crash-looping:** check its logs for the real
   error, don't just restart it repeatedly — `restart: unless-stopped`
   will keep trying, but a restart-loop burns real resources and
   indicates a real problem needs fixing, not retrying.
4. **If secrets are suspected compromised:** rotate `ORLINT_API_KEY` and
   `REACHER_HEADER_SECRET` — generate new 256-bit random values directly
   on the VPS, update `~/engine/deploy/.env` (chmod 600), update
   `~/.orlint_api_key_reference`, update `windows/.env` to match, restart
   both `engine` and `reacher` (their shared secret must stay in sync).
5. **If the VPS itself is unreachable:** this has been proven to recover
   cleanly from a full reboot with zero manual steps (real test, hardening
   pass) — but if it doesn't come back, the real recovery path is a
   fresh VPS + full restore from the off-box backup copy (`RESTORE.md`'s
   "what a full disaster-recovery drill would need" section — this exact
   scenario has not been drilled end-to-end on a second VPS, worth doing
   once before ever actually needing it for real).
6. **If data integrity is in question** (e.g. a batch's results look
   wrong): the SQLite system of record is on the Windows machine, not
   the VPS — check `verification_requests`/`verifications` tables
   directly; `verification_requests.status='in_progress'` rows left
   behind by a crash are diagnostic, not corruption — they get retried
   automatically on the next `--batch-id`-matched run.
7. **After any incident:** update this runbook and
   `FINAL_PROJECT_SUMMARY.md`'s technical debt section if the incident
   revealed something not already documented — the `.env`-overwrite
   near-incident during this release's own deployment is the model for
   how to do this (documented plainly, not hidden).
