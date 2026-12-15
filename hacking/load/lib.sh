#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Shared helpers for the load scenarios. Source it, do not execute it.
#
# Environment:
#   BASE_URL  Base URL of the demo app          (default: http://localhost:18080)
#   PROM_URL  Prometheus base URL, optional     (e.g. http://localhost:9090)
#             When set, show_gc_percent queries the current GC percent.
#   NAMESPACE Namespace label used in PromQL    (default: demo)

BASE_URL="${BASE_URL:-http://localhost:18080}"
PROM_URL="${PROM_URL:-}"
NAMESPACE="${NAMESPACE:-demo}"

# Print the leading comment block of the calling script as usage text.
usage_from_header() {
  local script="$1"
  sed -n '2,/^$/p' "$script" | sed -e '/^# SPDX/d' -e 's/^# \{0,1\}//' -e '/^$/d'
}

# Handle --help/-h as the first argument of a scenario.
handle_help() {
  local script="$1"
  shift
  case "${1:-}" in
    -h | --help)
      usage_from_header "$script"
      exit 0
      ;;
  esac
}

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*"; }

# POST to the app and print the JSON answer. Fails (non-zero) on HTTP >= 400
# and prints the error body, so a rejected parameter is visible.
post() {
  local path="$1" body status
  body="$(mktemp)"
  status="$(curl -sS -o "$body" -w '%{http_code}' -X POST "${BASE_URL}${path}")" || {
    rm -f "$body"
    return 1
  }
  if [ "$status" -ge 400 ]; then
    log "POST ${path} -> HTTP ${status}: $(cat "$body")" >&2
    rm -f "$body"
    return 1
  fi
  cat "$body"
  echo
  rm -f "$body"
}

# Print /load/status (JSON, compact).
show_status() {
  curl -fsS "${BASE_URL}/load/status"
  echo
}

# Extract a numeric/boolean field from the flat /load/status JSON.
status_field() {
  curl -fsS "${BASE_URL}/load/status" | sed -n "s/.*\"$1\":\([^,}]*\).*/\1/p"
}

# Sum of jvm_gc_pause_seconds_sum over all series, read straight from the app.
gc_pause_sum() {
  curl -fsS "${BASE_URL}/actuator/prometheus" |
    awk '/^jvm_gc_pause_seconds_sum/ {s += $NF} END {printf "%.4f", s}'
}

# Query Prometheus for the worst-pod GC percent of the last 2 minutes.
# Summing over series first matters: the metric is split by gc/action/cause.
# Prints "n/a" when PROM_URL is unset or the query returns nothing.
prom_gc_percent() {
  if [ -z "$PROM_URL" ]; then
    echo "n/a"
    return 0
  fi
  local query="100*max(sum by (pod)(rate(jvm_gc_pause_seconds_sum{namespace=\"${NAMESPACE}\"}[2m])))"
  local value
  value="$(curl -fsS -G "${PROM_URL}/api/v1/query" --data-urlencode "query=${query}" 2>/dev/null |
    sed -n 's/.*"value":\[[^,]*,"\([^"]*\)"\].*/\1/p')" || value=""
  echo "${value:-n/a}"
}

# Print the load status and, if PROM_URL is set, the current GC percent.
show_state() {
  log "status: $(curl -fsS "${BASE_URL}/load/status")"
  if [ -n "$PROM_URL" ]; then
    log "GC percent (Prometheus, 2m rate, worst pod): $(prom_gc_percent)"
  fi
}

# Sample the GC percent straight from the app over WINDOW seconds
# (pause seconds per wall second, x100). Works without Prometheus.
measure_gc_percent() {
  local window="${1:-10}" s0 s1 t0 t1
  s0="$(gc_pause_sum)"
  t0="$(date +%s)"
  sleep "$window"
  s1="$(gc_pause_sum)"
  t1="$(date +%s)"
  awk -v a="$s0" -v b="$s1" -v t="$((t1 - t0))" \
    'BEGIN {printf "GC percent over %ds (direct sample): %.2f\n", t, 100 * (b - a) / t}'
}

# Wait until a boolean field of /load/status becomes false (timeout in seconds).
wait_until_false() {
  local field="$1" timeout="${2:-120}" waited=0
  while [ "$(status_field "$field")" = "true" ]; do
    sleep 2
    waited=$((waited + 2))
    if [ "$waited" -ge "$timeout" ]; then
      log "timeout waiting for ${field} to become false" >&2
      return 1
    fi
  done
}

# Fail early if the app is not reachable.
require_app() {
  if ! curl -fsS -o /dev/null "${BASE_URL}/actuator/health"; then
    log "demo app not reachable at ${BASE_URL}" >&2
    exit 1
  fi
}
