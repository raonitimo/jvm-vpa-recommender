#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# S8 premise: on the real app, after ANY memory change, the pods have memory limit == memory
# request (VPA controlledValues RequestsAndLimits, limit/request ratio 1) and NO CPU limit
# is ever invented.
#  A. checks the pods as they are (they carry the results of the earlier scenarios);
#  B. forces one deterministic memory change by writing a recommendation 64 MiB away from the
#     current target into the VPA status (no app load needed), waits for the updater to roll
#     the pods and checks again. The recommender adopts the new target as its baseline.
# Duration: about 5-12 minutes.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init s8_limits_premise 1500

scenario_cleanup() { :; } # nothing to undo: the recommender keeps managing the target

check_pods() { # label
  local label="$1" pod bad_eq=0 bad_cpu=0 n=0 req lim cpu
  for pod in $(pod_names); do
    n=$((n + 1))
    req="$(pod_request memory "$pod")"
    lim="$(pod_limit memory "$pod")"
    cpu="$(pod_limit cpu "$pod")"
    if [ "$req" != "$lim" ]; then bad_eq=$((bad_eq + 1)); log "${pod}: memory request ${req} != limit ${lim}"; fi
    if [ "$cpu" != "none" ]; then bad_cpu=$((bad_cpu + 1)); log "${pod}: unexpected CPU limit ${cpu}m"; fi
  done
  assert_num "${label}: pods inspected" "$n" ge 1
  assert_eq "${label}: memory limit == request on every pod" "0" "$bad_eq"
  assert_eq "${label}: no CPU limit on any pod" "0" "$bad_cpu"
}

settle 60 900
record_preconditions
snapshot start

assert_eq "VPA controls requests AND limits" "RequestsAndLimits" "$(vpa_get controlled_values)"
dep_cpu_limit="$(kg -n "$NS_APP" get deploy "$APP_DEPLOY" -o jsonpath='{.spec.template.spec.containers[?(@.name=="app")].resources.limits.cpu}' 2>/dev/null || true)"
assert_eq "the Deployment template itself has no CPU limit" "" "$dep_cpu_limit"
check_pods "A (current pods)"

# --- B: forced memory change -----------------------------------------------------------
tm="$(vpa_target memory)"
min="$(vpa_min_memory)"
max="$(vpa_max_memory)"
is_num "$tm" || precondition_failed "no memory recommendation yet"
step=67108864
new="$(calc0 "$tm + $step")"
if cmp_num "$new" gt "$max"; then new="$(calc0 "$tm - $step")"; fi
cmp_num "$new" ge "$min" || precondition_failed "cannot move the target by 64 MiB inside [${min}, ${max}]"
cpu_t="$(vpa_get target_cpu_raw)"
[ "$cpu_t" != "-" ] || precondition_failed "no CPU recommendation yet"
lower="$(calc0 "$new * 0.9")"
upper="$(calc0 "$new * 1.25")"
patch="$(printf '{"status":{"recommendation":{"containerRecommendations":[{"containerName":"app","target":{"cpu":"%s","memory":"%s"},"lowerBound":{"cpu":"%s","memory":"%s"},"upperBound":{"cpu":"%s","memory":"%s"},"uncappedTarget":{"cpu":"%s","memory":"%s"}}]}}}' \
  "$cpu_t" "$new" "$cpu_t" "$lower" "$cpu_t" "$upper" "$cpu_t" "$new")"
log "forcing memory target $(fmt_mem "$tm") -> $(fmt_mem "$new")"
kg -n "$NS_APP" patch vpa "$VPA_NAME" --subresource=status --type=merge -p "$patch" >/dev/null
T0="$(now)"

changed() { [ "$(pod_request_min memory)" != "$tm" ] || [ "$(pod_request memory)" != "$tm" ]; }
if wait_until "the updater starts replacing pods" 300 changed; then
  pass "the updater applied the new recommendation" "pod requests: $(pods_memory_report | tr '\n' ';')"
else
  fail "the updater applied the new recommendation" "pods unchanged after 300s: $(pods_memory_report | tr '\n' ';')"
fi
# The recommender may legitimately move the target again (e.g. a scale-down), so compare with the live target.
if wait_until "all pods recreated on the current VPA target" 900 pods_match_target; then
  pass "pods settled on the VPA target" "target $(fmt_mem "$(vpa_target memory)"); $(pods_memory_report | tr '\n' ';')"
else
  fail "pods settled on the VPA target" "$(pods_memory_report | tr '\n' ';')"
fi
check_pods "B (after a memory change)"
assert_true "the pod memory request differs from the one before the forced change" test "$(pod_request memory)" != "$tm"
info "recommender after the forced change" "$(rec_log_compact "$T0" --event container_decision | tail -n 2 | cut -c1-300)"
