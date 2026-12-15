#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# S2 retain: push the live set of EVERY pod above 80% of its heap.
# Expected: the VPA memory target rises (scale_up_live_set and/or scale_up_gc), the updater
# recreates the pods one at a time, the NEW pods have a bigger memory request == limit and a
# bigger heap, and when the same amount of data is retained again the live ratio is < 80%.
# (A new JVM starts empty, so the retained data is re-applied to the new pods.)
#
# Env: S2_RETAIN_FRACTION (default 0.85)  share of each pod's heap to retain (1 KiB objects)
#      S2_CHURN_MB_PER_SEC (default 20)   light background garbage: the recommender's heap_min live-set
#      source is GATED on at least one GC per 60 s window, and a pure retain allocates nothing
# Duration: about 15-25 minutes.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init s2_retain 2700

FRACTION="${S2_RETAIN_FRACTION:-0.85}"
CHURN="${S2_CHURN_MB_PER_SEC:-20}"
GRANULARITY=16777216

scenario_cleanup() { release_all_loads; }

mem_target_gt() { cmp_num "$(vpa_target memory)" gt "$1"; }

# Keeps churn alive on the pods that still hold the first load, and records how many replicas
# were unavailable at once (the PDB allows one).
LAST_CHURN=0
s2_hook() {
  local pod unavailable ready
  ready="$(ready_count)"
  unavailable=$(($(expected_replicas) - ${ready:-0}))
  echo "$unavailable" >>"${E2E_TMP}/s2.unavailable"
  if [ $(($(now) - LAST_CHURN)) -ge 240 ] && [ -n "${OLD_PODS:-}" ]; then
    LAST_CHURN="$(now)"
    for pod in $OLD_PODS; do
      if pod_names | grep -qx "$pod"; then load_churn "$pod" "$CHURN" 300 || true; fi
    done
  fi
}

all_live_ratio_gt() { # threshold, over the given pods
  local thr="$1" pod r
  shift
  for pod in "$@"; do
    r="$(live_ratio_of "$pod")"
    cmp_num "$r" gt "$thr" || return 1
  done
}
all_live_ratio_lt() {
  local thr="$1" pod r
  shift
  for pod in "$@"; do
    r="$(live_ratio_of "$pod")"
    cmp_num "$r" lt "$thr" || return 1
    cmp_num "$r" gt 0 || return 1
  done
}
all_heaps_known() {
  local pod
  for pod in "$@"; do is_num "$(heap_max_of "$pod")" || return 1; done
}

settle 90 900
record_preconditions
snapshot start

t0="$(vpa_target memory)"
max="$(vpa_max_memory)"
is_num "$t0" || precondition_failed "no memory recommendation yet"
cmp_num "$t0" lt "$(calc0 "$max * 0.8")" || precondition_failed "memory target $(fmt_mem "$t0") is already close to maxAllowed $(fmt_mem "$max"); run hacking/e2e/reset.sh first"

T0="$(now)"
OLD_PODS="$(ready_pod_names | tr '\n' ' ')"
req0="$(pod_request_min memory)"
heap0=""
for pod in $OLD_PODS; do
  h="$(heap_max_of "$pod")"
  if [ -z "$heap0" ] || cmp_num "$h" lt "$heap0"; then heap0="$h"; fi
done
is_num "$heap0" || precondition_failed "no jvm heap max metric for the current pods"
info "start" "target $(fmt_mem "$t0"), request $(fmt_mem "$req0"), smallest heap max $(fmt_mem "$heap0"), pods ${OLD_PODS}"
n0="$(($(rec_decisions_total scale_up_gc) + $(rec_decisions_total scale_up_live_set)))"

# --- phase 1: retain on every pod -------------------------------------------------------
retain_mb=0
for pod in $OLD_PODS; do
  mb="$(load_retain_fraction "$pod" "$FRACTION")" || precondition_failed "could not retain on ${pod}"
  log "retained ${mb} MiB on ${pod}"
  retain_mb="$mb"
done
each_ready_pod load_churn "$CHURN" 600 || true
LAST_CHURN="$(now)"

WAIT_HOOK=s2_hook
# shellcheck disable=SC2086
if wait_until "live set above 80% of the heap on every old pod" 300 all_live_ratio_gt 0.80 $OLD_PODS; then
  pass "live set of EACH old pod is above 80% of its heap" "$(for p in $OLD_PODS; do printf '%s=%s ' "$p" "$(live_ratio_of "$p")"; done)"
else
  fail "live set of EACH old pod is above 80% of its heap" "$(for p in $OLD_PODS; do printf '%s=%s ' "$p" "$(live_ratio_of "$p")"; done) (retained ${retain_mb} MiB each)"
fi
snapshot loaded

if wait_until "VPA memory target rises above $(fmt_mem "$t0")" 720 mem_target_gt "$t0"; then
  t1="$(vpa_target memory)"
  assert_num "memory target rose by at least one step" "$t1" ge "$(calc0 "$t0 * 1.2")" "(from $(fmt_mem "$t0") to $(fmt_mem "$t1"))"
  assert_num "single step is capped at max_up_step_factor (1.5x)" "$t1" le "$(calc0 "$t0 * 1.5 + $GRANULARITY")"
  up="$(rec_memory_reason_count "$T0" scale_up_live_set)"
  gc="$(rec_memory_reason_count "$T0" scale_up_gc)"
  assert_num "scale_up_live_set and/or scale_up_gc logged" "$((up + gc))" ge 1 "(live_set=${up} gc=${gc})"
  assert_num "decisions_total scale_up_* increased" "$(($(rec_decisions_total scale_up_gc) + $(rec_decisions_total scale_up_live_set)))" gt "$n0"
else
  fail "VPA memory target rises" "still $(fmt_mem "$(vpa_target memory)") after 720s; last decision: $(rec_last_decision "$T0" | cut -c1-400)"
fi
snapshot target-raised

# --- phase 2: the updater recreates the pods one at a time -------------------------------
if wait_until "pods recreated with request == limit == target" 900 pods_match_target; then
  pass "all pods run with memory request == limit == VPA target" "$(pods_memory_report | tr '\n' ';')"
else
  fail "all pods run with memory request == limit == VPA target" "$(pods_memory_report | tr '\n' ';')"
fi
WAIT_HOOK=""
max_unavail="$(sort -n "${E2E_TMP}/s2.unavailable" 2>/dev/null | tail -n 1)"
assert_num "never more than one replica unavailable at once" "${max_unavail:-0}" le 1 "(sampled every ${POLL}s)"

NEW_PODS="$(ready_pod_names | tr '\n' ' ')"
replaced=0
for pod in $NEW_PODS; do
  if ! printf '%s' " $OLD_PODS" | grep -q " ${pod} "; then replaced=$((replaced + 1)); fi
done
assert_num "pods were replaced (new names)" "$replaced" ge 1 "old: ${OLD_PODS}| new: ${NEW_PODS}"
assert_num "new pods' memory request is bigger than before" "$(pod_request_min memory)" gt "$req0"
mismatch=0
for pod in $NEW_PODS; do
  if [ "$(pod_limit memory "$pod")" != "$(pod_request memory "$pod")" ]; then mismatch=$((mismatch + 1)); fi
done
assert_eq "memory limit == request on every new pod" "0" "$mismatch"
assert_eq "no CPU limit was invented" "none" "$(pod_limit cpu)"

# shellcheck disable=SC2086
if wait_until "heap max metric exists for the new pods" 300 all_heaps_known $NEW_PODS; then
  newheap=""
  for pod in $NEW_PODS; do
    h="$(heap_max_of "$pod")"
    if [ -z "$newheap" ] || cmp_num "$h" lt "$newheap"; then newheap="$h"; fi
  done
  assert_num "jvm heap max of the new pods is larger" "$newheap" gt "$(calc0 "$heap0 * 1.15")" "(old $(fmt_mem "$heap0"), new $(fmt_mem "$newheap"))"
else
  fail "jvm heap max of the new pods is larger" "metric missing for the new pods"
fi

# --- phase 3: same data, bigger heap -> ratio below 80% -----------------------------------
t_final="$(vpa_target memory)"
for pod in $NEW_PODS; do
  load_retain_mb "$pod" "$retain_mb" || log "retain on ${pod} failed"
done
OLD_PODS="$NEW_PODS"
LAST_CHURN=0
WAIT_HOOK=s2_hook
# shellcheck disable=SC2086
if wait_until "live ratio below 80% on every new pod (same ${retain_mb} MiB retained)" 480 all_live_ratio_lt 0.80 $NEW_PODS; then
  pass "live ratio dropped below 80% after the scale-up" "$(for p in $NEW_PODS; do printf '%s=%s ' "$p" "$(live_ratio_of "$p")"; done)"
else
  fail "live ratio dropped below 80% after the scale-up" "$(for p in $NEW_PODS; do printf '%s=%s ' "$p" "$(live_ratio_of "$p")"; done)"
fi
observe_for 150 "no further scaling while the ratio is healthy"
WAIT_HOOK=""
assert_eq "memory target stayed stable after the scale-up" "$t_final" "$(vpa_target memory)"
assert_eq "pods were not replaced again" "$NEW_PODS" "$(ready_pod_names | tr '\n' ' ')"
