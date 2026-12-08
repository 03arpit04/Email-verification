#!/bin/bash
# Long-run stability soak test -- steady trickle of REAL verification calls
# against a small, safe, already-tested domain set (reused from earlier
# session, no new prospect data), sampling resource usage over time to
# check for leaks (RAM growth, fd leaks, zombie/Chrome process
# accumulation). Yahoo included sparingly (every 5th cycle) since it's the
# only way to get real signal on Chrome-process-leak behavior, given its
# known cost (~15s/call) and known unreliability (WebDriverError) found
# earlier this session -- not hammered every cycle.
set -u
KEY=$(cat ~/.orlint_api_key_reference)
DOMAINS_SAFE=("gmail.com" "microsoft.com" "gray.com" "ampacet.com" "mailinator.com" "thisdomaindoesnotexist-orlint-soak-2026.com")
LOG=~/logs/soak_test.log
SAMPLE=~/logs/soak_samples.log
END_TIME=$(($(date +%s) + 2700))  # 45 minutes
i=0
echo "=== Soak test started $(date -Iseconds), ending ~45min from now ===" >> "$LOG"

while [ "$(date +%s)" -lt "$END_TIME" ]; do
  i=$((i+1))
  if [ $((i % 5)) -eq 0 ]; then
    domain="yahoo.com"
  else
    domain=${DOMAINS_SAFE[$((RANDOM % 6))]}
  fi
  email="soaktest-$i@$domain"

  START=$(date +%s.%N)
  RESULT=$(docker exec deploy-orlint-verification-engine-1 python -c "
import urllib.request, json, sys
try:
    req = urllib.request.Request(
        'http://localhost:8000/api/v1/verify',
        data=json.dumps({'email': '$email'}).encode(),
        headers={'Content-Type': 'application/json', 'X-Orlint-Key': '$KEY'},
        method='POST',
    )
    r = urllib.request.urlopen(req, timeout=30)
    body = json.loads(r.read())
    print(f\"OK {r.status} {body.get('quality')} {body.get('result')}\")
except Exception as e:
    print(f'ERROR {type(e).__name__}: {e}')
" 2>&1)
  ELAPSED=$(echo "$(date +%s.%N) - $START" | bc)
  echo "{\"i\":$i,\"ts\":\"$(date -Iseconds)\",\"email\":\"$email\",\"elapsed_s\":$ELAPSED,\"result\":\"$RESULT\"}" >> "$LOG"

  # Resource sample every call
  REACHER_MEM=$(docker stats --no-stream --format '{{.MemUsage}}' deploy-reacher-1 2>/dev/null)
  ENGINE_MEM=$(docker stats --no-stream --format '{{.MemUsage}}' deploy-orlint-verification-engine-1 2>/dev/null)
  FDS_REACHER=$(docker exec deploy-reacher-1 sh -c 'ls /proc/*/fd 2>/dev/null | wc -l' 2>/dev/null || echo "NA")
  PROCS_REACHER=$(docker exec deploy-reacher-1 sh -c 'ps aux 2>/dev/null | wc -l' 2>/dev/null || echo "NA")
  CHROME_PROCS=$(docker exec deploy-reacher-1 sh -c 'ps aux 2>/dev/null | grep -c chrom' 2>/dev/null || echo "NA")
  DISK_PCT=$(df -h / | awk 'NR==2{print $5}' | tr -d '%')
  echo "{\"i\":$i,\"ts\":\"$(date -Iseconds)\",\"reacher_mem\":\"$REACHER_MEM\",\"engine_mem\":\"$ENGINE_MEM\",\"reacher_fds\":\"$FDS_REACHER\",\"reacher_procs\":\"$PROCS_REACHER\",\"chrome_procs\":\"$CHROME_PROCS\",\"disk_pct\":$DISK_PCT}" >> "$SAMPLE"

  sleep 5
done
echo "=== Soak test ended $(date -Iseconds), $i requests total ===" >> "$LOG"
