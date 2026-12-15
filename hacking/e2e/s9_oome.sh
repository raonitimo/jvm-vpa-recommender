#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# S9 oome (destructive): a genuine heap OutOfMemoryError. With -XX:+ExitOnOutOfMemoryError the
# JVM exits and the container terminates with reason `Error` and exit code 3 (NOT OOMKilled).
# The recommender must log reason `oome_bump` and raise the memory target by oom_bump_factor.
#
# How the heap OOME is provoked and why the kernel does not win the race (768 MiB limit, heap
# 60% = ~460 MiB, non-heap ~150 MiB, direct memory 256 MiB cap but NEVER touched here):
#   - retain ~85% of the heap (~392 MiB), then keep retaining 24 MiB per call (several calls);
#     there is no churn, so almost no young garbage is resident;
#   - the heap can never exceed ~460 MiB, so at the moment of the OOME the resident set is about
#     460 (heap) + 150 (non-heap) = ~610 MiB < 768 MiB. The JVM throws the OOME and exits
#     before the cgroup limit is reached. Off-heap memory (the thing that makes S5 an OOMKill)
#     stays at 0.
# The script recomputes this from the live pod and aborts if heap + 150 MiB >= the limit.
# Caveat: HeapDumpOnOutOfMemoryError writes a ~460 MiB dump into the emptyDir /dumps; its page
# cache is charged to the container but is reclaimable, so it normally does not OOMKill.
#
# Env: S9_START_FRACTION (default 0.85), S9_STEP_MB (default 24), S9_RESET (default 1)
# Duration: about 10-18 minutes.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init s9_oome 2700
POLL=5

START_FRACTION="${S9_START_FRACTION:-0.85}"
STEP_MB="${S9_STEP_MB:-24}"
RESET="${S9_RESET:-1}"

scenario_cleanup() { release_all_loads; }

restarted_since() { # pod baseline
  local r
  r="$(pod_restarts "$1")"
  [ -n "$r" ] && cmp_num "$r" gt "$2"
}
oome_logged() { [ "$(rec_memory_reason_count "$T0" oome_bump)" -ge 1 ]; }

settle 60 900
if [ "$RESET" = "1" ]; then
  reset_baseline
  wait_until "pods back on the baseline request" 900 pods_match_target || precondition_failed "could not reset to the baseline"
  settle 60 600
fi
record_preconditions
snapshot start

T0="$(now)"
t0="$(vpa_target memory)"
max="$(vpa_max_memory)"
victim="$(ready_pod_names | head -n 1)"
[ -n "$victim" ] || precondition_failed "no Ready pod"
r0="$(pod_restarts "$victim")"
req0="$(pod_request memory "$victim")"
heap="$(heap_max_of "$victim")"
is_num "$heap" || precondition_failed "no heap max metric for ${victim}"
resident="$(calc0 "$heap + 157286400")"
info "memory arithmetic" "limit $(fmt_mem "$req0"); heap max $(fmt_mem "$heap") + ~150MiB non-heap = $(fmt_mem "$resident") at the OOME (must be < limit)"
cmp_num "$resident" lt "$req0" || precondition_failed "heap + non-heap ($(fmt_mem "$resident")) >= limit: the container would be OOMKilled before a heap OOME; use a smaller MaxRAMPercentage"
oome0="$(rec_decisions_total oome_bump)"
oom0="$(rec_decisions_total oom_bump)"
info "start" "victim ${victim}, restarts ${r0}, target $(fmt_mem "$t0"), oome_bump counter ${oome0}"

mb="$(load_retain_fraction "$victim" "$START_FRACTION")" || precondition_failed "retain failed on ${victim}"
log "retained ${mb} MiB (${START_FRACTION} of the heap) on ${victim}"
killed=0
for step in $(seq 1 12); do
  log "retain step ${step}/12: +${STEP_MB} MiB beyond the previous total"
  pod_call "$victim" POST "/load/retain?mb=${STEP_MB}&objectKb=1" >/dev/null || log "retain call failed (container may have exited)"
  sleep 4
  if restarted_since "$victim" "$r0"; then killed=1; break; fi
done
if [ "$killed" = "0" ]; then
  fail "the JVM hit a heap OutOfMemoryError" "no restart of ${victim} after retaining well beyond the heap cap"
  exit 1
fi

assert_eq "last termination: reason Error, exit code 3 (heap OOME, not OOMKilled)" "Error 3" "$(pod_last_termination "$victim")"
snapshot terminated

if wait_until "recommender logs oome_bump" 300 oome_logged; then
  pass "recommender logged reason oome_bump" "$(rec_memory_reason_count "$T0" oome_bump) decision line(s)"
else
  fail "recommender logged reason oome_bump" "not seen in 300s; last decision: $(rec_last_decision "$T0" | cut -c1-500)"
fi
assert_num "decisions_total oome_bump increased" "$(rec_decisions_total oome_bump)" gt "$oome0"
assert_eq "no oom_bump (OOMKill) decision for this heap OOME" "$oom0" "$(rec_decisions_total oom_bump)"

t1="$(vpa_target memory)"
assert_num "memory target rose" "$t1" gt "$t0" "(from $(fmt_mem "$t0") to $(fmt_mem "$t1"))"
assert_num "first bump is about oom_bump_factor x baseline" "$t1" ge "$(calc0 "$t0 * 1.45")"
assert_num "bump stays within maxAllowed" "$t1" le "$max"

if wait_until "pods recreated with the bumped request == limit == target" 900 pods_match_target; then
  pass "pods run with request == limit == VPA target after the bump" "$(pods_memory_report | tr '\n' ';')"
else
  fail "pods run with request == limit == VPA target after the bump" "$(pods_memory_report | tr '\n' ';')"
fi
assert_num "pods' memory request is bigger than before" "$(pod_request_min memory)" gt "$req0"
