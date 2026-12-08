# Orlint Verification Engine — Restore Runbook

Written and live-tested 2026-07-17. This VPS is deliberately stateless
except for three things — SQLite is the system of record on the Windows
machine (ARCHITECTURE.md), not here.

## What gets backed up, where

- `~/backup.sh` on the VPS (`comacksverify`, `193.180.209.189`) runs daily
  at 2am via cron, writing to `~/backups/<timestamp>/`:
  - `engine-code.tar.gz` — the deployed `engine/` tree, including
    `deploy/.env` (real production secrets — this archive is `chmod 600`)
  - `caddy_data.tar.gz` — the real Let's Encrypt cert/key + ACME account
    state (losing this means re-requesting a cert, which has real rate
    limits)
  - `caddy_config.tar.gz` — Caddy's autosaved runtime config
- Last 7 daily backups are retained locally on the VPS; older ones are
  pruned automatically.
- **Off-box copy**: pull the whole `~/backups/` directory down to the
  Windows machine via:
  ```
  rsync -avz -e "ssh -i ~/.ssh/orlint_verify_vps" admin@193.180.209.189:~/backups/ \
    email_verification/vps_backups/
  ```
  This has been run and verified once (2026-07-17) — a real off-box copy
  exists at `email_verification/vps_backups/` in this repo. This pull is
  currently a manual step, not itself automated — worth scheduling (e.g.
  Windows Task Scheduler) if the operator wants this fully hands-off,
  since a VPS-only backup doesn't protect against losing the VPS itself.

## Restore procedure

### 1. Application code + config

```bash
mkdir -p ~/engine
tar xzf engine-code.tar.gz -C ~/
cd ~/engine/deploy
docker compose up -d --build
```
Because `engine-code.tar.gz` includes `deploy/.env`, this alone restores
real production secrets — no need to regenerate `ORLINT_API_KEY`/
`REACHER_HEADER_SECRET` unless they're suspected compromised.

### 2. Caddy's TLS state (avoids re-issuing a cert from scratch)

Restore the volumes **before** `docker compose up`, or recreate the caddy
service afterward so it picks up the restored volume:
```bash
docker volume create deploy_caddy_data
docker volume create deploy_caddy_config
docker run --rm -v deploy_caddy_data:/data -v $(pwd):/backup alpine \
  tar xzf /backup/caddy_data.tar.gz -C /data
docker run --rm -v deploy_caddy_config:/config -v $(pwd):/backup alpine \
  tar xzf /backup/caddy_config.tar.gz -C /config
docker compose up -d
```

### 3. SQLite / database files

**Not applicable on this VPS.** `runs/verification.db` is the system of
record on the Windows machine (`windows/db.py`), never written here — the
Engine is stateless by design. Restoring the Windows-side SQLite file is a
Windows-machine backup concern, unrelated to this VPS.

## Restore verification already performed (2026-07-17, non-disruptively — the live stack was never touched)

- Extracted `engine-code.tar.gz` and diffed against the real deployed
  source: identical except for `tests/`/`__pycache__`/`.pytest_cache`,
  which are deliberately excluded from every sync.
- Restored `caddy_data.tar.gz` into a **throwaway** test Docker volume
  (`caddy_data_restore_test`, deleted immediately after) and confirmed the
  real ACME account keys, instance UUID, and lock files extract correctly.
- Confirmed `gzip -t` integrity on all three archives.
- The live, running stack (`deploy-reacher-1`, `deploy-orlint-verification-engine-1`,
  `deploy-caddy-1`) stayed healthy and untouched throughout this entire
  verification — this was a read-only proof, not a live cutover drill.

## What a full disaster-recovery drill would still need (not yet performed)

A genuine end-to-end test — provisioning a *second*, throwaway VPS,
restoring onto it fully, and confirming it serves real traffic — has not
been done, since that requires spinning up (and paying for) a second
server. The verification above proves the archives are structurally sound
and restorable; it does not prove a from-scratch VPS rebuild completes
without any undocumented manual step. Worth doing once, deliberately, the
next time a VPS migration or major OS upgrade is planned anyway.
