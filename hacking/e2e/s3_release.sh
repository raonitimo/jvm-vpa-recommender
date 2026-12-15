#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# S3 release: after the load is released and the cooldowns elapse, memory scales DOWN by ONE
# small step (scale_down_step, 10%), never below the proportional floor
# (live set / live_set_target_ratio / heap fraction) nor below minAllowed, and the pods are
# replaced with the smaller request (== limit).
#
# The scenario first "primes" the pods (retains ~55% of the heap with background churn), then
# releases everything and keeps light churn running. The live-set source is the GATED heap_min:
# it only yields a sample for 60 s windows in which a GC ran, and after a release the dead
# objects sit in the old generation until G1 starts a concurrent cycle. The churn provides both
# the GC activity (so samples exist) and the allocation that triggers that cycle (so the
# minimum heap used finally drops to the real, small live set).
#
# Env: S3_PRIME (default 1), S3_PRIME_FRACTION (default 0.55), S3_CHURN_MB_PER_SEC (default 40)
# Duration: about 10-20 minutes.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init s3_release 2400

PRIME="${S3_PRIME:-1}"
PRIME_FRACTION="${S3_PRIME_FRACTION:-0.55}"
CHURN="${S3_CHURN_MB_PER_SEC:-40}"

scenario_cleanup() { release_all_loads; }

LAST_CHURN=0
s3_hook() {
  if [ $((SECONDS - LAST_CHURN)) -ge 200 ]; then
    LAST_CHURN="$SECONDS"
    each_ready_pod load_churn "$CHURN" 300 || true
  fi
}
mem_target_lt() { cmp_num "$(vpa_target memory)" lt "$1"; }

settle 90 900
record_preconditions
snapshot start

min="$(vpa_min_memory)"
if [ "$PRIME" = "1" ]; then
  log "priming: retain ${PRIME_FRACTION} of the heap, churn, then release"
  for pod in $(ready_pod_names); do load_retain_fraction "$pod" "$PRIME_FRACTION" >/dev/null || log "prime retain on ${pod} failed"; done
  each_ready_pod load_churn "$CHURN" 300 || true
  sleep 90
fi
INITIAL_PODS="$(ready_pod_names | tr '\n' ' ')"
log "releasing all retained memory"
each_ready_pod load_release || log "release failed on some pod"
T_REL="$(now)"
LAST_CHURN="$SECONDS"
each_ready_pod load_churn "$CHURN" 300 || true

t0="$(vpa_target memory)"
is_num "$t0" || precondition_failed "no memory recommendation yet"
cmp_num "$t0" ge "$(calc0 "$min * 1.12")" || precondition_failed "memory target $(fmt_mem "$t0") is at minAllowed $(fmt_mem "$min"): nothing to scale down (run S2 first)"
down0="$(rec_decisions_total scale_down)"
info "released" "target before: $(fmt_mem "$t0"); pods ${INITIAL_PODS}; scale_down counter ${down0}"

WAIT_HOOK=s3_hook
if wait_until "memory target drops below $(fmt_mem "$t0")" 1200 mem_target_lt "$t0"; then
  t1="$(vpa_target memory)"
  ratio="$(calc "$t1 / $t0")"
  assert_num "scale-down is a small step (>= 85% of the old target)" "$ratio" ge 0.85 "($(fmt_mem "$t0") -> $(fmt_mem "$t1"), ratio ${ratio})"
  assert_num "target is not below minAllowed" "$t1" ge "$min"
  # Proportional floor from the live set the recommender saw.
  decision="$(rec_last_decision "$T_REL")"
  live="$(printf '%s' "$decision" | json_field live_set_bytes)"
  heap="$(printf '%s' "$decision" | json_field heap_max_bytes)"
  req="$(printf '%s' "$decision" | sed -n 's/.*"current_requests": {[^}]*"memory": *\([0-9.e+]*\).*/\1/p')"
  if is_num "$live" && is_num "$heap" && is_num "$req"; then
    floor="$(calc0 "$live / 0.6 / ($heap / $req)")"
    assert_num "target is not below the proportional floor" "$t1" ge "$(calc0 "$floor * 0.95")" "(floor $(fmt_mem "$floor"): live $(fmt_mem "$live"), heap $(fmt_mem "$heap"), request $(fmt_mem "$req"))"
  else
    info "proportional floor" "not checked: decision log lacked live/heap/request (live='${live}' heap='${heap}' req='${req}')"
  fi
  assert_num "scale_down logged" "$(rec_memory_reason_count "$T_REL" scale_down)" ge 1
  assert_num "decisions_total scale_down increased" "$(rec_decisions_total scale_down)" gt "$down0"
else
  fail "memory target drops (scale_down)" "still $(fmt_mem "$(vpa_target memory)") after 1200s; last decision: $(rec_last_decision "$T_REL" | cut -c1-500)"
fi
snapshot target-lowered

# Pods must be replaced with the smaller request. A 10% step stays INSIDE the published
# [lower, upper] bounds, so this relies on the lab updater flags (see hacking/e2e/README.md).
if wait_until "pods recreated with request == limit == VPA target" 900 pods_match_target; then
  pass "all pods run with the smaller memory request == limit" "$(pods_memory_report | tr '\n' ';')"
else
  fail "all pods run with the smaller memory request == limit" "$(pods_memory_report | tr '\n' ';') -- if the pods were never evicted, the updater lab flags are missing (make -C hacking lab-tune) or ignored: see hacking/e2e/README.md 'scale-down eviction'"
fi
WAIT_HOOK=""
replaced=0
for pod in $(ready_pod_names); do
  if ! printf '%s' " $INITIAL_PODS" | grep -q " ${pod} "; then replaced=$((replaced + 1)); fi
done
assert_num "at least one pod was replaced" "$replaced" ge 1 "initial: ${INITIAL_PODS}"
assert_eq "no CPU limit on the pods" "none" "$(pod_limit cpu)"
