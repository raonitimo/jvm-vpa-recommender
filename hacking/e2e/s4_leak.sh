#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# S4 leak (destructive): a continuous leak makes the memory target climb until maxAllowed
# (2Gi in hacking/lab/demo-app.yaml, read from the VPA) and then stay capped: reason capped_at_max is logged,
# decisions_total{reason="capped_at_max"} increases and nothing above maxAllowed is ever
# recommended or applied.
#
# A recreated pod starts clean, so the leak is re-armed on every Ready pod at each poll.
# Env: S4_LEAK_MB_PER_MIN (default 400), S4_RESET (default auto: reset to the Deployment's
#      requests when the target already is above 75% of maxAllowed; 0 = never, 1 = always)
# Duration: about 25-60 minutes (about 6-10 minutes per growth step).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init s4_leak 4500
POLL=15

RATE="${S4_LEAK_MB_PER_MIN:-400}"
RESET="${S4_RESET:-auto}"

scenario_cleanup() {
  each_ready_pod load_leak_stop || true
  each_ready_pod load_release || true
}

MAX_SEEN=0
LAST_TARGET=""
s4_hook() {
  local t
  each_ready_pod load_leak_rearm "$RATE" || true
  t="$(vpa_target memory)"
  if is_num "$t"; then
    if cmp_num "$t" gt "$MAX_SEEN"; then MAX_SEEN="$t"; fi
    if [ "$t" != "$LAST_TARGET" ]; then
      log "target is now $(fmt_mem "$t") (max seen $(fmt_mem "$MAX_SEEN"))"
      LAST_TARGET="$t"
    fi
  fi
}
target_at_max() { [ "$(vpa_target memory)" = "$(vpa_max_memory)" ]; }
capped_logged() { [ "$(rec_memory_reason_count "$T0" capped_at_max)" -ge 1 ]; }

settle 60 900
max="$(vpa_max_memory)"
is_num "$max" || precondition_failed "VPA has no maxAllowed memory"
t_start="$(vpa_target memory)"
if [ "$RESET" = "1" ] || { [ "$RESET" = "auto" ] && cmp_num "$t_start" gt "$(calc0 "$max * 0.75")"; }; then
  reset_baseline
  wait_until "pods back on the baseline" 900 pods_match_target || precondition_failed "could not reset to the baseline"
  settle 60 600
fi
record_preconditions
snapshot start

T0="$(now)"
t0="$(vpa_target memory)"
cap0="$(rec_decisions_total capped_at_max)"
info "start" "target $(fmt_mem "$t0"), maxAllowed $(fmt_mem "$max"), leak ${RATE} MiB/min per pod"

WAIT_HOOK=s4_hook
s4_hook
if wait_until "memory target reaches maxAllowed $(fmt_mem "$max")" 3300 target_at_max; then
  pass "memory target climbed to maxAllowed" "from $(fmt_mem "$t0") to $(fmt_mem "$(vpa_target memory)")"
else
  fail "memory target climbed to maxAllowed" "stopped at $(fmt_mem "$(vpa_target memory)") (max seen $(fmt_mem "$MAX_SEEN"))"
fi
snapshot at-max

if wait_until "capped_at_max is logged" 900 capped_logged; then
  pass "capped_at_max reason logged" "$(rec_memory_reason_count "$T0" capped_at_max) decision line(s)"
else
  fail "capped_at_max reason logged" "not seen in 900s after reaching the cap"
fi
assert_num "capped_at_max logged at WARNING level" "$(rec_log_count "$T0" --level WARNING --reason memory:capped_at_max)" ge 1
assert_num "decisions_total{reason=capped_at_max} increased" "$(rec_decisions_total capped_at_max)" gt "$cap0" "(was ${cap0})"

observe_for 120 "still leaking at the cap: the target must stay put"
WAIT_HOOK=""
assert_eq "memory target stays at maxAllowed" "$max" "$(vpa_target memory)"
assert_num "no recommendation above maxAllowed was ever observed" "$MAX_SEEN" le "$max" "(max seen $(fmt_mem "$MAX_SEEN"))"
assert_num "no pod runs with a request above maxAllowed" "$(pod_request memory)" le "$max"
uncapped="$(vpa_get uncapped_mem_b)"
info "uncappedTarget" "$(fmt_mem "$uncapped") (what the engine wanted before clamping)"
