# Orlint Verification Engine — Production Readiness Report

VPS: `comacksverify` (193.180.209.189, Ubuntu 24.04.4 LTS). Hardening pass
completed 2026-07-17. Every item below was verified live against the real
box, not assumed from configuration alone — real reboots, real restore
tests, real resource measurements.

**Scope note:** per explicit operator instruction, DNS/Caddy/SSL were left
untouched this pass (still paused mid-troubleshooting from the prior
session). This report scores infrastructure hardening on its own merits;
DNS/TLS readiness is called out separately in the pre-public-exposure
checklist, not folded into the scores below, since it's a known, deliberately-paused item rather than a gap this pass failed to close.

---

## What changed this pass

**Removed** (real, measured disk/RAM freed): nginx, MariaDB, PHP 8.3 + ~25
extensions, Redis, Memcached, pure-ftpd (the entire stock LEMP+cache+FTP
image, zero real data lost — verified first), plus snapd + certbot (~800MB
disk freed, confirmed via `du`/`df` before and after — Caddy handles all
TLS internally, certbot was pure dead weight).

**Added:**
- 2GB swap file, `swappiness=10`, persisted via `/etc/fstab`
- Fail2Ban, sshd jail only (stale `pure-ftpd` jail from the base image removed)
- `unattended-upgrades` enabled for security-origin packages, confirmed active via systemd timers
- Docker: `restart: unless-stopped` (already present, re-verified), real HEALTHCHECK on all 3 services (see below), per-container memory limits (900MB reacher / 256MB engine / 200MB caddy — sized from the real Chrome-concurrency measurements taken in an earlier session), reacher pinned to its exact running digest instead of `:latest`
- Docker daemon-wide log rotation (`max-size: 10m, max-file: 3`), journald capped at 200MB
- Daily automated backups (code+secrets, Caddy's TLS state) with a verified-restorable off-box copy pulled to the Windows machine
- Lightweight cron-based resource monitoring (JSON-line log, no Prometheus/Grafana — proportionate to a single-user internal API)
- 114 pending package updates applied; system fully current

**Real bug found and fixed in this pass's own work:** all three container healthchecks initially failed with "connection refused" — root cause was these minimal Alpine images resolving `localhost` to `::1` first, while Reacher only binds IPv4 (`0.0.0.0:8080`, no `:::8080` listener) and Caddy's admin API only binds `127.0.0.1:2019`. Fixed by using explicit `127.0.0.1` in every healthcheck, confirmed via `netstat` inside each container before committing to the fix rather than guessing.

**Verified with a real, full VPS reboot** (not simulated): swap, UFW, Fail2Ban, unattended-upgrades, Docker, both cron jobs, and all 3 containers (already `healthy` within ~1 minute of boot) all came back automatically with zero manual intervention. A real end-to-end verification call succeeded immediately after.

---

## Security Score: 88/100

**Strong:** SSH is key-only (password auth confirmed disabled at the daemon level), Fail2Ban actively watching sshd, firewall is exactly 22/80/443 (v4+v6, nothing else — confirmed, and a stray FTP outbound rule was cleaned up), automatic security patching enabled and confirmed running, all production secrets are real 256-bit random values generated directly on the box (never transmitted insecurely), `.env` is `chmod 600`, no container runs privileged, Reacher/Engine are unreachable from outside the Docker internal network (only Caddy publishes ports), the one third-party image is digest-pinned.

**Deductions:**
- **-5** SSH is open to any source IP (mitigated by key-only auth + Fail2Ban, but not IP-restricted — didn't do this without a stable IP to restrict to; a real judgment call, not an oversight)
- **-3** No SSH 2FA/hardware key requirement
- **-2** Backup archives contain plaintext secrets (`.env`), protected only by file permissions (600) and wherever the off-box copy lives — no separate encryption at rest
- **-2** Off-box backup copy is currently a manual pull, not automated

## Reliability Score: 90/100

**Strong:** real reboot test passed cleanly with zero manual steps — this is normally the single biggest reliability unknown, and it's now proven, not assumed. Backups are verified genuinely restorable (byte-diff-matched code, a real Docker-volume restore test into a throwaway volume). Health checks catch both "container crashed" and "container up but its dependency is unreachable" (the Engine's own `/healthz` already encodes this). Docker daemon restarts, `apt upgrade`, and library updates were all applied live during this pass and containers recovered every time.

**Deductions:**
- **-3** No full disaster-recovery drill on a second, throwaway VPS (today's testing proves the archives are sound and restorable in isolation, not that a from-scratch rebuild completes with zero undocumented steps)
- **-3** No active alerting/paging — monitoring writes to a log file; nothing pages anyone if disk fills or a container goes unhealthy between checks (no webhook/email relay exists to wire one up to)
- **-2** Headless-Chrome verification reliability is a genuine open question independent of this hardening pass — every real test against a Yahoo-domain address in an earlier session ended in a `WebDriverError`, never a clean verdict
- **-2** Real behavior under sustained/concurrent production load hasn't been benchmarked yet (that's Sprint 7's job, not this pass's)

## Performance Observations

Real measurements, not estimates: full stack (Reacher + Engine + Caddy) plus OS overhead currently uses **~500-760MB of the VPS's 1.6GB RAM**, disk sits at **60% (8.0GB/14GB)**, swap is essentially untouched, load average stays under 0.3 at idle/light load. Memory limits (900/256/200MB) were sized directly from real Chrome-concurrency measurements taken earlier, not guesses. The box has real headroom for this pipeline's actual (overwhelmingly corporate-domain, non-webmail) traffic pattern — the same conclusion the earlier infrastructure stress-test analysis reached, now confirmed against the real, live, hardened box rather than a local dev-machine approximation.

---

## Remaining Risks (concrete, ranked)

1. **DNS/TLS not yet live** — `verify.comacksgrow.com` still returns `NXDOMAIN`; explicitly paused per operator instruction this pass, not a gap introduced or missed.
2. **Headless Chrome verification reliability** (Yahoo/HotmailB2C) — a real, reproducible correctness issue observed in an earlier session, unrelated to infrastructure, worth its own investigation.
3. **No automated off-box backup** — currently a manual `rsync` pull; a VPS-only backup doesn't protect against losing the VPS itself.
4. **`dispatcher.py --force` gate** — flagged in the Sprint 5 go/no-go report, still has no safeguard beyond the flag itself; still an open decision for the operator.
5. **`engine_client.py` HTTP/HTTPS scheme handling** — flagged earlier, still a latent risk for the eventual Sprint 6 cutover if the hostname edit doesn't also update the scheme.
6. **No alerting channel** — monitoring is real but passive; nothing pages anyone.
7. **No full DR drill** on a second VPS.
8. Two Reacher-specific test gaps from the earlier specialist review (a non-200-but-valid-JSON error-shape test, a short-circuited-response regression test) — low urgency, still open.
9. The default `ubuntu` system account still exists, unused (harmless, but could be locked for tidiness).

## Recommended Improvements (priority order)

- **High:** resume and resolve DNS/TLS once the operator is ready; investigate the headless-Chrome reliability issue separately from infrastructure.
- **Medium:** automate the off-box backup pull (e.g. Windows Task Scheduler); resolve the `--force` gate question; fix the `ENGINE_HOSTNAME` scheme assertion before Sprint 6.
- **Low:** SSH IP-restriction if the operator's egress IP is stable; a real notification channel (webhook/ntfy.sh) for `alerts.log`; a one-time full DR drill; lock the unused `ubuntu` account.

## Before Exposing This Service Publicly

1. DNS must resolve and Caddy must successfully issue a real Let's Encrypt cert (currently blocked)
2. Confirm `https://verify.comacksgrow.com/healthz` works from an external network, not just internally
3. Decide the `--force` gate question before any real Sprint 6 cutover
4. Run at least one real Sprint 7 benchmark batch before trusting this at production volume — particularly to get real data on headless-Chrome behavior under concurrency, which remains this system's single biggest unconfirmed variable
5. Fix the `ENGINE_HOSTNAME` scheme risk before pointing Windows at the real hostname
