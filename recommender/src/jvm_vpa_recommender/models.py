# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared data model: the contract between the engine, the clients and the loop.

Units used everywhere inside the program:
  * CPU     -> cores (float), e.g. 0.25 == 250m
  * memory  -> bytes (float)
Conversion to/from Kubernetes quantity strings happens only at the edges
(``units`` module), never inside the engine.

All dataclasses are frozen: components exchange immutable values.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum


class Resource(StrEnum):
    CPU = "cpu"
    MEMORY = "memory"


class Reason(StrEnum):
    """Why the engine decided what it decided (also the ``reason`` metric label)."""

    SCALE_UP_GC = "scale_up_gc"  # GC time above the high threshold for N windows
    SCALE_UP_LIVE_SET = "scale_up_live_set"  # live set / heap above the high ratio for N windows
    SCALE_DOWN = "scale_down"  # GC time low and live set small for a long period
    OOM_BUMP = "oom_bump"  # container was OOMKilled recently
    OOME_BUMP = "oome_bump"  # JVM heap OutOfMemoryError (exit code 3) seen recently
    COOLDOWN = "cooldown"  # change suppressed: too soon after the previous change
    PENDING_ROLLOUT = "pending_rollout"  # last recommendation not applied to the pods yet
    WARMUP = "warmup"  # change suppressed: pods are too young to trust metrics
    NO_DATA = "no_data"  # missing signals: keep the current recommendation
    CAPPED_AT_MAX = "capped_at_max"  # wanted more than maxAllowed
    STEADY = "steady"  # signals are inside the dead band: no change
    CPU_TRACKING = "cpu_tracking"  # CPU target recomputed from usage percentile


ResourceValues = Mapping[Resource, float]


@dataclass(frozen=True)
class PodInfo:
    name: str
    created_at: float  # epoch seconds
    # container name -> resource requests currently set on that container
    requests: Mapping[str, ResourceValues] = field(default_factory=dict)


@dataclass(frozen=True)
class ContainerPolicy:
    """One entry of ``spec.resourcePolicy.containerPolicies`` of a VPA."""

    container_name: str  # "*" means "all containers"
    controlled_resources: tuple[Resource, ...] = (Resource.CPU, Resource.MEMORY)
    min_allowed: ResourceValues = field(default_factory=dict)
    max_allowed: ResourceValues = field(default_factory=dict)


@dataclass(frozen=True)
class ContainerRecommendation:
    """One entry of ``status.recommendation.containerRecommendations``."""

    container_name: str
    target: ResourceValues
    lower_bound: ResourceValues
    upper_bound: ResourceValues
    uncapped_target: ResourceValues


@dataclass(frozen=True)
class VpaTarget:
    """A VPA object selected for this recommender (by name) and what it controls."""

    namespace: str
    name: str
    target_kind: str  # e.g. "Deployment"
    target_name: str
    container_policies: tuple[ContainerPolicy, ...] = ()
    current_recommendations: Mapping[str, ContainerRecommendation] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.namespace}/{self.name}"


@dataclass(frozen=True)
class ContainerSignals:
    """Observations for one container, aggregated across the pods of the target.

    Aggregation rule: worst (max) across pods, so that the busiest replica drives
    the decision. ``None`` / empty means "no data".
    """

    container_name: str
    # GC pause time as a percentage of wall-clock time, one value per consecutive
    # window, ordered OLDEST -> NEWEST. Empty tuple == no data.
    gc_percent_windows: tuple[float, ...] = ()
    live_set_bytes: float | None = None  # live data after last GC (newest value)
    # Live set in bytes, one value per window, aligned with ``gc_percent_windows`` (same
    # windows, OLDEST -> NEWEST, same drop-from-the-left rule). Empty == no data.
    live_set_bytes_windows: tuple[float, ...] = ()
    heap_max_bytes: float | None = None  # jvm_gc_max_data_size_bytes
    # CPU usage samples in cores over the lookback period (all pods pooled).
    cpu_samples_cores: tuple[float, ...] = ()
    # OOMKilled events seen in the lookback period (all pods, this container).
    oom_kill_events: int = 0
    # Reserved for heap OutOfMemoryError events (JVM exit); 0 until implemented.
    oome_events: int = 0
    pod_count: int = 0
    # Age of the youngest pod in seconds; filled in by the loop from PodInfo.
    youngest_pod_age_seconds: float | None = None
    # Requests currently set on the container (max across pods); filled in by the loop.
    current_requests: ResourceValues = field(default_factory=dict)
    # Smallest request across pods; with current_requests it brackets the stale pods during a
    # rollout so the published bounds keep every not-yet-updated pod evictable.
    min_requests: ResourceValues = field(default_factory=dict)


@dataclass(frozen=True)
class ContainerState:
    """Per (VPA, container) memory kept by the loop between iterations."""

    last_change_at: float | None = None  # epoch seconds of the last recommendation change
    last_change_direction: str | None = None  # "up" | "down" | None
    # CPU has its own clock so a CPU change never delays an urgent memory decision.
    cpu_last_change_at: float | None = None


@dataclass(frozen=True)
class Decision:
    """Result of ``engine.decide`` for one container."""

    # None means "keep whatever is in the VPA status now".
    recommendation: ContainerRecommendation | None
    state: ContainerState
    # Reasons per resource; at least one reason for every controlled resource.
    reasons: Mapping[Resource, tuple[Reason, ...]]


@dataclass(frozen=True)
class EngineConfig:
    # --- memory: GC-driven ---
    gc_high_percent: float = 5.0  # scale up when ALL required windows are above this
    gc_low_percent: float = 1.0  # scale down only when ALL required windows are below this
    gc_windows_required: int = 3
    scale_up_step: float = 0.25  # +25% of the baseline
    scale_down_step: float = 0.10  # -10% of the baseline
    scale_down_max_live_set_ratio: float = 0.5  # live_set / heap_max must be below this
    # Early-warning signal: live_set / heap_max above this for N windows triggers a scale up.
    live_set_high_ratio: float = 0.80
    # Sizing goal: choose the memory that brings live_set / heap_max back to this ratio.
    live_set_target_ratio: float = 0.60
    # Upper limit for a single increase, as a multiple of the baseline (1.5 == +50%).
    max_up_step_factor: float = 1.5
    oom_bump_factor: float = 1.5
    cooldown_seconds: float = 900.0  # min time between any two changes
    scale_down_cooldown_seconds: float = 3600.0  # min time after a change before scaling down
    warmup_seconds: float = 300.0  # ignore signals while the youngest pod is younger
    memory_granularity_bytes: int = 16 * 1024 * 1024
    # --- cpu: usage-driven ---
    cpu_percentile: float = 90.0
    cpu_headroom: float = 1.15
    cpu_granularity_cores: float = 0.01
    # Dead band: keep the current CPU target unless usage moved it by more than this fraction.
    # Stops the target (and thus pod evictions) from jittering with every sample. 0 disables.
    cpu_change_threshold: float = 0.15
    # Length of the CPU usage window that must lie entirely after warm-up: the percentile is
    # only trusted once the youngest pod is older than warmup_seconds + this, so the window
    # holds no samples of replaced pods or of JVM start-up. Match prometheus.cpu_lookback_seconds.
    cpu_settle_seconds: float = 3600.0
    # --- bounds around the target ---
    lower_bound_factor: float = 0.9
    upper_bound_factor: float = 1.25


@dataclass(frozen=True)
class PrometheusConfig:
    url: str = "http://prometheus.monitoring.svc.cluster.local:9090"
    token: str | None = None
    timeout_seconds: float = 10.0
    gc_window_seconds: int = 60  # size of each GC / live-set window
    gc_windows: int = 3  # how many consecutive windows to fetch (>= engine.gc_windows_required)
    cpu_lookback_seconds: int = 3600
    cpu_step_seconds: int = 15
    oom_lookback_seconds: int = 900  # keep equal to the engine cooldown to avoid repeated bumps
    # Where the live set comes from: "heap_min" = minimum heap used in the window, accepted only
    # when at least one GC ran in that window; "gauge" = jvm_gc_live_data_size_bytes (may be stale).
    live_set_source: str = "heap_min"


@dataclass(frozen=True)
class AppConfig:
    recommender_name: str = "jvm-vpa-recommender"  # matched against spec.recommenders[].name
    interval_seconds: float = 60.0
    dry_run: bool = False  # compute and log, never patch
    metrics_port: int = 9102
    log_level: str = "INFO"
    prometheus: PrometheusConfig = field(default_factory=PrometheusConfig)
    engine: EngineConfig = field(default_factory=EngineConfig)
