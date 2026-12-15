# Real-cluster experiments (kind `vpa-lab`, 2026-12-07)

Three experiments on the live lab to settle (A) which live-set source the recommender should
use, (B) whether the OOMKill PromQL of `docs/CONTRACTS.md` is correct, and (C) how to count
heap `OutOfMemoryError` events. All times are UTC. Raw samples were kept outside the repo
(scratch CSV/log files); the numbers below are copied from them.

## Method and caveats

- kubectl only through `hacking/kctl.sh`. The stock recommender stayed untouched. The
  `jvm-vpa-recommender` and the `vpa-updater` Deployments (recorded: 1 replica each) were scaled to 0 for
  the whole session and restored at the end; `demo-app` (2 replicas) ran with 1 replica during most of it.
- Prometheus through `port-forward svc/prometheus 19090:9090`; load through `port-forward pod/<name>`
  to the `/load/*` endpoints (a NodePort request would hit a random replica).
- Experiment A sampled every 15 s: three instant queries (exact text below) plus `/load/status`
  (`retainedBytes`, `heapUsedBytes`) and, in a second loop, the app's own `/actuator/prometheus`. The three
  queries are the ones of the contract (Amendment 1):
  - gauge: `max(jvm_gc_live_data_size_bytes{namespace="demo",pod="P",container="app"})`
  - heap_min: `max(min_over_time(sum by (pod)(jvm_memory_used_bytes{area="heap",namespace="demo",pod="P",container="app"})[60s:15s]))`
  - gc%: `100*max(sum by (pod)(rate(jvm_gc_pause_seconds_sum{namespace="demo",pod="P",container="app"}[60s])))`
- **The environment was hostile.** The Colima VM (4 CPU, 8 GiB) was shared with other kind
  clusters; load average reached 100-150, which caused kube-scheduler and kube-state-metrics crash loops,
  probe timeouts (demo pods restarted 4-6 times), Prometheus restarts (data gaps) and one stall of about 45
  minutes. Four runs of A were discarded for that reason. The results below come from runs made on a
  quiet VM, and B and C events were cross-checked against Prometheus history afterwards. When the other
  clusters were stopped the load fell below 5.
- **Finding about the lab app itself.** In the real `demo-app` pod (512 Mi request = limit, heap about 360 MiB)
  retaining 300 MiB (83 % of the heap) is not survivable: the cgroup limit is reached first and the container is
  OOMKilled (seen on `demo-app` at 20:46:43 and on the other replica at 18:52 with 280 MiB + churn). The
  non-heap part (metaspace, code cache, threads, direct buffers) is about 150 MiB, so heap > about 70 % of
  the limit leaves no headroom. Consequently the full A series (which needs 300 MiB retained) was run on a
  throwaway pod `gc-lab`: same image and flags as the demo app (G1, `ExitOnOutOfMemoryError`,
  `MaxDirectMemorySize=128m`) but `MaxRAMPercentage=35` with a 1 GiB limit, which gives the same heap
  (about 360 MiB, `heapMaxBytes` 377487360) with room for the non-heap part. B and C used another throwaway pod
  (`restart-lab`, 512 Mi, `MaxRAMPercentage=40`, `MaxDirectMemorySize=256m`) plus the real `demo-app` pod. Both
  throwaway pods were deleted.

## Experiment A: live-set source

Pod `gc-lab`, run started 20:52:45, one sample per 15 s. Phase commands (all `POST`):
idle 2 min; `retain?mb=100` (20:54:45); `retain?mb=100` again (200 MiB, 20:57:45); again (300 MiB, 21:00:46);
`churn?mbPerSec=200&seconds=170` (21:03:46, retained 300 MiB kept); `release` (21:06:46); idle (21:09:46).
Phases 3 min each (idle 2 min). "Steady" is the value in the last minute of the phase. Heap max 360 MiB.

| Phase | Real live set (app) | gauge (MiB) | heap_min (MiB) | gc% (max / steady) | Heap used (MiB) |
|---|---|---|---|---|---|
| idle | 0 | 0 | 30-33 | 0 / 0 | 28-39 |
| retain 100 | 100 | **0** | 126-128 | 0.16 / 0 | 127-133 |
| retain 200 | 200 | **0** | 238-241 | 0.34 / 0 | 234-247 |
| retain 300 (83 %) | 300 | **0** | 344-348 | 0.12 / 0 | 341-353 |
| + churn 200 MiB/s | 300 | 320.4 (from the first sample, <= 15 s) | 350 -> 321-323 | 1.46 / 1.46 | 325-348 |
| release | 0 | **320.5 (stale)** | 321-335 | 1.44 / 0.03 | 323-339 |
| idle again (3 min) | 0 | **320.5 (stale)** | 321-332 | 0 / 0 | 325-338 |

The same run on the real 512 Mi `demo-app` pod (before it was OOMKilled at the 300 MiB step) matched:
gauge 0 at 100 and 200 MiB (once it showed a stale 17.2 or 122.1 left by earlier runs), heap_min 124-131 and
234-240 MiB, gc% below 0.5.

Staleness (time from the load change to the source reflecting it):

| Source | Retain up | Churn / GC pressure | Release |
|---|---|---|---|
| gauge | **never** (stays 0, even at 83 % of the heap, until a GC marking cycle happens) | <= 15 s after churn started it jumped to 320 | **never within 9 min**; keeps the last value (320) |
| heap_min | 60-75 s (the 60 s window must be entirely above the old floor; it moved from 37 to 126 between t=45 s and t=60 s of the phase, same at 200 and 300) | follows used heap, converges to 321-323 within about 75 s | **does not fall**: 321-335 MiB for 6+ min |
| gc% | n/a (does not see the live set until about 90 %) | 1.3-1.5 % while churning | back to about 0 within 45 s of release |

Does the gauge stay at 0 or stale? Both. It is 0 until the first old-generation collection/marking cycle
(`jvm_gc_live_data_size_bytes` is only updated after a major collection, with G1: after the concurrent cycle), so with
a stable, never-collected retained set it stays 0 even at 83 % of the heap. Once a cycle ran it keeps that value
until the next one, which never came during idle (stale at 320 MiB for 9 minutes after the data was released).

Does heap_min falsely read high because of garbage? Yes, in one specific situation, and the table shows it:
after `release` the 300 MiB are unreachable but live in the old generation. A young GC does not reclaim them and
G1 only starts the next marking cycle when allocation pushes occupancy past the IHOP threshold. With no
allocation (idle) there is no GC at all (`increase(jvm_gc_pause_seconds_count[60s])` was 0 in every window
from 21:07 to 21:12), so `min_over_time(heap used)` stays at 321-335 MiB = 89-93 % of the heap while the true live
set is near 0. `heap_min` is therefore an upper bound of the live set, equal to it only after a collection. During
the retain phases there was nearly no garbage (the live set is the heap), so heap_min tracked reality within
2-8 MiB, and during churn it dropped from 350 to 321 as young GCs ran, matching the gauge (320.4).
Consequence if heap_min is used naively: an idle pod that once held a lot of data would look like "live set above
`live_set_high_ratio`" and trigger `SCALE_UP_LIVE_SET` without any real pressure. The error direction for scale
down is safe (it blocks it).

Recommender-window view (instant queries at `phase_end - k*60 s`, k = 4 ... 0, oldest -> newest, 60 s windows
as in the loop):

| Phase end | gauge (MiB) | heap_min (MiB) | gc% |
|---|---|---|---|
| idle | -, -, 0, 0, 0 | -, -, 23, 30, 34 | 0, 0, 0 |
| retain 100 | 0, 0, 0, 0, 0 | 30, 34, 126, 126, 128 | 0.0, 0.0, 0.0, 0.2, 0.0 |
| retain 200 | 0, 0, 0, 0, 0 | 126, 128, 234, 238, 242 | 0.2, 0.0, 0.0, 0.0, 0.0 |
| retain 300 | 0, 0, 0, 0, 0 | 238, 242, 340, 344, 349 | all 0.0 |
| churn | 0, 0, 320, 320, 321 | 344, 349, 327, 321, 323 | 0.0, 0.0, 1.3, 1.4, 1.4 |
| release | 320, 321, 321, 321, 321 | 321, 323, 331, 335, 321 | 1.4, 1.4, 0.0, 0.0, 0.0 |
| idle again | 321 x5 | 334, 321, 323, 328, 332 | 0 x5 |

What the engine would see: with `gauge` the windows are 0 (dropped by Amendment 2) for the whole retain ramp, i.e.
no `live_set_bytes_windows` at all, hence no early warning; the 83 % live set is only visible after something
forces a GC. With `heap_min` the newest three windows already read 340-349 MiB (94-97 % of 360) at the end of
the retain 300 phase, i.e. the early warning fires about 2 minutes after the data was retained, although GC
% is 0.0 the whole time. (The 97 % comes from heap used including about 10-20 MiB of young garbage; the true live set is
83 %.)

### Recommendation for A

- Default `live_set_source = "heap_min"`. The gauge is blind exactly in the case the early warning exists for (a
  growing/retained live set before the first major GC) and stale in the opposite one; heap_min needs no GC event and
  reacts in 60-75 s.
- heap_min needs a safeguard against the false-high case: accept a heap_min window as a live-set sample only
  if the pod really collected garbage in that same window, e.g. gate it with
  `... and on(pod) (increase(jvm_gc_pause_seconds_count{namespace="NS",pod=~"PODS",container="C"}[Ws]) > 0)`
  (sum per pod first). Checked on this run: the gate is 0 in all idle/retain/release/idle windows but one,
  and about 600 in all churn windows. It would have dropped the stale 321-335 MiB readings after the release.
  Caveat: it also hides the retain-only ramp (no GC during the three retain phases). If that case must keep
  warning, apply the gate only to scale up decisions of reason `SCALE_UP_LIVE_SET` when the ratio is >
  `live_set_high_ratio` and gc% is below `gc_low_percent` (i.e. "high live set, no GC activity": require two
  consecutive windows and do not step more than `scale_up_step`). This second variant is a suggestion; only the gate
  query itself was measured here. Not tested against the engine.
- The gauge is only worth keeping as an optional cross-check (`min(gauge, heap_min)` when gauge > 0), with the
  caveat that it is stale after a release. It must not be the default.
- Separate hazard found: for a container whose heap is more than about 70 % of its memory limit (like the lab
  default 70 % of 512 Mi) a live set of 80 % of the heap OOMKills the container before the live-set trigger can
  help (the pod died within about 30 s of retaining 300 MiB). The engine's `max_up_step_factor`/`oom_bump_factor` path
  is the only protection there.

## Experiment B: OOMKill metric staleness

### B1 events (real genuine kills)

Pod `demo-app-...-r6p4c` (512 Mi) and throwaway `restart-lab` (512 Mi, heap 40 %). Genuine OOMKill produced with
`retain?mb=280` + `churn?mbPerSec=300` on the demo pod (cgroup `memory.current` reached 512 MiB; no native call was
needed) and, on `restart-lab`, `retain?mb=120` + `native?mb=250` + `churn?mbPerSec=300&seconds=30`
(heap + direct buffers). Confirmed with `describe pod`: `Last State: Terminated, Reason: OOMKilled, Exit Code: 137`.
cAdvisor `container_oom_events_total` was not used (infra measured it at 0).

kube-state-metrics series (from Prometheus history, 15 s scrape; times are when the new value was first scraped):

`demo-app-...-r6p4c`:

| Time | Event | restarts_total | last_terminated_reason | exitcode |
|---|---|---|---|---|
| 18:53:00 | OOMKill (term. 18:52:18) | 1 | OOMKilled | 137 |
| 18:54:30 | `kubectl exec ... kill 1` (SIGTERM) | 1 -> 2 at 18:54:45 | **Error** (replaced) | 143 |
| 19:03:30 | SIGKILL of the JVM from the node (`kill -9 1` from inside the container is ignored by PID 1) | 2 -> 3 at 19:04:00 | Error | **137** |
| 19:04:45 | OOMKill (retain 450 MiB) | 3 -> 4 at 19:05:30 | **OOMKilled** (replaced again) | 137 |

`restart-lab` (ground truth, 15-minute lookback):

| Time | Event | restarts_total | reason | exitcode |
|---|---|---|---|---|
| 19:20:15 | heap OOME | 1 | Error | 3 |
| 19:21:45 | SIGTERM | 2 | Error | 143 |
| 19:23:00 | OOMKill | 3 | OOMKilled | 137 |
| 19:26:15 | heap OOME | 4 | Error | 3 |
| 19:28:45 | OOMKill | 5 | OOMKilled | 137 |
| 19:31:00 | SIGKILL from the node | 5 (-> 6 at 19:36:15) | Error | 137 |

Observations:
1. **The hypothesis is right**: kube-state-metrics rewrites `last_terminated_reason` and `last_terminated_exitcode` on every
   termination (the OOMKilled series disappears and the `Error` one appears, and the other way round). A later non-OOM
   restart is NOT labelled OOMKilled. The old series' "stale until the next termination" is only true while no other
   termination happens.
2. **But the contract's query still miscounts**, for a different reason. It multiplies `increase(restarts_total[L])`
   (all restarts in the lookback, of any cause) by the CURRENT reason. Measured with `L = 15m`:

   | Time | True OOMKills in 15 min | Contract query (sum) |
   |---|---|---|
   | 19:05:45, demo pod (3 other causes in the window) | 2 | **4.04** |
   | 19:22:53, restart-lab (OOME + SIGTERM + OOM) | 1 | **3.01** |
   | 19:28:51, restart-lab (2 OOME, 1 SIGTERM, 2 OOM) | 2 | **5.02** |
   | 19:31 and later, after a final non-OOM restart | 2 | **no result (0)** |

   So it over-counts when several restarts of mixed causes happen in the lookback and the last one is an OOM
   (false counts are all attributed to OOM), and it under-counts (0) when an OOM is followed by any other restart.
   The scenario "non-OOM restart alone is counted as OOM" does not happen (second row of the first table: query empty
   right after the SIGTERM).
3. `restarts_total` lags the termination: reason/exitcode change at the next scrape, but the counter increments only when the
   kubelet starts the new container: 15 s normally, up to 5 min in CrashLoopBackOff (19:31:00 -> 19:36:15). Do
   not assume the two move together.
4. **Exit code 137 alone is ambiguous**: a plain SIGKILL (not an OOM) shows reason Error, exit 137. A PromQL on
   `exitcode == 137` over-counts; use the reason for OOM.
5. Tooling note: `* on(...) (exitcode == 3)` returns `restarts * 3` (the comparison keeps the right-hand value);
   use `and on(...)` instead (see C).

### B2 candidate queries and results (`restart-lab`, same moments)

Let `sel = namespace="NS",pod=~"PODS",container="C"` and `R = kube_pod_container_status_restarts_total{sel}`.

| Name | Query | Result when truth was 2 OOMKills + 2 other restarts (19:30:54) |
|---|---|---|
| contract | `sum(increase(R[15m]) * on(namespace,pod,container) group_left kube_pod_container_status_last_terminated_reason{reason="OOMKilled"})` | 5.02 before the last restart, nothing after it: wrong |
| timestamp | `count((time() - kube_pod_container_status_last_terminated_timestamp{sel} < 900) and on(namespace,pod,container) kube_pod_container_status_last_terminated_reason{reason="OOMKilled",sel})` | 1 (binary per container) |
| **subquery** | the recommended one below | **2** (also 1 during the minute or two before the second increment became visible) |

Recommended (verified) query for `oom_kill_events`, lookback `L` = `oom_lookback_seconds` (900), per-minute step:

```
sum(sum_over_time(((kube_pod_container_status_restarts_total{namespace="NS",pod=~"PODS",container="C"} - kube_pod_container_status_restarts_total{namespace="NS",pod=~"PODS",container="C"} offset 1m) * on(namespace,pod,container) group_left kube_pod_container_status_last_terminated_reason{reason="OOMKilled",namespace="NS",pod=~"PODS",container="C"})[900s:1m]))
```

Why it is right: every minute it computes the exact number of restarts of that minute (counter minus itself one minute
earlier, no `increase()` extrapolation, no gap between windows) and keeps it only if the termination reason at
that moment is OOMKilled. A restart is therefore attributed to the reason that was current when it was counted, and
older OOMKills are not lost when a later non-OOM restart changes the reason. Round the result to an integer
(extrapolation noise was 1.00-1.05 in the logs of the contract query; this one returned exact 1.0 and 2.0). Limits: (a)
up to about 1-2 min of latency (the newest subquery step and the restart counter lag, see point 3); (b) two
terminations inside one minute are attributed to the later reason; (c) counts only pods in `PODS`, so an OOM
kill of a pod that VPA already replaced is not seen (the replacement has a fresh counter); (d) with
`restartPolicy: Never` pods there is no restart counter.
If only "was there an OOM in the lookback" is needed (the engine only tests `> 0`) the cheaper timestamp query
is adequate, but it forgets an OOM if another termination follows within the lookback, so prefer the subquery.

## Experiment C: heap OutOfMemoryError

Throwaway `restart-lab` (heap 206 MiB), `POST /load/retain?mb=400` at 19:19:40 (a single call is allowed; the retain cap
is 4096 MiB). On the real 512 Mi demo pod this does not work: a retain of 450 MiB OOMKilled the container (19:04:27)
before the heap was exhausted, because the cgroup limit is hit first (see caveats), so a heap OOME needs headroom
(here 512 Mi limit with a 40 % heap).

Evidence (`kubectl logs --previous`):
```
java.lang.OutOfMemoryError: Java heap space
Dumping heap to /dumps/java_pid1.hprof ...
Heap dump file created [232107977 bytes in 2.591 secs]
Terminating due to java.lang.OutOfMemoryError: Java heap space
```
`lastState.terminated`: `exitCode: 3, reason: Error` (finished 19:19:55). kube-state-metrics (first scrape 19:20:15):
`restarts_total 1`, `last_terminated_reason{reason="Error"} 1`, `last_terminated_exitcode 3`. A second heap OOME
(19:24:59) reproduced it. Your expectation (`Error`, exit code 3) is correct. Exit code 3 is not produced by
anything else in this image (SIGTERM is 143, SIGKILL/OOMKill 137, a clean exit 0).

PromQL tests (`restart-lab`, L = 15 m):

| Form | Result at 19:28 (true heap OOMEs in the window: 2; other restarts: 3) |
|---|---|
| `increase(R[15m]) * on(...) group_left () (kube_pod_container_status_last_terminated_exitcode{sel} == 3)` | **wrong** (comparison keeps the value 3: result = 3 * increase; and the same stale-attribution flaw as B) |
| `sum(increase(R[15m]) and on(namespace,pod,container) (kube_pod_container_status_last_terminated_exitcode{sel} == 3))` | 4.14 (all 4 restarts were counted because the last termination was an OOME): wrong |
| `count((time() - kube_pod_container_status_last_terminated_timestamp{sel} < 900) and on(namespace,pod,container) (kube_pod_container_status_last_terminated_exitcode{sel} == 3))` | 1 (binary) |
| **subquery with `and`** | **2** (1 once the first OOME left the 15 min window at 19:36) |

Final tested PromQL for `ContainerSignals.oome_events`:

```
sum(sum_over_time(((kube_pod_container_status_restarts_total{namespace="NS",pod=~"PODS",container="C"} - kube_pod_container_status_restarts_total{namespace="NS",pod=~"PODS",container="C"} offset 1m) and on(namespace,pod,container) (kube_pod_container_status_last_terminated_exitcode{namespace="NS",pod=~"PODS",container="C"} == 3))[900s:1m]))
```

`and on(...)` keeps the left-hand value (the per-minute restart delta) and filters by the exit code, so no
multiplication by 3 happens. Same latency and limits as the OOMKill query. Exit code 3 is the JVM's
`ExitOnOutOfMemoryError` code; it depends on that flag being set (it is in the contract JVM flags). Note the OOME
leaves a heap dump of about the heap size in `/dumps` (232 MiB here): clean it when testing on a disk-constrained
VM.

## Conclusions

1. **A.** Default `live_set_source = "heap_min"` with a GC-activity safeguard; the gauge reads 0 until a marking
   cycle (blind at 83 % retained) and stays stale after a release (320 MiB for 9 min). heap_min reflects a change in
   60-75 s and falsely reads 89-93 % after a release on an idle pod (uncollected old-generation garbage); it is an upper bound.
2. **B.** kube-state-metrics does replace the reason on every termination, so the feared "later non-OOM restart counted
   as OOM" is not real. The contract query is still wrong (it counts every restart in the lookback when the last
   one was an OOM: 3-5x over-count, and 0 if an OOM is followed by another restart). Use the subquery delta form.
3. **C.** Heap OOME gives `reason=Error`, `exitcode=3`; count it with the same subquery and `and on(...) (exitcode == 3)`;
   never multiply by the comparison.

Suggested contract changes (not applied, this file is the only one written): replace the OOMKill query of
`docs/CONTRACTS.md` with the subquery form; add the `oome_events` query; set the `live_set_source` default to
`heap_min`; document that `restarts_total` can lag the reason by up to 5 min.

## Cleanup performed

Throwaway pods `restart-lab` and `gc-lab` deleted; `/load/release` sent to the demo pod; `demo-app` scaled back to 2,
`vpa-updater` and `jvm-vpa-recommender` back to 1 replica each (all verified Running); port-forwards killed.
Because of the instability the demo pod `demo-app-6d5c9cf6fc-frzsm` shows 6 restarts (probe timeouts and
the OOMKills above); the other replica is new.
