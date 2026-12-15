# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the control loop, built on hand-written fakes."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import replace

import pytest

from jvm_vpa_recommender.loop import Recommender
from jvm_vpa_recommender.models import (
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
from jvm_vpa_recommender.ports import KubeError, PromError

MIB = 1024 * 1024
NOW = 10_000.0


def rec(name: str, cpu: float = 0.5, mem: float = 256 * MIB) -> ContainerRecommendation:
    return ContainerRecommendation(
        container_name=name,
        target={Resource.CPU: cpu, Resource.MEMORY: mem},
        lower_bound={Resource.CPU: cpu * 0.9, Resource.MEMORY: mem * 0.9},
        upper_bound={Resource.CPU: cpu * 1.2, Resource.MEMORY: mem * 1.2},
        uncapped_target={Resource.CPU: cpu, Resource.MEMORY: mem},
    )


def change(name: str, mem: float = 320 * MIB) -> Decision:
    return Decision(
        recommendation=rec(name, mem=mem),
        state=ContainerState(last_change_at=NOW, last_change_direction="up"),
        reasons={
            Resource.CPU: (Reason.CPU_TRACKING,),
            Resource.MEMORY: (Reason.SCALE_UP_GC,),
        },
    )


def keep(state: ContainerState | None = None) -> Decision:
    return Decision(
        recommendation=None,
        state=state or ContainerState(),
        reasons={Resource.CPU: (Reason.NO_DATA,), Resource.MEMORY: (Reason.STEADY,)},
    )


def vpa(
    name: str = "app",
    policies: tuple[ContainerPolicy, ...] | None = None,
    current: dict[str, ContainerRecommendation] | None = None,
) -> VpaTarget:
    if policies is None:
        policies = (ContainerPolicy("app", max_allowed={Resource.MEMORY: 1024 * MIB}),)
    return VpaTarget(
        namespace="demo",
        name=name,
        target_kind="Deployment",
        target_name=name,
        container_policies=policies,
        current_recommendations=current or {},
    )


class FakeKube:
    def __init__(self, vpas=(), pods=None, names=None):
        self.vpas = list(vpas)
        self.pods = pods if pods is not None else {}
        self.names = names or {}
        self.patches: list[tuple[VpaTarget, list[ContainerRecommendation]]] = []
        self.list_error: Exception | None = None
        self.pod_errors: dict[str, Exception] = {}
        self.patch_errors: dict[str, Exception] = {}
        self.list_calls: list[str] = []

    def list_vpas(self, recommender_name: str):
        self.list_calls.append(recommender_name)
        if self.list_error:
            raise self.list_error
        return list(self.vpas)

    def list_pods(self, vpa: VpaTarget):
        if vpa.name in self.pod_errors:
            raise self.pod_errors[vpa.name]
        return self.pods.get(vpa.name, [PodInfo("p1", NOW - 1000)])

    def list_container_names(self, vpa: VpaTarget) -> Sequence[str]:
        return self.names.get(vpa.name, ["app"])

    def patch_recommendation(self, vpa, recommendations):
        if vpa.name in self.patch_errors:
            raise self.patch_errors[vpa.name]
        self.patches.append((vpa, list(recommendations)))


class FakeSource:
    def __init__(self):
        self.calls: list[tuple[str, tuple[str, ...], str, float]] = []
        self.with_cpu: list[bool] = []
        self.signals: dict[str, ContainerSignals] = {}
        self.errors: dict[str, Exception] = {}

    def fetch_signals(self, namespace, pods, container, now, with_cpu=True):
        self.calls.append((namespace, tuple(p.name for p in pods), container, now))
        self.with_cpu.append(with_cpu)
        if container in self.errors:
            raise self.errors[container]
        return self.signals.get(container, ContainerSignals(container_name=container))


class FakeMetrics:
    def __init__(self):
        self.loops: list[tuple[float, bool]] = []
        self.successes: list[float] = []
        self.targets: list[int] = []
        self.recommendations: list[tuple] = []
        self.observed: list[tuple] = []
        self.decisions: list[tuple] = []
        self.errors: list[str] = []

    def observe_loop(self, duration_seconds, success):
        self.loops.append((duration_seconds, success))

    def mark_success(self, now):
        self.successes.append(now)

    def set_vpa_targets(self, count):
        self.targets.append(count)

    def set_recommendation(self, vpa, container, resource, bound, value):
        self.recommendations.append((vpa, container, resource, bound, value))

    def set_observed(self, vpa, container, gc_percent, live_set_bytes):
        self.observed.append((vpa, container, gc_percent, live_set_bytes))

    def inc_decision(self, vpa, container, resource, reason):
        self.decisions.append((vpa, container, resource, reason))

    def observe_prom_query(self, name, duration_seconds):
        pass

    def inc_error(self, error_type):
        self.errors.append(error_type)


class Clock:
    def __init__(self, now: float = NOW):
        self.now = now

    def __call__(self) -> float:
        return self.now


class ScriptedDecide:
    """Returns a Decision per container name and records every call."""

    def __init__(self, decisions: dict[str, Decision] | None = None):
        self.decisions = decisions or {}
        self.calls: list[dict] = []

    def __call__(self, signals, policy, current, state, config, now):
        self.calls.append(
            {
                "signals": signals,
                "policy": policy,
                "current": current,
                "state": state,
                "config": config,
                "now": now,
            }
        )
        return self.decisions.get(signals.container_name, keep(state))


def build(vpas=(), decisions=None, config=None, kube=None, source=None, decide=None):
    kube = kube or FakeKube(vpas)
    source = source or FakeSource()
    metrics = FakeMetrics()
    decide = decide or ScriptedDecide(decisions)
    clock = Clock()
    rc = Recommender(config or AppConfig(), kube, source, metrics, decide=decide, clock=clock)
    return rc, kube, source, metrics, decide, clock


# --------------------------------------------------------------------------- happy path


def test_happy_path_patches_and_updates_metrics():
    v = vpa()
    rc, kube, source, metrics, decide, _ = build([v], {"app": change("app")})

    rc.run_once()

    assert kube.list_calls == ["jvm-vpa-recommender"]
    assert metrics.targets == [1]
    assert len(kube.patches) == 1
    patched_vpa, recs = kube.patches[0]
    assert patched_vpa is v
    assert [r.container_name for r in recs] == ["app"]
    assert recs[0].target[Resource.MEMORY] == 320 * MIB
    assert metrics.loops and metrics.loops[0][1] is True
    assert metrics.successes == [NOW]
    assert metrics.errors == []


def test_fetch_signals_receives_namespace_pods_container_and_now():
    rc, _, source, _, _, _ = build([vpa()])
    rc.run_once()
    assert source.calls == [("demo", ("p1",), "app", NOW)]


def test_cpu_signals_are_fetched_only_for_containers_that_control_cpu():
    memory_only = ContainerPolicy("app", controlled_resources=(Resource.MEMORY,))
    both = ContainerPolicy("sidecar")
    rc, _, source, _, _, _ = build([vpa(policies=(memory_only, both))])
    rc.run_once()
    by_container = {c[2]: w for c, w in zip(source.calls, source.with_cpu, strict=True)}
    assert by_container == {"app": False, "sidecar": True}


def test_signals_are_enriched_with_pod_age_and_max_requests():
    pods = [
        PodInfo("old", NOW - 5000, {"app": {Resource.CPU: 0.2, Resource.MEMORY: 100 * MIB}}),
        PodInfo("new", NOW - 120, {"app": {Resource.CPU: 0.1, Resource.MEMORY: 300 * MIB}}),
    ]
    kube = FakeKube([vpa()], pods={"app": pods})
    rc, _, _, _, decide, _ = build(kube=kube)

    rc.run_once()

    sig = decide.calls[0]["signals"]
    assert sig.youngest_pod_age_seconds == pytest.approx(120)
    assert sig.current_requests == {Resource.CPU: 0.2, Resource.MEMORY: 300 * MIB}
    assert sig.min_requests == {Resource.CPU: 0.1, Resource.MEMORY: 100 * MIB}


def test_decide_receives_current_recommendation_policy_and_engine_config():
    current = {"app": rec("app")}
    v = vpa(current=current)
    rc, _, _, _, decide, _ = build([v])

    rc.run_once()

    call = decide.calls[0]
    assert call["current"] is current["app"]
    assert call["policy"].container_name == "app"
    assert call["config"] == AppConfig().engine
    assert call["now"] == NOW
    assert call["state"] == ContainerState()


def test_no_pods_leaves_age_unknown():
    kube = FakeKube([vpa()], pods={"app": []})
    rc, _, _, _, decide, _ = build(kube=kube)
    rc.run_once()
    assert decide.calls[0]["signals"].youngest_pod_age_seconds is None
    assert decide.calls[0]["signals"].current_requests == {}


# --------------------------------------------------------------------------- containers


def test_multiple_containers_patched_in_one_call():
    v = vpa(policies=(ContainerPolicy("app"), ContainerPolicy("sidecar")))
    rc, kube, _, _, _, _ = build([v], {"app": change("app"), "sidecar": change("sidecar")})
    rc.run_once()
    assert len(kube.patches) == 1
    assert [r.container_name for r in kube.patches[0][1]] == ["app", "sidecar"]


def test_star_policy_expands_to_all_container_names():
    star = ContainerPolicy("*", max_allowed={Resource.MEMORY: 512 * MIB})
    kube = FakeKube([vpa(policies=(star,))], names={"app": ["app", "sidecar"]})
    rc, _, source, _, decide, _ = build(kube=kube)
    rc.run_once()
    assert [c[2] for c in source.calls] == ["app", "sidecar"]
    assert [c["policy"].container_name for c in decide.calls] == ["app", "sidecar"]
    assert all(c["policy"].max_allowed == star.max_allowed for c in decide.calls)


def test_specific_policy_wins_over_star():
    star = ContainerPolicy("*", max_allowed={Resource.MEMORY: 512 * MIB})
    specific = ContainerPolicy("app", max_allowed={Resource.MEMORY: 2048 * MIB})
    kube = FakeKube([vpa(policies=(star, specific))], names={"app": ["app", "sidecar"]})
    rc, _, source, _, decide, _ = build(kube=kube)
    rc.run_once()
    by_name = {c["signals"].container_name: c["policy"] for c in decide.calls}
    assert sorted(by_name) == ["app", "sidecar"]  # no duplicates
    assert by_name["app"] is specific
    assert by_name["sidecar"].max_allowed == star.max_allowed


def test_vpa_without_policies_defaults_to_all_containers():
    kube = FakeKube([vpa(policies=())], names={"app": ["app", "sidecar"]})
    rc, _, source, _, _, _ = build(kube=kube)
    rc.run_once()
    assert [c[2] for c in source.calls] == ["app", "sidecar"]


# --------------------------------------------------------------------------- patching


def test_all_keep_does_not_patch():
    rc, kube, _, metrics, _, _ = build([vpa()])
    rc.run_once()
    assert kube.patches == []
    assert metrics.successes == [NOW]


def test_partial_keep_includes_existing_recommendations_of_kept_containers():
    existing = rec("sidecar", mem=128 * MIB)
    v = vpa(
        policies=(ContainerPolicy("app"), ContainerPolicy("sidecar")),
        current={"sidecar": existing},
    )
    rc, kube, _, _, _, _ = build([v], {"app": change("app")})
    rc.run_once()
    recs = kube.patches[0][1]
    assert [r.container_name for r in recs] == ["app", "sidecar"]
    assert recs[1] is existing


def test_partial_keep_without_existing_recommendation_omits_the_container():
    v = vpa(policies=(ContainerPolicy("app"), ContainerPolicy("sidecar")))
    rc, kube, _, _, _, _ = build([v], {"app": change("app")})
    rc.run_once()
    assert [r.container_name for r in kube.patches[0][1]] == ["app"]


def test_dry_run_never_patches_but_counts_decisions_and_logs_would_patch(caplog):
    caplog.set_level(logging.INFO)
    rc, kube, _, metrics, _, _ = build(
        [vpa()], {"app": change("app")}, config=AppConfig(dry_run=True)
    )
    rc.run_once()
    assert kube.patches == []
    assert ("demo/app", "app", Resource.MEMORY, Reason.SCALE_UP_GC) in metrics.decisions
    would = [r for r in caplog.records if r.getMessage() == "would_patch"]
    assert len(would) == 1
    fields = would[0].structured_fields
    assert fields["vpa"] == "demo/app"
    assert fields["recommendations"][0]["container"] == "app"
    assert fields["recommendations"][0]["target"]["memory"] == 320 * MIB
    assert metrics.successes == [NOW]


# --------------------------------------------------------------------------- errors


def test_list_vpas_failure_is_counted_and_never_raised():
    kube = FakeKube()
    kube.list_error = KubeError("boom")
    rc, _, _, metrics, _, _ = build(kube=kube)
    rc.run_once()
    assert metrics.errors == ["kube_api"]
    assert metrics.loops[0][1] is False
    assert metrics.successes == []


def test_one_failing_vpa_does_not_stop_the_others():
    kube = FakeKube([vpa("a"), vpa("b")])
    kube.pod_errors["a"] = KubeError("pods")
    rc, _, _, metrics, _, _ = build(kube=kube, decisions={"app": change("app")})
    rc.run_once()
    assert [p[0].name for p in kube.patches] == ["b"]
    assert metrics.errors == ["kube_api"]
    assert metrics.loops[0][1] is False
    assert metrics.successes == []


def test_prometheus_error_is_classified_and_isolated_per_container():
    v = vpa(policies=(ContainerPolicy("app"), ContainerPolicy("sidecar")))
    source = FakeSource()
    source.errors["app"] = PromError("down")
    existing = rec("app")
    v = replace(v, current_recommendations={"app": existing})
    rc, kube, _, metrics, _, _ = build([v], {"sidecar": change("sidecar")}, source=source)
    rc.run_once()
    assert metrics.errors == ["prometheus"]
    # the healthy container is still patched and the failed one keeps its recommendation
    assert [r.container_name for r in kube.patches[0][1]] == ["app", "sidecar"]
    assert kube.patches[0][1][0] is existing
    assert metrics.loops[0][1] is False


def test_patch_error_is_classified_and_state_not_committed():
    kube = FakeKube([vpa()])
    kube.patch_errors["app"] = KubeError("conflict")
    rc, _, _, metrics, decide, clock = build(kube=kube, decisions={"app": change("app")})
    rc.run_once()
    assert metrics.errors == ["patch"]
    assert metrics.loops[0][1] is False
    rc.run_once()
    assert decide.calls[1]["state"] == ContainerState()


def test_unexpected_exception_in_decide_is_isolated_and_counted():
    def boom(*args, **kwargs):
        raise RuntimeError("bug")

    kube = FakeKube([vpa("a"), vpa("b")])
    rc, _, _, metrics, _, _ = build(kube=kube, decide=boom)
    rc.run_once()
    assert metrics.errors == ["internal", "internal"]
    assert metrics.loops[0][1] is False


def test_failures_are_logged_with_traceback(caplog):
    caplog.set_level(logging.INFO)
    kube = FakeKube([vpa()])
    kube.pod_errors["app"] = KubeError("pods")
    rc, _, _, _, _, _ = build(kube=kube)
    rc.run_once()
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors
    assert "KubeError" in errors[0].structured_fields["exc"]
    assert errors[0].structured_fields["vpa"] == "demo/app"


# --------------------------------------------------------------------------- state


def test_state_persists_across_iterations():
    rc, _, _, _, decide, _ = build([vpa()], {"app": change("app")})
    rc.run_once()
    rc.run_once()
    assert decide.calls[0]["state"] == ContainerState()
    assert decide.calls[1]["state"].last_change_at == NOW


def test_state_of_vanished_vpas_is_dropped():
    kube = FakeKube([vpa("a"), vpa("b")])
    rc, _, _, _, decide, _ = build(kube=kube, decisions={"app": change("app")})
    rc.run_once()
    kube.vpas = [vpa("b")]
    rc.run_once()
    kube.vpas = [vpa("a"), vpa("b")]
    rc.run_once()
    states = [c["state"] for c in decide.calls]  # it3 calls: a, b
    assert states[-2] == ContainerState()  # "a" disappeared in it2 and came back fresh
    assert states[-1].last_change_at == NOW  # "b" never left


# --------------------------------------------------------------------------- metrics


def test_metrics_observed_decisions_and_recommendations():
    sig = ContainerSignals(
        "app", gc_percent_windows=(1.0, 2.0, 6.0), live_set_bytes=100.0, heap_max_bytes=200.0
    )
    source = FakeSource()
    source.signals["app"] = sig
    rc, _, _, metrics, _, _ = build([vpa()], {"app": change("app")}, source=source)
    rc.run_once()
    assert metrics.observed == [("demo/app", "app", 6.0, 100.0)]
    assert set(metrics.decisions) == {
        ("demo/app", "app", Resource.CPU, Reason.CPU_TRACKING),
        ("demo/app", "app", Resource.MEMORY, Reason.SCALE_UP_GC),
    }
    bounds = {(r[2], r[3]) for r in metrics.recommendations}
    all_bounds = ("target", "lower", "upper", "uncapped")
    assert bounds == {(res, b) for res in Resource for b in all_bounds}
    assert ("demo/app", "app", Resource.MEMORY, "target", 320 * MIB) in metrics.recommendations


def test_observed_without_gc_data_reports_none():
    rc, _, _, metrics, _, _ = build([vpa()])
    rc.run_once()
    assert metrics.observed == [("demo/app", "app", None, None)]


def test_multiple_reasons_are_each_counted():
    d = Decision(
        recommendation=None,
        state=ContainerState(),
        reasons={
            Resource.CPU: (Reason.NO_DATA,),
            Resource.MEMORY: (Reason.SCALE_UP_GC, Reason.CAPPED_AT_MAX),
        },
    )
    rc, _, _, metrics, _, _ = build([vpa()], {"app": d})
    rc.run_once()
    assert ("demo/app", "app", Resource.MEMORY, Reason.CAPPED_AT_MAX) in metrics.decisions
    assert ("demo/app", "app", Resource.MEMORY, Reason.SCALE_UP_GC) in metrics.decisions
    assert metrics.recommendations == []


# --------------------------------------------------------------------------- logging


def decision_events(caplog):
    return [r for r in caplog.records if r.getMessage() == "container_decision"]


def test_decision_log_carries_inputs_thresholds_and_outcome(caplog):
    caplog.set_level(logging.DEBUG)
    sig = ContainerSignals(
        "app",
        gc_percent_windows=(1.0, 6.0, 7.0),
        live_set_bytes=100.0,
        heap_max_bytes=200.0,
        cpu_samples_cores=(0.1, 0.2, 0.3),
        oom_kill_events=1,
        oome_events=2,
        pod_count=2,
    )
    source = FakeSource()
    source.signals["app"] = sig
    v = vpa(current={"app": rec("app", mem=256 * MIB)})
    rc, _, _, _, _, _ = build([v], {"app": change("app")}, source=source)
    rc.run_once()

    (event,) = decision_events(caplog)
    f = event.structured_fields
    assert event.levelno == logging.INFO
    assert f["vpa"] == "demo/app" and f["container"] == "app"
    assert f["gc_percent_windows"] == [1.0, 6.0, 7.0]
    assert f["live_set_bytes"] == 100.0 and f["heap_max_bytes"] == 200.0
    assert f["cpu_sample_count"] == 3
    assert f["cpu_percentile_cores"] == pytest.approx(0.28)  # p90 by interpolation
    assert f["oom_kill_events"] == 1
    assert f["oome_events"] == 2
    assert f["pod_count"] == 2
    assert f["youngest_pod_age_seconds"] == pytest.approx(1000)
    assert f["thresholds"]["gc_high_percent"] == AppConfig().engine.gc_high_percent
    assert f["reasons"]["memory"] == ["scale_up_gc"]
    assert f["previous_target"]["memory"] == 256 * MIB
    assert f["new_target"]["memory"] == 320 * MIB
    assert f["applied"] is True and f["changed"] is True
    assert any(r.levelno == logging.DEBUG for r in caplog.records)


def test_decision_log_carries_live_set_windows_ratios_and_new_thresholds(caplog):
    caplog.set_level(logging.INFO)
    sig = ContainerSignals(
        "app",
        live_set_bytes_windows=(50.0, 150.0, 180.0),
        live_set_bytes=180.0,
        heap_max_bytes=200.0,
    )
    source = FakeSource()
    source.signals["app"] = sig
    rc, _, _, _, _, _ = build([vpa()], source=source)
    rc.run_once()
    f = decision_events(caplog)[0].structured_fields
    assert f["live_set_bytes_windows"] == [50.0, 150.0, 180.0]
    assert f["live_set_bytes"] == 180.0
    assert f["live_ratio_windows"] == [0.25, 0.75, 0.9]
    assert f["thresholds"] == {
        "gc_high_percent": 5.0,
        "gc_low_percent": 1.0,
        "gc_windows_required": 3,
        "scale_down_max_live_set_ratio": 0.5,
        "live_set_high_ratio": 0.80,
        "live_set_target_ratio": 0.60,
        "max_up_step_factor": 1.5,
        "cooldown_seconds": 900.0,
        "scale_down_cooldown_seconds": 3600.0,
        "warmup_seconds": 300.0,
        "cpu_percentile": 90.0,
        "cpu_headroom": 1.15,
    }


def test_live_ratio_windows_empty_without_heap_max(caplog):
    caplog.set_level(logging.INFO)
    source = FakeSource()
    source.signals["app"] = ContainerSignals("app", live_set_bytes_windows=(1.0,))
    rc, _, _, _, _, _ = build([vpa()], source=source)
    rc.run_once()
    assert decision_events(caplog)[0].structured_fields["live_ratio_windows"] == []


def test_new_reasons_flow_unchanged_to_decision_metrics():
    d = Decision(
        recommendation=None,
        state=ContainerState(),
        reasons={
            Resource.MEMORY: (Reason.PENDING_ROLLOUT,),
            Resource.CPU: (Reason.OOME_BUMP,),
        },
    )
    rc, _, _, metrics, _, _ = build([vpa()], {"app": d})
    rc.run_once()
    assert set(metrics.decisions) == {
        ("demo/app", "app", Resource.MEMORY, Reason.PENDING_ROLLOUT),
        ("demo/app", "app", Resource.CPU, Reason.OOME_BUMP),
    }


def test_no_data_and_capped_at_max_are_logged_as_warnings(caplog):
    caplog.set_level(logging.INFO)
    rc, _, _, _, _, _ = build([vpa()])  # default scripted decision has NO_DATA
    rc.run_once()
    assert decision_events(caplog)[0].levelno == logging.WARNING

    caplog.clear()
    capped = Decision(
        recommendation=rec("app"),
        state=ContainerState(),
        reasons={Resource.MEMORY: (Reason.SCALE_UP_GC, Reason.CAPPED_AT_MAX)},
    )
    rc, _, _, _, _, _ = build([vpa()], {"app": capped})
    rc.run_once()
    assert decision_events(caplog)[0].levelno == logging.WARNING


def test_steady_decision_is_logged_as_info(caplog):
    caplog.set_level(logging.INFO)
    steady = Decision(None, ContainerState(), {Resource.MEMORY: (Reason.STEADY,)})
    rc, _, _, _, _, _ = build([vpa()], {"app": steady})
    rc.run_once()
    assert decision_events(caplog)[0].levelno == logging.INFO


# --------------------------------------------------------------------------- health


def test_health_follows_last_success_with_a_fake_clock():
    cfg = AppConfig(interval_seconds=60.0)
    rc, kube, _, _, _, clock = build([vpa()], config=cfg)
    assert rc.is_healthy()  # fresh process
    clock.now += 179
    assert rc.is_healthy()
    clock.now += 2  # 181s since start, no success yet
    assert not rc.is_healthy()
    rc.run_once()
    assert rc.is_healthy()
    clock.now += 180
    assert rc.is_healthy()
    clock.now += 1
    assert not rc.is_healthy()


def test_failed_iteration_does_not_refresh_health():
    cfg = AppConfig(interval_seconds=60.0)
    kube = FakeKube([vpa()])
    rc, _, _, _, _, clock = build(kube=kube, config=cfg)
    rc.run_once()
    kube.list_error = KubeError("down")
    clock.now += 200
    rc.run_once()
    assert not rc.is_healthy()


def test_liveness_survives_a_failing_dependency_but_not_a_stalled_loop():
    # Prometheus (or the API) down: iterations keep finishing with success=False. The process is
    # alive and must not be restarted; only readiness (is_healthy) goes red.
    cfg = AppConfig(interval_seconds=60.0)
    kube = FakeKube([vpa()])
    rc, _, _, _, _, clock = build(kube=kube, config=cfg)
    assert rc.is_alive()  # fresh process
    kube.list_error = KubeError("down")
    for _ in range(20):  # 20 minutes of failing iterations
        clock.now += 60
        rc.run_once()
        assert rc.is_alive()
    assert not rc.is_healthy()
    clock.now += 601  # no iteration finished for > 10 intervals: the loop is stuck
    assert not rc.is_alive()
    kube.list_error = None
    rc.run_once()
    assert rc.is_alive()


def test_liveness_has_a_floor_for_very_short_intervals():
    cfg = AppConfig(interval_seconds=5.0)
    rc, _, _, _, _, clock = build([vpa()], config=cfg)
    clock.now += 119
    assert rc.is_alive()
    clock.now += 2
    assert not rc.is_alive()


# --------------------------------------------------------------------------- run_forever


class StopSpy:
    """Event-like object: records waits and stops after ``limit`` of them."""

    def __init__(self, limit: int):
        self.limit = limit
        self.waits: list[float] = []

    def is_set(self) -> bool:
        return len(self.waits) >= self.limit

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(timeout)
        return self.is_set()


def test_run_forever_sleeps_interval_between_iterations_via_stop_wait():
    rc, kube, _, _, _, _ = build([vpa()], config=AppConfig(interval_seconds=7.0))
    stop = StopSpy(limit=3)
    rc.run_forever(stop)
    assert stop.waits == [7.0, 7.0, 7.0]
    assert len(kube.list_calls) == 3


def test_run_forever_returns_immediately_when_already_stopped():
    import threading

    rc, kube, _, _, _, _ = build([vpa()])
    stop = threading.Event()
    stop.set()
    rc.run_forever(stop)
    assert kube.list_calls == []


def test_run_forever_survives_unexpected_exceptions(caplog):
    class Exploding(FakeMetrics):
        def set_vpa_targets(self, count):
            raise RuntimeError("metrics bug")

    kube = FakeKube([vpa()])
    metrics = Exploding()
    rc = Recommender(
        AppConfig(), kube, FakeSource(), metrics, decide=ScriptedDecide(), clock=Clock()
    )
    stop = StopSpy(limit=2)
    rc.run_forever(stop)
    assert len(kube.list_calls) == 2
    assert metrics.errors == ["internal", "internal"]
    assert any(r.levelno == logging.ERROR for r in caplog.records)
