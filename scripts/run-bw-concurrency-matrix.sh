#!/usr/bin/env bash
# Run corp sweep at concurrency 20/30/40/50 for test backend workers 1,2,4.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TEST_ENV="/data/mini_program/environments/test"
TOKEN="$(grep '^SUPERVISOR_TOKEN=' "${ROOT}/supervisor.env" | cut -d= -f2-)"
API="http://127.0.0.1:25000"
TARGETS='["corp-site","corp-auth-status","corp-login","corp-progress","corp-progress-save","corp-submit"]'
LEVELS='[20,30,40,50]'
DURATION=30

set_workers() {
  local n="$1"
  sed -i "s/^BACKEND_WORKERS=.*/BACKEND_WORKERS=${n}/" "${TEST_ENV}/test.env"
  (cd "${TEST_ENV}" && ./test-compose.sh up -d --no-deps --no-build --force-recreate --wait backend)
  sleep 3
  echo "spawn_count=$(docker top mini-test-backend-1 -eo pid,cmd | grep -c 'multiprocessing.spawn' || true)"
  echo "BACKEND_WORKERS set to ${n}"
}

wait_sweep() {
  local expect_bw="$1"
  local i st rc
  for i in $(seq 1 120); do
    st="$(curl -sS -H "X-Supervisor-Token: ${TOKEN}" "${API}/api/loadtest/sweep" || true)"
    printf '%s' "$st" > "/tmp/sweep-live.json"
    python3 - <<'PY'
import json
d=json.load(open("/tmp/sweep-live.json"))
print("active=", d.get("active"), "status=", d.get("status"), "steps=", len(d.get("steps") or []), "bw=", d.get("backendWorkers"), "cur=", d.get("currentConcurrency"))
active=bool(d.get("active"))
status=str(d.get("status") or "")
steps=d.get("steps") or []
raise SystemExit(0 if ((not active) and status in ("completed","aborted","error") and len(steps)>=1) else 1)
PY
    rc=$?
    if [[ $rc -eq 0 ]]; then
      cp /tmp/sweep-live.json "/tmp/sweep-bw${expect_bw}.json"
      return 0
    fi
    sleep 5
  done
  echo "timeout waiting sweep bw=${expect_bw}" >&2
  return 1
}

start_sweep() {
  local bw="$1"
  curl -sS -H "X-Supervisor-Token: ${TOKEN}" -H 'Content-Type: application/json' \
    -d "{\"targetIds\":${TARGETS},\"concurrencyLevels\":${LEVELS},\"durationSec\":${DURATION},\"rpsFactor\":1.25,\"backendWorkers\":${bw},\"label\":\"backend workers=${bw}\"}" \
    "${API}/api/loadtest/sweep/start"
  echo
}

curl -sS -H "X-Supervisor-Token: ${TOKEN}" -X POST "${API}/api/loadtest/sweep/stop" >/dev/null || true
sleep 2

for bw in 1 2 4; do
  echo "======== matrix backend workers=${bw} ========"
  set_workers "$bw"
  start_sweep "$bw" >"/tmp/sweep-start-bw${bw}.json"
  if ! wait_sweep "$bw"; then
    echo "sweep bw=${bw} failed/timeout" >&2
    continue
  fi
  python3 - <<PY
import json
d=json.load(open("/tmp/sweep-bw${bw}.json"))
print("DONE bw=${bw}", "id=", d.get("id"), "status=", d.get("status"),
      "steps=", [(s.get("concurrency"), s.get("successRate"), s.get("p95LatencyMs")) for s in d.get("steps") or []])
PY
  sleep 5
done

echo "======== ALL DONE ========"
ls -lt /data/mini_program/logs/supervisor/loadtest-reports/sweeps/sweep-*.json 2>/dev/null | head -10 || true
