#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Preflight: verifies that the lab is ready for the e2e scenarios. Read-only: it changes
# nothing in the cluster. Exit code 0 = ready, 1 = at least one check FAILED.
#   1. cluster reachable (only through hacking/kctl.sh, context kind-vpa-lab)
#   2. demo-app has its replicas Ready, VPA has a recommendation and the expected policy
#   3. Prometheus is healthy and scrapes the app, cAdvisor and kube-state-metrics
#   4. recommender Running with the lab profile (15 s loop), fresh last_success
#   5. VPA updater and admission controller Running, updater carries the lab flags
#   6. per-pod access to the load API works (what the scenarios use); BASE_URL is checked too
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh source-path=SCRIPTDIR
. "${DIR}/lib.sh"
e2e_init preflight 600
SNAPSHOT_ON_EXIT=0

# 1. cluster
ctx="$(kc config current-context 2>/dev/null || true)"
assert_eq "kubectl context (through hacking/kctl.sh)" "kind-vpa-lab" "$ctx"
if kg get --raw /readyz >/dev/null 2>&1; then pass "API server ready" "/readyz ok"; else fail "API server ready" "/readyz failed"; exit 1; fi
assert_eq "kind node count" "2" "$(kg get nodes --no-headers 2>/dev/null | grep -c ' Ready' || true)"

# 2. app + VPA
expected="$(expected_replicas)"
assert_eq "demo-app has 2 replicas configured" "2" "$expected"
assert_eq "demo-app Ready replicas" "$expected" "$(ready_count)"
assert_eq "no demo pod is terminating" "0" "$(pods_tsv | awk -F'\t' '$4=="true"' | grep -c . || true)"
assert_eq "VPA has a recommendation" "true" "$(vpa_get has_recommendation)"
assert_eq "VPA update mode" "Recreate" "$(vpa_get mode)"
assert_eq "VPA controlled values" "RequestsAndLimits" "$(vpa_get controlled_values)"
assert_eq "VPA recommender name is ours" "jvm-vpa-recommender" "$(kg -n "$NS_APP" get vpa "$VPA_NAME" -o jsonpath='{.spec.recommenders[0].name}' 2>/dev/null || true)"
info "VPA bounds" "memory $(fmt_mem "$(vpa_min_memory)")..$(fmt_mem "$(vpa_max_memory)"), cpu $(vpa_get min_cpu_m)m..$(vpa_get max_cpu_m)m; target $(fmt_mem "$(vpa_get target_mem_b)") / $(vpa_get target_cpu_m)m"
info "pods" "$(pods_memory_report | tr '\n' ';')"

# 3. Prometheus
if prom_ensure; then pass "Prometheus reachable through the managed port-forward" "localhost:${PROM_PORT}"; else fail "Prometheus reachable" "port-forward failed"; fi
assert_eq "Prometheus scrapes every demo-app pod (up==1)" "$expected" "$(prom_value 'count(up{job="demo-app"} == 1)')"
assert_num "demo-app exposes jvm_gc_pause_seconds_sum" "$(prom_value 'count(jvm_gc_pause_seconds_sum{namespace="demo"})')" gt 0 "(absent until the first GC; run a churn if this fails on a fresh pod)"
assert_num "cAdvisor CPU series for the app" "$(prom_value 'count(container_cpu_usage_seconds_total{namespace="demo",container="app"})')" gt 0
assert_num "kube-state-metrics restart series for the app" "$(prom_value 'count(kube_pod_container_status_restarts_total{namespace="demo",container="app"})')" gt 0
assert_eq "recommender is scraped by Prometheus" "1" "$(prom_value 'count(up{job="jvm-vpa-recommender"} == 1)')"
cfs="$(prom_value 'count(container_cpu_cfs_throttled_periods_total{namespace="demo",container="app"})')"
if [ -n "$cfs" ]; then info "cfs throttling metric" "available (S7 will check it)"; else info "cfs throttling metric" "absent: S7 will skip the throttling check"; fi

# 4. recommender + lab profile
assert_eq "recommender Ready replicas" "1" "$(kg -n "$REC_NS" get deploy "$REC_DEPLOY" -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)"
cfg="$(kg -n "$REC_NS" get cm "$REC_DEPLOY" -o jsonpath='{.data.config\.yaml}' 2>/dev/null || true)"
if printf '%s' "$cfg" | grep -q '^interval_seconds: 15$' || printf '%s' "$cfg" | grep -q '^ *interval_seconds: 15$'; then
  pass "recommender ConfigMap is the lab profile" "interval_seconds: 15"
else
  fail "recommender ConfigMap is the lab profile" "interval_seconds: 15 not found: run 'make -C hacking lab-tune'"
fi
interval="$(rec_logs 600 | helper loop-interval 2>/dev/null || true)"
if is_num "$interval"; then
  assert_num "recommender loop interval seen in its logs (median, s)" "$interval" le 20 "(production would be 60)"
else
  fail "recommender loop interval seen in its logs" "fewer than two iteration_complete lines in the last 10 minutes"
fi
last="$(rec_last_success)"
if is_num "$last"; then
  assert_num "recommender last success is fresh (age, s)" "$(($(now) - $(calc0 "$last")))" le 60
else
  fail "recommender metrics reachable" "could not read :9102/metrics"
fi
info "recommender errors so far" "$(rec_metrics_text | grep "^jvm_vpa_recommender_errors_total" | tr "\n" ";")(none = no error series yet)"

# 5. VPA updater + admission controller
assert_eq "vpa-updater Ready replicas" "1" "$(kg -n kube-system get deploy vpa-updater -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)"
assert_eq "vpa-admission-controller Ready replicas" "1" "$(kg -n kube-system get deploy vpa-admission-controller -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)"
args="$(kg -n kube-system get deploy vpa-updater -o jsonpath='{.spec.template.spec.containers[*].args}' 2>/dev/null || true)"
flag="--updater-interval=15s"
if printf '%s' "$args" | grep -q -- "$flag"; then pass "updater flag ${flag}" "present"; else fail "updater flag ${flag}" "missing: run 'make -C hacking lab-tune' (args: ${args})"; fi

# 6. load access
for f in baseline ramp-retain churn release leak native-oom cpu-burn; do
  if [ -x "${ROOT}/hacking/load/${f}.sh" ]; then :; else fail "load script ${f}.sh" "missing or not executable"; fi
done
pod="$(ready_pod_names | head -n 1)"
if [ -n "$pod" ] && pod_call "$pod" GET /load/status >/dev/null; then
  pass "per-pod load API reachable through port-forward" "${pod}: $(pod_call "$pod" GET /load/status 2>/dev/null | cut -c1-200)"
else
  fail "per-pod load API reachable through port-forward" "pod='${pod}'"
fi
for p in $(ready_pod_names); do
  st="$(pod_call "$p" GET /load/status 2>/dev/null || true)"
  retained="$(printf '%s' "$st" | json_field retainedBytes)"
  leak="$(printf '%s' "$st" | json_field leakActive)"
  if [ "${retained:-0}" != "0" ] || [ "$leak" = "true" ]; then
    info "load still active on ${p}" "retainedBytes=${retained} leakActive=${leak} (scenarios release loads in their setup)"
  fi
done
if curl -fsS -o /dev/null --max-time 5 "${BASE_URL}/actuator/health" 2>/dev/null; then
  pass "BASE_URL (NodePort) answers" "${BASE_URL} (used by hacking/load, not by the e2e scenarios)"
else
  info "BASE_URL (NodePort) unreachable" "${BASE_URL}: only matters for hacking/load; the e2e scenarios use per-pod port-forwards"
fi
