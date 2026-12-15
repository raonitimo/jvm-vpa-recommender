# SPDX-License-Identifier: AGPL-3.0-or-later
"""Prometheus metrics of the recommender itself (implements ``ports.RecommenderMetrics``)."""

from __future__ import annotations

import contextlib

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from . import __version__
from .models import Reason, Resource

PREFIX = "jvm_vpa_recommender_"
BOUNDS = ("target", "lower", "upper", "uncapped")


class PrometheusRecommenderMetrics:
    """Own ``CollectorRegistry`` (a fresh one by default), so tests never collide.

    ``inc_error`` error types in use: ``prometheus``, ``kube_api``, ``patch``, ``config``
    and ``internal`` (unexpected bugs caught by the loop).
    """

    def __init__(self, registry: CollectorRegistry | None = None, version: str = __version__):
        self.registry = registry if registry is not None else CollectorRegistry()
        reg = self.registry
        self._loop_duration = Histogram(
            PREFIX + "loop_duration_seconds",
            "Duration of one recommender loop iteration.",
            registry=reg,
        )
        self._loop_total = Counter(
            PREFIX + "loop_total",
            "Recommender loop iterations by result (success or error).",
            ["result"],
            registry=reg,
        )
        self._last_success = Gauge(
            PREFIX + "last_success_timestamp_seconds",
            "Unix time of the last successful loop iteration.",
            registry=reg,
        )
        self._recommendation = Gauge(
            PREFIX + "recommendation",
            "Recommendation written to the VPA (CPU in cores, memory in bytes).",
            ["vpa", "container", "resource", "bound"],
            registry=reg,
        )
        self._gc_percent = Gauge(
            PREFIX + "observed_gc_percent",
            "Observed GC pause time as a percentage of wall-clock time (newest window).",
            ["vpa", "container"],
            registry=reg,
        )
        self._live_set = Gauge(
            PREFIX + "observed_live_set_bytes",
            "Observed live set (data after the last GC) in bytes.",
            ["vpa", "container"],
            registry=reg,
        )
        self._decisions = Counter(
            PREFIX + "decisions_total",
            "Engine decisions by resource and reason.",
            ["vpa", "container", "resource", "reason"],
            registry=reg,
        )
        self._prom_query = Histogram(
            PREFIX + "prom_query_duration_seconds",
            "Duration of Prometheus queries by query name.",
            ["query"],
            registry=reg,
        )
        self._errors = Counter(
            PREFIX + "errors_total",
            "Errors by type (prometheus, kube_api, patch, config, internal).",
            ["type"],
            registry=reg,
        )
        self._vpa_targets = Gauge(
            PREFIX + "vpa_targets",
            "Number of VPA objects currently handled by this recommender.",
            registry=reg,
        )
        self._build_info = Gauge(
            PREFIX + "build_info", "Build information.", ["version"], registry=reg
        )
        self._build_info.labels(version=version).set(1)
        for result in ("success", "error"):
            self._loop_total.labels(result=result)

    def observe_loop(self, duration_seconds: float, success: bool) -> None:
        self._loop_duration.observe(duration_seconds)
        self._loop_total.labels(result="success" if success else "error").inc()

    def mark_success(self, now: float) -> None:
        self._last_success.set(now)

    def set_vpa_targets(self, count: int) -> None:
        self._vpa_targets.set(count)

    def set_recommendation(
        self, vpa: str, container: str, resource: Resource, bound: str, value: float
    ) -> None:
        if bound not in BOUNDS:
            raise ValueError(f"unknown bound {bound!r}, expected one of {BOUNDS}")
        self._recommendation.labels(vpa, container, str(resource), bound).set(value)

    def set_observed(
        self, vpa: str, container: str, gc_percent: float | None, live_set_bytes: float | None
    ) -> None:
        # No data means no series, instead of a misleading stale or zero value.
        for gauge, value in ((self._gc_percent, gc_percent), (self._live_set, live_set_bytes)):
            if value is None:
                with contextlib.suppress(KeyError):
                    gauge.remove(vpa, container)
            else:
                gauge.labels(vpa, container).set(value)

    def inc_decision(self, vpa: str, container: str, resource: Resource, reason: Reason) -> None:
        self._decisions.labels(vpa, container, str(resource), str(reason)).inc()

    def observe_prom_query(self, name: str, duration_seconds: float) -> None:
        self._prom_query.labels(name).observe(duration_seconds)

    def inc_error(self, error_type: str) -> None:
        self._errors.labels(error_type).inc()
