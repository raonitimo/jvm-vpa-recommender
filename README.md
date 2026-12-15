# jvm-vpa-recommender

A Kubernetes [Vertical Pod Autoscaler](https://github.com/kubernetes/autoscaler/tree/master/vertical-pod-autoscaler)
custom recommender for **JVM workloads**. It sizes container **memory** from what the JVM
itself reports (GC time and live-set size) and container **CPU** from observed usage,
instead of from raw container memory usage.

> **Status: experimental.** Validated end to end on a local kind cluster with VPA 1.8.1 and a
> G1GC Spring Boot app (nine scenarios, see [`hacking/e2e/README.md`](hacking/e2e/README.md)). Not yet tried on a real
> cluster. It installs in `dry_run` mode (logs only); do not point it at production first.

## Why

The stock VPA recommender looks at memory *usage*. For a JVM, usage is almost always "the heap
the JVM was given", so recommendations chase the heap size upward
([kubernetes/autoscaler#5029](https://github.com/kubernetes/autoscaler/issues/5029)). The JVM
also sizes its heap at start-up and never adapts when the container limit changes, so a resize
only takes effect after a restart.

This recommender follows a different recipe:

- **Memory request = limit**, with the heap set as a percentage of the container memory
  (`-XX:MaxRAMPercentage`), so a restart with a new limit gives the JVM a proportionally new heap.
- **CPU: a request, no limit**, to avoid CFS throttling (which also stretches GC pauses and
  distorts the signal).
- Decisions come from two JVM signals: **GC time %** (pressure: the JVM is struggling) and
  **live set / max heap** (early warning: on G1 the GC time stays below ~1% until the live set
  passes ~90% of the heap and then explodes, so GC time alone reacts too late).
- OOM kills are tracked separately: they usually point to non-heap memory or a heap percentage
  that is too high, which more heap does not fix.

```
Prometheus  --->  recommender loop  --->  VPA status.recommendation  --->  VPA updater + admission controller
 (JVM, cAdvisor,   decide() per container   (target, lower/upper bound)        (evict out-of-bounds pods, resize)
  kube-state-metrics)
```

A VPA opts in with `spec.recommenders: [{name: jvm-vpa-recommender}]`. The stock recommender
ignores such VPAs and keeps handling all the others, so you can adopt this one workload by workload.

## Requirements

**Cluster**

- The VPA components (recommender, updater, admission controller) installed. Tested with
  **VPA 1.8.1**; the VPA must support `spec.recommenders`.
- **Prometheus** reachable from the recommender, scraping the three sources below. The
  recommender only reads from it; it needs no write access.

**Metrics** (all must carry the labels `namespace`, `pod` and `container`)

| Source | Metrics used |
|---|---|
| Your JVM app (Micrometer / Spring Boot Actuator `/actuator/prometheus`) | `jvm_gc_pause_seconds_sum`, `jvm_gc_pause_seconds_count`, `jvm_gc_max_data_size_bytes`, `jvm_memory_used_bytes{area="heap"}` |
| cAdvisor (kubelet) | `container_cpu_usage_seconds_total` (only if the recommender manages CPU, see below) |
| kube-state-metrics | `kube_pod_container_status_restarts_total`, `kube_pod_container_status_last_terminated_reason`, `kube_pod_container_status_last_terminated_exitcode` |

The reference scrape configuration is in
[`hacking/cluster/monitoring/prometheus.yaml`](hacking/cluster/monitoring/prometheus.yaml).

**Workloads you opt in**

- A JVM with a **fixed heap percentage** of the container memory, e.g.
  `JAVA_TOOL_OPTIONS=-XX:+UseG1GC -XX:InitialRAMPercentage=60 -XX:MaxRAMPercentage=60 -XX:+ExitOnOutOfMemoryError`.
  Leave room for non-heap memory (metaspace, code cache, threads, direct buffers: about
  150 MiB in the demo app), so a small container needs a lower percentage than a large one.
- **Memory `requests` equal to `limits`**, and **no CPU limit**.
- Validated with **G1GC** only.

## Install

The image is published, multi-arch (`linux/amd64`, `linux/arm64`) and public:
`ghcr.io/raonitimo/jvm-vpa-recommender`. The manifests pin it by digest, so you can install
straight from GitHub, with nothing to clone or build:

```sh
kubectl apply -k 'https://github.com/raonitimo/jvm-vpa-recommender/deploy/recommender?ref=main'
```

The shipped ConfigMap has **`dry_run: true`**: the recommender computes and logs every decision
but writes nothing to any VPA, so this is safe to try. It expects Prometheus at
`http://prometheus.monitoring.svc.cluster.local:9090`; **most clusters need a different URL**, so
clone the repository and edit the ConfigMap instead:

```sh
git clone https://github.com/raonitimo/jvm-vpa-recommender && cd jvm-vpa-recommender
$EDITOR deploy/recommender/configmap.yaml   # prometheus.url first; dry_run later; see "Configuration" below
kubectl apply -k deploy/recommender
```

To run your own build instead, push it to a registry your cluster can pull from and point the
manifests at it: `docker build -t REGISTRY/jvm-vpa-recommender:TAG recommender/ && docker push ...`, then
`(cd deploy/recommender && kustomize edit set image jvm-vpa-recommender=REGISTRY/jvm-vpa-recommender:TAG)`.

This creates the `jvm-vpa-recommender` namespace, a least-privilege `ClusterRole` (read VPAs,
pods and workloads; write only `verticalpodautoscalers/status`), the ConfigMap, a Service and a
single-replica Deployment. Run **exactly one replica**: the loop keeps state in memory and is
not leader-elected.

Check that it is up:

```sh
kubectl -n jvm-vpa-recommender logs deploy/jvm-vpa-recommender | tail
kubectl -n jvm-vpa-recommender port-forward deploy/jvm-vpa-recommender 9102 &
curl -s localhost:9102/metrics | grep ^jvm_vpa_recommender_
```

## Opt a workload in

Create (or edit) the VPA of the workload and name this recommender:

```yaml
apiVersion: autoscaling.k8s.io/v1
kind: VerticalPodAutoscaler
metadata:
  name: my-java-app
spec:
  targetRef:
    apiVersion: apps/v1
    kind: Deployment
    name: my-java-app
  recommenders:
    - name: jvm-vpa-recommender      # must match `recommender_name` in the config
  updatePolicy:
    updateMode: Recreate             # pods restart to apply a new size (see below)
  resourcePolicy:
    containerPolicies:
      - containerName: app
        controlledResources: [cpu, memory]
        controlledValues: RequestsAndLimits
        minAllowed: {cpu: 100m, memory: 384Mi}   # the recommender never goes below
        maxAllowed: {cpu: "2", memory: 4Gi}      # ...or above; hitting it is logged as capped_at_max
```

**Memory only.** If you already size CPU some other way (the stock recommender, an HPA, fixed
requests), let this one manage just memory with the standard VPA field:

```yaml
        controlledResources: [memory]    # CPU is not recommended, not queried, not touched
```

Per container, nothing else to configure. The recommender then neither queries cAdvisor nor
publishes a CPU target, and the VPA leaves the container's CPU alone. Note that a VPA that
names this recommender is not served by the stock one, so for CPU you would need a separate
mechanism (or leave CPU requests static).

**Try it safely first.** The shipped ConfigMap has `dry_run: true`: the recommender computes and
logs every decision (and exports its metrics) without writing anything to the VPA. Watch the
logs (`kubectl -n jvm-vpa-recommender logs deploy/jvm-vpa-recommender`); when the decisions look
right for your workload, set `dry_run: false` in the ConfigMap and restart the Deployment.

`Recreate` matters: the JVM does not resize its heap at runtime, so a new memory size only
takes effect when the pod is replaced. The VPA updater evicts a pod when its current request is
outside `[lowerBound, upperBound]`; the recommender deliberately publishes bounds that put stale
pods outside the range whenever it wants a change. Protect availability with a
`PodDisruptionBudget` and at least two replicas.

## Configuration

The recommender reads a YAML file (`--config PATH`, mounted from the ConfigMap in
`deploy/recommender/configmap.yaml`). **Every key is optional; unknown keys are rejected.**
[`deploy/recommender/config.example.yaml`](deploy/recommender/config.example.yaml) lists every
key with its default and a comment.

Overrides, in increasing priority: the file, environment variables
(`JVM_VPA_PROMETHEUS_URL`, `JVM_VPA_PROMETHEUS_TOKEN`, `JVM_VPA_LOG_LEVEL`, `JVM_VPA_DRY_RUN`),
command-line flags (`--dry-run`, `--log-level`).

The settings you will most likely touch:

| Key | Default | Meaning |
|---|---|---|
| `prometheus.url` | `http://prometheus.monitoring.svc.cluster.local:9090` | Where to query. Use `JVM_VPA_PROMETHEUS_TOKEN` for a bearer token. |
| `dry_run` | `false` (`true` in the shipped manifest) | Log decisions, never patch. |
| `interval_seconds` | `60` | Seconds between loop iterations. |
| `engine.gc_high_percent` | `5.0` | Scale **up** when GC time is above this in all of the newest windows. |
| `engine.gc_low_percent` | `1.0` | Scale **down** only when GC time is below this in all of the newest windows. |
| `engine.live_set_high_ratio` | `0.80` | Scale **up** early when live set / max heap is above this. |
| `engine.live_set_target_ratio` | `0.60` | When scaling up, size memory so live set / max heap comes back to this. |
| `engine.scale_up_step` / `max_up_step_factor` | `0.25` / `1.5` | Memory increase per GC-driven step, and the cap for one step. |
| `engine.scale_down_step` | `0.10` | Memory decrease per scale-down step (gentle on purpose). |
| `engine.oom_bump_factor` | `1.5` | Multiplier after an OOMKill. |
| `engine.cooldown_seconds` / `scale_down_cooldown_seconds` | `900` / `3600` | Minimum time between changes, and before a scale-down. |
| `engine.warmup_seconds` | `300` | Ignore GC signals while the youngest pod is younger than this. |
| `engine.cpu_percentile` / `cpu_headroom` | `90` / `1.15` | CPU request = percentile of usage x headroom. |
| `engine.cpu_change_threshold` | `0.15` | Keep the current CPU request unless usage moved it by this fraction (avoids restarts for noise). |
| `prometheus.live_set_source` | `heap_min` | `heap_min` (minimum heap used per window, gated on a GC having run) or `gauge` (`jvm_gc_live_data_size_bytes`). |

Windows are `prometheus.gc_window_seconds` (60) long and the engine needs
`engine.gc_windows_required` (3) agreeing windows before acting, so by default a GC problem must
persist for about three minutes before memory is raised.

## What it decides

Per VPA container, every iteration (the exact rules are in the docstring of [`engine.py`](recommender/src/jvm_vpa_recommender/engine.py)):

**Memory**

1. An **OOMKill** (or a JVM heap `OutOfMemoryError`) in the lookback window raises memory by
   `oom_bump_factor` immediately, bypassing warm-up.
2. Otherwise, during **warm-up** or **cooldown**, or while the previous recommendation is **not
   yet applied** to the pods, nothing changes.
3. If GC time **or** live-set ratio stays above its threshold for all the newest windows, memory
   is raised (sized to bring the live set back to the target ratio, capped per step).
4. If GC time is low **and** the live set is small for a long time, memory is lowered by one
   small step.
5. Otherwise it keeps the current value.

**CPU**: the request follows `percentile(usage) x headroom`, held while pods are warming up
(start-up bursts are not representative) and ignoring changes smaller than the dead band.

Every decision carries a **reason** (`scale_up_gc`, `scale_up_live_set`, `scale_down`,
`oom_bump`, `oome_bump`, `cpu_tracking`, `steady`, `warmup`, `cooldown`, `pending_rollout`,
`no_data`, `capped_at_max`), in the logs and in a metric label.

## Observability

- **Logs**: one JSON line per container per iteration (`event: container_decision`) with the
  inputs (GC % windows, live set, heap max, CPU percentile, OOM counts, pod ages), the
  thresholds in force, the decision, its reasons and the before/after values; plus
  `iteration_complete` and error events. Enough to answer "why did it do that?" from the logs alone.
- **Metrics** on `:9102/metrics`:

  | Metric | Labels | Meaning |
  |---|---|---|
  | `jvm_vpa_recommender_recommendation` | `vpa`, `container`, `resource`, `bound` (`target`, `lower`, `upper`, `uncapped`) | What was written to the VPA |
  | `jvm_vpa_recommender_decisions_total` | `vpa`, `container`, `resource`, `reason` | Decisions by reason |
  | `jvm_vpa_recommender_observed_gc_percent` | `vpa`, `container` | GC time % of the newest window |
  | `jvm_vpa_recommender_observed_live_set_bytes` | `vpa`, `container` | Live set it saw |
  | `jvm_vpa_recommender_errors_total` | `type` (`prometheus`, `kube_api`, `internal`) | Errors by origin |
  | `jvm_vpa_recommender_loop_total` / `_loop_duration_seconds` / `_last_success_timestamp_seconds` | `result` | Loop health |
  | `jvm_vpa_recommender_prom_query_duration_seconds` | `query` | Prometheus latency by query |
  | `jvm_vpa_recommender_vpa_targets`, `jvm_vpa_recommender_build_info` | | VPAs handled, version |

- **Health**: `:9102/healthz` is **readiness** (turns unready while Prometheus is unreachable);
  `:9102/livez` is **liveness** (the loop is still iterating). Do not use `/healthz` for
  liveness: a Prometheus outage must not restart the recommender. During an outage it keeps the
  current recommendations and reports `no_data` instead of guessing.

## Limitations

- Experimental: validated only on kind with VPA 1.8.1 and G1GC. Behaviour with other collectors
  (ZGC, Shenandoah, Parallel) is untested.
- Applying a memory change restarts the pods (`Recreate`). In-place resize is not used.
- Single replica, no leader election.
- A CFS-throttling signal is not used yet; CPU is sized from usage only.
- Needs Prometheus; without data it holds the current recommendation.

## Contributing

Contributions are welcome. Please read [`CONTRIBUTING.md`](CONTRIBUTING.md): it covers the
development setup, the test-first workflow and how to run the local lab. The lab
(kind cluster, demo app, load scripts and the end-to-end scenarios) lives in
[`hacking/`](hacking/README.md); the measurements behind the thresholds are in [`hacking/docs/`](hacking/docs/).

## License

[GNU Affero General Public License v3.0](LICENSE).
