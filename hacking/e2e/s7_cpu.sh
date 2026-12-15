#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# S7 cpu: `cpu-burn` raises CPU usage; the CPU request target rises accordingly
# (target ~ p90 of the pooled usage x cpu_headroom 1.15, checked against the recommender's own
# logged percentile), the pods have NO cpu limit and are not throttled.
#
# Each burn lasts 60 s and is re-armed every poll on every Ready pod (a pod recreated by the
# updater starts with no burn). The last burn ends at most 60 s after the scenario.
# Env: S7_CORES (default 1)
# Duration: about 10-20 minutes.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init s7_cpu 2400
POLL=15

CORES="${S7_CORES:-1}"
scenario_cleanup() { :; } # burns are time-boxed (60 s); there is no stop endpoint

s7_hook() { each_ready_pod load_cpu_rearm "$CORES" 60 || true; }
prom_has() { [ -n "$(prom_value "$1")" ]; }
cpu_target_high() { # threshold millicores
  local t
  t="$(vpa_target cpu)"
  cmp_num "$t" ge "$1"
}
pods_cpu_raised() { cmp_num "$(pod_request_min cpu)" gt "$1"; }

# Prometheus may have just been restarted by S6.
wait_until "Prometheus has cAdvisor CPU data for the app" 400 prom_has 'count(container_cpu_usage_seconds_total{namespace="demo",container="app"})' \
  || precondition_failed "no cAdvisor CPU series for the demo app"
settle 90 900
record_preconditions
snapshot start

T0="$(now)"
c0="$(vpa_target cpu)"
is_num "$c0" || precondition_failed "no CPU recommendation yet"
max_cpu="$(vpa_get max_cpu_m)"
cmp_num "$c0" lt "$(calc0 "$max_cpu * 0.5")" || precondition_failed "CPU target already ${c0}m (max ${max_cpu}m); let usage settle or run hacking/e2e/reset.sh"
req0="$(pod_request_min cpu)"
want="$(calc0 "$c0 * 2")"
if cmp_num "$want" lt 400; then want=400; fi
if cmp_num "$want" gt "$max_cpu"; then want="$max_cpu"; fi
info "start" "CPU target ${c0}m, pod request ${req0}m, burning ${CORES} core(s) per pod, expecting target >= ${want}m"

WAIT_HOOK=s7_hook
s7_hook
if wait_until "CPU target rises to >= ${want}m" 900 cpu_target_high "$want"; then
  pass "CPU target rose" "${c0}m -> $(vpa_target cpu)m"
else
  fail "CPU target rose" "still $(vpa_target cpu)m after 900s"
fi

# Formula check against the recommender's own logged percentile (cpu_percentile_cores).
sleep 30
# The decision that produced the change (reason cpu_tracking), not the newest line: by now the
# updater may have replaced the pods and the newest line is about their start-up samples.
decision="$(rec_last_decision "$T0" --reason cpu:cpu_tracking)"
p90="$(printf '%s' "$decision" | json_field cpu_percentile_cores)"
target="$(vpa_target cpu)"
if is_num "$p90" && is_num "$target"; then
  expect="$(calc0 "$p90 * 1000 * 1.15")"
  if cmp_num "$expect" ge "$max_cpu" && [ "$target" = "$max_cpu" ]; then
    pass "CPU target == maxAllowed because p90 x headroom exceeds it" "p90=${p90} cores -> ${expect}m >= max ${max_cpu}m"
  else
    assert_num "CPU target is about p90 x 1.15 (lower)" "$target" ge "$(calc0 "$expect * 0.75 - 20")" "(p90 ${p90} cores -> ${expect}m)"
    assert_num "CPU target is about p90 x 1.15 (upper)" "$target" le "$(calc0 "$expect * 1.3 + 20")" "(p90 ${p90} cores -> ${expect}m)"
  fi
else
  fail "CPU target is about p90 x 1.15" "decision log lacked cpu_percentile_cores (p90='${p90}', target='${target}')"
fi
snapshot burning

# The updater should replace the pods because the request left the bounds.
if wait_until "pods recreated with a larger CPU request" 600 pods_cpu_raised "$req0"; then
  pass "pods carry a larger CPU request" "$(pod_request_min cpu)m (was ${req0}m)"
else
  fail "pods carry a larger CPU request" "$(pods_tsv | awk -F'\t' '{printf "%s cpu_req=%sm; ", $1, $7}')"
fi
observe_for 60 "burn plateau for the throttling check"
WAIT_HOOK=""

pod_with_limit=0
for pod in $(pod_names); do
  if [ "$(pod_limit cpu "$pod")" != "none" ]; then pod_with_limit=$((pod_with_limit + 1)); fi
done
assert_eq "no pod has a CPU limit" "0" "$pod_with_limit"

series="$(prom_value 'count(container_cpu_cfs_throttled_periods_total{namespace="demo",container="app"})')"
if [ -z "$series" ]; then
  info "throttling check" "SKIPPED: cAdvisor does not expose container_cpu_cfs_throttled_periods_total here"
else
  throttled="$(prom_value 'sum(increase(container_cpu_cfs_throttled_periods_total{namespace="demo",container="app"}[5m]))')"
  assert_num "no CPU throttling during the burn (periods, 5m increase)" "${throttled:-0}" le 5
fi
