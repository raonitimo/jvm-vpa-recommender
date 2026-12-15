# SPDX-License-Identifier: AGPL-3.0-or-later
"""Configuration loading and validation.

File format: YAML, every key optional. Top-level keys mirror ``models.AppConfig``;
the nested sections ``prometheus:`` and ``engine:`` mirror ``models.PrometheusConfig``
and ``models.EngineConfig`` field for field. Unknown keys are rejected.

Value types follow the defaults declared in ``models`` (so the loader cannot drift
from the dataclasses): integers may be given as integral floats, floats may be given
as integers, booleans must be real YAML booleans. The one convenience:
``engine.memory_granularity_bytes`` may also be a Kubernetes quantity string such
as ``16Mi``.

Environment overrides (win over the file; empty values are ignored):
``JVM_VPA_PROMETHEUS_URL``, ``JVM_VPA_PROMETHEUS_TOKEN``, ``JVM_VPA_LOG_LEVEL``,
``JVM_VPA_DRY_RUN`` (one of 1/0, true/false, yes/no, on/off).

All problems found are reported together in a single ``ConfigError``.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from typing import Any

import yaml

from .models import AppConfig, EngineConfig, PrometheusConfig
from .units import parse_memory

_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})
_LIVE_SET_SOURCES = ("gauge", "heap_min")
_QUANTITY_FIELDS = frozenset({"memory_granularity_bytes"})


class ConfigError(Exception):
    """The configuration file or environment is invalid."""


# --- coercion of raw YAML values ---


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _coerce_float(value: object) -> float:
    if not _is_number(value) or not math.isfinite(value):  # type: ignore[arg-type]
        raise ValueError("expected a finite number")
    return float(value)  # type: ignore[arg-type]


def _coerce_int(value: object) -> int:
    number = _coerce_float(value)
    if number != int(number):
        raise ValueError("expected an integer")
    return int(number)


def _coerce_quantity_int(value: object) -> int:
    if isinstance(value, str):
        try:
            value = parse_memory(value)
        except ValueError as exc:
            raise ValueError(f"{exc}") from None
    return _coerce_int(value)


def _coerce_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("expected true or false")
    return value


def _coerce_str(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("expected a string")
    return value


def _coerce_optional_str(value: object) -> str | None:
    return None if value is None else _coerce_str(value)


def _coercer_for(name: str, default: object) -> Callable[[object], Any]:
    """Pick the coercion from the declared default (bool before int: bool is an int)."""
    if name in _QUANTITY_FIELDS:
        return _coerce_quantity_int
    if default is None:
        return _coerce_optional_str
    if isinstance(default, bool):
        return _coerce_bool
    if isinstance(default, int):
        return _coerce_int
    if isinstance(default, float):
        return _coerce_float
    return _coerce_str


def _build(cls: type, raw: Mapping[str, Any], prefix: str, errors: list[str]) -> dict[str, Any]:
    """Coerce the scalar fields of dataclass ``cls`` found in ``raw``; collect errors."""
    defaults = cls()
    scalar_fields = {f.name for f in fields(cls) if not is_dataclass(getattr(defaults, f.name))}
    values: dict[str, Any] = {}
    for key, value in raw.items():
        label = f"{prefix}{key}"
        if key not in scalar_fields:
            valid = ", ".join(sorted(scalar_fields | _sections_of(defaults)))
            errors.append(
                f"{prefix.rstrip('.') or 'top level'}: unknown key '{key}' (valid: {valid})"
            )
            continue
        try:
            values[key] = _coercer_for(key, getattr(defaults, key))(value)
        except ValueError as exc:
            errors.append(f"{label}: {exc} (got {value!r})")
    return values


def _sections_of(defaults: object) -> set[str]:
    return {f.name for f in fields(defaults) if is_dataclass(getattr(defaults, f.name))}  # type: ignore[arg-type]


# --- file and environment ---


def _read_yaml(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc.strerror or exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: top level must be a mapping, got {type(data).__name__}")
    return data


def _env(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name, "").strip()
    return value or None


def _apply_env(top: dict[str, Any], prom: dict[str, Any], environ: Mapping[str, str]) -> None:
    if (url := _env(environ, "JVM_VPA_PROMETHEUS_URL")) is not None:
        prom["url"] = url
    if (token := _env(environ, "JVM_VPA_PROMETHEUS_TOKEN")) is not None:
        prom["token"] = token
    if (level := _env(environ, "JVM_VPA_LOG_LEVEL")) is not None:
        top["log_level"] = level
    if (dry_run := _env(environ, "JVM_VPA_DRY_RUN")) is not None:
        lowered = dry_run.lower()
        if lowered not in _TRUE | _FALSE:
            raise ConfigError(
                f"JVM_VPA_DRY_RUN: expected a boolean (1/0, true/false), got {dry_run!r}"
            )
        top["dry_run"] = lowered in _TRUE


# --- validation ---


def _validate(cfg: AppConfig) -> list[str]:
    e, p = cfg.engine, cfg.prometheus
    checks: list[tuple[bool, str]] = [
        (bool(cfg.recommender_name.strip()), "recommender_name must not be empty"),
        (cfg.interval_seconds > 0, "interval_seconds must be > 0"),
        (1 <= cfg.metrics_port <= 65535, "metrics_port must be in 1..65535"),
        (cfg.log_level in _LOG_LEVELS, f"log_level must be one of {', '.join(_LOG_LEVELS)}"),
        (
            p.url.startswith(("http://", "https://")),
            "prometheus.url must start with http:// or https://",
        ),
        (p.timeout_seconds > 0, "prometheus.timeout_seconds must be > 0"),
        (p.gc_window_seconds > 0, "prometheus.gc_window_seconds must be > 0"),
        (p.gc_windows >= 1, "prometheus.gc_windows must be >= 1"),
        (
            p.gc_windows >= e.gc_windows_required,
            f"prometheus.gc_windows ({p.gc_windows}) must be >= "
            f"engine.gc_windows_required ({e.gc_windows_required})",
        ),
        (p.cpu_lookback_seconds > 0, "prometheus.cpu_lookback_seconds must be > 0"),
        (p.cpu_step_seconds > 0, "prometheus.cpu_step_seconds must be > 0"),
        (
            p.cpu_step_seconds <= p.cpu_lookback_seconds,
            "prometheus.cpu_step_seconds must be <= prometheus.cpu_lookback_seconds",
        ),
        (p.oom_lookback_seconds > 0, "prometheus.oom_lookback_seconds must be > 0"),
        (
            0 <= e.gc_low_percent < e.gc_high_percent,
            "engine.gc_low_percent must be >= 0 and < engine.gc_high_percent",
        ),
        (e.gc_high_percent <= 100, "engine.gc_high_percent must be <= 100"),
        (e.gc_windows_required >= 1, "engine.gc_windows_required must be >= 1"),
        (e.scale_up_step > 0, "engine.scale_up_step must be > 0"),
        (0 < e.scale_down_step < 1, "engine.scale_down_step must be in (0, 1)"),
        (
            0 < e.scale_down_max_live_set_ratio <= 1,
            "engine.scale_down_max_live_set_ratio must be in (0, 1]",
        ),
        (0 < e.live_set_high_ratio <= 1, "engine.live_set_high_ratio must be in (0, 1]"),
        (
            0 < e.live_set_target_ratio < 1 and e.live_set_target_ratio < e.live_set_high_ratio,
            "engine.live_set_target_ratio must be in (0, 1) and < engine.live_set_high_ratio",
        ),
        (
            e.max_up_step_factor > 1 + e.scale_up_step,
            "engine.max_up_step_factor must be > 1 + engine.scale_up_step",
        ),
        (
            p.live_set_source in _LIVE_SET_SOURCES,
            f"prometheus.live_set_source must be one of {', '.join(_LIVE_SET_SOURCES)}",
        ),
        (e.oom_bump_factor > 1, "engine.oom_bump_factor must be > 1"),
        (e.cooldown_seconds >= 0, "engine.cooldown_seconds must be >= 0"),
        (e.scale_down_cooldown_seconds >= 0, "engine.scale_down_cooldown_seconds must be >= 0"),
        (e.warmup_seconds >= 0, "engine.warmup_seconds must be >= 0"),
        (e.memory_granularity_bytes > 0, "engine.memory_granularity_bytes must be > 0"),
        (0 < e.cpu_percentile <= 100, "engine.cpu_percentile must be in (0, 100]"),
        (
            e.cpu_headroom >= 1,
            "engine.cpu_headroom must be >= 1 (never provision below the percentile)",
        ),
        (e.cpu_granularity_cores > 0, "engine.cpu_granularity_cores must be > 0"),
        (0 <= e.cpu_change_threshold < 1, "engine.cpu_change_threshold must be in [0, 1)"),
        (e.cpu_settle_seconds >= 0, "engine.cpu_settle_seconds must be >= 0"),
        (0 < e.lower_bound_factor <= 1, "engine.lower_bound_factor must be in (0, 1]"),
        (e.upper_bound_factor >= 1, "engine.upper_bound_factor must be >= 1"),
    ]
    return [message for ok, message in checks if not ok]


# --- public API ---


def load_config(path: str | None) -> AppConfig:
    """Load, override from the environment and validate the configuration.

    ``path=None`` yields the defaults (plus environment overrides).
    """
    raw = _read_yaml(path) if path is not None else {}
    sections: dict[str, dict[str, Any]] = {}
    for name in _sections_of(AppConfig()):
        section = raw.pop(name, None)
        if section is None:
            section = {}
        if not isinstance(section, dict):
            raise ConfigError(f"{name}: must be a mapping, got {type(section).__name__}")
        sections[name] = section

    top = dict(raw)
    _apply_env(top, sections["prometheus"], os.environ)
    if isinstance(top.get("log_level"), str):
        top["log_level"] = top["log_level"].strip().upper()

    errors: list[str] = []
    top_values = _build(AppConfig, top, "", errors)
    prom_values = _build(PrometheusConfig, sections["prometheus"], "prometheus.", errors)
    engine_values = _build(EngineConfig, sections["engine"], "engine.", errors)
    if errors:
        raise ConfigError("; ".join(errors))

    cfg = AppConfig(
        **top_values,
        prometheus=PrometheusConfig(**prom_values),
        engine=EngineConfig(**engine_values),
    )
    if problems := _validate(cfg):
        raise ConfigError("; ".join(problems))
    return cfg
