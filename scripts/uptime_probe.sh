#!/usr/bin/env bash
# Probe sentpul from outside the cluster. Prints one line per check and exits
# non-zero if any check fails. Run by .github/workflows/uptime.yml on a
# GitHub-hosted runner, so it keeps working when every home node is down.
set -uo pipefail

MAX_HEARTBEAT_AGE="${MAX_HEARTBEAT_AGE:-600}"   # seconds
fail=0

check_http() {  # name url
  local code
  code=$(curl -s -o /dev/null -m 15 -w '%{http_code}' "$2" || echo 000)
  if [[ "$code" == 200 ]]; then echo "ok   $1 ($code)"; else echo "FAIL $1 (HTTP $code) $2"; fail=1; fi
}

check_airflow() {
  local body now age status comp
  body=$(curl -s -m 15 https://airflow.sentpul.click/api/v2/monitor/health) || body=""
  if ! jq -e . >/dev/null 2>&1 <<<"$body"; then
    echo "FAIL airflow health (no JSON reply)"; fail=1; return
  fi
  now=$(date -u +%s)
  for comp in scheduler triggerer dag_processor; do
    status=$(jq -r ".${comp}.status // \"missing\"" <<<"$body")
    hb=$(jq -r ".${comp}.latest_${comp}_heartbeat // empty" <<<"$body")
    age=$(( now - $(date -u -d "${hb:-1970-01-01}" +%s) ))
    if [[ "$status" == healthy && "$age" -le "$MAX_HEARTBEAT_AGE" ]]; then
      echo "ok   airflow $comp (heartbeat ${age}s ago)"
    else
      echo "FAIL airflow $comp (status $status, heartbeat ${age}s ago)"; fail=1
    fi
  done
}

check_http wepower https://wepower.sentpul.click/health
check_http auth    https://auth.sentpul.click
# Not public since INC-006 (2026-12-24). Restore with their tunnel routes:
# check_http argocd  https://argocd.sentpul.click/healthz
# check_airflow
exit "$fail"
