<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
# End-to-end scenarios (S1-S9)

The scenarios drive the real demo app in the local kind cluster `vpa-lab`, let the real
recommender and the real VPA updater react, and assert on what happens (VPA status, pods,
recommender logs and metrics, Prometheus). They are plain bash plus a small Python helper
(`hacking/e2e/helpers.py`); no `jq` is needed.

**Every cluster call goes through `hacking/kctl.sh`** (repo-local kubeconfig, context
`kind-vpa-lab` only). Nothing here touches any other kubeconfig or context.

## How to run

```sh
make lab-tune                      # lab-speed recommender config + VPA updater flags (once)
hacking/e2e/preflight.sh           # read-only readiness checks
hacking/e2e/run_all.sh             # preflight + S1 S2 S3 S5 S9 S4 S6 S7 S8 + final report
hacking/e2e/run_all.sh S2 S3       # a subset (always executed in the safe order)
hacking/e2e/s2_retain.sh           # one scenario on its own
hacking/e2e/reset.sh               # back to the Deployment's own sizing (768Mi / 100m)
make e2e ARGS="S1 S8"              # same as run_all.sh
make lab-untune                    # restore the production config and the stock updater flags
```

Run `run_all.sh` only when nothing else is using the cluster: the scenarios generate load,
scale Prometheus to zero (S6) and kill containers (S4, S5, S9).

Exit code: 0 only if every assertion of every selected scenario passed.

### Lab profile (`make lab-tune`)

| Setting | Lab | Production default | Why |
|---|---|---|---|
| `interval_seconds` | 15 | 60 | fast loop |
| GC / live-set windows | 3 x 60 s | 3 x 60 s | unchanged |
| `engine.cooldown_seconds` | 120 | 900 | |
| `engine.scale_down_cooldown_seconds` | 300 | 3600 | |
| `engine.warmup_seconds` | 90 | 300 | |
| `prometheus.oom_lookback_seconds` | 300 | 900 | |
| `prometheus.cpu_lookback_seconds` | 300 | 3600 | **deviation from the brief**: with 1 h of samples a few minutes of CPU burn never reaches the p90 (S7) |
| updater `--updater-interval` | 15s | 1m | faster eviction cycles |

Files: `hacking/lab/recommender-config.lab.yaml` (ConfigMap with the same name/key as the
production one, so it replaces it), `hacking/lab/updater-tune.sh` (`apply | restore | show`,
appends/removes exactly the lab flag with a JSON patch and fails loudly, printing the pod
logs, when the updater does not come back Ready). `make lab-untune` re-applies
`deploy/recommender/configmap.yaml` and removes the flags.

## Scenarios

| # | Script | What it asserts | Why | Duration |
|---|---|---|---|---|
| preflight | `preflight.sh` | cluster reachable through kctl; 2 Ready replicas; VPA has a recommendation, `Recreate`, `RequestsAndLimits`, recommender `jvm-vpa-recommender`; Prometheus healthy and scraping app, cAdvisor, kube-state-metrics, recommender; recommender Running with the lab profile (ConfigMap, measured loop interval <= 20 s, fresh `last_success`); updater and admission controller Ready, updater has the 3 lab flags; per-pod load API reachable | fail fast instead of failing 20 minutes into S2 | 1 min |
| S1 | `s1_idle.sh` | after a quiet period, 8 minutes without load: memory target never changes, CPU target takes at most 2 distinct values, no pod replaced or restarted, no `scale_up_*`/`scale_down`/`oom*`/`capped_at_max` reason, counters unchanged, the recommender kept deciding | no flapping | 12-18 min |
| S2 | `s2_retain.sh` | retain ~85% of each pod's real heap (from `/load/status` `heapMaxBytes`, 1 KiB objects) + light churn (20 MiB/s, kept alive for the whole scenario: the gated heap_min live-set source needs a GC in every 60 s window and a pure retain allocates nothing); heap_min live ratio > 80% on each old pod; memory target rises by 1.2x-1.5x; `scale_up_live_set` and/or `scale_up_gc` logged and counted; updater replaces pods with at most one unavailable at a time; new pods: request == limit > old request, no CPU limit, heap max larger (> 1.15x); the same data re-applied to the new pods gives a live ratio < 80%; then 150 s of stability | the full scale-up loop, including the "new JVM starts empty" effect | 15-25 min |
| S3 | `s3_release.sh` | prime (retain 55% + churn) then release with churn kept running (the gated heap_min needs GC activity to show the live set dropping); target drops by one small step (ratio >= 0.85), not below `minAllowed` nor the proportional floor; `scale_down` logged and counted; pods replaced, request == limit == target, no CPU limit | scale-down is conservative and size-aware | 10-20 min |
| S5 | `s5_oomkill.sh` | reset to the Deployment sizing; heap ~85% (resident thanks to churn) + off-heap buffers up to the 256 MiB cap; the container is OOMKilled (reason `OOMKilled`, exit 137); `oom_bump` logged and counted; first bump ~1.5x the baseline (>= 1.45x), <= `maxAllowed`; pods come back with request == limit == bumped target | OOMKill is its own signal, not GC pressure | 12-20 min |
| S9 | `s9_oome.sh` | reset; retain ~85% of the heap, then +24 MiB per call beyond the cap with no off-heap use; the JVM exits with reason `Error`, exit code 3 (not OOMKilled); `oome_bump` logged and counted, no `oom_bump`; first bump >= 1.45x baseline, <= `maxAllowed`; pods come back with request == limit == target | heap OutOfMemoryError is a separate signal (`ExitOnOutOfMemoryError`) | 10-18 min |
| S4 | `s4_leak.sh` | leak re-armed on every Ready pod (recreated pods start clean); the target reaches `maxAllowed`; `capped_at_max` logged at WARNING and `decisions_total{reason="capped_at_max"}` increases; for 2 more minutes the target stays at max (2Gi); no recommendation or pod request above max was ever seen | the cap is honoured | 25-60 min |
| S6 | `s6_prometheus_down.sh` | Prometheus at 0 replicas for 180 s: VPA recommendation unchanged (every sample), `errors_total{type="prometheus"}` grows, an ERROR/WARNING log mentions it, `last_success_timestamp` stops advancing; after the restore: Prometheus answers, `last_success` advances, errors stop growing, memory target unchanged. Replicas are always restored (exit trap) | fail-safe behaviour | 8-10 min |
| S7 | `s7_cpu.sh` | 1 core burn per pod (re-armed every poll): CPU target >= max(2x, 400m); target ~ p90 x 1.15 compared with the recommender's own logged `cpu_percentile_cores` (or == `maxAllowed`); pods get the larger CPU request; no pod has a CPU limit; `container_cpu_cfs_throttled_periods_total` increase <= 5 (skipped with a note if the metric is absent) | CPU follows usage and is never limited | 10-20 min |
| S8 | `s8_limits_premise.sh` | VPA `RequestsAndLimits`; Deployment has no CPU limit; every pod has memory limit == request and no CPU limit (A: as is; B: after a forced +/-64 MiB recommendation written into the VPA status and rolled by the updater) | design premise 3 on the real app | 5-12 min |

Expected total for `run_all.sh`: about **2.5 to 3 hours** (S4 dominates; S9 adds 10-18 min; S4 now climbs 768Mi -> 2Gi).

### Order and state

S1 S2 S3 S5 S9 S4 S6 S7 S8. The VPA recommendation persists between scenarios, so each scenario
starts with `settle`: replicas Ready, loads released, nothing changing for 60-150 s. S5 and S9 (and
S4 when the target is already above 75% of max) call `reset_baseline`, which writes the
Deployment's own requests into the VPA status so the memory limit is small enough to be
OOMKilled / OOME / climb in a bounded time. All sizes are read from the live data (Deployment requests, VPA min/max, `heapMaxBytes`, `jvm_gc_max_data_size_bytes`), not hard-coded. `reset.sh` does the same on demand.

Pods are replaced by the updater during most scenarios, so pod names are re-resolved on every
use; per-pod loads use a short-lived `kubectl port-forward pod/<name>` per call (the NodePort
`BASE_URL` would hit a random pod; only preflight probes it).

## Reading the snapshots

Every scenario writes `hacking/e2e/runs/<timestamp>-<scenario>/` (add `hacking/e2e/runs/` to
`.gitignore`; the e2e work does not own that file). `run_all.sh` adds
`<timestamp>-run_all/` with `report.txt` and the console log of each step.

| File | Content |
|---|---|
| `scenario.log` | everything the scenario printed (`PASS`/`FAIL`/`INFO`, waits, observations) |
| `results.tsv` | one row per assertion: `PASS|FAIL|INFO`, description, evidence |
| `result` | `PASS` or `FAIL` |
| `<label>/` | one snapshot (`start`, `loaded`, `target-raised`, ..., always `final`, also on failure/timeout) |

Inside a snapshot: `vpa.yaml` (raw), `vpa-normalised.txt` (bytes / millicores),
`pods.txt`, `pods-resources.tsv` (name phase ready deleting created restarts req_cpu_m
req_mem_b lim_cpu_m lim_mem_b last_reason last_exit), `deployment.yaml`,
`events-demo.txt`, `events-vpa.txt` (evictions), `updater.log`, `recommender-raw.log`,
`recommender-decisions.txt` (compact `container_decision` lines: GC windows, live ratios,
reasons, previous/new target), `recommender-problems.txt` (ERROR/WARNING),
`recommender-metrics.txt` (`jvm_vpa_recommender_*`) and `prometheus.txt` (GC %, live set, heap
max, CPU, working set, throttling and restarts per pod).

Start with `results.tsv` for the FAIL rows, then `recommender-decisions.txt` to see what the
engine decided and why, then `events-vpa.txt` / `updater.log` if pods were not replaced.

## Findings worth knowing

- **Scale-down eviction.** The updater evicts a pod when its request is outside the published
  `[lowerBound, upperBound]`. The recommender forces the current request outside the bounds
  whenever it wants a change (including a 10% scale-down), so the stock outside-bounds path
  applies it. The lab therefore leaves `--in-recommendation-bounds-eviction-lifetime-threshold`
  and `--pod-update-threshold` at their defaults; an earlier lab profile lowered them, which
  turned tiny in-bounds CPU target jitter into 34 pod evictions in 20 minutes (S1 failure).
  `engine.cpu_change_threshold` (dead band, default 0.15) removes that jitter at the source.
- **OOM lookback vs cooldown.** The lab uses `oom_lookback_seconds: 300` with
  `cooldown_seconds: 120` (CONTRACTS.md recommends them equal). If the OOMKilled pod stays
  around longer than the cooldown, a second 1.5x bump for the same kill is possible. S5 judges
  the first bump only (it polls every 5 s) and reports the rest.
- **Prometheus history is lost on restart** (emptyDir), so after S6 the recommender sees no
  GC/live-set data for a few minutes (`no_data`, memory unchanged) and CPU starts from fresh
  samples. S7 waits for cAdvisor data first.
- **Live-set source is the gated heap_min** (Amendment 4, `docs/EXPERIMENTS.md` A). The gauge is
  0 or stale; ungated heap_min reads high on an idle pod. A window yields a sample only if a GC ran
  in it. Consequences for the scenarios: a pure retain produces no samples, so S2 (and S5/S9 for
  their heap fill) run a light churn; after a release (S3) heap_min only drops once G1 starts a
  concurrent cycle, which the churn triggers. `lib.sh` `live_set_of` uses the same gated query
  (`live_set_gauge_of` is diagnostics only).

## Memory arithmetic at the lab sizing (768Mi limit, heap 60%, direct cap 256m)

Measured non-heap (metaspace, code cache, threads) is about 150 MiB (`EXPERIMENTS.md`). Heap max is
60% x 768 = ~460 MiB. The scripts recompute these from the live pod and abort (precondition) when the
premise does not hold.

- **S5 (OOMKill):** heap 85% (~392 MiB) is fully resident once churn touches the young regions
  (<= 460 MiB). Resident set ~ 460 + 150 = 610 MiB, plus up to 256 MiB direct = ~866 MiB > 768 MiB.
  The limit is crossed after ~160 MiB (worst case ~226 MiB if only the retained 392 MiB were
  resident) of direct buffers, which fits in the 256 MiB cap. A heap OOME cannot come first: only 85%
  of the heap is retained. Fallback: if no kill after 256 MiB of direct memory, retain up to 92% of the
  heap. The precondition requires `limit - heap - 150MiB < 256MiB` and `> 0`.
- **S9 (heap OOME):** direct memory is never touched. The heap is filled to 85% and then retained in
  24 MiB calls past the cap. At the OOME the resident set is at most 460 (heap) + 150 (non-heap) =
  ~610 MiB < 768 MiB, i.e. 158 MiB of margin, so the JVM throws `OutOfMemoryError: Java heap space`
  and `ExitOnOutOfMemoryError` ends the container (reason `Error`, exit 3) before the kernel can
  OOMKill it. Precondition: `heap + 150MiB < limit`. Caveat: the heap dump (~460 MiB into `/dumps`)
  charges reclaimable page cache to the container.

## Assumptions NOT verified without the cluster

These were written without running anything against the cluster. Check them on the first real run
(a failure of the related assertion most likely points here, not at the recommender).

1. VPA 1.8.1 updater accepts `--updater-interval` (name from `docs/INFRA-FINDINGS.md`, not from the binary), and the
   Deployment is `kube-system/vpa-updater` with a container called `updater` (the script falls
   back to container 0). A rejected flag makes `make lab-tune` fail with the pod logs.
2. A forced-outside-bounds change (S3) is evicted by the stock updater within a few 15 s cycles.
3. The recommender's log field names used by the scenarios: `container_decision` with `reasons`
   (`{"memory": [...]}`), `live_set_bytes`, `heap_max_bytes`, `cpu_percentile_cores`,
   `current_requests` (`{"memory": <bytes>}`), `level` WARNING for `capped_at_max`. Taken from
   `loop.py`, not from a live log.
4. `last_success_timestamp_seconds` is NOT updated on an iteration where Prometheus failed, and
   a Prometheus outage is counted as `errors_total{type="prometheus"}` (from reading `loop.py` and
   `classify_error`; not executed).
5. S2 relies on the gated heap_min live-set windows: whether 20 MiB/s of churn gives a young GC in
   EVERY 60 s window on an 85%-full heap, and whether the exact PromQL text in `live_set_of` matches
   the recommender's (EXPERIMENTS.md gives the gate but not the final text), is unmeasured. When no GC has
   happened, `jvm_gc_max_data_size_bytes` is absent; `heap_max_of` falls back to
   `max(jvm_memory_max_bytes{area="heap"})` assuming the old-gen pool max equals the heap max.
6. S5/S9: the non-heap footprint is ~150 MiB at 768Mi (measured at 512Mi in EXPERIMENTS.md; it may
   differ with a bigger heap). S5 then needs ~160-226 MiB of direct memory to cross the limit; S9 stays
   ~158 MiB under it. If S9 ends with `OOMKilled 137` the margin was lost (heap dump page cache, larger
   non-heap); if S5 ends with `Error 3` the heap filled first. The demo manifest must really carry
   `MaxRAMPercentage=60`, `MaxDirectMemorySize=256m`, 768Mi (applied by the integrator, not by these scripts).
   Also unverified: that a retain call that triggers the OOME simply fails the HTTP request while the JVM exits.
7. `container_cpu_cfs_throttled_periods_total` is exposed by this cAdvisor for containers without
   a CPU limit (otherwise S7 records an INFO and skips). `kubectl --subresource=status` patches
   (verified in INFRA-FINDINGS) are used for the forced recommendations in S8 and `reset_baseline`.
8. `kubectl port-forward` exits when its pod goes away (the managed Prometheus/recommender
   forwards are re-created by `pf_ensure` when the health check fails; a stale-but-alive forward is
   also replaced). `svc/` forwards bind to one backing pod.
9. Timings (detection takes at least 3 windows = 3 min after the load, plus the 15 s loop and the
   15 s scrape, plus pod start of 30-60 s) are estimates; the timeouts in each script have a
   2x-3x margin but were not measured. Every `wait_until` prints its elapsed time: use those to
   tighten them.
10. The memory limit after VPA admission is exactly the request in bytes (INFRA-FINDINGS saw
    `300Mi` == `300Mi`; the recommender writes plain byte strings, normalised by `helpers.py`).
11. The kind nodes have room for the larger pods (S4 goes up to 2Gi x 2 replicas); a pending
    pod would show up as `pods_match_target` timing out.

## Results (2026-12-14, kind lab, VPA 1.8.1, 6 CPU / 12 GiB Colima VM)

All nine scenarios pass. They were run in several rounds because the first runs exposed real
defects and test-harness bugs, all fixed (see `docs/CONTRACTS.md` amendments 5-7).

The run directories named below are local evidence (git-ignored, not in the repository). Run the
scenarios yourself to regenerate them; each writes one under `hacking/e2e/runs/`.

| Scenario | Result | Run dir (hacking/e2e/runs/) |
|---|---|---|
| S1 idle | PASS 11/11 | 20261207-195108-s1_idle |
| S2 retain | PASS 15/15 | 20261214-111351-s2_retain |
| S3 release | PASS 8/8 | 20261214-114936-s3_release |
| S4 leak | PASS 7/7 | 20261214-120700-s4_leak |
| S5 oomkill | PASS 8/8 | 20261214-115610-s5_oomkill |
| S6 prometheus down | PASS 12/12 | 20261214-130449-s6_prometheus_down |
| S7 cpu | PASS 5/5 | 20261214-125914-s7_cpu |
| S8 limits premise | PASS 11/11 | 20261214-123913-s8_limits_premise |
| S9 oome | PASS 9/9 | 20261214-120202-s9_oome |

Defects found by the lab and fixed in the recommender:

1. **CPU target jitter** caused pod restarts: CPU now has a dead band (`cpu_change_threshold`), honours
   warm-up and its own cooldown, and waits `warmup_seconds + cpu_settle_seconds` so the usage window
   holds no start-up samples (amendment 5).
2. **Stale pods never replaced** after a scale-down: bounds now keep every request different from the
   target outside the range on every loop (`min_requests`, amendment 6).
3. **Liveness restarted the pod during a Prometheus outage**: new `/livez`, separate from the
   readiness `/healthz` (amendment 7).

Harness fixes: lab updater no longer lowers the in-bounds eviction flags, demo CPU baseline is
100m (= minAllowed), S6 forwards to the pod instead of the Service, S7 checks the decision that
produced the change.

Environment note: running two other kind clusters in the same Colima VM at 4 CPU / 8 GiB
overloaded it (load > 160) and invalidated runs; 6 CPU / 12 GiB was enough for all three. The experiments of
`docs/EXPERIMENTS.md` ran with vpa-lab alone on 4 CPU / 8 GiB (load average < 5).
