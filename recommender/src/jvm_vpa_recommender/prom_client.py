# SPDX-License-Identifier: AGPL-3.0-or-later
"""Prometheus HTTP API client (implements ``ports.MetricsSource``).

The PromQL was verified against a real cluster; the measurements behind it are in
hacking/docs/EXPERIMENTS.md.
Aggregation across pods is "worst pod" (``max``) for GC time, live set and heap
max; CPU samples of all pods are pooled; OOMKill and OOME counts are summed.

Why each form:

* GC percent: ``jvm_gc_pause_seconds_sum`` is split by gc/action/cause, so it is
  summed per pod before taking the worst pod.
* Live set ``heap_min`` (default): the minimum total heap used over the window.
  It needs no GC event, unlike the Micrometer gauge, which reads 0 until the first
  old-generation cycle and then stays stale for many minutes. Uncollected garbage
  makes it read high on an idle pod, so a window only yields a sample if at least
  one GC ran in it. ``gauge`` stays selectable; samples <= 0 are no data.
* OOMKills / heap OOMEs: ``increase(restarts) * reason`` over-counts when restarts of
  mixed causes happen in the lookback and returns 0 when an OOM is followed by
  another restart, because kube-state-metrics keeps only the LAST reason. Instead a
  subquery computes, per minute, the exact restart delta (counter minus itself one
  minute earlier, no extrapolation) and keeps it only if the reason at that moment
  matches. OOMKills use ``* group_left`` with ``reason="OOMKilled"``. Heap OOMEs use
  ``and on(...)`` with ``exitcode == 3`` (the JVM's ExitOnOutOfMemoryError code);
  never multiply by the comparison, it would return 3x.
* Lag: results trail reality by 1-2 minutes (subquery step plus the delay of
  ``restarts_total``, which can be up to 5 minutes in CrashLoopBackOff). Accepted.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Sequence
from typing import Any

import requests

from .logging_setup import log_event
from .models import ContainerSignals, PodInfo, PrometheusConfig
from .ports import PromError, RecommenderMetrics

__all__ = ["PromClient", "PromError"]

logger = logging.getLogger(__name__)

_RE2_META = frozenset("\\.+*?()|[]{}^$")
_ERROR_BODY_LIMIT = 200
_LIVE_SET_SOURCES = ("gauge", "heap_min")


def _escape_regex(text: str) -> str:
    """Escape RE2 metacharacters (pod names are DNS labels, so this is mostly ``.``)."""
    return "".join("\\" + ch if ch in _RE2_META else ch for ch in text)


def _quote(text: str) -> str:
    """Render ``text`` as a double-quoted PromQL string literal."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _selector(namespace: str, pods: Sequence[PodInfo], container: str) -> str:
    pod_regex = "|".join(_escape_regex(p.name) for p in pods)
    return f"namespace={_quote(namespace)},pod=~{_quote(pod_regex)},container={_quote(container)}"


def _finite(raw: Any) -> float | None:
    """Parse a Prometheus sample value; NaN/Inf/garbage mean "no data"."""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


class PromClient:
    def __init__(
        self,
        config: PrometheusConfig,
        metrics: RecommenderMetrics | None = None,
        session: requests.Session | None = None,
    ) -> None:
        if config.live_set_source not in _LIVE_SET_SOURCES:
            raise ValueError(
                f"invalid live_set_source {config.live_set_source!r}, "
                f"expected one of {sorted(_LIVE_SET_SOURCES)}"
            )
        self._config = config
        self._metrics = metrics
        self._session = session if session is not None else requests.Session()
        self._base = config.url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {config.token}"} if config.token else {}

    # ------------------------------------------------------------------ public

    def fetch_signals(
        self,
        namespace: str,
        pods: Sequence[PodInfo],
        container: str,
        now: float,
        with_cpu: bool = True,
    ) -> ContainerSignals:
        if not pods:
            return ContainerSignals(container_name=container)
        sel = _selector(namespace, pods, container)
        cfg = self._config
        window = cfg.gc_window_seconds
        # The GC metric is split by gc/action/cause: sum those per pod, then take the worst pod.
        gc_query = f"100 * max(sum by (pod) (rate(jvm_gc_pause_seconds_sum{{{sel}}}[{window}s])))"
        gc_windows = self._windows("gc_percent", gc_query, now)
        live_windows = self._windows(
            "live_set_windows", self._live_set_query(sel), now, valid=lambda v: v > 0
        )
        return ContainerSignals(
            container_name=container,
            gc_percent_windows=gc_windows,
            live_set_bytes=live_windows[-1] if live_windows else None,
            live_set_bytes_windows=live_windows,
            heap_max_bytes=self._max_instant(
                "heap_max", f"max(jvm_gc_max_data_size_bytes{{{sel}}})", now
            ),
            cpu_samples_cores=self._cpu_samples(sel, now) if with_cpu else (),
            oom_kill_events=self._oom_kills(sel, now),
            oome_events=self._oome_events(sel, now),
            pod_count=len(pods),
        )

    # ----------------------------------------------------------------- signals

    def _live_set_query(self, sel: str) -> str:
        if self._config.live_set_source == "gauge":
            return f"max(jvm_gc_live_data_size_bytes{{{sel}}})"
        # heap_min, gated on at least one GC in the window (see the module docstring).
        window = self._config.gc_window_seconds
        return (
            "max(min_over_time(sum by (pod) "
            f'(jvm_memory_used_bytes{{area="heap",{sel}}})[{window}s:15s])'
            " and on(pod) (sum by (pod) "
            f"(increase(jvm_gc_pause_seconds_count{{{sel}}}[{window}s])) > 0))"
        )

    def _windows(
        self,
        name: str,
        query: str,
        now: float,
        valid: Callable[[float], bool] = lambda _v: True,
    ) -> tuple[float, ...]:
        """Evaluate ``query`` at the end of each GC window; oldest -> newest.

        A sample failing ``valid`` (e.g. a live set of 0) counts as no data.
        Never invents values: only the newest contiguous run of windows with data is kept.
        """
        window = self._config.gc_window_seconds
        newest_first: list[float] = []
        for k in range(self._config.gc_windows):
            value = self._max_instant(name, query, now - k * window)
            if value is None or not valid(value):
                break
            newest_first.append(value)
        return tuple(reversed(newest_first))

    def _cpu_samples(self, sel: str, now: float) -> tuple[float, ...]:
        cfg = self._config
        query = f"sum by (pod) (rate(container_cpu_usage_seconds_total{{{sel}}}[1m]))"
        params = {
            "query": query,
            "start": f"{now - cfg.cpu_lookback_seconds:.3f}",
            "end": f"{now:.3f}",
            "step": str(cfg.cpu_step_seconds),
        }
        result = self._call("cpu_usage", "/api/v1/query_range", params, "matrix")
        samples = []
        for series in result:
            for point in series.get("values", []):
                value = _finite(point[1]) if len(point) > 1 else None
                if value is not None:
                    samples.append(value)
        return tuple(samples)

    def _restart_delta_query(self, sel: str, filter_expr: str) -> str:
        """Per-minute restart delta kept only where ``filter_expr`` holds, summed over ``L``."""
        lookback = self._config.oom_lookback_seconds
        restarts = f"kube_pod_container_status_restarts_total{{{sel}}}"
        return (
            f"sum(sum_over_time((({restarts} - {restarts} offset 1m)"
            f"{filter_expr})[{lookback}s:1m]))"
        )

    def _count_events(self, name: str, query: str, now: float) -> int:
        total = self._max_instant(name, query, now)
        return round(total) if total is not None else 0

    def _oom_kills(self, sel: str, now: float) -> int:
        reason = f'kube_pod_container_status_last_terminated_reason{{reason="OOMKilled",{sel}}}'
        query = self._restart_delta_query(
            sel, f" * on(namespace,pod,container) group_left {reason}"
        )
        return self._count_events("oom_kills", query, now)

    def _oome_events(self, sel: str, now: float) -> int:
        exitcode = f"kube_pod_container_status_last_terminated_exitcode{{{sel}}}"
        query = self._restart_delta_query(
            sel, f" and on(namespace,pod,container) ({exitcode} == 3)"
        )
        return self._count_events("oome_events", query, now)

    # ------------------------------------------------------------------- HTTP

    def _max_instant(self, name: str, query: str, at: float) -> float | None:
        """Instant query; the largest finite sample, or None when there is no data."""
        params = {"query": query, "time": f"{at:.3f}"}
        result = self._call(name, "/api/v1/query", params, "vector")
        values = [
            v for r in result if (v := _finite((r.get("value") or [None, None])[1])) is not None
        ]
        return max(values) if values else None

    def _call(self, name: str, path: str, params: dict[str, str], expected: str) -> list[dict]:
        query = params["query"]
        started = time.monotonic()
        try:
            result = self._request(name, path, params, expected)
        except PromError as exc:
            duration = time.monotonic() - started
            self._report(name, duration)
            log_event(
                logger,
                logging.ERROR,
                "prom_query_failed",
                name=name,
                query=query,
                duration_seconds=duration,
                error=str(exc),
            )
            raise
        duration = time.monotonic() - started
        self._report(name, duration)
        log_event(
            logger,
            logging.DEBUG,
            "prom_query",
            name=name,
            query=query,
            results=len(result),
            duration_seconds=duration,
        )
        return result

    def _report(self, name: str, duration: float) -> None:
        if self._metrics is not None:
            self._metrics.observe_prom_query(name, duration)

    def _request(self, name: str, path: str, params: dict[str, str], expected: str) -> list[dict]:
        url = self._base + path
        try:
            resp = self._session.get(
                url,
                params=params,
                headers=self._headers,
                timeout=self._config.timeout_seconds,
            )
        except requests.RequestException as exc:
            raise PromError(f"prometheus query {name!r}: request failed: {exc}") from exc
        if not resp.ok:
            body = resp.text[:_ERROR_BODY_LIMIT].strip()
            raise PromError(f"prometheus query {name!r}: HTTP {resp.status_code}: {body}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise PromError(f"prometheus query {name!r}: response is not valid JSON") from exc
        if not isinstance(payload, dict) or payload.get("status") != "success":
            detail = ""
            if isinstance(payload, dict):
                detail = f"{payload.get('errorType', '')}: {payload.get('error', '')}"
            raise PromError(f"prometheus query {name!r}: status is not success ({detail})")
        data = payload.get("data")
        if (
            not isinstance(data, dict)
            or data.get("resultType") != expected
            or not isinstance(data.get("result"), list)
        ):
            raise PromError(
                f"prometheus query {name!r}: unexpected response shape (wanted {expected})"
            )
        return data["result"]
