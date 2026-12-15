#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# S6 Prometheus down: scale Prometheus to 0 for 3 minutes. Fail-safe behaviour expected:
#   - the VPA recommendation does not change
#   - jvm_vpa_recommender_errors_total{type="prometheus"} increases
#   - an ERROR/WARNING log line appears
#   - jvm_vpa_recommender_last_success_timestamp_seconds stops advancing
# Then Prometheus is scaled back to its recorded replicas (always, also from the exit trap)
# and the recommender must recover. NOTE: Prometheus uses an emptyDir, so its history is lost
# by the restart; the recommender sees empty results (no_data) until new samples exist.
#
# Env: S6_OUTAGE_SECONDS (default 180)
# Duration: about 8-10 minutes.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init s6_prometheus_down 1500

OUTAGE="${S6_OUTAGE_SECONDS:-180}"
REPLICAS_FILE="${E2E_TMP}/prom.replicas"

restore_prometheus() {
  local want current
  want="$(cat "$REPLICAS_FILE" 2>/dev/null || true)"
  [ -n "$want" ] || return 0
  current="$(kg -n "$PROM_NS" get deploy "$PROM_DEPLOY" -o jsonpath='{.spec.replicas}' 2>/dev/null || true)"
  if [ "$current" != "$want" ]; then
    log "restoring Prometheus to ${want} replica(s)"
    kc -n "$PROM_NS" scale "deploy/${PROM_DEPLOY}" --replicas="$want" --request-timeout=30s >/dev/null || log "scale failed"
  fi
  kc -n "$PROM_NS" rollout status "deploy/${PROM_DEPLOY}" --timeout=180s >/dev/null 2>&1 || log "Prometheus rollout not finished"
}
scenario_cleanup() { restore_prometheus; }

prom_pod_count() { kg -n "$PROM_NS" get pods -l app.kubernetes.io/name=prometheus --no-headers 2>/dev/null | grep -c . || true; }
no_prom_pods() { [ "$(prom_pod_count)" = "0" ]; }
prom_answers() { [ -n "$(prom_query 'vector(1)' 2>/dev/null)" ]; }

S6_SAMPLES="${E2E_TMP}/s6.samples"
s6_sample() { printf '%s %s\n' "$(vpa_get target_mem_raw)" "$(vpa_get target_cpu_raw)" >>"$S6_SAMPLES"; }

settle 60 900
record_preconditions
snapshot start

replicas="$(kg -n "$PROM_NS" get deploy "$PROM_DEPLOY" -o jsonpath='{.spec.replicas}')"
[ -n "$replicas" ] && [ "$replicas" != "0" ] || precondition_failed "Prometheus has ${replicas:-no} replicas; expected at least 1"
echo "$replicas" >"$REPLICAS_FILE"

last0="$(rec_last_success)"
is_num "$last0" || precondition_failed "recommender metrics unreachable"
age0=$(($(now) - $(calc0 "$last0")))
assert_num "recommender is healthy before the outage (last success age, s)" "$age0" le 90
before="$(vpa_get target_mem_raw) $(vpa_get target_cpu_raw)"
err0="$(rec_errors_total prometheus)"
T0="$(now)"
info "start" "Prometheus replicas ${replicas}, VPA target (mem cpu) ${before}, errors_total{prometheus}=${err0}, last success ${last0}"

log "scaling Prometheus to 0 for ${OUTAGE}s"
kc -n "$PROM_NS" scale "deploy/${PROM_DEPLOY}" --replicas=0 --request-timeout=30s >/dev/null
wait_until "Prometheus pods are gone" 120 no_prom_pods || fail "Prometheus stopped" "pods still present after 120s"

WAIT_HOOK=s6_sample
observe_for 45 "let in-flight loop iterations finish"
last1="$(rec_last_success)"
err1="$(rec_errors_total prometheus)"
observe_for "$((OUTAGE - 45))" "outage"
WAIT_HOOK=""
last2="$(rec_last_success)"
err2="$(rec_errors_total prometheus)"
after="$(vpa_get target_mem_raw) $(vpa_get target_cpu_raw)"
snapshot outage

assert_num "last_success_timestamp was readable during the outage" "${last1:-0}" gt 0
assert_eq "VPA recommendation unchanged during the outage (end)" "$before" "$after"
assert_eq "VPA recommendation never changed (all samples)" "1" "$(sort -u "$S6_SAMPLES" | grep -c . || true)"
assert_num "errors_total{type=prometheus} increased" "$err2" gt "$err0" "(${err0} -> ${err1} -> ${err2})"
assert_num "errors kept growing during the outage" "$err2" gt "$err1"
assert_num "an ERROR/WARNING log mentions the failure" "$(rec_log_count "$T0" --level ERROR,WARNING --contains prometheus)" ge 1
assert_eq "last_success_timestamp stopped advancing" "$last1" "$last2"

# --- recovery ---------------------------------------------------------------------------
restore_prometheus
if wait_until "Prometheus answers queries again" 180 prom_answers; then
  pass "Prometheus is back" "replicas restored to ${replicas}"
else
  fail "Prometheus is back" "no answer within 180s of the restore"
fi
last_success_advanced() { cmp_num "$(rec_last_success)" gt "$last2"; }
wait_until "recommender succeeds again (last_success advances)" 300 last_success_advanced || true
last3="$(rec_last_success)"
assert_num "last_success_timestamp advances after recovery" "$last3" gt "$last2"
err3="$(rec_errors_total prometheus)"
observe_for 60 "errors must stop growing"
assert_eq "errors_total{type=prometheus} stopped growing after recovery" "$err3" "$(rec_errors_total prometheus)"
# Memory only: with Prometheus' history gone the CPU target is legitimately recomputed from fresh samples.
assert_eq "VPA memory recommendation still unchanged after recovery" "${before%% *}" "$(vpa_get target_mem_raw)"
