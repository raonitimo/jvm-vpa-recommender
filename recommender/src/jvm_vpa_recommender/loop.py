# SPDX-License-Identifier: AGPL-3.0-or-later
"""Control loop: lists VPAs, gathers signals, asks the engine, patches the result."""

from __future__ import annotations

import logging
import threading
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from .logging_setup import log_event
from .models import (
    AppConfig,
    ContainerPolicy,
    ContainerRecommendation,
    ContainerSignals,
    ContainerState,
    Decision,
    PodInfo,
    Reason,
    Resource,
    VpaTarget,
)
from .ports import KubeApi, KubeError, MetricsSource, PromError, RecommenderMetrics

logger = logging.getLogger(__name__)

STAR = "*"
BOUNDS = ("target", "lower", "upper", "uncapped")
WARNING_REASONS = frozenset({Reason.NO_DATA, Reason.CAPPED_AT_MAX})


@dataclass(frozen=True)
class _Outcome:
    """Result of processing one container of one VPA."""

    container: str
    signals: ContainerSignals | None = None  # None when the container failed
    previous: ContainerRecommendation | None = None
    decision: Decision | None = None  # None when the container failed


def expand_policies(
    policies: Sequence[ContainerPolicy], workload_containers: Callable[[], Sequence[str]]
) -> list[ContainerPolicy]:
    """Resolve policies to one entry per container; a specific policy beats ``*``."""
    star = next((p for p in policies if p.container_name == STAR), None)
    specific = [p for p in policies if p.container_name != STAR]
    if star is None and policies:
        return specific
    star = star or ContainerPolicy(STAR)
    named = {p.container_name for p in specific}
    expanded = [replace(star, container_name=n) for n in workload_containers() if n not in named]
    return specific + expanded


def pod_age_seconds(pods: Sequence[PodInfo], now: float) -> float | None:
    return now - max(p.created_at for p in pods) if pods else None


def max_requests(pods: Sequence[PodInfo], container: str) -> dict[Resource, float]:
    result: dict[Resource, float] = {}
    for pod in pods:
        for resource, value in pod.requests.get(container, {}).items():
            result[resource] = max(result.get(resource, value), value)
    return result


def min_requests(pods: Sequence[PodInfo], container: str) -> dict[Resource, float]:
    result: dict[Resource, float] = {}
    for pod in pods:
        for resource, value in pod.requests.get(container, {}).items():
            result[resource] = min(result.get(resource, value), value)
    return result


def percentile(samples: Sequence[float], pct: float) -> float | None:
    """Linear-interpolation percentile (for log context only)."""
    if not samples:
        return None
    ordered = sorted(samples)
    rank = (len(ordered) - 1) * pct / 100.0
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _live_ratios(signals: ContainerSignals) -> list[float]:
    """live_set / heap_max per window; empty when the heap maximum is unknown."""
    if not signals.heap_max_bytes:
        return []
    return [v / signals.heap_max_bytes for v in signals.live_set_bytes_windows]


def classify_error(exc: BaseException, default: str = "internal") -> str:
    if isinstance(exc, PromError):
        return "prometheus"
    if isinstance(exc, KubeError):
        return "kube_api"
    return default


def _by_resource(values: Mapping[Resource, float] | None) -> dict[str, float] | None:
    return None if values is None else {str(r): v for r, v in values.items()}


def _recommendation_fields(rec: ContainerRecommendation) -> dict[str, object]:
    return {
        "container": rec.container_name,
        "target": _by_resource(rec.target),
        "lower_bound": _by_resource(rec.lower_bound),
        "upper_bound": _by_resource(rec.upper_bound),
        "uncapped_target": _by_resource(rec.uncapped_target),
    }


class Recommender:
    def __init__(
        self,
        config: AppConfig,
        kube: KubeApi,
        source: MetricsSource,
        metrics: RecommenderMetrics,
        decide: Callable[..., Decision] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if decide is None:
            from .engine import decide as engine_decide

            decide = engine_decide
        self._config = config
        self._kube = kube
        self._source = source
        self._metrics = metrics
        self._decide = decide
        self._clock = clock
        self._states: dict[tuple[str, str], ContainerState] = {}
        self._started_at = clock()
        self._last_success_at: float | None = None
        self._last_iteration_at: float | None = None  # last iteration that finished, any outcome

    # ------------------------------------------------------------------ iteration

    def run_once(self) -> None:
        """One full pass over all VPAs. Never raises."""
        now = self._clock()
        success = self._iterate(now)
        self._metrics.observe_loop(self._clock() - now, success)
        self._last_iteration_at = self._clock()
        if success:
            self._last_success_at = now
            self._metrics.mark_success(now)

    def run_forever(self, stop: threading.Event) -> None:
        """Iterate until ``stop`` is set; an iteration crash never ends the loop."""
        while not stop.is_set():
            try:
                self.run_once()
            except Exception as exc:
                self._fail("iteration_crashed", exc)
            stop.wait(self._config.interval_seconds)

    def is_healthy(self) -> bool:
        """True while the last success (or process start, before the first one) is recent."""
        reference = self._last_success_at
        if reference is None:
            reference = self._started_at
        return self._clock() - reference <= 3 * self._config.interval_seconds

    def is_alive(self) -> bool:
        """Liveness: the loop keeps finishing iterations (successful or not).

        A dependency outage (Prometheus, API server) makes iterations fail but must not get the
        pod restarted: that fixes nothing and drops the in-memory cooldown state. Only a loop
        that stopped iterating (hung) is not alive.
        """
        reference = self._last_iteration_at
        if reference is None:
            reference = self._started_at
        return self._clock() - reference <= max(10 * self._config.interval_seconds, 120.0)

    def _iterate(self, now: float) -> bool:
        try:
            vpas = list(self._kube.list_vpas(self._config.recommender_name))
        except Exception as exc:
            self._fail("list_vpas_failed", exc, default="kube_api")
            return False
        self._metrics.set_vpa_targets(len(vpas))
        log_event(logger, logging.DEBUG, "vpas_listed", count=len(vpas))
        self._forget_vanished({v.key for v in vpas})
        success = True
        for vpa in vpas:
            try:
                success &= self._process_vpa(vpa, now)
            except Exception as exc:
                self._fail("vpa_failed", exc, vpa=vpa.key)
                success = False
        log_event(logger, logging.INFO, "iteration_complete", vpas=len(vpas), success=success)
        return success

    def _fail(
        self,
        event: str,
        exc: Exception,
        *,
        error_type: str | None = None,
        default: str = "internal",
        **fields: object,
    ) -> None:
        error_type = error_type or classify_error(exc, default)
        self._metrics.inc_error(error_type)
        trace = "".join(traceback.format_exception(exc))
        log_event(
            logger, logging.ERROR, event, error_type=error_type, error=str(exc), exc=trace, **fields
        )

    def _forget_vanished(self, live_keys: set[str]) -> None:
        for key in [k for k in self._states if k[0] not in live_keys]:
            del self._states[key]

    # ------------------------------------------------------------------ one VPA

    def _process_vpa(self, vpa: VpaTarget, now: float) -> bool:
        try:
            pods = self._kube.list_pods(vpa)
            policies = expand_policies(
                vpa.container_policies, lambda: self._kube.list_container_names(vpa)
            )
        except Exception as exc:
            self._fail("vpa_failed", exc, default="kube_api", vpa=vpa.key)
            return False

        outcomes = [self._process_container(vpa, pods, p, now) for p in policies]
        success = all(o.decision is not None for o in outcomes)
        changed = any(o.decision and o.decision.recommendation for o in outcomes)

        applied = False
        if changed:
            payload = self._merged(vpa, outcomes)
            if self._config.dry_run:
                log_event(
                    logger,
                    logging.INFO,
                    "would_patch",
                    vpa=vpa.key,
                    recommendations=[_recommendation_fields(r) for r in payload],
                )
            else:
                try:
                    self._kube.patch_recommendation(vpa, payload)
                    applied = True
                except Exception as exc:
                    self._fail("patch_failed", exc, error_type="patch", vpa=vpa.key)
                    success = False

        # State advances only if the change reached the cluster (or nothing changed).
        if applied or not changed:
            for o in outcomes:
                if o.decision:
                    self._states[(vpa.key, o.container)] = o.decision.state
        for o in outcomes:
            if o.decision:
                self._report(vpa, o, applied)
        return success

    def _process_container(
        self, vpa: VpaTarget, pods: Sequence[PodInfo], policy: ContainerPolicy, now: float
    ) -> _Outcome:
        container = policy.container_name
        try:
            signals = self._source.fetch_signals(
                vpa.namespace,
                pods,
                container,
                now,
                with_cpu=Resource.CPU in policy.controlled_resources,
            )
            signals = replace(
                signals,
                youngest_pod_age_seconds=pod_age_seconds(pods, now),
                current_requests=max_requests(pods, container),
                min_requests=min_requests(pods, container),
            )
            previous = vpa.current_recommendations.get(container)
            state = self._states.get((vpa.key, container), ContainerState())
            decision = self._decide(signals, policy, previous, state, self._config.engine, now)
        except Exception as exc:
            self._fail("container_failed", exc, vpa=vpa.key, container=container)
            return _Outcome(container)
        return _Outcome(container, signals, previous, decision)

    @staticmethod
    def _merged(vpa: VpaTarget, outcomes: Sequence[_Outcome]) -> list[ContainerRecommendation]:
        """New recommendations, plus the existing ones of kept containers.

        The JSON merge patch replaces the whole list, so omitting a kept container
        would silently drop its recommendation.
        """
        merged: list[ContainerRecommendation] = []
        for o in outcomes:
            chosen = (o.decision and o.decision.recommendation) or (
                vpa.current_recommendations.get(o.container)
            )
            if chosen is not None:
                merged.append(chosen)
        return merged

    # ------------------------------------------------------------------ reporting

    def _report(self, vpa: VpaTarget, o: _Outcome, applied: bool) -> None:
        """Update metrics and emit the structured decision log for one container."""
        assert o.signals is not None and o.decision is not None
        signals, decision = o.signals, o.decision
        dry_run = self._config.dry_run
        windows = signals.gc_percent_windows
        self._metrics.set_observed(
            vpa.key,
            o.container,
            windows[-1] if windows else None,
            signals.live_set_bytes,
        )
        for resource, reasons in decision.reasons.items():
            for reason in reasons:
                self._metrics.inc_decision(vpa.key, o.container, resource, reason)

        rec = decision.recommendation
        if rec is not None and (applied or dry_run):
            for bound, values in zip(
                BOUNDS,
                (rec.target, rec.lower_bound, rec.upper_bound, rec.uncapped_target),
                strict=True,
            ):
                for resource, value in values.items():
                    self._metrics.set_recommendation(vpa.key, o.container, resource, bound, value)

        all_reasons = {r for reasons in decision.reasons.values() for r in reasons}
        level = logging.WARNING if all_reasons & WARNING_REASONS else logging.INFO
        engine = self._config.engine
        log_event(
            logger,
            level,
            "container_decision",
            vpa=vpa.key,
            namespace=vpa.namespace,
            container=o.container,
            gc_percent_windows=list(windows),
            live_set_bytes=signals.live_set_bytes,
            live_set_bytes_windows=list(signals.live_set_bytes_windows),
            live_ratio_windows=_live_ratios(signals),
            heap_max_bytes=signals.heap_max_bytes,
            cpu_sample_count=len(signals.cpu_samples_cores),
            cpu_percentile_cores=percentile(signals.cpu_samples_cores, engine.cpu_percentile),
            oom_kill_events=signals.oom_kill_events,
            oome_events=signals.oome_events,
            pod_count=signals.pod_count,
            youngest_pod_age_seconds=signals.youngest_pod_age_seconds,
            current_requests=_by_resource(signals.current_requests),
            thresholds={
                "gc_high_percent": engine.gc_high_percent,
                "gc_low_percent": engine.gc_low_percent,
                "gc_windows_required": engine.gc_windows_required,
                "scale_down_max_live_set_ratio": engine.scale_down_max_live_set_ratio,
                "live_set_high_ratio": engine.live_set_high_ratio,
                "live_set_target_ratio": engine.live_set_target_ratio,
                "max_up_step_factor": engine.max_up_step_factor,
                "cooldown_seconds": engine.cooldown_seconds,
                "scale_down_cooldown_seconds": engine.scale_down_cooldown_seconds,
                "warmup_seconds": engine.warmup_seconds,
                "cpu_percentile": engine.cpu_percentile,
                "cpu_headroom": engine.cpu_headroom,
            },
            reasons={str(r): [str(x) for x in xs] for r, xs in decision.reasons.items()},
            previous_target=_by_resource(o.previous.target) if o.previous else None,
            new_target=_by_resource(rec.target) if rec else None,
            changed=rec is not None,
            applied=applied,
            dry_run=dry_run,
        )
