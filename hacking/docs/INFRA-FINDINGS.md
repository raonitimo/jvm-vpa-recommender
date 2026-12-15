# Infrastructure findings (verified on the live `vpa-lab` cluster, 2026-12-07)

## What is installed

| Component | Version | Where |
|---|---|---|
| kind cluster `vpa-lab` | kind v0.32.0, nodes `kindest/node:v1.35.5` (1 control-plane + 1 worker) | `hacking/cluster/kind-config.yaml` |
| metrics-server | v0.9.1 (`--kubelet-insecure-tls` patched in) | `kube-system` |
| kube-state-metrics | v2.20.0 (trimmed RBAC/resources) | `monitoring` |
| Prometheus | v3.16.0, 15s scrape, 6h retention, emptyDir | `monitoring`, Service `prometheus:9090` |
| VPA (recommender, updater, admission-controller) | **1.8.1** (tag `vertical-pod-autoscaler-1.8.1`) | `kube-system` |

Bring-up from scratch: `make -C hacking cluster-up infra-up` (needs internet; `openssl` for the VPA admission cert).
`up.sh` takes `HOST_PORT` (default 18080) for the NodePort host mapping. 18080 rather than 8080 because 8080 is
the most likely port to be taken by another local service or kind cluster.

VPA `updateMode` values in the 1.8.1 CRD: `Off`, `Initial`, `Recreate`, `InPlaceOrRecreate`, `InPlace`, `Auto`
(`Auto` is deprecated upstream). Stock recommender defaults: `--storage=checkpoint`, metrics from metrics-server
(so metrics-server IS needed by the stock recommender), `--recommender-name=default`.

## (A) Is `status` a subresource? YES

```
$ kctl get crd verticalpodautoscalers.autoscaling.k8s.io -o jsonpath='{range .spec.versions[*]}{.name} served={.served} subresources={.subresources}{"\n"}{end}'
v1 served=true subresources={"status":{}}
v1beta2 served=false subresources={"status":{}}
```

Conclusion: `patch_status_subresource = true` (the default). A PATCH on the main object would silently ignore
`status`. Verified writing works: `kctl patch vpa exp --subresource=status --type=merge -p '{"status":{...}}'`
succeeded and the stock recommender did not overwrite it (see B/C).

## (B) `spec.recommenders` and the stock recommender: YES, ignored

The CRD has `spec.recommenders` ("empty or exactly one recommender"). Test in `vpa-experiment`: VPA `exp`
(`recommenders: [{name: jvm-vpa-recommender}]`) and control VPA `ctl` (no recommenders, `updateMode: Off`), both on
`pause` Deployments.

```
$ kctl -n vpa-experiment get vpa     # 2 minutes after creation
NAME   MODE       CPU   MEM     PROVIDED   AGE
ctl    Off        25m   250Mi   True       2m4s
exp    Recreate                            2m4s
```

`exp` status stayed empty; `ctl` received a recommendation. After we wrote a recommendation into `exp.status`
by hand it was never overwritten by the stock recommender (stayed intact for the 3+ minutes observed).

## (C) Updater + admission controller with a hand-written recommendation: YES

Setup: Deployment `exp`, 2 replicas, `registry.k8s.io/pause:3.10`, requests `cpu=50m, memory=100Mi`,
limits `memory=100Mi` (no CPU limit). VPA: `Recreate`, `RequestsAndLimits`, min 10m/50Mi, max 1/1Gi.
At 10:28:27 we wrote (via `--subresource=status`): target cpu 200m / mem 300Mi, lowerBound 180m/270Mi,
upperBound 220m/330Mi.

Observed:
- First pod evicted ~27 s later (13:28:54Z), second ~60 s after that (13:29:53Z): one pod per updater cycle
  (`--updater-interval` 1m, `--eviction-tolerance` 0.5 of 2 replicas = 1 at a time). Events `EvictedByVPA` / `EvictedPod`.
- Recreated pods: `{"limits":{"memory":"300Mi"},"requests":{"cpu":"200m","memory":"300Mi"}}`:
  new memory request AND limit = target (limit scaled proportionally, ratio 1), and **no CPU limit was invented**.
  This confirms the design premise of scenario S8.
- With 2 replicas the stock rule `--min-replicas=2` (default) is satisfied, so eviction proceeds; with 1 replica
  the updater would not evict (not tested, per the flag documentation).
- Once the pods sit at the target (inside [lowerBound, upperBound]) the updater logged
  `Not updating a short-lived pod, request within recommended range` and did nothing more.

Updater decision logic (and flags worth knowing for the lab):
- A pod is evicted when its request is OUTSIDE [lowerBound, upperBound] of the recommendation (this is why the
  recommender must publish sensible bounds: target +/- a margin). Inside the bounds the pod is left alone unless it
  has lived longer than `--in-recommendation-bounds-eviction-lifetime-threshold` (12h) AND the update priority exceeds
  `--pod-update-threshold` (0.1).
- `--evict-after-oom-threshold` (10m): pods that OOMed within this time of starting are evicted regardless.
- `--min-replicas` (2), `--eviction-tolerance` (0.5), `--eviction-rate-limit`/`--eviction-rate-burst`,
  `--updater-interval` (1m; lower it for faster lab cycles, e.g. 15s).
- PDBs are honoured through the Eviction API (the demo PDB allows 1 unavailable).
- `--use-admission-controller-status` (true): updater only evicts when the admission controller is healthy.

The `vpa-experiment` namespace was deleted afterwards.

## Verified Prometheus series (real output from this cluster)

Test pod in `demo` with 32Mi memory limit that gets OOMKilled repeatedly:

- `kube_pod_container_status_restarts_total{namespace,pod,container,uid}` exists (value 2 after two restarts).
- `kube_pod_container_status_last_terminated_reason{namespace,pod,container,uid,reason="OOMKilled"} 1` exists
  (label `reason`, value 1 while it is the last reason; the series only exists for the active reason).
- `kube_pod_container_status_last_terminated_exitcode{...} 137` exists.
- `kube_pod_container_status_terminated_reason{reason="OOMKilled"}` exists (current state only).
- cAdvisor `container_oom_events_total{namespace,pod,container,id,...}` exists but stayed **0** for the real OOMKill
  of the test pod (it is per container instance/cgroup `id`, and a recreated container starts a new series).
  Do NOT rely on it; use the kube-state-metrics pair.
- The contract's OOM query works as written: 
  `increase(kube_pod_container_status_restarts_total{...}[5m]) * on(namespace,pod,container) group_left kube_pod_container_status_last_terminated_reason{reason="OOMKilled"}`
  returned `2.058` (note: `increase` extrapolates, so the client must round, and `last_terminated_reason` stays
  OOMKilled until another termination, so a later non-OOM restart of the same container would be counted as OOM
  while the reason is still OOMKilled; the `uid` label is extra and harmless because of `on(...)`).
- cAdvisor series carry one series per container instance (`id` label): after a restart there are old and new
  series for the same pod/container until the old ones go stale (about 5 min). `sum(rate(...))` over them is still
  correct for CPU (the old one is flat), but `max(...)`/`count` of memory can briefly see both. Pod-level cgroup
  series (empty `container`) and the pause container (`POD`) are dropped at scrape time.
- App scrape (`job=demo-app`) series carry `namespace`, `pod`, `container` (verified with a test exporter).
  Prometheus 3 rejects targets that send no Content-Type; the demo jobs set
  `fallback_scrape_protocol: PrometheusText1.0.0` (the real Spring Boot endpoint sends a proper type anyway).

## Environment surprises

- The Colima Docker VM was shared with other kind clusters. Node boot failed silently
  ("could not find a log line that matches Reached target") until `fs.inotify.max_user_instances` was raised in the VM
  (`colima ssh -- sudo sysctl -w fs.inotify.max_user_instances=1024`; not persistent across a VM restart).
- Host port 8080 was already taken by another kind cluster (hence the 18080 default; see above).
- The Docker data disk (98 GB) was 100% full, so Prometheus crash-looped with "no space left on device".
  `docker builder prune -f` (9.6 GB of build cache) fixed it; 50 GB of unused images remain reclaimable.
- Docker Hub pulls from the VM intermittently time out (some resolved IPs are dead): retry.
- `~/.kube/config` checksum was identical before and after (sha1 1533168a...); only `<repo>/hacking/.kubeconfig` was written.
- `hacking/.cache/` (VPA release checkout used by `infra-up.sh`) and `hacking/.kubeconfig` are gitignored.
