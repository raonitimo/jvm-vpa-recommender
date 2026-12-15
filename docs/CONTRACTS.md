# Cross-component contracts

Everything that more than one component depends on: names, interfaces, PromQL,
decision semantics, and the amendments that refined them (kept in order as a design
log; where an amendment replaces an earlier rule, it says so). If a change deviates
from this file, update the file in the same pull request.

## Safety rule for the local lab

Developer machines usually have kubectl contexts for other, real clusters.
**Never run `kubectl`, `helm` or `kind` against anything but the local kind
cluster `vpa-lab`.** Use `hacking/kctl.sh` (wraps `kubectl` with
`KUBECONFIG=<repo>/hacking/.kubeconfig --context kind-vpa-lab`) and the same
kubeconfig for `helm`. Never touch `~/.kube/config`.

## Conventions

- English only: code, comments, docstrings, log messages, metric names and
  `help` text, docs, commit messages.
- Every source file starts with `SPDX-License-Identifier: AGPL-3.0-or-later`
  (comment syntax of the language). Copyright holder: Raoni Cambiaghi.
- Strict TDD per function: write the test, run it and SEE IT FAIL for the right
  reason, implement the minimum, see it pass, then refactor with tests green.
- `models.py` and `ports.py` are the shared vocabulary: change them deliberately, with the
  tests of every component that uses the changed type.

## Names

| Thing | Value |
|---|---|
| kind cluster / context | `vpa-lab` / `kind-vpa-lab` |
| App namespace | `demo` |
| App Deployment / Service / label | `demo-app` / `demo-app` / `app=demo-app` |
| App container name, port | `app`, `8080` |
| App image | `jvm-vpa-demo-app:dev` (loaded into kind, `imagePullPolicy: IfNotPresent`) |
| Prometheus | namespace `monitoring`, Service `prometheus`, port `9090` (URL `http://prometheus.monitoring.svc.cluster.local:9090`) |
| Recommender namespace / Deployment / SA | `jvm-vpa-recommender` / `jvm-vpa-recommender` / `jvm-vpa-recommender` |
| Recommender image | `jvm-vpa-recommender:dev` |
| Recommender name (in `spec.recommenders[].name`) | `jvm-vpa-recommender` |
| Recommender metrics / health | `:9102/metrics`, `:9102/healthz` (readiness), `:9102/livez` (liveness) |
| Host access to the app | kind `extraPortMappings` containerPort 30080 -> host 18080 by default, `HOST_PORT` overrides (NodePort Service `demo-app-nodeport`) |

## Demo app contract

- Spring Boot 3.x, Maven, built with `--release 21`, runs on Java 21.
- Actuator Prometheus endpoint: `GET /actuator/prometheus` on 8080.
- Micrometer metrics that MUST be exposed: `jvm_gc_pause_seconds_sum`,
  `jvm_gc_pause_seconds_count`, `jvm_gc_live_data_size_bytes`,
  `jvm_gc_max_data_size_bytes`, `jvm_memory_used_bytes{area}`.
- JVM flags (env `JAVA_TOOL_OPTIONS`, set in the Deployment, not hardcoded):
  `-XX:+UseG1GC -XX:InitialRAMPercentage=60 -XX:MaxRAMPercentage=60
  -XX:+ExitOnOutOfMemoryError -XX:+HeapDumpOnOutOfMemoryError`.
- Load endpoints (all `POST` unless noted, return JSON status):
  `/load/retain?mb=&objectKb=`, `/load/churn?mbPerSec=&seconds=`,
  `/load/release`, `/load/leak?mbPerMin=` (and `/load/leak/stop`),
  `/load/native?mb=`, `GET /load/status`, `/load/cpu?cores=&seconds=`.
  Retained objects must be SMALL (default 1 KiB) to avoid G1 humongous
  allocations.

## Prometheus scrape contract

Every app metric scraped from pods in namespace `demo` MUST carry the labels
`namespace`, `pod` and `container` (from Kubernetes service discovery
relabeling). cAdvisor metrics (`container_cpu_usage_seconds_total`,
`container_memory_working_set_bytes`) and kube-state-metrics
(`kube_pod_container_status_restarts_total`,
`kube_pod_container_status_last_terminated_reason`) must be available with the
usual `namespace`, `pod`, `container` labels.

## PromQL contract

Let `NS` be the namespace, `PODS` the regex `pod1|pod2|...` (regex-escaped),
`C` the container name, `W` the GC window in seconds, `N` the number of windows.

- GC percent of window k (k = 0 newest): evaluate at `now - k*W`
  `100 * max(sum by (pod)(rate(jvm_gc_pause_seconds_sum{namespace="NS",pod=~"PODS",container="C"}[W])))`
  (the metric is split by `gc`, `action` and `cause`, so it must be summed per pod
  first; `max` is then the worst pod). Result ordered OLDEST -> NEWEST.
- Live set: `max(jvm_gc_live_data_size_bytes{...})`.
  Heap max: `max(jvm_gc_max_data_size_bytes{...})`.
  Both instant queries at `now`.
- CPU samples: range query over `cpu_lookback_seconds`, step
  `cpu_step_seconds`, of
  `sum(rate(container_cpu_usage_seconds_total{namespace="NS",pod=~"PODS",container="C"}[1m]))`
  divided by the pod count at each step is NOT required: pool the per-pod
  series instead (`sum by (pod)`), flatten all points into `cpu_samples_cores`.
- OOMKills in lookback L:
  `sum(increase(kube_pod_container_status_restarts_total{namespace="NS",pod=~"PODS",container="C"}[L]) * on(namespace,pod,container) group_left kube_pod_container_status_last_terminated_reason{reason="OOMKilled"})`
  (value rounded to int; the metric names must be verified against the real
  kube-state-metrics output in the cluster during integration).
- Empty result == no data (not an error). HTTP/transport/status!=success ==
  `PromError`.

## Engine contract

```python
# jvm_vpa_recommender/engine.py
def decide(
    signals: ContainerSignals,
    policy: ContainerPolicy,           # already resolved for this container
    current: ContainerRecommendation | None,
    state: ContainerState,
    config: EngineConfig,
    now: float,
) -> Decision: ...
```

Baseline for a "step" (in this order): `current.target` -> `signals.current_requests`
-> `policy.min_allowed`. Pure function: no I/O, no clock, no globals.
Memory targets are rounded UP to `memory_granularity_bytes`; CPU to
`cpu_granularity_cores`. Everything is clamped to `policy.min_allowed` /
`policy.max_allowed` when present. `uncapped_target` is the value before
clamping. If the engine wants more memory than `max_allowed`, reason
`CAPPED_AT_MAX` is included. `lower_bound`/`upper_bound` derive from the target
using `lower_bound_factor`/`upper_bound_factor` (also clamped).

`jvm_vpa_recommender/units.py`: `parse_cpu(str) -> float`, `parse_memory(str) ->
float`, `format_cpu(float) -> str` (millicores, e.g. `250m`),
`format_memory(float) -> str` (exact integer bytes as a plain number string is
acceptable; Kubernetes accepts it), all raising `ValueError` on bad input.

`jvm_vpa_recommender/config.py`: `load_config(path: str | None) -> AppConfig`
(YAML, every field optional, unknown keys rejected, environment overrides
`JVM_VPA_PROMETHEUS_URL`, `JVM_VPA_PROMETHEUS_TOKEN`, `JVM_VPA_LOG_LEVEL`,
`JVM_VPA_DRY_RUN`), with validation (see `models.EngineConfig` fields: e.g.
`gc_low_percent < gc_high_percent`, `prometheus.gc_windows >=
engine.gc_windows_required`, positive steps, ...). Raises `ConfigError`.

## Observability contract

Prometheus metrics (prefix `jvm_vpa_recommender_`), implementing
`ports.RecommenderMetrics`, with its own `CollectorRegistry` (injectable for
tests): `loop_duration_seconds` (histogram), `loop_total{result}`,
`last_success_timestamp_seconds`, `recommendation{vpa,container,resource,bound}`
(`bound` in target|lower|upper|uncapped; CPU in cores, memory in bytes),
`observed_gc_percent{vpa,container}`, `observed_live_set_bytes{vpa,container}`,
`decisions_total{vpa,container,resource,reason}`,
`prom_query_duration_seconds{query}` (histogram), `errors_total{type}`,
`vpa_targets`, `build_info{version}`.
`jvm_vpa_recommender/logging_setup.py`: `configure_logging(level: str)` (JSON
lines to stdout: `ts`, `level`, `logger`, `event`, plus arbitrary structured
fields) and `log_event(logger, level, event, **fields)`.
HTTP server for `/metrics` and `/healthz` (health: loop heartbeat is recent).

## Public class and function names

| Module | Public API |
|---|---|
| `config` | `ConfigError(Exception)`, `load_config(path: str \| None) -> AppConfig` |
| `prom_client` | `PromClient(config: PrometheusConfig, metrics: RecommenderMetrics \| None = None, session: requests.Session \| None = None)` implementing `ports.MetricsSource` |
| `kube_client` | `KubeClient(core_v1, apps_v1, custom_objects, patch_status_subresource: bool = True)` implementing `ports.KubeApi`; `build_kube_client(patch_status_subresource: bool = True) -> KubeClient` (in-cluster config when `KUBERNETES_SERVICE_HOST` is set, kubeconfig otherwise) |
| `metrics` | `PrometheusRecommenderMetrics(registry: CollectorRegistry \| None = None)` implementing `ports.RecommenderMetrics` |
| `http_server` | `start_observability_server(port: int, registry: CollectorRegistry, is_healthy: Callable[[], bool]) -> handle` where `handle.shutdown()` stops it; serves `/metrics` and `/healthz` (200 healthy / 503 not) |
| `logging_setup` | `configure_logging(level: str) -> None`, `log_event(logger, level, event, **fields) -> None` |
| `engine` | `decide(...)` (see above) |
| `loop` | `Recommender(config: AppConfig, kube: KubeApi, source: MetricsSource, metrics: RecommenderMetrics, decide=engine.decide, clock=time.time)` with `run_once() -> None`, `run_forever(stop: threading.Event) -> None`, `is_healthy() -> bool` |
| `main` | `main(argv: list[str] \| None = None) -> int` (`--config PATH`; SIGTERM/SIGINT stop cleanly) |

`KubeClient.patch_status_subresource`: whether the recommendation is written
through the `/status` subresource (`patch_namespaced_custom_object_status`) or
the main object. The right value for the installed VPA CRD is recorded in
`docs/INFRA-FINDINGS.md`; `main` reads it from the environment variable
`JVM_VPA_PATCH_STATUS_SUBRESOURCE`, default `true`.

## Decision semantics the engine must implement (precise)

Per call, for the controlled resources of `policy`:

Memory (uses and updates `state`; CPU never touches `state`):
1. No GC windows AND no OOM events -> keep memory unchanged, `NO_DATA`.
2. `oom_kill_events > 0` -> candidate = baseline * `oom_bump_factor`, `OOM_BUMP`.
   Bypasses warm-up; honours `cooldown_seconds`.
3. Otherwise, if `youngest_pod_age_seconds < warmup_seconds` -> keep, `WARMUP`.
4. Otherwise, if `now - state.last_change_at < cooldown_seconds` -> keep, `COOLDOWN`.
5. Otherwise, if at least `gc_windows_required` windows exist and the newest
   `gc_windows_required` are ALL `> gc_high_percent` ->
   candidate = baseline * (1 + `scale_up_step`), `SCALE_UP_GC`.
6. Otherwise, if the newest `gc_windows_required` are ALL `< gc_low_percent`,
   `live_set/heap_max < scale_down_max_live_set_ratio`, and
   (`last_change_at` is None or `now - last_change_at >= scale_down_cooldown_seconds`)
   -> candidate = baseline * (1 - `scale_down_step`), `SCALE_DOWN`.
7. Otherwise -> keep, `STEADY`.
Round the candidate (up to granularity), clamp to min/max (adding
`CAPPED_AT_MAX` if max clamped an increase). If the final value differs from
the baseline, update state (`last_change_at=now`, direction up/down).

CPU: no samples -> keep, `NO_DATA`; else
`target = percentile(samples, cpu_percentile) * cpu_headroom` (linear
interpolation percentile, stdlib only), rounded up, clamped, `CPU_TRACKING`.

A returned `recommendation` always carries every controlled resource that has
a known value (use the baseline for a kept resource). If nothing is known and
nothing changed, `recommendation` is `None`.

## Amendment 1 (2026-12-07): live set as an early-warning signal

Measured on the real app (G1, fixed 512 MiB heap): GC time stays below ~1% until the
live set passes ~90% of the heap, then explodes (5.9% at 95%, 55.8% at 97%). GC % alone
reacts too late, so the live set ratio is added as a second scale-up trigger and as the
basis for sizing. `models.py` already contains the new fields (`live_set_bytes_windows`,
`Reason.SCALE_UP_LIVE_SET`, `EngineConfig.live_set_high_ratio/live_set_target_ratio/
max_up_step_factor`, `PrometheusConfig.live_set_source`; defaults changed: GC window 60 s,
OOM lookback 900 s).

### PromQL for the live-set windows

For window k (k = 0 newest), evaluate at `now - k*W` with the same windows as the GC percent:
- `live_set_source = "gauge"`: `max(jvm_gc_live_data_size_bytes{namespace="NS",pod=~"PODS",container="C"})`
- `live_set_source = "heap_min"`: `max(min_over_time(sum by (pod)(jvm_memory_used_bytes{area="heap",namespace="NS",pod=~"PODS",container="C"})[Ws:15s]))`
  (a subquery: the minimum of the total heap used over the window approximates the live
  set without depending on a GC event).
Windows with no data are dropped from the LEFT, exactly like the GC windows.
`ContainerSignals.live_set_bytes` is the newest value. Add the query name `live_set_windows`
for the duration metric. `KubeClient` gains an optional `metrics: RecommenderMetrics | None`
argument and calls `metrics.inc_error("config")` when it skips a malformed VPA.
`inc_error` accepts one more type: `internal`.

### Memory decision, steps 5 and 6 replaced

Let `N = gc_windows_required`, `heap_max = signals.heap_max_bytes`,
`live_ratio[k] = live_set_bytes_windows[k] / heap_max` (undefined if `heap_max` is missing
or 0), and `request_mem = signals.current_requests[MEMORY]` when known.
`heap_fraction = heap_max / request_mem` (None when either is unknown).

5. Scale up if at least N windows exist and the newest N satisfy, independently:
   (a) GC: all `gc_percent > gc_high_percent`  -> reason `SCALE_UP_GC`;
   (b) LIVE: all `live_ratio > live_set_high_ratio` -> reason `SCALE_UP_LIVE_SET`.
   Candidates: GC -> `baseline * (1 + scale_up_step)`. LIVE -> if `heap_fraction` is
   known, `newest_live / live_set_target_ratio / heap_fraction`, else
   `baseline * (1 + scale_up_step)`. When both fire, take the larger. The final value is
   at least `baseline * (1 + scale_up_step)` and at most `baseline * max_up_step_factor`
   (then rounded and clamped to min/max as before, `CAPPED_AT_MAX` included).
   If both triggers fire, both reasons are reported.
6. Scale down if the newest N windows satisfy all `gc_percent < gc_low_percent` AND all
   `live_ratio < scale_down_max_live_set_ratio` (unknown live data blocks the scale down),
   plus the existing cooldown rule. Candidate = `max(baseline * (1 - scale_down_step),
   proportional)` where `proportional = newest_live / live_set_target_ratio /
   heap_fraction` when `heap_fraction` is known (never shrink below what the live set
   needs). If the final value is not below the baseline (pinned by min_allowed or by the
   proportional floor) the reason is `STEADY`, not `SCALE_DOWN`, and state is untouched.

## Amendment 2 (2026-12-07): findings from the first integration run

`models.py` now has `Reason.PENDING_ROLLOUT`.

### Engine
- Step 1 (`NO_DATA`) fires only when there are NO GC windows, NO live-set windows and
  NO OOM events (today live-set windows alone are ignored).
- New step between warm-up and cooldown: if `current` is known, `signals.current_requests`
  has MEMORY, and `abs(current.target[MEMORY] - signals.current_requests[MEMORY]) >
  memory_granularity_bytes`, the previous recommendation has not reached the pods yet
  (the VPA updater replaces pods one per cycle). Keep memory unchanged with reason
  `PENDING_ROLLOUT`. This does NOT apply to the OOM bump (step 2), which keeps its
  current behaviour. Purpose: stop repeated proportional scale-ups from compounding
  while pods still carry the old request.

### Clients
- A live-set sample `<= 0` or NaN is "no data" (the Micrometer gauge reads 0 until the
  first old-generation collection): drop it for both `live_set_source` values, using
  the same drop-from-the-left rule, and never fabricate values.
- `http_server`: a client closing the connection early (kubelet probe timeouts)
  raises `BrokenPipeError` / `ConnectionResetError`; handle them quietly (DEBUG
  `log_event`, no traceback on stderr).

## Amendment 3 (2026-12-07): heap OutOfMemoryError as a signal; lab profile

Experiment C showed that with `-XX:+ExitOnOutOfMemoryError` a heap OOME terminates the
container with reason `Error` and exit code 3, which kube-state-metrics can count, so
`ContainerSignals.oome_events` becomes real. `models.py` has `Reason.OOME_BUMP`.

### Engine
`oome_events > 0` behaves exactly like `oom_kill_events > 0` (step 2: candidate =
baseline * `oom_bump_factor`; bypasses warm-up; honours `cooldown_seconds`; not blocked
by `PENDING_ROLLOUT`) but reports `Reason.OOME_BUMP`. If both counters are positive, one
bump is applied and BOTH reasons are reported (`OOM_BUMP` first). `NO_DATA` also counts
`oome_events` as data.

### Lab profile
The production defaults (cooldown 900 s, scale-down cooldown 3600 s) make end-to-end
scenarios too slow. A lab profile of the recommender config and of the VPA updater flags
lives in `hacking/lab/` and is applied only by `make lab-tune`.

## Amendment 4 (2026-12-07): decisions taken from docs/EXPERIMENTS.md

Source of truth for every PromQL below: `docs/EXPERIMENTS.md` (verified in the real
cluster). Where this text and that document differ, the document wins.

### Defaults and queries
- `PrometheusConfig.live_set_source` default is now `"heap_min"` (models.py already
  changed). It MUST be gated: a window yields a live-set sample only if at least one GC
  ran in it (`... and on(pod) (increase(jvm_gc_pause_seconds_count{...}[Ws]) > 0)`, exact
  text in EXPERIMENTS.md, Experiment A recommendation). Windows without a GC are
  dropped from the LEFT like any other missing window. `"gauge"` stays selectable.
  Rationale: the Micrometer gauge reads 0 or goes stale (9 minutes after a release),
  and ungated `heap_min` reads high on an idle pod because garbage is never collected.
- OOMKill count: replace the contract query by the verified subquery form
  `sum(sum_over_time(((restarts - restarts offset 1m) * on(namespace,pod,container)
  group_left kube_pod_container_status_last_terminated_reason{reason="OOMKilled",...})
  [Ls:1m]))` with `L = oom_lookback_seconds` (exact text in EXPERIMENTS.md, experiment B2).
  Round to an int.
- Heap OOME count (`ContainerSignals.oome_events`): the verified `and on(...)` form on
  `kube_pod_container_status_last_terminated_exitcode == 3` (experiment C). Add query
  names `oom_kills` (existing) and `oome_events` for duration metrics. Never use
  `increase(...) * ... == 3` (returns 3x).
- Results lag 1-2 minutes; that is accepted.

### Demo app sizing
Real finding: the Spring Boot demo uses ~150 MiB of non-heap memory, so with a 512 MiB
limit and `MaxRAMPercentage=70` (heap ~360 MiB) retaining 300 MiB OOMKills the container in
~30 s instead of producing GC pressure. The lab app moves to: memory request = limit =
768Mi, `-XX:MaxRAMPercentage=60 -XX:InitialRAMPercentage=60` (heap ~460 MiB),
`-XX:MaxDirectMemorySize=256m`, VPA memory `maxAllowed` 2Gi (minAllowed 384Mi).

## Amendment 5 (2026-12-07): CPU dead band

`EngineConfig.cpu_change_threshold` (default 0.15, valid in [0, 1), 0 disables). When the
CPU target computed from usage differs from the baseline (current target, else request) by
less than this fraction, the engine keeps the baseline and reports `Reason.STEADY` instead of
`CPU_TRACKING`. Found in the lab: without it the p90-based target moved every loop, and
every move re-published bounds and pod evictions.

CPU also honours `warmup_seconds` (reason `warmup`, held while the youngest pod is younger) and
`cooldown_seconds` (reason `cooldown`), but only when a baseline exists. The CPU cooldown uses its
own clock, `ContainerState.cpu_last_change_at`, so a CPU change never delays a memory decision.
Lab finding: without this every restart produced a start-up CPU spike, a new CPU change and
another restart.

`cpu_settle_seconds` is the length of the usage window that must lie entirely after warm-up: CPU
is held (reason `warmup`) until `youngest_pod_age_seconds >= warmup_seconds + cpu_settle_seconds`.
Holding only until age >= window was not enough: the window then covered the pod's whole life,
including the JVM start-up CPU burst, and the p90 alternated between 0.19 and 0.05 cores.

## Amendment 6 (2026-12-14): bounds keep stale pods evictable during a rollout

`ContainerSignals.min_requests` (smallest request across pods; filled by the loop next to
`current_requests`, the largest). For MEMORY the bounds exclude a request different from the target
on every loop, not only on the loop that decides the change: `upper < max request` when it is above
the target, `lower > min request` when it is below. Found in S3: after the first pod was replaced the
decision became `steady`, the bounds went back to 0.9x-1.25x the target, the other pod (1152Mi vs
target 1040Mi) fell inside them and was never evicted.

## Amendment 7 (2026-12-14): liveness is separate from readiness

`/healthz` (readiness) is red when no iteration succeeded for 3 intervals, e.g. while Prometheus is
down. `/livez` (liveness) stays green while the loop keeps finishing iterations, successful or not
(`Recommender.is_alive`: last finished iteration within `max(10 x interval, 120 s)`). The Deployment
uses `/livez` for the liveness probe. Found in S6: with the liveness probe on `/healthz` the kubelet
restarted the recommender every ~2 minutes during a Prometheus outage, which fixes nothing and
drops the in-memory cooldown state.
