#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# S1 idle: with no load, the recommender must not flap.
#   - the memory target never changes during the observation window
#   - the CPU target may settle (at most two distinct values)
#   - no pod is replaced, no scale/OOM reason is logged
# Env: S1_OBSERVE_SECONDS (default 480), S1_QUIET_SECONDS (default 150)
# Duration: about 12-18 minutes.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init s1_idle 2400

OBSERVE="${S1_OBSERVE_SECONDS:-480}"
QUIET="${S1_QUIET_SECONDS:-150}"

s1_sample() {
  local info
  info="$(vpa_info)"
  printf '%s %s\n' \
    "$(printf '%s\n' "$info" | awk -F= '$1=="target_mem_b"{print $2}')" \
    "$(printf '%s\n' "$info" | awk -F= '$1=="target_cpu_m"{print $2}')" >>"${E2E_TMP}/s1.samples"
}

# Settling first: the very first CPU recommendation can legitimately replace the pods once
# (their request moves outside the new bounds). That must happen before the window starts.
settle "$QUIET" 900
record_preconditions
snapshot start

T0="$(now)"
mem0="$(vpa_target memory)"
pods0="$(pod_names | tr '\n' ' ')"
restarts0="$(pods_tsv | awk -F'\t' '{s+=$6} END{print s+0}')"
up0="$(rec_decisions_total scale_up_gc)"
upl0="$(rec_decisions_total scale_up_live_set)"
down0="$(rec_decisions_total scale_down)"
info "window start" "memory target $(fmt_mem "$mem0"), pods: ${pods0}"

WAIT_HOOK=s1_sample
observe_for "$OBSERVE" "idle app, nothing is touched"
WAIT_HOOK=""
s1_sample

mem_values="$(awk '{print $1}' "${E2E_TMP}/s1.samples" | sort -u | tr '\n' ' ')"
mem_distinct="$(awk '{print $1}' "${E2E_TMP}/s1.samples" | sort -u | grep -c . || true)"
cpu_distinct="$(awk '{print $2}' "${E2E_TMP}/s1.samples" | sort -u | grep -c . || true)"
samples="$(grep -c . "${E2E_TMP}/s1.samples" || true)"
assert_num "enough samples were taken" "$samples" ge "$((OBSERVE / (POLL * 2)))" "(one every ${POLL}s)"
assert_eq "memory target never changed" "1" "$mem_distinct"
assert_eq "memory target equals the starting value" "$mem0" "$(vpa_target memory)"
assert_num "CPU target settled at most once (distinct values)" "$cpu_distinct" le 2 "values: $(awk '{print $2}' "${E2E_TMP}/s1.samples" | sort -u | tr '\n' ' ')m"
assert_eq "no pod was replaced" "$pods0" "$(pod_names | tr '\n' ' ')"
assert_eq "no container restarted" "$restarts0" "$(pods_tsv | awk -F'\t' '{s+=$6} END{print s+0}')"

bad=0
for reason in scale_up_gc scale_up_live_set scale_down oom_bump oome_bump capped_at_max; do
  n="$(rec_memory_reason_count "$T0" "$reason")"
  if [ "${n:-0}" -gt 0 ]; then
    bad=$((bad + n))
    log "memory reason ${reason} logged ${n} time(s)"
  fi
done
assert_eq "no scale-up/scale-down/OOM reason in the decision logs" "0" "$bad"
assert_num "the recommender kept deciding (container_decision lines)" "$(rec_log_count "$T0" --event container_decision)" ge "$((OBSERVE / 60))"
assert_eq "decisions_total scale_up_gc unchanged" "$up0" "$(rec_decisions_total scale_up_gc)"
assert_eq "decisions_total scale_up_live_set unchanged" "$upl0" "$(rec_decisions_total scale_up_live_set)"
assert_eq "decisions_total scale_down unchanged" "$down0" "$(rec_decisions_total scale_down)"
info "memory reasons seen" "$(rec_log_compact "$T0" --event container_decision | sed -n 's/.*"reasons": {\([^}]*\)}.*/\1/p' | sort | uniq -c | tr '\n' ';')"
info "memory target values" "$mem_values"
