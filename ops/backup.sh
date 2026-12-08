#!/bin/bash
# Orlint Verification Engine -- VPS backup.
#
# What gets backed up, and why (nothing else lives on this box that needs it --
# SQLite is the system of record on the WINDOWS side, per ARCHITECTURE.md;
# this VPS is deliberately stateless except for these three things):
#   1. ~/engine/       -- deployed app code + docker-compose.yml + Caddyfile
#                          + .env (real production secrets -- restore is
#                          meaningless without them)
#   2. caddy_data vol   -- the real, issued Let's Encrypt cert/key. Losing
#                          this on a rebuild means re-requesting from Let's
#                          Encrypt, which has real rate limits.
#   3. caddy_config vol -- Caddy's autosaved runtime config state.
#
# Retention: keeps the last 7 daily backups locally (bounded disk use on a
# 14GB box) -- this is the LOCAL copy only. A real off-box copy (this VPS
# being lost/wiped would otherwise take the only copy with it) is pulled
# separately via rsync from the operator's own machine -- see RESTORE.md.
set -euo pipefail
STAMP=$(date +%Y-%m-%d_%H%M%S)
DEST=~/backups/$STAMP
mkdir -p "$DEST"

tar czf "$DEST/engine-code.tar.gz" -C ~ engine
chmod 600 "$DEST/engine-code.tar.gz"   # contains real secrets (.env)

docker run --rm -v deploy_caddy_data:/data:ro -v "$DEST":/backup alpine \
  tar czf /backup/caddy_data.tar.gz -C /data .
docker run --rm -v deploy_caddy_config:/config:ro -v "$DEST":/backup alpine \
  tar czf /backup/caddy_config.tar.gz -C /config .

echo "$(date -Iseconds)" > "$DEST/BACKUP_TIMESTAMP"
echo "Backup complete: $DEST"
ls -la "$DEST"

# Prune anything older than the last 7 backups
cd ~/backups
ls -1d 20* 2>/dev/null | sort | head -n -7 | xargs -r rm -rf
echo "Retained backups:"
ls -1d ~/backups/20* 2>/dev/null
