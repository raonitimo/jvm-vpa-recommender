# SPDX-License-Identifier: AGPL-3.0-or-later
"""Interfaces (ports) between the loop and the I/O components.

The loop depends only on these protocols, so it can be tested with fakes.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from .models import (
    ContainerRecommendation,
    ContainerSignals,
    PodInfo,
    Reason,
    Resource,
    VpaTarget,
)


class PromError(Exception):
    """Prometheus unreachable, timed out, returned an error or malformed data."""


class KubeError(Exception):
    """Kubernetes API call failed."""


class MetricsSource(Protocol):
    def fetch_signals(
        self,
        namespace: str,
        pods: Sequence[PodInfo],
        container: str,
        now: float,
        with_cpu: bool = True,
    ) -> ContainerSignals:
        """Return aggregated signals for ``container`` over ``pods``.

        ``with_cpu=False`` skips the CPU usage query (the VPA does not control CPU).

        Raises PromError on failure. Missing series are NOT an error: they yield
        empty/None fields in the returned ContainerSignals.
        """
        ...


class KubeApi(Protocol):
    def list_vpas(self, recommender_name: str) -> Sequence[VpaTarget]:
        """VPAs (all namespaces) whose spec.recommenders contains ``recommender_name``."""
        ...

    def list_pods(self, vpa: VpaTarget) -> Sequence[PodInfo]:
        """Pods of the VPA's targetRef (resolved through the workload's selector)."""
        ...

    def list_container_names(self, vpa: VpaTarget) -> Sequence[str]:
        """Container names of the target workload (used to expand a "*" policy)."""
        ...

    def patch_recommendation(
        self, vpa: VpaTarget, recommendations: Sequence[ContainerRecommendation]
    ) -> None:
        """Write status.recommendation.containerRecommendations. Raises KubeError."""
        ...


class RecommenderMetrics(Protocol):
    """Observability surface used by the loop (Prometheus-backed in production)."""

    def observe_loop(self, duration_seconds: float, success: bool) -> None: ...

    def mark_success(self, now: float) -> None: ...

    def set_vpa_targets(self, count: int) -> None: ...

    def set_recommendation(
        self, vpa: str, container: str, resource: Resource, bound: str, value: float
    ) -> None:
        """``bound`` is one of: target, lower, upper, uncapped."""
        ...

    def set_observed(
        self,
        vpa: str,
        container: str,
        gc_percent: float | None,
        live_set_bytes: float | None,
    ) -> None: ...

    def inc_decision(
        self, vpa: str, container: str, resource: Resource, reason: Reason
    ) -> None: ...

    def observe_prom_query(self, name: str, duration_seconds: float) -> None: ...

    def inc_error(self, error_type: str) -> None:
        """``error_type`` is one of: prometheus, kube_api, patch, config."""
        ...
