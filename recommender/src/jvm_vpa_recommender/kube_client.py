# SPDX-License-Identifier: AGPL-3.0-or-later
"""Kubernetes API client (implements ``ports.KubeApi``).

The three API objects are injected, so unit tests use fakes and never read a
kubeconfig. :func:`build_kube_client` wires the real ones.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any, TypeVar

import urllib3
from kubernetes import client as k8s_client
from kubernetes import config as k8s_config
from kubernetes.client.rest import ApiException

from .logging_setup import log_event
from .models import (
    ContainerPolicy,
    ContainerRecommendation,
    PodInfo,
    Resource,
    ResourceValues,
    VpaTarget,
)
from .ports import KubeError, RecommenderMetrics
from .units import format_cpu, format_memory, parse_cpu, parse_memory

__all__ = ["KubeClient", "KubeError", "build_kube_client"]

logger = logging.getLogger(__name__)

VPA_GROUP = "autoscaling.k8s.io"
VPA_VERSION = "v1"
VPA_PLURAL = "verticalpodautoscalers"
_PAGE_SIZE = 500
_FINISHED_PHASES = frozenset({"Succeeded", "Failed"})

_PARSERS: dict[Resource, Callable[[str], float]] = {
    Resource.CPU: parse_cpu,
    Resource.MEMORY: parse_memory,
}
_FORMATTERS: dict[Resource, Callable[[float], str]] = {
    Resource.CPU: format_cpu,
    Resource.MEMORY: format_memory,
}
_RESOURCE_NAMES = frozenset(r.value for r in Resource)
# TargetRef kind -> AppsV1Api reader method.
_WORKLOAD_READERS = {
    "Deployment": "read_namespaced_deployment",
    "StatefulSet": "read_namespaced_stateful_set",
    "DaemonSet": "read_namespaced_daemon_set",
    "ReplicaSet": "read_namespaced_replica_set",
}
# Recommendation field name in the VPA status -> attribute of ContainerRecommendation.
_REC_FIELDS = (
    ("target", "target"),
    ("lowerBound", "lower_bound"),
    ("upperBound", "upper_bound"),
    ("uncappedTarget", "uncapped_target"),
)

T = TypeVar("T")


def _parse_resources(raw: Mapping[str, str] | None) -> dict[Resource, float]:
    """Parse a Kubernetes resource map, keeping only cpu and memory."""
    out: dict[Resource, float] = {}
    for resource, parse in _PARSERS.items():
        if raw and resource.value in raw:
            out[resource] = parse(raw[resource.value])
    return out


def _format_resources(values: ResourceValues) -> dict[str, str]:
    return {r.value: _FORMATTERS[r](v) for r, v in values.items()}


def _controlled(raw: Sequence[str] | None) -> tuple[Resource, ...]:
    if raw is None:
        return (Resource.CPU, Resource.MEMORY)
    return tuple(Resource(r) for r in raw if r in _RESOURCE_NAMES)


def _container_policy(raw: Mapping[str, Any]) -> ContainerPolicy:
    return ContainerPolicy(
        container_name=raw.get("containerName") or "*",
        controlled_resources=_controlled(raw.get("controlledResources")),
        min_allowed=_parse_resources(raw.get("minAllowed")),
        max_allowed=_parse_resources(raw.get("maxAllowed")),
    )


def _recommendation(raw: Mapping[str, Any]) -> ContainerRecommendation:
    fields = {attr: _parse_resources(raw.get(key)) for key, attr in _REC_FIELDS}
    return ContainerRecommendation(container_name=raw["containerName"], **fields)


def _selector_string(selector: Any) -> str:
    """Render a V1LabelSelector as a label selector string (empty selector is refused)."""
    parts = [f"{k}={v}" for k, v in sorted((selector.match_labels or {}).items())]
    for expr in selector.match_expressions or []:
        values = ",".join(expr.values or [])
        if expr.operator == "In":
            parts.append(f"{expr.key} in ({values})")
        elif expr.operator == "NotIn":
            parts.append(f"{expr.key} notin ({values})")
        elif expr.operator == "Exists":
            parts.append(expr.key)
        elif expr.operator == "DoesNotExist":
            parts.append(f"!{expr.key}")
        else:
            raise KubeError(f"unsupported matchExpressions operator {expr.operator!r}")
    if not parts:
        raise KubeError("workload has an empty selector; refusing to match every pod")
    return ",".join(parts)


def _describe(error: Exception) -> str:
    if isinstance(error, ApiException):
        return f"HTTP {error.status} {error.reason}"
    return f"{type(error).__name__}: {error}"


class KubeClient:
    def __init__(
        self,
        core_v1: Any,
        apps_v1: Any,
        custom_objects: Any,
        patch_status_subresource: bool = True,
        metrics: RecommenderMetrics | None = None,
    ) -> None:
        self._metrics = metrics
        self._core = core_v1
        self._apps = apps_v1
        self._custom = custom_objects
        self._patch_status = patch_status_subresource

    # ------------------------------------------------------------------ VPAs

    def list_vpas(self, recommender_name: str) -> Sequence[VpaTarget]:
        items = self._list_all_vpas()
        targets = []
        for item in items:
            recommenders = (item.get("spec") or {}).get("recommenders") or []
            if not any(r.get("name") == recommender_name for r in recommenders):
                continue
            meta = item.get("metadata") or {}
            try:
                targets.append(self._to_target(item))
            except (KeyError, TypeError, ValueError) as exc:
                # One malformed object must not hide the others.
                log_event(
                    logger,
                    logging.ERROR,
                    "vpa_skipped_malformed",
                    vpa=f"{meta.get('namespace')}/{meta.get('name')}",
                    error=f"{type(exc).__name__}: {exc}",
                )
                if self._metrics is not None:
                    self._metrics.inc_error("config")
        return targets

    def _list_all_vpas(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"limit": _PAGE_SIZE}
            if token:
                kwargs["_continue"] = token
            page = self._call(
                "list VPAs",
                self._custom.list_cluster_custom_object,
                VPA_GROUP,
                VPA_VERSION,
                VPA_PLURAL,
                **kwargs,
            )
            items.extend(page.get("items") or [])
            token = (page.get("metadata") or {}).get("continue")
            if not token:
                return items

    @staticmethod
    def _to_target(item: Mapping[str, Any]) -> VpaTarget:
        meta, spec = item["metadata"], item["spec"]
        ref = spec["targetRef"]
        policies = tuple(
            _container_policy(p)
            for p in (spec.get("resourcePolicy") or {}).get("containerPolicies") or []
        )
        if not policies:
            policies = (ContainerPolicy("*"),)
        recs = ((item.get("status") or {}).get("recommendation") or {}).get(
            "containerRecommendations"
        ) or []
        current = {r["containerName"]: _recommendation(r) for r in recs}
        return VpaTarget(
            namespace=meta["namespace"],
            name=meta["name"],
            target_kind=ref["kind"],
            target_name=ref["name"],
            container_policies=policies,
            current_recommendations=current,
        )

    # ------------------------------------------------------------- workloads

    def _workload(self, vpa: VpaTarget) -> Any:
        reader = _WORKLOAD_READERS.get(vpa.target_kind)
        if reader is None:
            raise KubeError(f"{vpa.key}: unsupported targetRef kind {vpa.target_kind!r}")
        return self._call(
            f"read {vpa.target_kind} {vpa.namespace}/{vpa.target_name}",
            getattr(self._apps, reader),
            name=vpa.target_name,
            namespace=vpa.namespace,
        )

    def list_pods(self, vpa: VpaTarget) -> Sequence[PodInfo]:
        workload = self._workload(vpa)
        selector = _selector_string(workload.spec.selector)
        pod_list = self._call(
            f"list pods of {vpa.namespace}/{vpa.target_name}",
            self._core.list_namespaced_pod,
            vpa.namespace,
            label_selector=selector,
        )
        pods = []
        for pod in pod_list.items:
            if pod.status and pod.status.phase in _FINISHED_PHASES:
                continue
            created = pod.metadata.creation_timestamp
            if created is None:
                continue
            requests = {
                c.name: _parse_resources(c.resources.requests if c.resources else None)
                for c in pod.spec.containers
            }
            pods.append(PodInfo(pod.metadata.name, created.timestamp(), requests))
        return pods

    def list_container_names(self, vpa: VpaTarget) -> Sequence[str]:
        workload = self._workload(vpa)
        return [c.name for c in workload.spec.template.spec.containers]

    # ----------------------------------------------------------------- patch

    def patch_recommendation(
        self, vpa: VpaTarget, recommendations: Sequence[ContainerRecommendation]
    ) -> None:
        """Write ``status.recommendation.containerRecommendations`` with a JSON merge patch.

        A merge patch replaces the whole list, which is intended: the recommender owns it.
        An empty ``recommendations`` is a no-op (it never wipes the current status).
        """
        if not recommendations:
            return
        entries = []
        for rec in recommendations:
            entry: dict[str, Any] = {"containerName": rec.container_name}
            for key, attr in _REC_FIELDS:
                if values := getattr(rec, attr):
                    entry[key] = _format_resources(values)
            entries.append(entry)
        body = {"status": {"recommendation": {"containerRecommendations": entries}}}
        patch = (
            self._custom.patch_namespaced_custom_object_status
            if self._patch_status
            else self._custom.patch_namespaced_custom_object
        )
        self._call(
            f"patch recommendation of VPA {vpa.key}",
            patch,
            group=VPA_GROUP,
            version=VPA_VERSION,
            namespace=vpa.namespace,
            plural=VPA_PLURAL,
            name=vpa.name,
            body=body,
        )

    # --------------------------------------------------------------- helpers

    @staticmethod
    def _call(what: str, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        try:
            return fn(*args, **kwargs)
        except (ApiException, urllib3.exceptions.HTTPError, OSError) as exc:
            raise KubeError(f"{what}: {_describe(exc)}") from exc


def build_kube_client(
    patch_status_subresource: bool = True, metrics: RecommenderMetrics | None = None
) -> KubeClient:
    """In-cluster configuration when ``KUBERNETES_SERVICE_HOST`` is set, else kubeconfig."""
    try:
        if os.environ.get("KUBERNETES_SERVICE_HOST"):
            k8s_config.load_incluster_config()
        else:
            k8s_config.load_kube_config()
    except k8s_config.ConfigException as exc:
        raise KubeError(f"cannot load Kubernetes configuration: {exc}") from exc
    api_client = k8s_client.ApiClient()
    # Older client versions would send a strategic-merge patch (rejected by CRDs).
    api_client.set_default_header("Content-Type", "application/merge-patch+json")
    return KubeClient(
        k8s_client.CoreV1Api(api_client),
        k8s_client.AppsV1Api(api_client),
        k8s_client.CustomObjectsApi(api_client),
        patch_status_subresource=patch_status_subresource,
        metrics=metrics,
    )
