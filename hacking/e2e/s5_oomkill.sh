#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# S5 oomkill (destructive): a heap filled to ~85% plus off-heap (direct) buffers up to the
# MaxDirectMemorySize cap provoke a genuine OOMKill (reason OOMKilled, exit code 137) of one
# pod. The recommender must log `oom_bump` and raise the memory target by oom_bump_factor (1.5),
# within maxAllowed.
#
# Arithmetic at the lab sizing (limit 768 MiB, heap 60% = ~460 MiB, direct cap 256 MiB, non-heap
# ~150 MiB): heap 85% = ~392 MiB, fully resident because of the churn (+~70 MiB of young
# garbage -> ~460) => RSS ~ 460 + 150 = 610 MiB; + 256 MiB direct = ~866 MiB > 768 MiB.
# The limit is crossed after ~160 MiB of direct memory, and a heap OutOfMemoryError cannot come
# first because the heap never exceeds its 460 MiB cap while only 85% is retained.
# All numbers are recomputed from the live pod (limit, heapMaxBytes); see hacking/e2e/README.md.
#
# It first resets the VPA to the Deployment's own requests so the pod starts at the sizing
# above. S5_RESET=0 skips that.
# Env: S5_HEAP_FRACTION (default 0.85), S5_RESET (default 1)
# Duration: about 12-20 minutes.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init s5_oomkill 2700

HEAP_FRACTION="${S5_HEAP_FRACTION:-0.85}"
RESET="${S5_RESET:-1}"
GRANULARITY=16777216
POLL=5

scenario_cleanup() { release_all_loads; }

restarted_since() { # pod baseline
  local r
  r="$(pod_restarts "$1")"
  [ -n "$r" ] && cmp_num "$r" gt "$2"
}
oom_logged() { [ "$(rec_memory_reason_count "$T0" oom_bump)" -ge 1 ]; }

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
oom0="$(rec_decisions_total oom_bump)"
info "start" "victim ${victim}, request $(fmt_mem "$req0"), restarts ${r0}, target $(fmt_mem "$t0"), oom_bump counter ${oom0}"

# Precondition from live data: heap + assumed non-heap must stay under the limit (no heap OOME
# first) and the direct-memory cap must be enough to cross the limit.
heap="$(heap_max_of "$victim")"
if is_num "$heap" && is_num "$req0"; then
  nonheap=157286400 # ~150 MiB measured in hacking/docs/EXPERIMENTS.md
  headroom="$(calc0 "$req0 - $heap - $nonheap")"
  info "memory arithmetic" "limit $(fmt_mem "$req0") - heap max $(fmt_mem "$heap") - ~150MiB non-heap = $(fmt_mem "$headroom") of headroom; direct cap 256MiB"
  cmp_num "$headroom" lt 268435456 || precondition_failed "headroom $(fmt_mem "$headroom") is not below the 256 MiB direct cap: the limit cannot be crossed with off-heap memory"
  cmp_num "$headroom" gt 0 || precondition_failed "heap + non-heap already exceeds the limit"
fi

# Heap: retained data plus churn so the heap pages are really resident.
mb="$(load_retain_fraction "$victim" "$HEAP_FRACTION")" || precondition_failed "retain failed on ${victim}"
log "retained ${mb} MiB of heap on ${victim}"
pod_call "$victim" POST "/load/churn?mbPerSec=100&seconds=300" >/dev/null || true
sleep 20

killed=0
for step in $(seq 1 16); do
  log "native step ${step}/16: +16 MiB off-heap (cap 256 MiB)"
  if ! pod_call "$victim" POST "/load/native?mb=16" >/dev/null; then
    log "native call failed: the container may already be dead"
  fi
  sleep 4
  if restarted_since "$victim" "$r0"; then killed=1; break; fi
done
if [ "$killed" = "0" ]; then
  log "no kill after 256 MiB off-heap; retaining more heap (0.92)"
  load_retain_fraction "$victim" 0.92 >/dev/null || true
  for _ in $(seq 1 12); do
    sleep 5
    if restarted_since "$victim" "$r0"; then killed=1; break; fi
  done
fi
if [ "$killed" = "0" ]; then
  fail "the container was OOMKilled" "no restart of ${victim}; heap + off-heap never exceeded the limit $(fmt_mem "$req0") (is MaxDirectMemorySize still 256m? non-heap overhead lower than the assumed ~150 MiB?)"
  exit 1
fi

term="$(pod_last_termination "$victim")"
assert_eq "last termination reason is OOMKilled with exit code 137" "OOMKilled 137" "$term"
snapshot killed

WAIT_HOOK=""
if wait_until "recommender logs oom_bump" 240 oom_logged; then
  pass "recommender logged reason oom_bump" "$(rec_memory_reason_count "$T0" oom_bump) decision line(s)"
else
  fail "recommender logged reason oom_bump" "not seen in 240s; last decision: $(rec_last_decision "$T0" | cut -c1-500)"
fi
assert_num "decisions_total oom_bump increased" "$(rec_decisions_total oom_bump)" gt "$oom0"
info "oome_bump decisions" "$(rec_memory_reason_count "$T0" oome_bump) (heap OutOfMemoryError path; should be 0 here)"

# First bump: the lookback (300 s) is longer than the cooldown (120 s), so a later second bump
# for the same kill is possible while the old pod is still counted; judge the first value.
expected="$(calc0 "(int($t0 * 1.5 / $GRANULARITY) + 1) * $GRANULARITY")"
if cmp_num "$expected" gt "$max"; then expected="$max"; fi
t1="$(vpa_target memory)"
assert_num "memory target rose" "$t1" gt "$t0" "(from $(fmt_mem "$t0") to $(fmt_mem "$t1"))"
assert_num "first bump is about oom_bump_factor x baseline" "$t1" ge "$(calc0 "$t0 * 1.45")" "(expected about $(fmt_mem "$expected"))"
assert_num "bump stays within maxAllowed" "$t1" le "$max"

if wait_until "pods recreated with the bumped request == limit == target" 900 pods_match_target; then
  pass "pods run with request == limit == VPA target after the bump" "$(pods_memory_report | tr '\n' ';')"
else
  fail "pods run with request == limit == VPA target after the bump" "$(pods_memory_report | tr '\n' ';')"
fi
assert_num "pods' memory request is bigger than before" "$(pod_request_min memory)" gt "$req0"
