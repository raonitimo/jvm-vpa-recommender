# Load scenarios

Bash + `curl` drivers for the demo app (`hacking/app/`). They are the building
blocks of the end-to-end scenarios (see `hacking/e2e/README.md`). S6 (Prometheus down) and S8 (limit
semantics) need no app load: they are cluster-side checks.

Every script is `set -euo pipefail`, shellcheck-clean, prints usage with
`--help`, and is configured through environment variables.

Common variables (see `lib.sh`):

| Variable | Default | Meaning |
|---|---|---|
| `BASE_URL` | `http://localhost:18080` | Demo app (kind maps NodePort 30080 to host 18080) |
| `PROM_URL` | unset | If set, each status print also shows the GC percent from Prometheus: `100*max(sum by (pod)(rate(jvm_gc_pause_seconds_sum{namespace="demo"}[2m])))` |
| `NAMESPACE` | `demo` | Namespace label used in that query |

The query sums the per-`gc`/`cause` series of each pod before taking the max
across pods. A plain `max(rate(...))` would only report the single busiest
series (for example young collections) and hide the total.

`lib.sh` is meant to be sourced; it provides `show_state`, `post`,
`measure_gc_percent` (GC percent sampled directly from the app, no Prometheus
needed), `wait_until_false` and friends.

| Script | Scenario | Purpose | Expected effect |
|---|---|---|---|
| `baseline.sh` | S1 | Observe the idle app. | GC percent about 0; recommendation must not change. |
| `ramp-retain.sh` | S2 | Retain memory in steps (with light background churn). | Live set grows, GC percent climbs as the heap fills; the recommender raises memory, the pod is recreated, `jvm_gc_max_data_size_bytes` grows, GC percent drops. Tune `STEP_MB`/`STEPS` to reach about 90-97% of the heap. |
| `churn.sh` | S1/S2 | Allocation pressure with no live set growth. | Cheap young collections: GC percent stays low unless the heap is nearly full. Shows that allocation rate alone must not trigger scale-up. |
| `release.sh` | S3 | Drop everything held, then watch. | Live set and GC percent fall; after the cooldown the recommender scales down in a small step. |
| `leak.sh` | S4 | Continuous leak. | Memory keeps being raised until `maxAllowed`, then `capped_at_max`; beyond that the pod dies and restarts clean. |
| `native-oom.sh` | S5 | Allocate off-heap memory step by step. | Heap stays healthy, container is OOMKilled (exit 137); the recommender must treat it as an OOM bump, not as GC pressure. Needs `-XX:MaxDirectMemorySize` above the headroom. |
| `cpu-burn.sh` | S7 | Burn N cores for a while. | CPU request rises towards percentile x headroom; no CPU limit, so no throttling. |

## Calibration numbers (local run)

Measured with the packaged jar, `-XX:+UseG1GC -Xmx512m -Xms512m`, 4-core host,
1 KiB retained objects. GC percent is `100 * delta(sum of jvm_gc_pause_seconds_sum) / wall seconds`:

| Situation | GC percent |
|---|---|
| Idle | 0.0 |
| Churn 200 MiB/s, live set ~0 | 0.5 |
| Churn 1000 MiB/s, live set ~0 | 0.4 |
| Live set 200 MiB (39% of heap) + churn 200 MiB/s | 1.1 |
| Live set 350 MiB (68%) + churn 200 MiB/s | 0.6 |
| Live set 430 MiB (84%) + churn 200 MiB/s | 0.9 |
| Live set 485 MiB (95%) + churn 200 MiB/s | 5.9 |
| Live set 485 MiB (95%) + churn 500 MiB/s | 9.1 |
| Live set 495 MiB (97%) + churn 200 MiB/s | 55.8 |

Takeaway: with G1 the GC percent stays flat until the live set reaches roughly
90% of the heap and then rises sharply, so thresholds around 5% (high) and 1%
(low) separate "healthy" from "starved" well, but the transition is steep.
