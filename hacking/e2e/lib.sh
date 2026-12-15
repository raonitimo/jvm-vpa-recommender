#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Shared helpers for the end-to-end scenarios. Source it, do not execute it.
# Targets bash 3.2 (macOS) and later: no associative arrays, no mapfile.
#
# Every cluster call goes through hacking/kctl.sh (local kind cluster "vpa-lab" only).
# All log output goes to STDERR so that command substitutions stay clean.
#
# Environment (all optional):
#   BASE_URL        Demo app through the NodePort (default http://localhost:18080). It hits ONE
#                   pod, round-robin: the scenarios use per-pod port-forwards instead and only
#                   preflight touches BASE_URL.
#   PROM_PORT       Local port of the managed Prometheus port-forward (default 19190)
#   REC_PORT        Local port of the managed recommender port-forward (default 19202)
#   POLL            Default poll interval of wait_until, seconds (default 10)
#   E2E_RUNS_DIR    Where snapshots go (default <repo>/hacking/e2e/runs)
#   SNAPSHOT_ON_EXIT  1 (default) = final snapshot when a scenario ends (also on failure)

E2E_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "${E2E_DIR}/../.." && pwd)"
KCTL="${ROOT}/hacking/kctl.sh"

NS_APP="${NS_APP:-demo}"
APP_SELECTOR="app=demo-app"
APP_DEPLOY="demo-app"
VPA_NAME="demo-app"
REC_NS="jvm-vpa-recommender"
REC_DEPLOY="jvm-vpa-recommender"
# shellcheck disable=SC2034 # used by preflight.sh
REC_SELECTOR="app.kubernetes.io/name=jvm-vpa-recommender"
PROM_NS="monitoring"
PROM_DEPLOY="prometheus"

BASE_URL="${BASE_URL:-http://localhost:18080}"
PROM_PORT="${PROM_PORT:-19190}"
REC_PORT="${REC_PORT:-19202}"
POLL="${POLL:-10}"
E2E_RUNS_DIR="${E2E_RUNS_DIR:-${ROOT}/hacking/e2e/runs}"
SNAPSHOT_ON_EXIT="${SNAPSHOT_ON_EXIT:-1}"
PY="${PYTHON:-python3}"

SCENARIO="e2e"
RUN_DIR=""
E2E_TMP=""
RESULTS_FILE=""
T_START="$(date +%s)"
WATCHDOG_PID=""
WAIT_HOOK=""

# ------------------------------------------------------------------------------ basics

helper() { "$PY" -I "${E2E_DIR}/helpers.py" "$@"; }

# kubectl against the lab cluster only.
kc() { "$KCTL" "$@"; }
# Same, with a client-side timeout (for get / logs / patch; never for port-forward).
kg() { "$KCTL" "$@" --request-timeout=25s; }

now() { date +%s; }

log() {
  local line
  line="$(date +%H:%M:%S) [${SCENARIO}] $*"
  printf '%s\n' "$line" >&2
  if [ -n "$RUN_DIR" ] && [ -d "$RUN_DIR" ]; then
    printf '%s\n' "$line" >>"${RUN_DIR}/scenario.log"
  fi
  return 0
}

# Numeric helpers (awk: no bc dependency). Inputs are trusted, never user supplied.
is_num() { awk -v v="${1:-}" 'BEGIN{exit (v ~ /^[-+]?[0-9]*\.?[0-9]+([eE][-+]?[0-9]+)?$/) ? 0 : 1}'; }
calc() { awk "BEGIN{printf \"%.6g\", $1}"; }
calc0() { awk "BEGIN{printf \"%.0f\", $1}"; }
# cmp_num A op B   (op: lt le gt ge eq). Non-numeric input -> exit 2.
cmp_num() {
  is_num "$1" && is_num "$3" || return 2
  awk -v a="$1" -v b="$3" -v op="$2" \
    'BEGIN{r=(op=="lt")?(a+0<b+0):(op=="le")?(a+0<=b+0):(op=="gt")?(a+0>b+0):(op=="ge")?(a+0>=b+0):(a+0==b+0); exit r?0:1}'
}
mib() { helper mib "${1:-0}" 2>/dev/null || echo "?"; }
# Memory bytes -> "NNN.N MiB" for logs; anything non-numeric is printed as is.
fmt_mem() { if is_num "${1:-}"; then printf '%sMiB' "$(mib "$1")"; else printf '%s' "${1:-?}"; fi; }

# ------------------------------------------------------------------------------ lifecycle

# e2e_init <scenario-name> <overall-timeout-seconds>
# Creates the run directory, installs the exit/timeout traps and the watchdog.
e2e_init() {
  SCENARIO="$1"
  local timeout="${2:-1800}"
  T_START="$(now)"
  RUN_DIR="${E2E_RUNS_DIR}/$(date +%Y%m%d-%H%M%S)-${SCENARIO}"
  mkdir -p "$RUN_DIR"
  E2E_TMP="$(mktemp -d "${TMPDIR:-/tmp}/e2e.XXXXXX")"
  RESULTS_FILE="${RUN_DIR}/results.tsv"
  : >"$RESULTS_FILE"
  trap '_on_exit' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  _watchdog "$$" "$(($(now) + timeout))" &
  WATCHDOG_PID=$!
  disown "$WATCHDOG_PID" 2>/dev/null || true
  echo "E2E_RUN_DIR=${RUN_DIR}"
  log "start (overall timeout ${timeout}s, run dir ${RUN_DIR})"
  if [ ! -x "$KCTL" ]; then
    fail "tooling" "${KCTL} is missing or not executable"
    exit 1
  fi
  if [ "${E2E_NO_PF:-0}" != "1" ]; then pf_start_all; fi
}

# Kills the scenario shell (TERM, handled by the EXIT trap) when the deadline passes.
_watchdog() {
  local main="$1" deadline="$2"
  while sleep 5; do
    if ! kill -0 "$main" 2>/dev/null; then
      exit 0
    fi
    if [ "$(now)" -ge "$deadline" ]; then
      : >"${E2E_TMP}/timeout"
      kill -TERM "$main" 2>/dev/null
      exit 0
    fi
  done
}

_count() { grep -c "^$1"$'\t' "$RESULTS_FILE" 2>/dev/null || true; }

_on_exit() {
  local rc=$?
  trap - EXIT INT TERM
  set +e +u
  if [ -n "$WATCHDOG_PID" ]; then kill "$WATCHDOG_PID" 2>/dev/null; fi
  if [ -f "${E2E_TMP}/timeout" ]; then
    fail "overall timeout" "scenario exceeded its time budget and was aborted"
  elif [ "$rc" -ne 0 ] && [ "$(_count FAIL)" -eq 0 ]; then
    fail "script error" "exit code ${rc} before any assertion failed (see the log above)"
  fi
  if declare -F scenario_cleanup >/dev/null 2>&1; then
    log "cleanup"
    scenario_cleanup
  fi
  if [ "$SNAPSHOT_ON_EXIT" = "1" ]; then snapshot final; fi
  print_summary
  pf_stop_all
  rm -rf "$E2E_TMP"
  local fails passes
  fails="$(_count FAIL)"
  passes="$(_count PASS)"
  if [ "${fails:-0}" -gt 0 ]; then echo FAIL >"${RUN_DIR}/result"; else echo PASS >"${RUN_DIR}/result"; fi
  if [ "$rc" -ne 0 ]; then exit "$rc"; fi
  if [ "${fails:-0}" -gt 0 ] || [ "${passes:-0}" -eq 0 ]; then exit 1; fi
  exit 0
}

print_summary() {
  local elapsed=$(($(now) - T_START))
  echo >&2
  printf '=== %s: summary (%ss) ===\n' "$SCENARIO" "$elapsed" >&2
  if [ -s "$RESULTS_FILE" ]; then
    awk -F'\t' '{printf "%-5s %-58s %s\n", $1, substr($2,1,58), $3}' "$RESULTS_FILE" >&2
  fi
  printf 'PASS=%s FAIL=%s INFO=%s  run dir: %s\n' "$(_count PASS)" "$(_count FAIL)" "$(_count INFO)" "$RUN_DIR" >&2
}

# ------------------------------------------------------------------------------ assertions

_record() { printf '%s\t%s\t%s\n' "$1" "$2" "$3" >>"$RESULTS_FILE"; }
pass() { log "PASS  $1 -- $2"; _record PASS "$1" "$2"; }
fail() { log "FAIL  $1 -- $2"; _record FAIL "$1" "$2"; }
info() { log "INFO  $1 -- $2"; _record INFO "$1" "$2"; }

# A failed precondition ends the scenario (cleanup and snapshot still run).
precondition_failed() {
  fail "precondition" "$1"
  exit 1
}

# assert_true "<description>" cmd args...  (evidence = the command)
assert_true() {
  local desc="$1"
  shift
  if "$@" >/dev/null 2>&1; then pass "$desc" "ok: $*"; else fail "$desc" "command failed: $*"; fi
}

# assert_num "<description>" ACTUAL OP EXPECTED [note]   (OP: lt le gt ge eq)
assert_num() {
  local desc="$1" actual="$2" op="$3" expected="$4" note="${5:-}" rc=0
  cmp_num "$actual" "$op" "$expected" || rc=$?
  if [ "$rc" -eq 0 ]; then
    pass "$desc" "${actual} ${op} ${expected} ${note}"
  elif [ "$rc" -eq 2 ]; then
    fail "$desc" "no numeric value (actual='${actual}', expected ${op} ${expected}) ${note}"
  else
    fail "$desc" "${actual} is not ${op} ${expected} ${note}"
  fi
}

# assert_eq "<description>" EXPECTED ACTUAL  (string comparison)
assert_eq() {
  if [ "$2" = "$3" ]; then pass "$1" "'$3'"; else fail "$1" "expected '$2', got '$3'"; fi
}

# ------------------------------------------------------------------------------ waiting

# wait_until "<description>" <timeout_s> <command...>
# Polls every POLL seconds until the command succeeds. If WAIT_HOOK names a function it
# runs before every poll (used to sample values or re-arm loads). Returns 1 on timeout.
wait_until() {
  local desc="$1" timeout="$2" start="$SECONDS" elapsed remaining next_note=60
  shift 2
  log "WAIT  ${desc} (timeout ${timeout}s)"
  while :; do
    if [ -n "$WAIT_HOOK" ]; then "$WAIT_HOOK" || true; fi
    if "$@" >/dev/null 2>&1; then
      log "OK    ${desc} after $((SECONDS - start))s"
      return 0
    fi
    elapsed=$((SECONDS - start))
    if [ "$elapsed" -ge "$timeout" ]; then
      log "TIMEOUT ${desc} after ${elapsed}s | $(brief_state)"
      return 1
    fi
    if [ "$elapsed" -ge "$next_note" ]; then
      log "...   ${desc} (${elapsed}s) | $(brief_state)"
      next_note=$((next_note + 60))
    fi
    remaining=$((timeout - elapsed))
    sleep "$((POLL < remaining ? POLL : remaining))"
  done
}

# Sleep while still running WAIT_HOOK every POLL seconds (so samples/re-arms keep going).
observe_for() {
  local seconds="$1" label="${2:-observing}" start="$SECONDS"
  log "OBSERVE ${label} for ${seconds}s"
  while [ $((SECONDS - start)) -lt "$seconds" ]; do
    if [ -n "$WAIT_HOOK" ]; then "$WAIT_HOOK" || true; fi
    sleep "$POLL"
  done
}

# One line describing the lab: VPA target, pods, requests.
brief_state() {
  local tm tc names
  tm="$(vpa_get target_mem_b)"
  tc="$(vpa_get target_cpu_m)"
  names="$(pods_tsv | awk -F'\t' '{r=($4=="true")?"X":($3=="true"?"R":"-"); printf "%s%s(%s/%s)", sep, substr($1,length($1)-4), r, ($8=="-"?"-":int($8/1048576)); sep=" "}')"
  printf 'target mem=%s cpu=%sm | pods %s' "$(fmt_mem "$tm")" "$tc" "$names"
}

# ------------------------------------------------------------------------------ port-forwards

# Every port-forward (managed ones and the short-lived per-pod ones) is started through
# _spawn_detached: a double fork + setsid, stdin from /dev/null, stdout/stderr to a log file and
# every inherited fd >= 3 closed. A child started that way can neither keep a command
# substitution's pipe open (the old hang) nor be lost: its pid goes to a pidfile in
# ${E2E_TMP}/pf/, which pf_stop_all (exit trap) walks, so it works from subshells too.
_pf_dir() {
  local d="${E2E_TMP:-/tmp}/pf"
  mkdir -p "$d"
  printf '%s' "$d"
}

# _spawn_detached <pidfile> <logfile> <command...>
_spawn_detached() {
  local pidfile="$1" logfile="$2"
  shift 2
  perl -e 'use POSIX qw(setsid);
    my ($pf, $lf, @cmd) = @ARGV;
    my $pid = fork();
    die "fork failed" unless defined $pid;
    if ($pid) { open(my $f, ">", $pf) or die "pidfile"; print $f "$pid\n"; close $f; exit 0; }
    setsid();
    open(STDIN, "<", "/dev/null");
    open(STDOUT, ">>", $lf);
    open(STDERR, ">&", \*STDOUT);
    POSIX::close($_) for 3 .. 255;
    exec { $cmd[0] } @cmd;
    exit 127;' "$pidfile" "$logfile" "$@" </dev/null >/dev/null 2>&1
}

# _pf_kill <pidfile>: terminate the whole process group of that pid, then forget it.
_pf_kill() {
  local pid
  pid="$(cat "$1" 2>/dev/null || true)"
  if [ -n "$pid" ]; then
    kill -TERM -- "-${pid}" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
    sleep 0.2
    kill -KILL -- "-${pid}" 2>/dev/null || true
  fi
  rm -f "$1"
}

_pf_alive() { # pidfile
  local pid
  pid="$(cat "$1" 2>/dev/null || true)"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

# pf_ensure <name> <namespace> <target> <local-port> <remote-port> <health-path>
# Checks the forward; when it is down, restarts it (safe inside $(...)).
pf_ensure() {
  local name="$1" ns="$2" target="$3" lport="$4" rport="$5" path="$6" pidfile logfile
  pidfile="$(_pf_dir)/${name}.pid"
  logfile="$(_pf_dir)/${name}.log"
  if _pf_alive "$pidfile" && curl -fsS -o /dev/null --max-time 3 "http://127.0.0.1:${lport}${path}" 2>/dev/null; then
    return 0
  fi
  _pf_kill "$pidfile"
  : >"$logfile"
  _spawn_detached "$pidfile" "$logfile" "$KCTL" -n "$ns" port-forward "$target" "${lport}:${rport}"
  for _ in $(seq 1 40); do
    if ! _pf_alive "$pidfile"; then
      log "port-forward ${name} exited: $(tr '\n' ' ' <"$logfile")"
      return 1
    fi
    if curl -fsS -o /dev/null --max-time 2 "http://127.0.0.1:${lport}${path}" 2>/dev/null; then
      return 0
    fi
    sleep 0.5
  done
  log "port-forward ${name} did not become ready on :${lport}"
  return 1
}

pf_stop_all() {
  local f
  for f in "$(_pf_dir)"/*.pid; do
    if [ -e "$f" ]; then _pf_kill "$f"; fi
  done
  return 0
}

prom_ensure() { pf_ensure prom "$PROM_NS" "svc/${PROM_DEPLOY}" "$PROM_PORT" 9090 /-/ready; }
# Start the managed forwards from the main shell (library init); *_ensure only re-checks later.
pf_start_all() {
  prom_ensure || log "WARN  Prometheus port-forward not available"
  rec_ensure || log "WARN  recommender port-forward not available"
  return 0
}
# Forward to the Deployment's pod, not the Service: during a dependency outage (S6) the pod is
# deliberately NotReady (/healthz is the readiness probe), so the Service has no endpoints. The
# probe path is /livez for the same reason.
rec_ensure() { pf_ensure rec "$REC_NS" "deploy/${REC_DEPLOY}" "$REC_PORT" 9102 /livez; }

# ------------------------------------------------------------------------------ prometheus

# prom_query <promql>  -> first sample value on stdout (empty = no data); non-zero on error.
prom_query() {
  local out
  prom_ensure || return 1
  out="$(curl -fsS --max-time 20 -G "http://127.0.0.1:${PROM_PORT}/api/v1/query" --data-urlencode "query=$1" 2>/dev/null)" || return 1
  printf '%s' "$out" | helper prom-scalar
}

# prom_value <promql> -> value or empty; never fails (safe under set -e).
prom_value() { prom_query "$1" 2>/dev/null || true; }

# prom_vector <promql> -> "pod value" lines; never fails.
prom_vector() {
  local out
  prom_ensure || return 0
  out="$(curl -fsS --max-time 20 -G "http://127.0.0.1:${PROM_PORT}/api/v1/query" --data-urlencode "query=$1" 2>/dev/null)" || return 0
  printf '%s' "$out" | helper prom-pods 2>/dev/null || true
}

_sel() { printf 'namespace="%s",pod="%s",container="app"' "$NS_APP" "$1"; }
# Heap max of one pod: the GC gauge, falling back to the heap pool max (the gauge only
# appears after the first collection of a fresh JVM).
heap_max_of() {
  local v
  v="$(prom_value "max(jvm_gc_max_data_size_bytes{$(_sel "$1")})")"
  if [ -z "$v" ]; then v="$(prom_value "max(jvm_memory_max_bytes{$(_sel "$1"),area=\"heap\"})")"; fi
  printf '%s' "$v"
}
# Live set as the recommender sees it (live_set_source = heap_min, Amendment 4): the minimum
# total heap used over the last 60 s, GATED on at least one GC in that window (otherwise the
# value is just uncollected garbage, or nothing at all). Empty when no GC ran in the last 60 s.
live_set_of() {
  prom_value "max(min_over_time(sum by (pod)(jvm_memory_used_bytes{area=\"heap\",$(_sel "$1")})[60s:15s]) and on(pod) (sum by (pod)(increase(jvm_gc_pause_seconds_count{$(_sel "$1")}[60s])) > 0))"
}
# The Micrometer gauge (stale or 0 without a major GC): diagnostics only.
live_set_gauge_of() { prom_value "max(jvm_gc_live_data_size_bytes{$(_sel "$1")})"; }
# live set / heap max of one pod (empty when unknown).
live_ratio_of() {
  local live heap
  live="$(live_set_of "$1")"
  heap="$(heap_max_of "$1")"
  if is_num "$live" && is_num "$heap" && cmp_num "$heap" gt 0; then calc "$live / $heap"; fi
}
gc_percent_of() { prom_value "100*sum(rate(jvm_gc_pause_seconds_sum{$(_sel "$1")}[1m]))"; }

# ------------------------------------------------------------------------------ pods

# TSV: name phase ready deleting created restarts req_cpu_m req_mem_b lim_cpu_m lim_mem_b last_reason last_exit
pods_tsv() {
  kg -n "$NS_APP" get pods -l "$APP_SELECTOR" -o json 2>/dev/null | helper pods 2>/dev/null || true
}
pod_names() { pods_tsv | awk -F'\t' '$4=="false"{print $1}' | sort; }
ready_pod_names() { pods_tsv | awk -F'\t' '$2=="Running" && $3=="true" && $4=="false"{print $1}' | sort; }
ready_count() { ready_pod_names | grep -c . || true; }
expected_replicas() {
  local r
  r="$(kg -n "$NS_APP" get deploy "$APP_DEPLOY" -o jsonpath='{.spec.replicas}' 2>/dev/null || true)"
  printf '%s' "${r:-2}"
}
# pod_restarts <pod> -> container restart count (empty when the pod is gone)
pod_restarts() { pods_tsv | awk -F'\t' -v p="$1" '$1==p{print $6}'; }
# pod_last_termination <pod> -> "reason exitcode" of the last terminated state of the container
pod_last_termination() { pods_tsv | awk -F'\t' -v p="$1" '$1==p{print $11, $12}'; }
# pod_age <pod> -> seconds
pod_age() { pods_tsv | awk -F'\t' -v p="$1" -v n="$(now)" '$1==p{print n-$5}'; }
youngest_pod_age() { pods_tsv | awk -F'\t' -v n="$(now)" '$4=="false"{a=n-$5; if(m==""||a<m)m=a} END{print m}'; }

_col() { # resource kind -> column number
  case "$1:$2" in
    request:cpu) echo 7 ;; request:memory) echo 8 ;;
    limit:cpu) echo 9 ;; limit:memory) echo 10 ;;
    *) return 1 ;;
  esac
}

# pod_request memory|cpu [pod]   memory in bytes, cpu in millicores. Without a pod: the
# maximum over all non-terminating pods. Prints "-" when unset.
pod_request() { _pod_res request "$1" "${2:-}" max; }
pod_request_min() { _pod_res request "$1" "${2:-}" min; }
# pod_limit memory|cpu [pod]  -> "none" when the pod has no such limit.
pod_limit() {
  local v
  v="$(_pod_res limit "$1" "${2:-}" max)"
  if [ "$v" = "-" ] || [ -z "$v" ]; then echo none; else echo "$v"; fi
}
_pod_res() {
  local kind="$1" res="$2" pod="$3" agg="$4" col
  col="$(_col "$kind" "$res")"
  pods_tsv | awk -F'\t' -v c="$col" -v p="$pod" -v agg="$agg" '
    $4=="true" {next}
    p!="" && $1!=p {next}
    {v=$c; if (v=="-") next; if (best=="" || (agg=="max" && v+0>best+0) || (agg=="min" && v+0<best+0)) best=v}
    END{print (best==""?"-":best)}'
}

# "name request limit" lines for memory, in bytes (non-terminating pods).
pods_memory_report() { pods_tsv | awk -F'\t' '$4=="false"{print $1, "req=" $8, "lim=" $10, "cpu_lim=" $9}'; }

# True when every non-terminating pod is Ready and runs with memory request == limit == $1.
pods_all_memory_eq() {
  local want="$1" n
  n="$(pods_tsv | awk -F'\t' -v w="$want" '$4=="true"{bad=1} $4=="false"{ if ($3!="true" || $8!=w || $10!=w) bad=1; c++ } END{print (bad||c<1)?"no":"yes"}')"
  [ "$n" = "yes" ]
}
# True when the replicas are all Ready, none is terminating and memory request == VPA target.
pods_match_target() {
  local t
  t="$(vpa_get target_mem_b)"
  is_num "$t" || return 1
  [ "$(ready_count)" = "$(expected_replicas)" ] || return 1
  pods_all_memory_eq "$t"
}
# True when no pod is terminating and all replicas are Ready.
pods_healthy() {
  [ "$(ready_count)" = "$(expected_replicas)" ] || return 1
  ! pods_tsv | awk -F'\t' '$4=="true"{f=1} END{exit f?0:1}'
}

# ------------------------------------------------------------------------------ pod HTTP

# pod_call <pod> <METHOD> <path>  -> response body on stdout; non-zero on failure or HTTP >= 400.
# Uses a short-lived port-forward to that exact pod (the NodePort would pick a random one).
pod_call() {
  local pod="$1" method="$2" path="$3" port pidfile out code body
  for _ in 1 2; do
    port=$((20000 + RANDOM % 10000))
    pidfile="$(_pf_dir)/pod-${port}.pid"
    _spawn_detached "$pidfile" "$(_pf_dir)/pod-${port}.log" "$KCTL" -n "$NS_APP" port-forward "pod/${pod}" "${port}:8080"
    for _ in $(seq 1 30); do
      if ! _pf_alive "$pidfile"; then break; fi
      if curl -fsS -o /dev/null --max-time 2 "http://127.0.0.1:${port}/actuator/health/liveness" 2>/dev/null; then
        out="$(curl -sS --max-time 30 -X "$method" -w '\n%{http_code}' "http://127.0.0.1:${port}${path}" 2>/dev/null)" || out=""
        _pf_kill "$pidfile"
        code="${out##*$'\n'}"
        body="${out%$'\n'*}"
        printf '%s\n' "$body"
        if is_num "$code" && [ "$code" -lt 400 ]; then return 0; fi
        log "pod_call ${pod} ${method} ${path} -> HTTP ${code:-none}: ${body}"
        return 1
      fi
      sleep 0.4
    done
    _pf_kill "$pidfile"
  done
  log "pod_call ${pod} ${method} ${path}: pod not reachable through port-forward"
  return 1
}

json_field() { sed -n "s/.*\"$1\": *\([^,}]*\).*/\1/p" | tr -d ' "' | head -n 1; }
# pod_status_field <pod> <field>  (retainedBytes leakActive churnActive nativeBytes cpuBurnActive heapMaxBytes ...)
pod_status_field() { pod_call "$1" GET /load/status 2>/dev/null | json_field "$2" || true; }

# each_ready_pod <function> [args...]: calls `<function> <pod> [args...]` for every Ready pod
# (names re-resolved now). Returns 1 if any call failed. Never caches names.
each_ready_pod() {
  local fn="$1" pod rc=0
  shift
  while IFS= read -r pod; do
    if [ -z "$pod" ]; then continue; fi
    "$fn" "$pod" "$@" || rc=1
  done <<EOF
$(ready_pod_names)
EOF
  return "$rc"
}

# --- load primitives (one pod each, to be used with each_ready_pod) ---
load_release() { pod_call "$1" POST /load/release >/dev/null; }
load_leak_stop() { pod_call "$1" POST /load/leak/stop >/dev/null; }
load_retain_mb() { pod_call "$1" POST "/load/retain?mb=$2&objectKb=1" >/dev/null; }
load_churn() { # pod mbPerSec seconds ; a running churn answers 409, which is fine
  local st
  st="$(pod_status_field "$1" churnActive)"
  if [ "$st" = "true" ]; then return 0; fi
  pod_call "$1" POST "/load/churn?mbPerSec=$2&seconds=$3" >/dev/null
}
load_leak_rearm() { # pod mbPerMin
  local st
  st="$(pod_status_field "$1" leakActive)"
  if [ "$st" = "true" ]; then return 0; fi
  pod_call "$1" POST "/load/leak?mbPerMin=$2" >/dev/null
}
load_cpu_rearm() { # pod cores seconds
  local st
  st="$(pod_status_field "$1" cpuBurnActive)"
  if [ "$st" = "true" ]; then return 0; fi
  pod_call "$1" POST "/load/cpu?cores=$2&seconds=$3" >/dev/null
}
# load_retain_fraction <pod> <fraction-of-heap>: retain up to that share of the pod's heap max
# (cumulative, so it only adds what is missing). Prints the MiB added.
load_retain_fraction() {
  local pod="$1" frac="$2" st heap retained add
  st="$(pod_call "$pod" GET /load/status 2>/dev/null)" || return 1
  heap="$(printf '%s' "$st" | json_field heapMaxBytes)"
  retained="$(printf '%s' "$st" | json_field retainedBytes)"
  is_num "$heap" && is_num "$retained" || return 1
  add="$(calc0 "($heap * $frac - $retained) / 1048576")"
  if cmp_num "$add" le 0; then echo 0; return 0; fi
  load_retain_mb "$pod" "$add" || return 1
  echo "$add"
}
# Full cleanup of every load on every Ready pod. Safe to call repeatedly, never fails.
release_all_loads() {
  each_ready_pod load_leak_stop || true
  each_ready_pod load_release || true
  return 0
}

# ------------------------------------------------------------------------------ VPA

vpa_json() { kg -n "$NS_APP" get vpa "$VPA_NAME" -o json 2>/dev/null || true; }
vpa_info() { vpa_json | helper vpa 2>/dev/null || true; }
# vpa_get <key>: target_mem_b target_cpu_m lower_* upper_* uncapped_* min_/max_mem_b ...
vpa_get() { vpa_info | awk -F= -v k="$1" '$1==k{print substr($0,length(k)+2); exit}'; }
# vpa_target memory|cpu -> bytes | millicores ("-" when there is no recommendation yet)
vpa_target() {
  case "$1" in
    memory) vpa_get target_mem_b ;;
    cpu) vpa_get target_cpu_m ;;
    *) return 1 ;;
  esac
}
vpa_max_memory() { vpa_get max_mem_b; }
vpa_min_memory() { vpa_get min_mem_b; }

# ------------------------------------------------------------------------------ recommender

# rec_logs [seconds-back] -> raw log lines (JSON lines) of the running recommender pod.
rec_logs() { kc -n "$REC_NS" logs "deploy/${REC_DEPLOY}" --since="${1:-3600}s" --request-timeout=30s 2>/dev/null || true; }
_since_seconds() { echo $(($(now) - $1 + 30)); }

# rec_log_count <since-epoch> [filters...]   filters: --event E --level L1,L2 --reason memory:scale_up_gc --contains S
rec_log_count() {
  local since="$1"
  shift
  rec_logs "$(_since_seconds "$since")" | helper logs --since "$since" "$@" --count 2>/dev/null || echo 0
}
rec_log_lines() {
  local since="$1"
  shift
  rec_logs "$(_since_seconds "$since")" | helper logs --since "$since" "$@" --lines 2>/dev/null || true
}
rec_log_compact() {
  local since="$1"
  shift
  rec_logs "$(_since_seconds "$since")" | helper logs --since "$since" "$@" --compact 2>/dev/null || true
}
# Convenience: number of container_decision lines carrying a memory reason since <epoch>.
rec_memory_reason_count() { rec_log_count "$1" --event container_decision --reason "memory:$2"; }

# rec_last_decision <since-epoch> [helper filters, e.g. --reason cpu:cpu_tracking]
# -> the newest container_decision line (JSON) since then that matches the filters.
rec_last_decision() {
  local since="$1"
  shift
  rec_logs "$(_since_seconds "$since")" | helper logs --since "$since" --event container_decision "$@" --last 1 2>/dev/null || true
}

# rec_metrics_text -> exposition text of the recommender (via the managed port-forward).
rec_metrics_text() {
  rec_ensure >/dev/null 2>&1 || return 1
  curl -fsS --max-time 10 "http://127.0.0.1:${REC_PORT}/metrics" 2>/dev/null
}
# rec_metric <name-without-prefix> [label=value ...] -> summed value, "0" when the series is
# absent, empty when the recommender cannot be reached.
rec_metric() {
  local name="jvm_vpa_recommender_$1" text v
  shift
  if ! text="$(rec_metrics_text)"; then
    log "WARN  recommender metrics unreachable"
    return 0
  fi
  v="$(printf '%s\n' "$text" | helper metric "$name" "$@" 2>/dev/null || true)"
  printf '%s' "${v:-0}"
}
rec_decisions_total() { rec_metric decisions_total "reason=$1"; }
rec_errors_total() { rec_metric errors_total "type=$1"; }
rec_last_success() { rec_metric last_success_timestamp_seconds; }

# ------------------------------------------------------------------------------ stability

# Fingerprint of everything that must NOT change in a quiet system: memory target and the pod set.
state_fingerprint() {
  printf '%s|%s' "$(vpa_get target_mem_b)" "$(pods_tsv | awk -F'\t' '{printf "%s:%s:%s;", $1, $3, $4}')"
}
# wait_stable <quiet-seconds> <timeout-seconds>: the fingerprint is unchanged for the whole
# quiet period and all replicas are Ready.
wait_stable() {
  local need="$1" timeout="$2" start="$SECONDS" last="" since="$SECONDS" fp
  log "WAIT  stable state for ${need}s (timeout ${timeout}s)"
  while :; do
    fp="$(state_fingerprint)"
    if [ "$fp" != "$last" ]; then
      last="$fp"
      since="$SECONDS"
    fi
    if [ $((SECONDS - since)) -ge "$need" ] && pods_healthy; then
      log "OK    stable for ${need}s | $(brief_state)"
      return 0
    fi
    if [ $((SECONDS - start)) -ge "$timeout" ]; then
      log "TIMEOUT waiting for a stable state | $(brief_state)"
      return 1
    fi
    sleep "$POLL"
  done
}

# Writes the baseline recommendation (the Deployment's own requests) into the VPA status and
# waits for the updater to roll the pods onto it. Used to start destructive scenarios from a
# known size. The recommender keeps running and continues from that value.
reset_baseline() {
  local mem cpu mem_b cpu_m lower upper patch
  mem="$(kg -n "$NS_APP" get deploy "$APP_DEPLOY" -o jsonpath='{.spec.template.spec.containers[?(@.name=="app")].resources.requests.memory}' 2>/dev/null)"
  cpu="$(kg -n "$NS_APP" get deploy "$APP_DEPLOY" -o jsonpath='{.spec.template.spec.containers[?(@.name=="app")].resources.requests.cpu}' 2>/dev/null)"
  mem_b="$(helper qty memory "${mem:-768Mi}")"
  cpu_m="$(helper qty cpu "${cpu:-100m}")"
  lower="$(calc0 "$mem_b * 0.9")"
  upper="$(calc0 "$mem_b * 1.25")"
  patch="$(printf '{"status":{"recommendation":{"containerRecommendations":[{"containerName":"app","target":{"cpu":"%sm","memory":"%s"},"lowerBound":{"cpu":"%sm","memory":"%s"},"upperBound":{"cpu":"%sm","memory":"%s"},"uncappedTarget":{"cpu":"%sm","memory":"%s"}}]}}}' \
    "$cpu_m" "$mem_b" "$cpu_m" "$lower" "$(calc0 "$cpu_m * 1.25")" "$upper" "$cpu_m" "$mem_b")"
  log "reset: writing baseline recommendation memory=$(fmt_mem "$mem_b") cpu=${cpu_m}m into the VPA status"
  kg -n "$NS_APP" patch vpa "$VPA_NAME" --subresource=status --type=merge -p "$patch" >/dev/null
}

# ------------------------------------------------------------------------------ snapshots

# snapshot [label]: dump the state to <run dir>/<label>/. Best effort, never fails, bounded.
snapshot() {
  local label="${1:-snap}" d
  d="${RUN_DIR}/${label}"
  mkdir -p "$d"
  log "snapshot ${label} -> ${d}"
  (
    set +e
    kg -n "$NS_APP" get vpa "$VPA_NAME" -o yaml >"${d}/vpa.yaml" 2>&1
    vpa_info >"${d}/vpa-normalised.txt"
    kg -n "$NS_APP" get pods -l "$APP_SELECTOR" -o wide >"${d}/pods.txt" 2>&1
    {
      echo "# name phase ready deleting created restarts req_cpu_m req_mem_b lim_cpu_m lim_mem_b last_reason last_exit"
      pods_tsv
    } >"${d}/pods-resources.tsv"
    kg -n "$NS_APP" get deploy "$APP_DEPLOY" -o yaml >"${d}/deployment.yaml" 2>&1
    kg -n "$NS_APP" get events --sort-by=.lastTimestamp 2>&1 | tail -n 60 >"${d}/events-demo.txt"
    kg -n kube-system get events --sort-by=.lastTimestamp 2>&1 | grep -i -E 'vpa|evict' | tail -n 40 >"${d}/events-vpa.txt"
    kc -n kube-system logs deploy/vpa-updater --tail=80 --request-timeout=30s >"${d}/updater.log" 2>&1
    kc -n "$REC_NS" logs "deploy/${REC_DEPLOY}" --tail=400 --request-timeout=30s >"${d}/recommender-raw.log" 2>&1
    helper logs --event container_decision --compact <"${d}/recommender-raw.log" | tail -n 40 >"${d}/recommender-decisions.txt"
    helper logs --level ERROR,WARNING --compact <"${d}/recommender-raw.log" | tail -n 40 >"${d}/recommender-problems.txt"
    rec_metrics_text | grep '^jvm_vpa_recommender_' >"${d}/recommender-metrics.txt" 2>&1
    {
      echo "# GC percent per pod (1m rate)"
      prom_vector 'sum by (pod)(100*rate(jvm_gc_pause_seconds_sum{namespace="demo"}[1m]))'
      echo "# live set bytes per pod"
      prom_vector 'max by (pod)(jvm_gc_live_data_size_bytes{namespace="demo"})'
      echo "# heap max bytes per pod"
      prom_vector 'max by (pod)(jvm_gc_max_data_size_bytes{namespace="demo"})'
      echo "# heap pool max (fallback) per pod"
      prom_vector 'max by (pod)(jvm_memory_max_bytes{namespace="demo",area="heap"})'
      echo "# cpu cores per pod (1m rate)"
      prom_vector 'sum by (pod)(rate(container_cpu_usage_seconds_total{namespace="demo",container="app"}[1m]))'
      echo "# working set bytes per pod"
      prom_vector 'max by (pod)(container_memory_working_set_bytes{namespace="demo",container="app"})'
      echo "# cfs throttled periods, increase 5m"
      prom_vector 'sum by (pod)(increase(container_cpu_cfs_throttled_periods_total{namespace="demo",container="app"}[5m]))'
      echo "# restarts"
      prom_vector 'max by (pod)(kube_pod_container_status_restarts_total{namespace="demo",container="app"})'
    } >"${d}/prometheus.txt" 2>&1
  ) >/dev/null 2>&1
  return 0
}

# ------------------------------------------------------------------------------ scenario setup

# record_preconditions: INFO lines describing the starting point (they end up in the summary).
record_preconditions() {
  info "precondition: VPA target" "memory=$(fmt_mem "$(vpa_get target_mem_b)") cpu=$(vpa_get target_cpu_m)m min=$(fmt_mem "$(vpa_min_memory)") max=$(fmt_mem "$(vpa_max_memory)")"
  info "precondition: pods" "$(pods_memory_report | tr '\n' ';')"
  info "precondition: recommender" "decisions_total(steady)=$(rec_decisions_total steady) errors_total(prometheus)=$(rec_errors_total prometheus)"
}

# settle <quiet-seconds> <timeout>: all replicas Ready, loads released, nothing changing.
settle() {
  if ! wait_until "all replicas Ready and none terminating" 900 pods_healthy; then
    precondition_failed "the demo app does not have its replicas Ready (run preflight.sh)"
  fi
  release_all_loads
  if ! wait_stable "$1" "$2"; then
    precondition_failed "the VPA target / pod set keeps changing; cannot start from a quiet state"
  fi
}
