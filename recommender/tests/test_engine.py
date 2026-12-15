# SPDX-License-Identifier: AGPL-3.0-or-later
import dataclasses
import random

import pytest

from jvm_vpa_recommender.engine import decide, percentile
from jvm_vpa_recommender.models import (
    ContainerPolicy,
    ContainerRecommendation,
    ContainerSignals,
    ContainerState,
    EngineConfig,
    Reason,
    Resource,
)

MIB = 1024**2
GIB = 1024**3
NOW = 1_000_000.0
CFG = EngineConfig()  # defaults: gc 5/1, 3 windows, +25%/-10%, 16Mi granularity, ...
MEM = Resource.MEMORY
CPU = Resource.CPU

HIGH = (9.0, 9.0, 9.0)
LOW = (0.2, 0.2, 0.2)


def sig(**kw) -> ContainerSignals:
    base = {
        "container_name": "app",
        "gc_percent_windows": (3.0, 3.0, 3.0),
        "live_set_bytes": 100.0 * MIB,
        "live_set_bytes_windows": (100.0 * MIB,) * 3,
        "heap_max_bytes": 1.0 * GIB,
        "youngest_pod_age_seconds": 10_000.0,
        "pod_count": 2,
    }
    base.update(kw)
    return ContainerSignals(**base)


def cur(mem: float | None = 512 * MIB, cpu: float | None = None, **kw) -> ContainerRecommendation:
    target = {}
    if mem is not None:
        target[MEM] = mem
    if cpu is not None:
        target[CPU] = cpu
    return ContainerRecommendation(
        container_name="app",
        target=target,
        lower_bound=kw.get("lower_bound", target),
        upper_bound=kw.get("upper_bound", target),
        uncapped_target=kw.get("uncapped_target", target),
    )


def pol(**kw) -> ContainerPolicy:
    kw.setdefault("container_name", "app")
    return ContainerPolicy(**kw)


MEM_ONLY = pol(controlled_resources=(MEM,))
CPU_ONLY = pol(controlled_resources=(CPU,))
NO_STATE = ContainerState()


def run(signals=None, policy=None, current="default", state=NO_STATE, config=CFG, now=NOW):
    return decide(
        signals if signals is not None else sig(),
        policy if policy is not None else MEM_ONLY,
        cur() if current == "default" else current,
        state,
        config,
        now,
    )


def mem_target(decision) -> float:
    return decision.recommendation.target[MEM]


# --- percentile helper ---


@pytest.mark.parametrize(
    ("values", "pct", "expected"),
    [
        ([1, 2, 3, 4, 5], 90, 4.6),  # rank 3.6 -> 4 + 0.6 * (5 - 4)
        ([1, 2, 3, 4], 50, 2.5),  # rank 1.5 -> midway between 2 and 3
        ([5, 1, 4, 2, 3], 50, 3.0),  # unsorted input
        ([7], 90, 7.0),
        ([1, 2, 3], 100, 3.0),
        ([1, 2, 3], 50, 2.0),
        ([10, 20], 25, 12.5),
    ],
)
def test_percentile_linear_interpolation(values, pct, expected):
    assert percentile(values, pct) == pytest.approx(expected)


def test_percentile_empty_raises():
    with pytest.raises(ValueError):
        percentile([], 90)


# --- memory: no data ---


def test_no_gc_windows_and_no_oom_keeps_memory_with_no_data():
    d = run(sig(gc_percent_windows=(), live_set_bytes_windows=()))
    assert d.reasons == {MEM: (Reason.NO_DATA,)}
    assert mem_target(d) == 512 * MIB
    assert d.state == NO_STATE


def test_no_data_wins_over_warmup_and_cooldown():
    d = run(
        sig(gc_percent_windows=(), live_set_bytes_windows=(), youngest_pod_age_seconds=1.0),
        state=ContainerState(last_change_at=NOW - 1, last_change_direction="up"),
    )
    assert d.reasons[MEM] == (Reason.NO_DATA,)


# --- memory: OOM bump ---


def test_oom_bumps_baseline_by_factor():
    d = run(sig(oom_kill_events=1))
    assert d.reasons[MEM] == (Reason.OOM_BUMP,)
    assert mem_target(d) == 768 * MIB
    assert d.state == ContainerState(last_change_at=NOW, last_change_direction="up")


def test_oom_works_without_any_gc_windows():
    d = run(sig(oom_kill_events=2, gc_percent_windows=()))
    assert d.reasons[MEM] == (Reason.OOM_BUMP,)
    assert mem_target(d) == 768 * MIB


def test_oom_bypasses_warmup():
    d = run(sig(oom_kill_events=1, youngest_pod_age_seconds=5.0))
    assert d.reasons[MEM] == (Reason.OOM_BUMP,)


def test_oom_bypasses_unknown_pod_age():
    d = run(sig(oom_kill_events=1, youngest_pod_age_seconds=None))
    assert d.reasons[MEM] == (Reason.OOM_BUMP,)


def test_oom_inside_cooldown_keeps_value():
    state = ContainerState(last_change_at=NOW - 100, last_change_direction="up")
    d = run(sig(oom_kill_events=1), state=state)
    assert d.reasons[MEM] == (Reason.COOLDOWN,)
    assert mem_target(d) == 512 * MIB
    assert d.state == state


def test_oom_after_cooldown_bumps_again():
    state = ContainerState(last_change_at=NOW - 900, last_change_direction="up")
    d = run(sig(oom_kill_events=1), state=state)
    assert d.reasons[MEM] == (Reason.OOM_BUMP,)


def test_oom_wins_over_high_gc():
    d = run(sig(oom_kill_events=1, gc_percent_windows=HIGH))
    assert d.reasons[MEM] == (Reason.OOM_BUMP,)
    assert mem_target(d) == 768 * MIB  # 1.5x, not 1.25x


def test_oom_capped_at_max():
    d = run(
        sig(oom_kill_events=1),
        policy=pol(controlled_resources=(MEM,), max_allowed={MEM: 640 * MIB}),
    )
    assert d.reasons[MEM] == (Reason.OOM_BUMP, Reason.CAPPED_AT_MAX)
    assert mem_target(d) == 640 * MIB
    assert d.recommendation.uncapped_target[MEM] == 768 * MIB
    assert d.state.last_change_direction == "up"


def test_oom_when_already_at_max_does_not_touch_state():
    d = run(
        sig(oom_kill_events=1),
        policy=pol(controlled_resources=(MEM,), max_allowed={MEM: 512 * MIB}),
    )
    assert d.reasons[MEM] == (Reason.OOM_BUMP, Reason.CAPPED_AT_MAX)
    assert mem_target(d) == 512 * MIB
    assert d.state == NO_STATE


def test_oom_without_any_known_baseline_emits_nothing():
    d = run(sig(oom_kill_events=1), current=None)
    assert d.recommendation is None
    assert d.reasons[MEM] == (Reason.NO_DATA,)
    assert d.state == NO_STATE


# --- memory: warm-up and cooldown ---------------------------------------------------------------


def test_warmup_keeps_value():
    d = run(sig(gc_percent_windows=HIGH, youngest_pod_age_seconds=299.0))
    assert d.reasons[MEM] == (Reason.WARMUP,)
    assert mem_target(d) == 512 * MIB
    assert d.state == NO_STATE


def test_warmup_boundary_is_exclusive():
    d = run(sig(gc_percent_windows=HIGH, youngest_pod_age_seconds=300.0))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


def test_unknown_pod_age_is_treated_as_warmup_when_unsure():
    d = run(sig(gc_percent_windows=HIGH, youngest_pod_age_seconds=None))
    assert d.reasons[MEM] == (Reason.WARMUP,)


def test_warmup_wins_over_cooldown():
    d = run(
        sig(gc_percent_windows=HIGH, youngest_pod_age_seconds=1.0),
        state=ContainerState(last_change_at=NOW - 1),
    )
    assert d.reasons[MEM] == (Reason.WARMUP,)


def test_cooldown_blocks_scale_up():
    state = ContainerState(last_change_at=NOW - 899, last_change_direction="down")
    d = run(sig(gc_percent_windows=HIGH), state=state)
    assert d.reasons[MEM] == (Reason.COOLDOWN,)
    assert mem_target(d) == 512 * MIB
    assert d.state == state


def test_cooldown_boundary_is_exclusive():
    d = run(sig(gc_percent_windows=HIGH), state=ContainerState(last_change_at=NOW - 900))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


def test_cooldown_blocks_scale_down():
    d = run(sig(gc_percent_windows=LOW), state=ContainerState(last_change_at=NOW - 10))
    assert d.reasons[MEM] == (Reason.COOLDOWN,)


def test_future_last_change_counts_as_cooldown():
    d = run(sig(gc_percent_windows=HIGH), state=ContainerState(last_change_at=NOW + 50))
    assert d.reasons[MEM] == (Reason.COOLDOWN,)


def test_custom_cooldown_from_config():
    cfg = dataclasses.replace(CFG, cooldown_seconds=10.0)
    d = run(sig(gc_percent_windows=HIGH), state=ContainerState(last_change_at=NOW - 11), config=cfg)
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


# --- memory: scale up ---


def test_scale_up_when_all_required_windows_high():
    d = run(sig(gc_percent_windows=HIGH))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)
    assert mem_target(d) == 640 * MIB
    assert d.state == ContainerState(last_change_at=NOW, last_change_direction="up")


def test_scale_up_uses_only_newest_required_windows():
    d = run(sig(gc_percent_windows=(0.0, 0.0, 9.0, 9.0, 9.0)))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


def test_one_low_window_among_newest_prevents_scale_up():
    d = run(sig(gc_percent_windows=(9.0, 9.0, 0.5)))
    assert d.reasons[MEM] == (Reason.STEADY,)


def test_threshold_is_exclusive_for_scale_up():
    d = run(sig(gc_percent_windows=(5.0, 5.0, 5.0)))
    assert d.reasons[MEM] == (Reason.STEADY,)


def test_fewer_windows_than_required_is_steady_even_if_high():
    d = run(sig(gc_percent_windows=(50.0, 50.0)))
    assert d.reasons[MEM] == (Reason.STEADY,)
    assert d.state == NO_STATE


def test_fewer_windows_than_required_is_steady_even_if_low():
    d = run(sig(gc_percent_windows=(0.0, 0.0)))
    assert d.reasons[MEM] == (Reason.STEADY,)


def test_required_windows_comes_from_config():
    cfg = dataclasses.replace(CFG, gc_windows_required=2)
    d = run(sig(gc_percent_windows=(9.0, 9.0)), config=cfg)
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


def test_scale_up_rounds_up_to_granularity():
    d = run(current=cur(mem=100 * MIB), signals=sig(gc_percent_windows=HIGH))
    assert mem_target(d) == 128 * MIB  # 125Mi -> next multiple of 16Mi


def test_scale_up_float_noise_does_not_add_a_granule():
    # 1.1 * 1000Mi is 1100.0000000000002Mi in floating point: must not cost an extra granule
    cfg = dataclasses.replace(CFG, memory_granularity_bytes=8 * MIB, scale_up_step=0.1)
    d = run(current=cur(mem=1000 * MIB), signals=sig(gc_percent_windows=HIGH), config=cfg)
    assert mem_target(d) == 1104 * MIB  # 1100Mi -> 1104Mi
    cfg = dataclasses.replace(CFG, memory_granularity_bytes=MIB, scale_up_step=0.1)
    d = run(current=cur(mem=1000 * MIB), signals=sig(gc_percent_windows=HIGH), config=cfg)
    assert mem_target(d) == pytest.approx(1100 * MIB)


def test_scale_up_capped_at_max():
    d = run(
        sig(gc_percent_windows=HIGH),
        policy=pol(controlled_resources=(MEM,), max_allowed={MEM: 600 * MIB}),
    )
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC, Reason.CAPPED_AT_MAX)
    assert mem_target(d) == 600 * MIB
    assert d.recommendation.uncapped_target[MEM] == 640 * MIB
    assert d.state == ContainerState(last_change_at=NOW, last_change_direction="up")


def test_scale_up_exactly_at_max_is_not_capped():
    d = run(
        sig(gc_percent_windows=HIGH),
        policy=pol(controlled_resources=(MEM,), max_allowed={MEM: 640 * MIB}),
    )
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


def test_scale_up_raised_to_min():
    d = run(
        sig(gc_percent_windows=HIGH),
        current=cur(mem=100 * MIB),
        policy=pol(controlled_resources=(MEM,), min_allowed={MEM: 256 * MIB}),
    )
    assert mem_target(d) == 256 * MIB
    assert d.recommendation.uncapped_target[MEM] == 128 * MIB
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


# --- memory: scale down ---


def test_scale_down_when_low_and_live_set_small():
    d = run(sig(gc_percent_windows=LOW))
    assert d.reasons[MEM] == (Reason.SCALE_DOWN,)
    assert mem_target(d) == 464 * MIB  # 460.8Mi rounded up to 16Mi
    assert d.state == ContainerState(last_change_at=NOW, last_change_direction="down")


def test_scale_down_allowed_when_never_changed_before():
    assert run(sig(gc_percent_windows=LOW), state=NO_STATE).reasons[MEM] == (Reason.SCALE_DOWN,)


def test_scale_down_blocked_by_scale_down_cooldown():
    state = ContainerState(last_change_at=NOW - 3599, last_change_direction="up")
    d = run(sig(gc_percent_windows=LOW), state=state)
    assert d.reasons[MEM] == (Reason.STEADY,)
    assert d.state == state
    assert mem_target(d) == 512 * MIB


def test_scale_down_cooldown_boundary_is_inclusive():
    state = ContainerState(last_change_at=NOW - 3600, last_change_direction="up")
    assert run(sig(gc_percent_windows=LOW), state=state).reasons[MEM] == (Reason.SCALE_DOWN,)


def test_scale_down_cooldown_does_not_block_scale_up():
    state = ContainerState(last_change_at=NOW - 1000, last_change_direction="down")
    assert run(sig(gc_percent_windows=HIGH), state=state).reasons[MEM] == (Reason.SCALE_UP_GC,)


@pytest.mark.parametrize(
    ("live_windows", "heap"),
    [
        ((600 * MIB,) * 3, GIB),  # ratio 0.586 >= 0.5
        ((512 * MIB,) * 3, GIB),  # ratio exactly 0.5 (exclusive)
        ((100 * MIB, 100 * MIB, 600 * MIB), GIB),  # newest window too high
        ((), GIB),  # unknown live set: do not shrink
        ((100 * MIB, 100 * MIB), GIB),  # fewer live windows than required
        ((100 * MIB,) * 3, None),  # unknown heap max: do not shrink
        ((100 * MIB,) * 3, 0.0),  # degenerate heap max
    ],
)
def test_scale_down_blocked_by_live_set_ratio(live_windows, heap):
    d = run(sig(gc_percent_windows=LOW, live_set_bytes_windows=live_windows, heap_max_bytes=heap))
    assert d.reasons[MEM] == (Reason.STEADY,)
    assert mem_target(d) == 512 * MIB
    assert d.state == NO_STATE


def test_scale_down_ignores_the_single_live_set_value_without_windows():
    d = run(sig(gc_percent_windows=LOW, live_set_bytes_windows=(), live_set_bytes=1.0))
    assert d.reasons[MEM] == (Reason.STEADY,)


def test_low_threshold_is_exclusive_for_scale_down():
    assert run(sig(gc_percent_windows=(1.0, 1.0, 1.0))).reasons[MEM] == (Reason.STEADY,)


def test_one_high_window_among_newest_prevents_scale_down():
    assert run(sig(gc_percent_windows=(0.1, 0.1, 2.0))).reasons[MEM] == (Reason.STEADY,)


def test_scale_down_uses_only_newest_required_windows():
    assert run(sig(gc_percent_windows=(9.0, 9.0, 0.1, 0.1, 0.1))).reasons[MEM] == (
        Reason.SCALE_DOWN,
    )


def test_scale_down_pinned_by_min_is_steady_and_leaves_state_unchanged():
    d = run(
        sig(gc_percent_windows=LOW),
        policy=pol(controlled_resources=(MEM,), min_allowed={MEM: 512 * MIB}),
    )
    assert mem_target(d) == 512 * MIB
    assert d.state == NO_STATE
    # Not below the baseline -> STEADY, never SCALE_DOWN.
    assert d.reasons[MEM] == (Reason.STEADY,)


def test_scale_down_clamped_to_min_when_partially_blocked():
    d = run(
        sig(gc_percent_windows=LOW),
        policy=pol(controlled_resources=(MEM,), min_allowed={MEM: 480 * MIB}),
    )
    assert mem_target(d) == 480 * MIB
    assert d.state.last_change_direction == "down"


# --- memory: steady ---


@pytest.mark.parametrize(
    "windows", [(3.0, 3.0, 3.0), (1.0, 5.0, 3.0), (5.0, 5.0, 5.0), (1.0, 1.0, 1.0)]
)
def test_dead_band_is_steady(windows):
    d = run(sig(gc_percent_windows=windows))
    assert d.reasons[MEM] == (Reason.STEADY,)
    assert mem_target(d) == 512 * MIB
    assert d.state == NO_STATE


# --- baseline fallback ---


def test_baseline_prefers_current_target_over_requests():
    # requests differ from the target by less than a rollout: both are "known", target wins
    d = run(
        sig(gc_percent_windows=HIGH, current_requests={MEM: 520.0 * MIB}),
        current=cur(mem=512 * MIB),
    )
    assert mem_target(d) == 640 * MIB


def test_baseline_falls_back_to_current_requests():
    d = run(sig(gc_percent_windows=HIGH, current_requests={MEM: 400.0 * MIB}), current=None)
    assert mem_target(d) == 512 * MIB  # 500Mi -> 512Mi


def test_baseline_falls_back_to_requests_when_current_lacks_the_resource():
    d = run(
        sig(gc_percent_windows=HIGH, current_requests={MEM: 400.0 * MIB}),
        current=cur(mem=None, cpu=0.5),
    )
    assert mem_target(d) == 512 * MIB


def test_baseline_falls_back_to_min_allowed():
    d = run(
        sig(gc_percent_windows=HIGH),
        current=None,
        policy=pol(controlled_resources=(MEM,), min_allowed={MEM: 256 * MIB}),
    )
    assert mem_target(d) == 320 * MIB


def test_nothing_known_and_nothing_changed_gives_no_recommendation():
    d = run(sig(gc_percent_windows=(3.0, 3.0, 3.0)), current=None)
    assert d.recommendation is None
    assert d.reasons[MEM] == (Reason.STEADY,)
    assert d.state == NO_STATE


def test_nothing_known_with_no_data_gives_no_recommendation():
    d = run(sig(gc_percent_windows=(), live_set_bytes_windows=()), current=None)
    assert d.recommendation is None
    assert d.reasons[MEM] == (Reason.NO_DATA,)


def test_kept_resource_reports_baseline_from_requests():
    d = run(sig(gc_percent_windows=(), current_requests={MEM: 300.0 * MIB}), current=None)
    assert mem_target(d) == 300 * MIB


# --- bounds and uncapped ---


def test_bounds_derive_from_target():
    d = run(sig(gc_percent_windows=HIGH))
    rec = d.recommendation
    assert rec.target[MEM] == 640 * MIB
    assert rec.lower_bound[MEM] == 576 * MIB  # 0.9x
    assert rec.upper_bound[MEM] == 800 * MIB  # 1.25x
    assert rec.uncapped_target[MEM] == 640 * MIB
    assert rec.container_name == "app"


def test_bounds_are_clamped_to_policy():
    d = run(
        sig(gc_percent_windows=HIGH),
        policy=pol(
            controlled_resources=(MEM,),
            min_allowed={MEM: 600 * MIB},
            max_allowed={MEM: 700 * MIB},
        ),
    )
    rec = d.recommendation
    assert rec.target[MEM] == 640 * MIB
    assert rec.lower_bound[MEM] == 600 * MIB
    assert rec.upper_bound[MEM] == 700 * MIB


def test_bounds_never_cross_target_when_clamping_moves_it():
    d = run(
        sig(gc_percent_windows=HIGH),
        policy=pol(controlled_resources=(MEM,), max_allowed={MEM: 600 * MIB}),
    )
    rec = d.recommendation
    assert rec.lower_bound[MEM] <= rec.target[MEM] <= rec.upper_bound[MEM]
    assert rec.upper_bound[MEM] == 600 * MIB


def test_bounds_use_config_factors():
    cfg = dataclasses.replace(CFG, lower_bound_factor=0.5, upper_bound_factor=2.0)
    rec = run(sig(gc_percent_windows=(3.0, 3.0, 3.0)), config=cfg).recommendation
    assert rec.lower_bound[MEM] == 256 * MIB
    assert rec.upper_bound[MEM] == 1024 * MIB


def test_kept_resource_preserves_previous_uncapped_target():
    previous = cur(mem=512 * MIB, uncapped_target={MEM: 700.0 * MIB})
    d = run(sig(gc_percent_windows=(3.0, 3.0, 3.0)), current=previous)
    assert d.recommendation.target[MEM] == 512 * MIB
    assert d.recommendation.uncapped_target[MEM] == 700 * MIB


def test_kept_resource_without_previous_uncapped_uses_baseline():
    d = run(
        sig(gc_percent_windows=(3.0, 3.0, 3.0), current_requests={MEM: 300.0 * MIB}), current=None
    )
    assert d.recommendation.uncapped_target[MEM] == 300 * MIB


# --- CPU ---


def test_cpu_percentile_times_headroom_hand_computed():
    # p90 of [0.1..0.5]: rank 0.9 * 4 = 3.6 -> 0.4 + 0.6 * 0.1 = 0.46; * 1.15 = 0.529 -> 0.53
    d = run(sig(cpu_samples_cores=(0.5, 0.1, 0.3, 0.2, 0.4)), policy=CPU_ONLY, current=None)
    assert d.recommendation.target[CPU] == pytest.approx(0.53)
    assert d.reasons == {CPU: (Reason.CPU_TRACKING,)}


def test_memory_only_policy_ignores_cpu_samples_and_publishes_no_cpu():
    d = run(
        sig(cpu_samples_cores=(0.5, 0.1, 0.3), gc_percent_windows=(1.0, 1.0, 1.0)),
        policy=MEM_ONLY,
        current=cur(),
    )
    assert CPU not in d.recommendation.target
    assert CPU not in d.reasons
    assert MEM in d.reasons


def test_cpu_uses_configured_percentile_and_headroom():
    cfg = dataclasses.replace(
        CFG, cpu_percentile=50.0, cpu_headroom=1.0, cpu_granularity_cores=0.001
    )
    d = run(sig(cpu_samples_cores=(1.0, 2.0, 3.0, 4.0)), policy=CPU_ONLY, current=None, config=cfg)
    assert d.recommendation.target[CPU] == pytest.approx(2.5)


def test_cpu_rounds_up_to_granularity():
    cfg = dataclasses.replace(
        CFG, cpu_headroom=1.0, cpu_granularity_cores=0.05, cpu_percentile=100.0
    )
    d = run(sig(cpu_samples_cores=(0.11,)), policy=CPU_ONLY, current=None, config=cfg)
    assert d.recommendation.target[CPU] == pytest.approx(0.15)


def test_cpu_exact_multiple_is_not_rounded_up_by_float_noise():
    cfg = dataclasses.replace(
        CFG, cpu_headroom=1.0, cpu_granularity_cores=0.01, cpu_percentile=100.0
    )
    d = run(sig(cpu_samples_cores=(0.29,)), policy=CPU_ONLY, current=None, config=cfg)
    assert d.recommendation.target[CPU] == pytest.approx(0.29)


def test_cpu_change_within_dead_band_keeps_current_target():
    # p100 0.17 * 1.0 = 0.17 vs current 0.18: |change| = 5.6% < 15% -> hold, no jitter.
    cfg = dataclasses.replace(CFG, cpu_headroom=1.0, cpu_percentile=100.0)
    current = cur(mem=None, cpu=0.18)
    d = run(sig(cpu_samples_cores=(0.17,)), policy=CPU_ONLY, current=current, config=cfg)
    assert d.recommendation.target[CPU] == pytest.approx(0.18)
    assert d.reasons == {CPU: (Reason.STEADY,)}


def test_cpu_change_beyond_dead_band_is_applied():
    # 0.25 vs current 0.18: +38.9% > 15% -> follow usage.
    cfg = dataclasses.replace(CFG, cpu_headroom=1.0, cpu_percentile=100.0)
    current = cur(mem=None, cpu=0.18)
    d = run(sig(cpu_samples_cores=(0.25,)), policy=CPU_ONLY, current=current, config=cfg)
    assert d.recommendation.target[CPU] == pytest.approx(0.25)
    assert d.reasons == {CPU: (Reason.CPU_TRACKING,)}


def test_cpu_dead_band_threshold_is_configurable_and_zero_disables_it():
    cfg = dataclasses.replace(CFG, cpu_headroom=1.0, cpu_percentile=100.0, cpu_change_threshold=0.0)
    current = cur(mem=None, cpu=0.18)
    d = run(sig(cpu_samples_cores=(0.17,)), policy=CPU_ONLY, current=current, config=cfg)
    assert d.recommendation.target[CPU] == pytest.approx(0.17)


def test_cpu_is_held_while_the_youngest_pod_is_warming_up():
    # A fresh JVM burns CPU on start-up; its samples must not move the target.
    d = run(
        sig(cpu_samples_cores=(0.9,), youngest_pod_age_seconds=10.0),
        policy=CPU_ONLY,
        current=cur(mem=None, cpu=0.2),
    )
    assert d.recommendation.target[CPU] == pytest.approx(0.2)
    assert d.reasons == {CPU: (Reason.WARMUP,)}


def test_cpu_waits_until_the_window_holds_only_post_warmup_samples_of_current_pods():
    # The usage window (cpu_settle_seconds) must fit entirely after the start-up phase of the
    # youngest pod: hold until age >= warmup + window, otherwise the window still contains
    # the JVM start-up CPU burst (or samples of replaced pods) and the percentile oscillates.
    cfg = dataclasses.replace(CFG, warmup_seconds=90.0, cpu_settle_seconds=300.0)
    for age in (100.0, 300.0, 389.0):
        held = run(
            sig(cpu_samples_cores=(0.9,), youngest_pod_age_seconds=age),
            policy=CPU_ONLY,
            current=cur(mem=None, cpu=0.2),
            config=cfg,
        )
        assert held.recommendation.target[CPU] == pytest.approx(0.2)
        assert held.reasons == {CPU: (Reason.WARMUP,)}
    ready = run(
        sig(cpu_samples_cores=(0.9,), youngest_pod_age_seconds=390.0),
        policy=CPU_ONLY,
        current=cur(mem=None, cpu=0.2),
        config=cfg,
    )
    assert ready.reasons == {CPU: (Reason.CPU_TRACKING,)}


def test_cpu_change_starts_the_cooldown_and_is_held_during_it():
    first = run(sig(cpu_samples_cores=(0.9,)), policy=CPU_ONLY, current=cur(mem=None, cpu=0.2))
    assert first.recommendation.target[CPU] > 0.2
    assert first.state.cpu_last_change_at == NOW
    assert first.state.last_change_at is None  # memory clock untouched
    held = run(
        sig(cpu_samples_cores=(0.2,)),
        policy=CPU_ONLY,
        current=first.recommendation,
        state=first.state,
        now=NOW + CFG.cooldown_seconds - 1,
    )
    assert held.recommendation.target[CPU] == first.recommendation.target[CPU]
    assert held.reasons == {CPU: (Reason.COOLDOWN,)}


def test_cpu_without_any_baseline_is_not_held_by_warmup():
    d = run(
        sig(cpu_samples_cores=(0.5,), youngest_pod_age_seconds=10.0),
        policy=CPU_ONLY,
        current=None,
    )
    assert d.reasons == {CPU: (Reason.CPU_TRACKING,)}


def test_cpu_clamped_to_max_and_min_with_uncapped_reported():
    samples = (0.5, 0.1, 0.3, 0.2, 0.4)
    capped = run(
        sig(cpu_samples_cores=samples),
        policy=pol(controlled_resources=(CPU,), max_allowed={CPU: 0.4}),
        current=None,
    )
    assert capped.recommendation.target[CPU] == pytest.approx(0.4)
    assert capped.recommendation.uncapped_target[CPU] == pytest.approx(0.53)
    floored = run(
        sig(cpu_samples_cores=samples),
        policy=pol(controlled_resources=(CPU,), min_allowed={CPU: 1.0}),
        current=None,
    )
    assert floored.recommendation.target[CPU] == pytest.approx(1.0)


def test_cpu_bounds():
    rec = run(
        sig(cpu_samples_cores=(0.5, 0.1, 0.3, 0.2, 0.4)), policy=CPU_ONLY, current=None
    ).recommendation
    assert rec.lower_bound[CPU] == pytest.approx(0.48)  # 0.477 up to 0.01
    assert rec.upper_bound[CPU] == pytest.approx(0.67)  # 0.6625 up to 0.01


def test_cpu_no_samples_keeps_baseline():
    d = run(sig(cpu_samples_cores=()), policy=CPU_ONLY, current=cur(mem=None, cpu=0.5))
    assert d.reasons == {CPU: (Reason.NO_DATA,)}
    assert d.recommendation.target[CPU] == 0.5


def test_cpu_no_samples_no_baseline_no_recommendation():
    d = run(sig(cpu_samples_cores=()), policy=CPU_ONLY, current=None)
    assert d.recommendation is None
    assert d.reasons == {CPU: (Reason.NO_DATA,)}


def test_cpu_ignores_non_finite_samples():
    d = run(sig(cpu_samples_cores=(float("nan"), 0.2, float("inf"))), policy=CPU_ONLY, current=None)
    assert d.recommendation.target[CPU] == pytest.approx(0.23)
    d = run(sig(cpu_samples_cores=(float("nan"),)), policy=CPU_ONLY, current=None)
    assert d.reasons == {CPU: (Reason.NO_DATA,)}


def test_cpu_ignores_warmup_cooldown_and_oom():
    state = ContainerState(last_change_at=NOW - 1, last_change_direction="up")
    d = run(
        sig(cpu_samples_cores=(0.2,), youngest_pod_age_seconds=1.0, oom_kill_events=3),
        policy=CPU_ONLY,
        current=None,
        state=state,
    )
    assert d.reasons == {CPU: (Reason.CPU_TRACKING,)}


def test_cpu_never_touches_the_memory_clock():
    state = ContainerState(last_change_at=NOW - 5000, last_change_direction="down")
    d = run(
        sig(cpu_samples_cores=(0.2, 0.9)),
        policy=CPU_ONLY,
        current=cur(mem=None, cpu=0.1),
        state=state,
    )
    assert d.recommendation.target[CPU] != 0.1  # it did change...
    assert d.state == dataclasses.replace(state, cpu_last_change_at=NOW)  # only the CPU clock
    # no baseline -> nothing counts as a change, nothing is recorded
    assert run(sig(cpu_samples_cores=(0.9,)), policy=CPU_ONLY, current=None).state == NO_STATE


# --- both resources, controlled_resources ---


def test_both_resources_are_decided_independently():
    d = run(
        sig(gc_percent_windows=HIGH, cpu_samples_cores=(0.2,) * 10),
        policy=pol(),
        current=cur(mem=512 * MIB, cpu=0.1),
    )
    assert d.reasons == {MEM: (Reason.SCALE_UP_GC,), CPU: (Reason.CPU_TRACKING,)}
    assert d.recommendation.target[MEM] == 640 * MIB
    assert d.recommendation.target[CPU] == pytest.approx(0.23)
    assert d.state.last_change_direction == "up"


def test_memory_kept_while_cpu_changes_carries_both():
    d = run(
        sig(gc_percent_windows=(3.0, 3.0, 3.0), cpu_samples_cores=(0.2,)),
        policy=pol(),
        current=cur(mem=512 * MIB, cpu=0.1),
    )
    assert d.reasons == {MEM: (Reason.STEADY,), CPU: (Reason.CPU_TRACKING,)}
    assert d.recommendation.target[MEM] == 512 * MIB
    assert d.state == ContainerState(cpu_last_change_at=NOW)


def test_memory_only_policy_emits_no_cpu():
    d = run(
        sig(gc_percent_windows=HIGH, cpu_samples_cores=(0.2,)),
        policy=MEM_ONLY,
        current=cur(mem=512 * MIB, cpu=0.1),
    )
    assert set(d.reasons) == {MEM}
    rec = d.recommendation
    for values in (rec.target, rec.lower_bound, rec.upper_bound, rec.uncapped_target):
        assert set(values) == {MEM}


def test_cpu_only_policy_leaves_state_and_memory_alone():
    d = run(
        sig(gc_percent_windows=HIGH, oom_kill_events=5, cpu_samples_cores=(0.2,)),
        policy=CPU_ONLY,
        current=cur(mem=512 * MIB, cpu=0.1),
    )
    assert set(d.reasons) == {CPU}
    assert set(d.recommendation.target) == {CPU}
    assert d.state == ContainerState(cpu_last_change_at=NOW)


def test_no_controlled_resources_yields_nothing():
    d = run(sig(), policy=pol(controlled_resources=()))
    assert d.recommendation is None
    assert d.reasons == {}
    assert d.state == NO_STATE


def test_every_controlled_resource_gets_a_reason():
    d = run(
        sig(gc_percent_windows=(), live_set_bytes_windows=(), cpu_samples_cores=()),
        policy=pol(),
        current=None,
    )
    assert d.reasons == {MEM: (Reason.NO_DATA,), CPU: (Reason.NO_DATA,)}
    assert d.recommendation is None


def test_container_name_comes_from_signals_not_policy():
    d = run(
        sig(container_name="sidecar"), policy=pol(container_name="*", controlled_resources=(MEM,))
    )
    assert d.recommendation.container_name == "sidecar"


# --- purity ---


def test_decide_is_deterministic():
    args = (sig(gc_percent_windows=HIGH), pol(), cur(cpu=0.1), NO_STATE, CFG, NOW)
    assert decide(*args) == decide(*args)


# --- no-oscillation property ---


def _simulate(windows_per_step: list[tuple[float, ...]], step_seconds: float, cfg: EngineConfig):
    """Feed the engine one signal per step, threading target and state like the loop does."""
    state = NO_STATE
    current = cur(mem=512 * MIB)
    changes = []  # (time, direction)
    for i, windows in enumerate(windows_per_step):
        now = NOW + i * step_seconds
        d = decide(sig(gc_percent_windows=windows), MEM_ONLY, current, state, cfg, now)
        if d.state != state:
            changes.append((now, d.state.last_change_direction))
        state = d.state
        current = d.recommendation
    return changes


def test_alternating_high_low_windows_never_change_back_to_back_within_cooldown():
    pattern = [HIGH, LOW] * 100  # worst case: the signal flips every step
    changes = _simulate(pattern, step_seconds=60.0, cfg=CFG)
    assert changes, "scenario should produce at least one change"
    for (t1, dir1), (t2, dir2) in zip(changes, changes[1:], strict=False):
        assert t2 - t1 >= CFG.cooldown_seconds
        if dir1 == "up" and dir2 == "down":
            assert t2 - t1 >= CFG.scale_down_cooldown_seconds


def test_random_signals_respect_cooldowns():
    rng = random.Random(1234)
    pool = [HIGH, LOW, (3.0, 3.0, 3.0), (9.0, 0.1, 9.0)]
    pattern = [rng.choice(pool) for _ in range(500)]
    changes = _simulate(pattern, step_seconds=30.0, cfg=CFG)
    for (t1, _), (t2, dir2) in zip(changes, changes[1:], strict=False):
        assert t2 - t1 >= CFG.cooldown_seconds
        if dir2 == "down":
            assert t2 - t1 >= CFG.scale_down_cooldown_seconds


# --- live-set trigger and proportional sizing ---

REQ512 = {MEM: 512.0 * MIB}
HEAP358 = 358.0 * MIB


def live_sig(live_mib, heap=HEAP358, gc=(0.5, 0.5, 0.5), requests=REQ512, **kw):
    return sig(
        gc_percent_windows=gc,
        live_set_bytes=live_mib * MIB,
        live_set_bytes_windows=(live_mib * MIB,) * 3,
        heap_max_bytes=heap,
        current_requests=requests,
        **kw,
    )


def test_worked_example_live_trigger_sizes_proportionally():
    # live 300Mi / heap 358Mi = 0.838 > 0.80; heap_fraction 358/512; 300 / 0.6 / 0.699 = 715Mi
    d = run(live_sig(300))
    assert d.reasons[MEM] == (Reason.SCALE_UP_LIVE_SET,)
    assert mem_target(d) == 720 * MIB
    assert d.state == ContainerState(last_change_at=NOW, last_change_direction="up")


def test_live_trigger_threshold_is_exclusive():
    d = run(live_sig(0.8 * 358))
    assert d.reasons[MEM] == (Reason.STEADY,)


def test_live_trigger_needs_all_newest_windows_high():
    d = run(sig(live_set_bytes_windows=(300 * MIB, 300 * MIB, 200 * MIB), heap_max_bytes=HEAP358))
    assert d.reasons[MEM] == (Reason.STEADY,)


def test_live_trigger_needs_enough_windows():
    d = run(sig(live_set_bytes_windows=(300 * MIB, 300 * MIB), heap_max_bytes=HEAP358))
    assert d.reasons[MEM] == (Reason.STEADY,)


@pytest.mark.parametrize("heap", [None, 0.0])
def test_live_trigger_needs_a_usable_heap_max(heap):
    d = run(sig(live_set_bytes_windows=(300 * MIB,) * 3, heap_max_bytes=heap))
    assert d.reasons[MEM] == (Reason.STEADY,)


def test_live_trigger_without_gc_trigger_even_with_quiet_gc():
    d = run(live_sig(300, gc=(0.0, 0.0, 0.0)))
    assert d.reasons[MEM] == (Reason.SCALE_UP_LIVE_SET,)


def test_live_trigger_works_when_gc_windows_are_fewer_than_required():
    d = run(live_sig(300, gc=(9.0,)))
    assert d.reasons[MEM] == (Reason.SCALE_UP_LIVE_SET,)


def test_gc_trigger_without_live_data_uses_flat_step():
    d = run(sig(gc_percent_windows=HIGH, live_set_bytes_windows=(), live_set_bytes=None))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)
    assert mem_target(d) == 640 * MIB


def test_gc_trigger_ignores_proportional_sizing():
    d = run(live_sig(100, gc=HIGH))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)
    assert mem_target(d) == 640 * MIB


def test_both_triggers_report_both_reasons_and_take_the_larger_candidate():
    d = run(live_sig(300, gc=HIGH))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC, Reason.SCALE_UP_LIVE_SET)
    assert mem_target(d) == 720 * MIB  # live candidate 715Mi beats GC's 640Mi


def test_both_triggers_when_gc_candidate_is_larger():
    cfg = dataclasses.replace(CFG, scale_up_step=0.4, max_up_step_factor=2.0)
    d = run(live_sig(300, gc=HIGH), config=cfg)
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC, Reason.SCALE_UP_LIVE_SET)
    assert mem_target(d) == 720 * MIB  # 512 * 1.4 = 716.8Mi -> 720Mi; live wants 715Mi


def test_live_candidate_is_floored_at_the_step():
    # target ratio 0.78: proportional = 0.81 / 0.78 * 512Mi = 532Mi < step floor 640Mi
    cfg = dataclasses.replace(CFG, live_set_target_ratio=0.78)
    d = run(live_sig(0.81 * 358), config=cfg)
    assert d.reasons[MEM] == (Reason.SCALE_UP_LIVE_SET,)
    assert mem_target(d) == 640 * MIB


def test_live_candidate_is_capped_by_max_up_step_factor():
    # live 340 / heap 358 -> proportional 811Mi; cap 512 * 1.5 = 768Mi
    d = run(live_sig(340))
    assert d.reasons[MEM] == (Reason.SCALE_UP_LIVE_SET,)
    assert mem_target(d) == 768 * MIB


def test_max_up_step_factor_comes_from_config():
    cfg = dataclasses.replace(CFG, max_up_step_factor=1.3)
    assert mem_target(run(live_sig(340), config=cfg)) == 672 * MIB  # 665.6Mi -> 672Mi


def test_live_candidate_still_capped_at_max_allowed():
    pol_max = pol(controlled_resources=(MEM,), max_allowed={MEM: 700 * MIB})
    d = run(live_sig(300), policy=pol_max)
    assert d.reasons[MEM] == (Reason.SCALE_UP_LIVE_SET, Reason.CAPPED_AT_MAX)
    assert mem_target(d) == 700 * MIB
    assert d.recommendation.uncapped_target[MEM] == 720 * MIB


def test_unknown_heap_fraction_falls_back_to_flat_step():
    d = run(live_sig(300, requests={}))
    assert d.reasons[MEM] == (Reason.SCALE_UP_LIVE_SET,)
    assert mem_target(d) == 640 * MIB


def test_live_trigger_respects_warmup_and_cooldown():
    assert run(live_sig(300, youngest_pod_age_seconds=1.0)).reasons[MEM] == (Reason.WARMUP,)
    state = ContainerState(last_change_at=NOW - 10)
    assert run(live_sig(300), state=state).reasons[MEM] == (Reason.COOLDOWN,)


def test_scale_down_uses_live_ratio_windows():
    d = run(live_sig(100, heap=GIB, gc=LOW))
    assert d.reasons[MEM] == (Reason.SCALE_DOWN,)
    assert mem_target(d) == 464 * MIB


def test_scale_down_proportional_floor_limits_the_shrink():
    # live 0.57 of heap: proportional = 0.57 / 0.6 * 512Mi = 486.4Mi > step floor 460.8Mi
    cfg = dataclasses.replace(CFG, scale_down_max_live_set_ratio=0.6)
    d = run(live_sig(0.57 * GIB / MIB, heap=GIB, gc=LOW, requests={MEM: 512.0 * MIB}), config=cfg)
    assert d.reasons[MEM] == (Reason.SCALE_DOWN,)
    assert mem_target(d) == 496 * MIB  # 486.4Mi rounded up to 16Mi


def test_scale_down_floor_above_baseline_is_steady():
    cfg = dataclasses.replace(CFG, scale_down_max_live_set_ratio=0.9)
    d = run(live_sig(0.7 * GIB / MIB, heap=GIB, gc=LOW, requests={MEM: 512.0 * MIB}), config=cfg)
    assert d.reasons[MEM] == (Reason.STEADY,)
    assert mem_target(d) == 512 * MIB
    assert d.state == NO_STATE


def test_scale_down_without_heap_fraction_uses_flat_step():
    d = run(live_sig(100, heap=GIB, gc=LOW, requests={}))
    assert mem_target(d) == 464 * MIB


def _simulate_live(live_per_step, step_seconds, cfg=CFG):
    """Loop-like feedback: the pod request follows the recommendation, heap = 70% of it."""
    state, current, request = NO_STATE, cur(mem=512 * MIB), 512.0 * MIB
    changes = []
    for i, live in enumerate(live_per_step):
        now = NOW + i * step_seconds
        heap = 0.7 * request
        signals = sig(
            gc_percent_windows=(0.5,) * 3,
            live_set_bytes=live,
            live_set_bytes_windows=(live,) * 3,
            heap_max_bytes=heap,
            current_requests={MEM: request},
        )
        d = decide(signals, MEM_ONLY, current, state, cfg, now)
        if d.state != state:
            changes.append((now, d.state.last_change_direction))
        state, current = d.state, d.recommendation
        request = d.recommendation.target[MEM]
    return changes


def test_live_ratio_flapping_never_oscillates_within_cooldowns():
    rng = random.Random(99)
    live = [rng.choice([60.0, 150.0, 300.0, 340.0, 400.0]) * MIB for _ in range(600)]
    changes = _simulate_live(live, step_seconds=30.0)
    assert changes
    for (t1, _), (t2, dir2) in zip(changes, changes[1:], strict=False):
        assert t2 - t1 >= CFG.cooldown_seconds
        if dir2 == "down":
            assert t2 - t1 >= CFG.scale_down_cooldown_seconds


def test_steady_live_set_converges_without_endless_growth():
    changes = _simulate_live([300.0 * MIB] * 400, step_seconds=60.0)
    assert [d for _, d in changes] == ["up"]  # one proportional jump, then the ratio is healthy


# --- bounds exclude the current request when we decide a change ---


def bounds_of(decision, resource=MEM):
    rec = decision.recommendation
    return rec.lower_bound[resource], rec.target[resource], rec.upper_bound[resource]


def with_request(request, **kw):
    return sig(current_requests={MEM: request * MIB}, **kw)


def test_pending_scale_down_keeps_the_stale_request_outside_the_bounds():
    # One pod already runs the new 1040Mi, the other still 1152Mi (the largest request). The
    # decision this loop is "keep", yet the stale pod must stay evictable: upper < 1152Mi.
    d = run(
        sig(current_requests={MEM: 1152 * MIB}, min_requests={MEM: 1040 * MIB}),
        current=cur(mem=1040 * MIB),
    )
    assert d.reasons == {MEM: (Reason.PENDING_ROLLOUT,)}
    lower, target, upper = bounds_of(d)
    assert target == 1040 * MIB
    assert upper < 1152 * MIB
    assert lower <= 1040 * MIB <= upper  # pods already at the target stay inside


def test_pending_scale_up_keeps_the_smallest_stale_request_outside_the_bounds():
    d = run(
        sig(current_requests={MEM: 640 * MIB}, min_requests={MEM: 512 * MIB}),
        current=cur(mem=640 * MIB),
    )
    lower, target, _ = bounds_of(d)
    assert target == 640 * MIB
    assert lower > 512 * MIB
    assert lower <= 640 * MIB


def test_requests_equal_to_the_target_keep_the_base_bounds():
    d = run(
        sig(current_requests={MEM: 640 * MIB}, min_requests={MEM: 640 * MIB}),
        current=cur(mem=640 * MIB),
    )
    assert bounds_of(d) == (576 * MIB, 640 * MIB, 800 * MIB)


def test_increase_25_percent_puts_request_below_lower_bound():
    lower, target, upper = bounds_of(run(with_request(512, gc_percent_windows=HIGH)))
    assert (lower, target, upper) == (576 * MIB, 640 * MIB, 800 * MIB)
    assert lower > 512 * MIB


def test_increase_50_percent_puts_request_below_lower_bound():
    lower, target, upper = bounds_of(run(with_request(512, oom_kill_events=1)))
    assert target == 768 * MIB
    assert lower == 704 * MIB  # 0.9 * 768 = 691.2Mi up to 16Mi
    assert lower > 512 * MIB
    assert upper == 960 * MIB


def test_decrease_10_percent_puts_request_above_upper_bound():
    lower, target, upper = bounds_of(run(with_request(512, gc_percent_windows=LOW)))
    assert target == 464 * MIB
    assert upper == 496 * MIB  # not 1.25 * 464 = 580Mi: capped one step below the request
    assert upper < 512 * MIB
    assert lower == 432 * MIB


def test_tiny_increase_pinned_by_rounding_still_excludes_the_request():
    cfg = dataclasses.replace(CFG, scale_up_step=0.02)
    lower, target, upper = bounds_of(run(with_request(512, gc_percent_windows=HIGH), config=cfg))
    assert target == 528 * MIB  # +2% = 522Mi, rounded up one granule
    assert lower == 528 * MIB  # request + one step is clamped to the target
    assert lower > 512 * MIB
    assert upper == 672 * MIB  # 660Mi up to 16Mi


def test_steady_keeps_request_inside_the_bounds():
    lower, target, upper = bounds_of(run(with_request(512, gc_percent_windows=(3.0, 3.0, 3.0))))
    assert (lower, target, upper) == (464 * MIB, 512 * MIB, 640 * MIB)
    assert lower <= 512 * MIB <= upper


def test_increase_bound_respects_max_allowed():
    policy = pol(controlled_resources=(MEM,), max_allowed={MEM: 600 * MIB})
    lower, target, upper = bounds_of(run(with_request(512, gc_percent_windows=HIGH), policy=policy))
    assert (lower, target, upper) == (544 * MIB, 600 * MIB, 600 * MIB)


def test_decrease_bound_respects_min_allowed():
    policy = pol(controlled_resources=(MEM,), min_allowed={MEM: 480 * MIB})
    lower, target, upper = bounds_of(run(with_request(512, gc_percent_windows=LOW), policy=policy))
    assert (lower, target, upper) == (480 * MIB, 480 * MIB, 496 * MIB)


def test_unknown_request_falls_back_to_baseline():
    lower, _, _ = bounds_of(run(sig(gc_percent_windows=HIGH), current=cur(mem=512 * MIB)))
    assert lower > 512 * MIB


def test_request_differing_from_target_uses_the_request():
    # the pod runs with 510Mi while the VPA target is 512Mi: lower must exceed 510Mi
    d = run(with_request(510, gc_percent_windows=HIGH))
    lower, target, _ = bounds_of(d)
    assert target == 640 * MIB
    assert lower > 510 * MIB


def test_cpu_bounds_are_not_forced_around_the_request():
    d = run(
        sig(cpu_samples_cores=(0.2,) * 5, current_requests={CPU: 0.22}),
        policy=CPU_ONLY,
        current=cur(mem=None, cpu=0.22),
        config=dataclasses.replace(CFG, cpu_change_threshold=0.0),
    )
    lower, target, upper = bounds_of(d, CPU)
    assert target == pytest.approx(0.23)
    assert lower == pytest.approx(0.21)  # 0.207 up to 0.01: request 0.22 stays inside
    assert upper == pytest.approx(0.29)


# --- live windows alone, pending rollout ---


def test_live_windows_alone_are_data_and_can_scale_up():
    d = run(live_sig(300, gc=()))
    assert d.reasons[MEM] == (Reason.SCALE_UP_LIVE_SET,)
    assert mem_target(d) == 720 * MIB


def test_live_windows_alone_that_are_healthy_are_steady_not_no_data():
    d = run(sig(gc_percent_windows=(), live_set_bytes_windows=(100 * MIB,) * 3))
    assert d.reasons[MEM] == (Reason.STEADY,)


def test_no_gc_no_live_no_oom_is_still_no_data():
    d = run(sig(gc_percent_windows=(), live_set_bytes_windows=()))
    assert d.reasons[MEM] == (Reason.NO_DATA,)


def pending(request_mib, **kw):
    return sig(current_requests={MEM: request_mib * MIB}, **kw)


def test_pending_rollout_blocks_scale_up():
    d = run(pending(400, gc_percent_windows=HIGH))  # target 512Mi, pods still at 400Mi
    assert d.reasons[MEM] == (Reason.PENDING_ROLLOUT,)
    assert mem_target(d) == 512 * MIB
    assert d.state == NO_STATE


def test_pending_rollout_blocks_scale_down():
    d = run(pending(640, gc_percent_windows=LOW))
    assert d.reasons[MEM] == (Reason.PENDING_ROLLOUT,)
    assert d.state == NO_STATE


def test_pending_rollout_blocks_live_trigger():
    d = run(live_sig(300, requests={MEM: 400.0 * MIB}))
    assert d.reasons[MEM] == (Reason.PENDING_ROLLOUT,)


def test_pending_rollout_reports_steady_signals_too():
    d = run(pending(400, gc_percent_windows=(3.0, 3.0, 3.0)))
    assert d.reasons[MEM] == (Reason.PENDING_ROLLOUT,)


def test_pending_rollout_comes_after_warmup_and_before_cooldown():
    assert run(pending(400, youngest_pod_age_seconds=1.0)).reasons[MEM] == (Reason.WARMUP,)
    state = ContainerState(last_change_at=NOW - 10)
    assert run(pending(400, gc_percent_windows=HIGH), state=state).reasons[MEM] == (
        Reason.PENDING_ROLLOUT,
    )


def test_pending_rollout_does_not_apply_without_signals_data():
    assert run(pending(400, gc_percent_windows=(), live_set_bytes_windows=())).reasons[MEM] == (
        Reason.NO_DATA,
    )


def test_pending_rollout_skipped_when_current_is_unknown():
    d = run(pending(400, gc_percent_windows=HIGH), current=None)
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


def test_pending_rollout_skipped_when_current_has_no_memory_target():
    d = run(pending(400, gc_percent_windows=HIGH), current=cur(mem=None, cpu=0.5))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


def test_pending_rollout_skipped_when_request_is_unknown():
    d = run(sig(gc_percent_windows=HIGH), current=cur(mem=512 * MIB))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


def test_oom_bump_still_works_during_a_pending_rollout():
    d = run(pending(400, oom_kill_events=1))
    assert d.reasons[MEM] == (Reason.OOM_BUMP,)
    assert mem_target(d) == 768 * MIB


def test_rollout_within_one_granule_does_not_block():
    d = run(pending(512 - 16, gc_percent_windows=HIGH))  # exactly one granule apart
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)
    d = run(pending(512 + 16, gc_percent_windows=HIGH))
    assert d.reasons[MEM] == (Reason.SCALE_UP_GC,)


def test_rollout_just_over_one_granule_blocks():
    d = run(pending(512 - 17, gc_percent_windows=HIGH))
    assert d.reasons[MEM] == (Reason.PENDING_ROLLOUT,)


def test_pending_rollout_ignored_for_cpu_only_policy():
    d = run(pending(400, cpu_samples_cores=(0.2,)), policy=CPU_ONLY, current=cur(cpu=0.1))
    assert d.reasons == {CPU: (Reason.CPU_TRACKING,)}


def test_proportional_scale_up_does_not_compound_while_pods_lag():
    # first decision jumps to 720Mi; pods still carry 512Mi, so the next ones are held
    first = run(live_sig(300))
    assert mem_target(first) == 720 * MIB
    later = run(
        live_sig(300),
        current=first.recommendation,
        state=first.state,
        now=NOW + 10_000,
    )
    assert later.reasons[MEM] == (Reason.PENDING_ROLLOUT,)


# --- heap OutOfMemoryError ---


def test_oome_bumps_like_an_oom_kill_with_its_own_reason():
    d = run(sig(oome_events=1))
    assert d.reasons[MEM] == (Reason.OOME_BUMP,)
    assert mem_target(d) == 768 * MIB
    assert d.state == ContainerState(last_change_at=NOW, last_change_direction="up")


def test_oome_alone_with_no_gc_or_live_data_still_bumps():
    d = run(sig(oome_events=2, gc_percent_windows=(), live_set_bytes_windows=()))
    assert d.reasons[MEM] == (Reason.OOME_BUMP,)
    assert mem_target(d) == 768 * MIB


def test_both_counters_apply_one_bump_and_report_both_reasons():
    d = run(sig(oom_kill_events=1, oome_events=1))
    assert d.reasons[MEM] == (Reason.OOM_BUMP, Reason.OOME_BUMP)
    assert mem_target(d) == 768 * MIB  # one bump, not two


def test_oome_bypasses_warmup_and_unknown_age():
    assert run(sig(oome_events=1, youngest_pod_age_seconds=1.0)).reasons[MEM] == (Reason.OOME_BUMP,)
    assert run(sig(oome_events=1, youngest_pod_age_seconds=None)).reasons[MEM] == (
        Reason.OOME_BUMP,
    )


def test_oome_honours_cooldown():
    state = ContainerState(last_change_at=NOW - 100, last_change_direction="up")
    d = run(sig(oome_events=1), state=state)
    assert d.reasons[MEM] == (Reason.COOLDOWN,)
    assert mem_target(d) == 512 * MIB
    assert d.state == state


def test_oome_not_blocked_by_pending_rollout():
    d = run(sig(oome_events=1, current_requests={MEM: 400.0 * MIB}))
    assert d.reasons[MEM] == (Reason.OOME_BUMP,)


def test_oome_wins_over_gc_and_live_triggers():
    d = run(live_sig(300, gc=HIGH, oome_events=1))
    assert d.reasons[MEM] == (Reason.OOME_BUMP,)
    assert mem_target(d) == 768 * MIB


def test_oome_baseline_falls_back_to_requests_then_min_then_nothing():
    d = run(sig(oome_events=1, current_requests={MEM: 400.0 * MIB}), current=None)
    assert mem_target(d) == 608 * MIB  # 600Mi up to 16Mi
    policy = pol(controlled_resources=(MEM,), min_allowed={MEM: 256 * MIB})
    assert mem_target(run(sig(oome_events=1), current=None, policy=policy)) == 384 * MIB
    d = run(sig(oome_events=1), current=None)
    assert d.recommendation is None
    assert d.reasons[MEM] == (Reason.NO_DATA,)


def test_oome_capped_at_max_reports_both_reasons():
    policy = pol(controlled_resources=(MEM,), max_allowed={MEM: 640 * MIB})
    d = run(sig(oome_events=1), policy=policy)
    assert d.reasons[MEM] == (Reason.OOME_BUMP, Reason.CAPPED_AT_MAX)
    assert mem_target(d) == 640 * MIB
    assert d.recommendation.uncapped_target[MEM] == 768 * MIB


def test_both_counters_capped_at_max_orders_reasons():
    policy = pol(controlled_resources=(MEM,), max_allowed={MEM: 640 * MIB})
    d = run(sig(oom_kill_events=1, oome_events=1), policy=policy)
    assert d.reasons[MEM] == (Reason.OOM_BUMP, Reason.OOME_BUMP, Reason.CAPPED_AT_MAX)


def test_zero_or_negative_oome_is_ignored():
    d = run(sig(oome_events=0, gc_percent_windows=(), live_set_bytes_windows=()))
    assert d.reasons[MEM] == (Reason.NO_DATA,)
