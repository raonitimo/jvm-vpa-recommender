# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pure decision engine: signals + policy + current recommendation -> new recommendation.

``decide`` has no I/O, no clock and no globals; time is passed in as ``now``.

Memory (the only resource that touches ``ContainerState.last_change_*``)
------------------------------------------------------------------------
The baseline of a step is, in this order: the current recommendation's target, the largest
current pod request, ``policy.min_allowed``. Rules, first match wins (``N`` is
``gc_windows_required``; windows are ordered oldest to newest and only the newest ``N`` count):

1. No GC windows, no live-set windows and no OOM/OOME events -> keep, ``NO_DATA``.
2. Unless an OOM/OOME is present: pods younger than ``warmup_seconds`` (or of unknown age)
   -> keep, ``WARMUP``; the previous target not yet reflected in the pods' requests (they differ by
   more than one granule) -> keep, ``PENDING_ROLLOUT``. Both stop proportional scale-ups from
   compounding while pods still carry the old request.
3. Less than ``cooldown_seconds`` since the last change -> keep, ``COOLDOWN`` (also for a bump).
4. An OOMKill (``oom_kill_events``) or a heap ``OutOfMemoryError`` (``oome_events``, exit code 3
   under ``-XX:+ExitOnOutOfMemoryError``) -> ``baseline * oom_bump_factor``; reasons ``OOM_BUMP``
   and/or ``OOME_BUMP`` (both are reported when both are present, ``OOM_BUMP`` first).
5. Scale up when the newest ``N`` windows all satisfy either trigger:
   GC time above ``gc_high_percent`` (``SCALE_UP_GC``) or live set / max heap above
   ``live_set_high_ratio`` (``SCALE_UP_LIVE_SET``; GC time alone reacts too late, it stays near
   zero until the live set is about 90% of the heap). GC sizing: ``baseline * (1 + scale_up_step)``.
   Live-set sizing: ``newest_live / live_set_target_ratio / (heap_max / request)`` (the memory at
   which the live set would be back at the target ratio), or the GC step when the heap fraction is
   unknown. When both fire the larger wins; the result is at least one GC step and at most
   ``baseline * max_up_step_factor``.
6. Scale down when the newest ``N`` windows all have GC time below ``gc_low_percent`` and live set /
   max heap below ``scale_down_max_live_set_ratio`` (unknown live data blocks it), and
   ``scale_down_cooldown_seconds`` have passed since the last change. Target:
   ``max(baseline * (1 - scale_down_step), live-set-proportional floor)``. If that is not below the
   baseline (pinned by ``min_allowed`` or the floor) the answer is ``STEADY``.
7. Otherwise ``STEADY``.

Memory targets are rounded up to ``memory_granularity_bytes`` and clamped to
``min_allowed``/``max_allowed``; ``CAPPED_AT_MAX`` is reported when the maximum clamps an increase.

CPU
---
No samples -> keep, ``NO_DATA``. Otherwise ``percentile(samples, cpu_percentile) * cpu_headroom``,
rounded up and clamped, ``CPU_TRACKING``. When a baseline exists the target is held while pods are
warming up (``WARMUP`` until the youngest pod is older than ``warmup_seconds + cpu_settle_seconds``,
so the usage window holds no start-up burst), during ``cooldown_seconds`` since the last CPU change
(its own clock, ``ContainerState.cpu_last_change_at``, so CPU never delays a memory decision), and
when the new target differs from the baseline by less than ``cpu_change_threshold`` (``STEADY``).
Without the dead band the p90 moved every loop and every move re-published bounds and evictions.

Bounds
------
``lower_bound``/``upper_bound`` are the target times ``lower_bound_factor``/``upper_bound_factor``,
except that for memory a pod request different from the target is kept OUTSIDE the range on every
loop (largest request above the target -> ``upper`` below it; smallest request below -> ``lower``
above it), not only on the loop that decides the change. The stock VPA updater evicts only pods
whose request is outside the bounds, so otherwise a pod left over from a rollout would never be
replaced once the decision went back to ``STEADY``.

Where the rules are silent the engine picks the safest behaviour (never shrink memory when unsure):

* Unknown youngest-pod age (``None``) is treated as "still warming up".
* Scale-down needs a known live set and a positive heap max; otherwise it is blocked.
* Memory with no known baseline (no current target, no current requests, no ``min_allowed``)
  cannot be stepped: the result is "keep" with ``NO_DATA`` and no value.
* A *kept* resource is reported unchanged (baseline value, previous ``uncapped_target`` when
  there is one); it is never re-rounded or re-clamped.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .models import (
    ContainerPolicy,
    ContainerRecommendation,
    ContainerSignals,
    ContainerState,
    Decision,
    EngineConfig,
    Reason,
    Resource,
    ResourceValues,
)

# Relative precision used to absorb floating-point noise before rounding up.
_ROUNDING_DIGITS = 9


@dataclass(frozen=True)
class _ResourceOutcome:
    """Decision for one resource. ``target`` is None when nothing is known."""

    target: float | None
    uncapped: float | None
    reasons: tuple[Reason, ...]
    changed: bool = False
    direction: str | None = None  # "up" | "down" when changed
    baseline: float | None = None  # value the step started from (None when unknown)


# --- small pure helpers ---


def percentile(values: Sequence[float], pct: float) -> float:
    """Percentile with linear interpolation between closest ranks (0 < pct <= 100)."""
    if not values:
        raise ValueError("percentile of an empty sequence")
    ordered = sorted(values)
    rank = pct / 100.0 * (len(ordered) - 1)
    low = math.floor(rank)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _round_up(value: float, granularity: float) -> float:
    """Round ``value`` up to a multiple of ``granularity`` (ignoring float noise)."""
    return math.ceil(round(value / granularity, _ROUNDING_DIGITS)) * granularity


def _clamp(value: float, lower: float | None, upper: float | None) -> float:
    if lower is not None:
        value = max(value, lower)
    if upper is not None:
        value = min(value, upper)
    return value


def _baseline(
    resource: Resource,
    current: ContainerRecommendation | None,
    signals: ContainerSignals,
    policy: ContainerPolicy,
) -> float | None:
    """First known of: current target, requests currently set, policy minimum."""
    sources: tuple[ResourceValues, ...] = (
        current.target if current else {},
        signals.current_requests,
        policy.min_allowed,
    )
    return next((src[resource] for src in sources if resource in src), None)


def _keep(
    resource: Resource,
    baseline: float | None,
    current: ContainerRecommendation | None,
    reasons: tuple[Reason, ...],
) -> _ResourceOutcome:
    uncapped = baseline
    if current is not None and resource in current.uncapped_target and baseline is not None:
        uncapped = current.uncapped_target[resource]
    return _ResourceOutcome(baseline, uncapped, reasons, baseline=baseline)


def _step_to(
    resource: Resource,
    wanted: float,
    baseline: float | None,
    granularity: float,
    policy: ContainerPolicy,
    reasons: tuple[Reason, ...],
) -> _ResourceOutcome:
    """Round ``wanted`` up, clamp it to the policy and describe the outcome.

    ``baseline`` is None when no previous value is known (then nothing counts as a change).
    """
    uncapped = _round_up(wanted, granularity)
    max_allowed = policy.max_allowed.get(resource)
    target = _clamp(uncapped, policy.min_allowed.get(resource), max_allowed)
    reasons = list(reasons)
    wants_more_than_max = max_allowed is not None and uncapped > max_allowed
    if resource is Resource.MEMORY and wants_more_than_max and uncapped > (baseline or 0.0):
        reasons.append(Reason.CAPPED_AT_MAX)
    if baseline is None or target == baseline:
        return _ResourceOutcome(target, uncapped, tuple(reasons), baseline=baseline)
    direction = "up" if target > baseline else "down"
    return _ResourceOutcome(target, uncapped, tuple(reasons), True, direction, baseline)


def _bounds(
    resource: Resource,
    outcome: _ResourceOutcome,
    request: float | None,
    request_low: float | None,
    granularity: float,
    policy: ContainerPolicy,
    config: EngineConfig,
) -> tuple[float, float]:
    """Lower/upper bound around the target.

    Base formulas: ``lower = target * lower_bound_factor``, ``upper = target *
    upper_bound_factor``, both rounded up to the granularity and clamped to the policy.

    The VPA updater evicts a pod only when its request lies outside [lower, upper]. For MEMORY,
    whenever pods run a request different from the target (``request`` = largest request,
    ``request_low`` = smallest; not only on the loop that decides the change, because the
    updater replaces pods one at a time) the bounds are tightened to exclude them:
      * largest request above the target:
        ``upper = max(target, min(upper, request - granularity))``
      * smallest request below the target:
        ``lower = min(target, max(lower, request_low + granularity))``
    Finally ``lower <= target <= upper`` always holds, so pods already at the target stay inside.
    CPU keeps the base formulas (its current request stays inside the range).
    """
    target = outcome.target
    assert target is not None
    lower = _round_up(target * config.lower_bound_factor, granularity)
    upper = _round_up(target * config.upper_bound_factor, granularity)
    if resource is Resource.MEMORY:
        # Not only on the loop that decides a change: while any pod still runs a request that
        # differs from the target (a rollout in progress, the updater replaces pods one at a
        # time) its request must stay outside the bounds or the updater never replaces it.
        if request is not None and request > target + granularity / 2:
            upper = min(upper, request - granularity)
        if request_low is not None and request_low < target - granularity / 2:
            lower = max(lower, request_low + granularity)
    lower = _clamp(lower, policy.min_allowed.get(resource), policy.max_allowed.get(resource))
    upper = _clamp(upper, policy.min_allowed.get(resource), policy.max_allowed.get(resource))
    return min(lower, target), max(upper, target)


# --- memory ---


def _all_windows(windows: Sequence[float], required: int, test: Callable[[float], bool]) -> bool:
    """True when at least ``required`` windows exist and the newest ``required`` all pass."""
    return len(windows) >= required and all(test(w) for w in windows[-required:])


def _live_ratio_windows(signals: ContainerSignals) -> tuple[float, ...]:
    """``live_set / heap_max`` per window, oldest -> newest; empty when heap max is unusable."""
    heap = signals.heap_max_bytes
    if heap is None or heap <= 0:
        return ()
    return tuple(live / heap for live in signals.live_set_bytes_windows)


def _heap_fraction(signals: ContainerSignals) -> float | None:
    """``heap_max / current memory request``; None when either is unknown."""
    request = signals.current_requests.get(Resource.MEMORY)
    heap = signals.heap_max_bytes
    if request is None or heap is None or request <= 0 or heap <= 0:
        return None
    return heap / request


def _proportional_size(signals: ContainerSignals, config: EngineConfig) -> float | None:
    """Memory that brings the newest live set back to ``live_set_target_ratio`` of the heap."""
    fraction = _heap_fraction(signals)
    if fraction is None or not signals.live_set_bytes_windows:
        return None
    return signals.live_set_bytes_windows[-1] / config.live_set_target_ratio / fraction


def _in_cooldown(state: ContainerState, now: float, seconds: float) -> bool:
    return state.last_change_at is not None and now - state.last_change_at < seconds


def _scale_up_reasons(signals: ContainerSignals, config: EngineConfig) -> tuple[Reason, ...]:
    """Independent GC and live-set triggers; both may fire."""
    required = config.gc_windows_required
    reasons = []
    if _all_windows(signals.gc_percent_windows, required, lambda w: w > config.gc_high_percent):
        reasons.append(Reason.SCALE_UP_GC)
    if _all_windows(
        _live_ratio_windows(signals), required, lambda r: r > config.live_set_high_ratio
    ):
        reasons.append(Reason.SCALE_UP_LIVE_SET)
    return tuple(reasons)


def _scale_up_wanted(
    reasons: tuple[Reason, ...], signals: ContainerSignals, config: EngineConfig, baseline: float
) -> float:
    """Larger of the fired candidates, floored at one step and capped by max_up_step_factor."""
    step = baseline * (1.0 + config.scale_up_step)
    candidates = [step]
    if Reason.SCALE_UP_LIVE_SET in reasons:
        candidates.append(_proportional_size(signals, config) or step)
    return _clamp(max(candidates), step, baseline * config.max_up_step_factor)


def _may_scale_down(
    signals: ContainerSignals, state: ContainerState, config: EngineConfig, now: float
) -> bool:
    required = config.gc_windows_required
    cooled_down = state.last_change_at is None or (
        now - state.last_change_at >= config.scale_down_cooldown_seconds
    )
    return (
        cooled_down
        and _all_windows(signals.gc_percent_windows, required, lambda w: w < config.gc_low_percent)
        and _all_windows(
            _live_ratio_windows(signals),
            required,
            lambda r: r < config.scale_down_max_live_set_ratio,
        )
    )


def _scale_down_wanted(signals: ContainerSignals, config: EngineConfig, baseline: float) -> float:
    """Step down, but never below what the live set needs (when that is known)."""
    return max(
        baseline * (1.0 - config.scale_down_step), _proportional_size(signals, config) or 0.0
    )


_Wanted = Callable[[float], float]


def _bump_reasons(signals: ContainerSignals) -> tuple[Reason, ...]:
    """Out-of-memory evidence: container OOM kills and heap OutOfMemoryErrors."""
    reasons = []
    if signals.oom_kill_events > 0:
        reasons.append(Reason.OOM_BUMP)
    if signals.oome_events > 0:
        reasons.append(Reason.OOME_BUMP)
    return tuple(reasons)


def _rollout_pending(
    signals: ContainerSignals, current: ContainerRecommendation | None, config: EngineConfig
) -> bool:
    """True when the previous memory recommendation has not reached the pods yet.

    Needs both the current target and the pods' request; unknown either way -> False.
    """
    request = signals.current_requests.get(Resource.MEMORY)
    if current is None or request is None or Resource.MEMORY not in current.target:
        return False
    return abs(current.target[Resource.MEMORY] - request) > config.memory_granularity_bytes


def _memory_intent(
    signals: ContainerSignals,
    current: ContainerRecommendation | None,
    state: ContainerState,
    config: EngineConfig,
    now: float,
) -> tuple[tuple[Reason, ...], _Wanted | None]:
    """Walk the memory rules of the module docstring: (reasons, wanted-size function or None)."""
    bump_reasons = _bump_reasons(signals)
    oom = bool(bump_reasons)
    if not signals.gc_percent_windows and not signals.live_set_bytes_windows and not oom:
        return (Reason.NO_DATA,), None
    if not oom:
        age = signals.youngest_pod_age_seconds
        if age is None or age < config.warmup_seconds:
            return (Reason.WARMUP,), None
        if _rollout_pending(signals, current, config):
            return (Reason.PENDING_ROLLOUT,), None
    if _in_cooldown(state, now, config.cooldown_seconds):
        return (Reason.COOLDOWN,), None
    if oom:
        return bump_reasons, lambda baseline: baseline * config.oom_bump_factor
    if up_reasons := _scale_up_reasons(signals, config):
        return up_reasons, lambda baseline: _scale_up_wanted(up_reasons, signals, config, baseline)
    if _may_scale_down(signals, state, config, now):
        return (Reason.SCALE_DOWN,), lambda baseline: _scale_down_wanted(signals, config, baseline)
    return (Reason.STEADY,), None


def _decide_memory(
    signals: ContainerSignals,
    policy: ContainerPolicy,
    current: ContainerRecommendation | None,
    state: ContainerState,
    config: EngineConfig,
    now: float,
) -> _ResourceOutcome:
    baseline = _baseline(Resource.MEMORY, current, signals, policy)
    reasons, wanted = _memory_intent(signals, current, state, config, now)
    if wanted is None:
        return _keep(Resource.MEMORY, baseline, current, reasons)
    if baseline is None:
        return _keep(Resource.MEMORY, None, current, (Reason.NO_DATA,))
    outcome = _step_to(
        Resource.MEMORY,
        wanted(baseline),
        baseline,
        config.memory_granularity_bytes,
        policy,
        reasons,
    )
    if reasons == (Reason.SCALE_DOWN,) and not (outcome.target < baseline):
        # Pinned by min_allowed or by the proportional floor: nothing shrinks.
        return _keep(Resource.MEMORY, baseline, current, (Reason.STEADY,))
    return outcome


# --- cpu ---


def _decide_cpu(
    signals: ContainerSignals,
    policy: ContainerPolicy,
    current: ContainerRecommendation | None,
    state: ContainerState,
    config: EngineConfig,
    now: float,
) -> _ResourceOutcome:
    baseline = _baseline(Resource.CPU, current, signals, policy)
    samples = [s for s in signals.cpu_samples_cores if math.isfinite(s)]
    if not samples:
        return _keep(Resource.CPU, baseline, current, (Reason.NO_DATA,))
    # A fresh JVM burns CPU while starting; every CPU change restarts pods, so holding here
    # also breaks the "restart -> start-up spike -> new change -> restart" loop.
    if baseline is not None:
        if signals.youngest_pod_age_seconds < config.warmup_seconds + config.cpu_settle_seconds:
            return _keep(Resource.CPU, baseline, current, (Reason.WARMUP,))
        if state.cpu_last_change_at is not None and (
            now - state.cpu_last_change_at < config.cooldown_seconds
        ):
            return _keep(Resource.CPU, baseline, current, (Reason.COOLDOWN,))
    wanted = percentile(samples, config.cpu_percentile) * config.cpu_headroom
    outcome = _step_to(
        Resource.CPU, wanted, baseline, config.cpu_granularity_cores, policy, (Reason.CPU_TRACKING,)
    )
    if (
        baseline is not None
        and baseline > 0
        and outcome.target is not None
        and abs(outcome.target - baseline) / baseline < config.cpu_change_threshold
    ):
        return _keep(Resource.CPU, baseline, current, (Reason.STEADY,))
    return outcome


# --- assembly ---


def _granularity(resource: Resource, config: EngineConfig) -> float:
    if resource is Resource.MEMORY:
        return config.memory_granularity_bytes
    return config.cpu_granularity_cores


def _build_recommendation(
    signals: ContainerSignals,
    policy: ContainerPolicy,
    outcomes: dict[Resource, _ResourceOutcome],
    config: EngineConfig,
) -> ContainerRecommendation | None:
    known = {r: o for r, o in outcomes.items() if o.target is not None}
    if not known:
        return None
    target: dict[Resource, float] = {}
    lower: dict[Resource, float] = {}
    upper: dict[Resource, float] = {}
    uncapped: dict[Resource, float] = {}
    for resource, outcome in known.items():
        assert outcome.target is not None and outcome.uncapped is not None
        target[resource] = outcome.target
        uncapped[resource] = outcome.uncapped
        request = signals.current_requests.get(resource, outcome.baseline)
        request_low = signals.min_requests.get(resource, request)
        lower[resource], upper[resource] = _bounds(
            resource, outcome, request, request_low, _granularity(resource, config), policy, config
        )
    return ContainerRecommendation(signals.container_name, target, lower, upper, uncapped)


def decide(
    signals: ContainerSignals,
    policy: ContainerPolicy,
    current: ContainerRecommendation | None,
    state: ContainerState,
    config: EngineConfig,
    now: float,
) -> Decision:
    """Decide the recommendation of one container. Pure; see the module docstring."""
    outcomes: dict[Resource, _ResourceOutcome] = {}
    new_state = state
    for resource in dict.fromkeys(policy.controlled_resources):  # ordered, de-duplicated
        if resource is Resource.MEMORY:
            outcome = _decide_memory(signals, policy, current, state, config, now)
            if outcome.changed:
                new_state = dataclasses.replace(
                    new_state, last_change_at=now, last_change_direction=outcome.direction
                )
        else:
            outcome = _decide_cpu(signals, policy, current, state, config, now)
            if outcome.changed:
                new_state = dataclasses.replace(new_state, cpu_last_change_at=now)
        outcomes[resource] = outcome
    return Decision(
        recommendation=_build_recommendation(signals, policy, outcomes, config),
        state=new_state,
        reasons={resource: outcome.reasons for resource, outcome in outcomes.items()},
    )
