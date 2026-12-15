# SPDX-License-Identifier: AGPL-3.0-or-later
from dataclasses import fields

import pytest

from jvm_vpa_recommender.config import ConfigError, load_config
from jvm_vpa_recommender.models import AppConfig, EngineConfig, PrometheusConfig

ENV_VARS = (
    "JVM_VPA_PROMETHEUS_URL",
    "JVM_VPA_PROMETHEUS_TOKEN",
    "JVM_VPA_LOG_LEVEL",
    "JVM_VPA_DRY_RUN",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def write(tmp_path):
    def _write(text: str) -> str:
        path = tmp_path / "config.yaml"
        path.write_text(text)
        return str(path)

    return _write


# --- defaults ---------------------------------------------------------------


def test_none_path_returns_defaults():
    assert load_config(None) == AppConfig()


def test_empty_file_returns_defaults(write):
    assert load_config(write("")) == AppConfig()


def test_comment_only_file_returns_defaults(write):
    assert load_config(write("# nothing here\n")) == AppConfig()


def test_empty_sections_are_defaults(write):
    assert load_config(write("prometheus:\nengine:\n")) == AppConfig()


def test_amendment_defaults():
    cfg = load_config(None)
    assert cfg.prometheus.gc_window_seconds == 60
    assert cfg.prometheus.oom_lookback_seconds == 900
    assert cfg.prometheus.live_set_source == "heap_min"
    assert cfg.engine.live_set_high_ratio == 0.80
    assert cfg.engine.live_set_target_ratio == 0.60
    assert cfg.engine.max_up_step_factor == 1.5


def test_defaults_are_valid_through_every_field():
    # guards the models' defaults against the validation rules
    cfg = load_config(None)
    assert cfg.engine == EngineConfig()
    assert cfg.prometheus == PrometheusConfig()


# --- parsing ----------------------------------------------------------------


def test_top_level_and_nested_values(write):
    cfg = load_config(
        write(
            """
recommender_name: my-recommender
interval_seconds: 30
dry_run: true
metrics_port: 9200
log_level: debug
prometheus:
  url: https://prom.example:9090
  token: s3cret
  timeout_seconds: 2.5
  gc_window_seconds: 120
  gc_windows: 5
  cpu_lookback_seconds: 600
  cpu_step_seconds: 30
  oom_lookback_seconds: 7200
  live_set_source: heap_min
engine:
  gc_high_percent: 8
  gc_low_percent: 0.5
  gc_windows_required: 4
  scale_up_step: 0.5
  max_up_step_factor: 2
  live_set_high_ratio: 0.9
  live_set_target_ratio: 0.7
  scale_down_step: 0.2
  scale_down_max_live_set_ratio: 0.4
  oom_bump_factor: 2
  cooldown_seconds: 60
  scale_down_cooldown_seconds: 120
  warmup_seconds: 10
  memory_granularity_bytes: 33554432
  cpu_percentile: 95
  cpu_headroom: 1.2
  cpu_granularity_cores: 0.05
  lower_bound_factor: 0.8
  upper_bound_factor: 1.5
"""
        )
    )
    assert cfg.recommender_name == "my-recommender"
    assert cfg.interval_seconds == 30.0
    assert cfg.dry_run is True
    assert cfg.metrics_port == 9200
    assert cfg.log_level == "DEBUG"  # normalised to upper case
    assert cfg.prometheus == PrometheusConfig(
        url="https://prom.example:9090",
        token="s3cret",
        timeout_seconds=2.5,
        gc_window_seconds=120,
        gc_windows=5,
        cpu_lookback_seconds=600,
        cpu_step_seconds=30,
        oom_lookback_seconds=7200,
        live_set_source="heap_min",
    )
    assert cfg.engine == EngineConfig(
        gc_high_percent=8,
        gc_low_percent=0.5,
        gc_windows_required=4,
        scale_up_step=0.5,
        max_up_step_factor=2,
        live_set_high_ratio=0.9,
        live_set_target_ratio=0.7,
        scale_down_step=0.2,
        scale_down_max_live_set_ratio=0.4,
        oom_bump_factor=2,
        cooldown_seconds=60,
        scale_down_cooldown_seconds=120,
        warmup_seconds=10,
        memory_granularity_bytes=33554432,
        cpu_percentile=95,
        cpu_headroom=1.2,
        cpu_granularity_cores=0.05,
        lower_bound_factor=0.8,
        upper_bound_factor=1.5,
    )


def test_partial_override_keeps_other_defaults(write):
    cfg = load_config(write("engine:\n  cooldown_seconds: 10\n"))
    assert cfg.engine == EngineConfig(cooldown_seconds=10)
    assert cfg.prometheus == PrometheusConfig()


def test_integer_valued_float_is_accepted_for_int_field(write):
    assert load_config(write("metrics_port: 9200.0\n")).metrics_port == 9200


def test_memory_granularity_accepts_quantity_string(write):
    cfg = load_config(write("engine:\n  memory_granularity_bytes: 32Mi\n"))
    assert cfg.engine.memory_granularity_bytes == 32 * 1024**2


def test_memory_granularity_quantity_must_be_whole_bytes(write):
    with pytest.raises(ConfigError, match="memory_granularity_bytes"):
        load_config(write("engine:\n  memory_granularity_bytes: 0.5\n"))


def test_memory_granularity_bad_quantity(write):
    with pytest.raises(ConfigError, match="memory_granularity_bytes"):
        load_config(write("engine:\n  memory_granularity_bytes: lots\n"))


# --- file / syntax errors -----------------------------------------------------


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="nope.yaml"):
        load_config(str(tmp_path / "nope.yaml"))


def test_invalid_yaml(write):
    with pytest.raises(ConfigError, match="YAML"):
        load_config(write("engine: [unclosed\n"))


def test_top_level_must_be_mapping(write):
    with pytest.raises(ConfigError, match="mapping"):
        load_config(write("- a\n- b\n"))


def test_section_must_be_mapping(write):
    with pytest.raises(ConfigError, match="engine"):
        load_config(write("engine: 3\n"))


# --- unknown keys ---------------------------------------------------------------


def test_unknown_top_level_key(write):
    with pytest.raises(ConfigError, match=r"unknown key.*'intervall_seconds'"):
        load_config(write("intervall_seconds: 5\n"))


def test_unknown_nested_key_names_section(write):
    with pytest.raises(ConfigError, match=r"engine.*unknown key.*'gc_hi'"):
        load_config(write("engine:\n  gc_hi: 5\n"))


def test_unknown_key_message_lists_valid_keys(write):
    with pytest.raises(ConfigError, match="gc_high_percent"):
        load_config(write("engine:\n  gc_hi: 5\n"))


def test_every_dataclass_field_is_settable_by_name(write):
    # no field of the models may be silently unsupported by the loader
    for name in (f.name for f in fields(EngineConfig)):
        default = getattr(EngineConfig(), name)
        cfg = load_config(write(f"engine:\n  {name}: {default}\n"))
        assert getattr(cfg.engine, name) == default
    for f in fields(PrometheusConfig):
        default = getattr(PrometheusConfig(), f.name)
        if default is None:
            default = "tok"
        cfg = load_config(write(f"prometheus:\n  {f.name}: {default}\n"))
        assert getattr(cfg.prometheus, f.name) == default


# --- types ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "interval_seconds: fast\n",
        "interval_seconds: true\n",
        "dry_run: 1\n",
        "dry_run: 'yes'\n",
        "metrics_port: 9102.5\n",
        "recommender_name: 5\n",
        "engine:\n  cooldown_seconds: soon\n",
        "engine:\n  gc_windows_required: 2.5\n",
        "prometheus:\n  url: 5\n",
        "prometheus:\n  token: 5\n",
        "prometheus:\n  gc_windows: three\n",
        "engine:\n  cpu_headroom: .nan\n",
        "engine:\n  cpu_headroom: .inf\n",
    ],
)
def test_wrong_types_rejected(write, text):
    with pytest.raises(ConfigError):
        load_config(write(text))


def test_null_value_for_non_nullable_field_rejected(write):
    with pytest.raises(ConfigError, match="interval_seconds"):
        load_config(write("interval_seconds:\n"))


def test_null_token_is_allowed(write):
    assert load_config(write("prometheus:\n  token:\n")).prometheus.token is None


# --- validation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("engine:\n  gc_low_percent: 5\n  gc_high_percent: 5\n", "gc_low_percent"),
        ("engine:\n  gc_low_percent: 6\n  gc_high_percent: 5\n", "gc_low_percent"),
        ("engine:\n  gc_low_percent: -1\n", "gc_low_percent"),
        ("engine:\n  gc_high_percent: 101\n", "gc_high_percent"),
        ("engine:\n  gc_windows_required: 0\n", "gc_windows_required"),
        (
            "engine:\n  gc_windows_required: 4\nprometheus:\n  gc_windows: 3\n",
            "gc_windows",
        ),
        ("prometheus:\n  gc_windows: 0\n", "gc_windows"),
        ("prometheus:\n  gc_window_seconds: 0\n", "gc_window_seconds"),
        ("prometheus:\n  timeout_seconds: 0\n", "timeout_seconds"),
        ("prometheus:\n  cpu_step_seconds: 0\n", "cpu_step_seconds"),
        ("prometheus:\n  cpu_step_seconds: -5\n", "cpu_step_seconds"),
        (
            "prometheus:\n  cpu_step_seconds: 7200\n  cpu_lookback_seconds: 3600\n",
            "cpu_step_seconds",
        ),
        ("prometheus:\n  cpu_lookback_seconds: 0\n", "cpu_lookback_seconds"),
        ("prometheus:\n  oom_lookback_seconds: 0\n", "oom_lookback_seconds"),
        ("prometheus:\n  url: ''\n", "url"),
        ("prometheus:\n  url: prom:9090\n", "url"),
        ("engine:\n  scale_up_step: 0\n", "scale_up_step"),
        ("engine:\n  scale_down_step: 0\n", "scale_down_step"),
        ("engine:\n  scale_down_step: 1\n", "scale_down_step"),
        ("engine:\n  scale_down_max_live_set_ratio: 0\n", "scale_down_max_live_set_ratio"),
        ("engine:\n  scale_down_max_live_set_ratio: 1.5\n", "scale_down_max_live_set_ratio"),
        ("engine:\n  oom_bump_factor: 1\n", "oom_bump_factor"),
        ("engine:\n  live_set_high_ratio: 0\n", "live_set_high_ratio"),
        ("engine:\n  live_set_high_ratio: 1.1\n", "live_set_high_ratio"),
        ("engine:\n  live_set_target_ratio: 0\n", "live_set_target_ratio"),
        ("engine:\n  live_set_target_ratio: 1\n", "live_set_target_ratio"),
        (
            "engine:\n  live_set_target_ratio: 0.8\n  live_set_high_ratio: 0.8\n",
            "live_set_target_ratio",
        ),
        ("engine:\n  max_up_step_factor: 1\n", "max_up_step_factor"),
        ("engine:\n  max_up_step_factor: 1.25\n", "max_up_step_factor"),
        (
            "engine:\n  scale_up_step: 0.6\n  max_up_step_factor: 1.5\n",
            "max_up_step_factor",
        ),
        ("prometheus:\n  live_set_source: histogram\n", "live_set_source"),
        ("engine:\n  cooldown_seconds: -1\n", "cooldown_seconds"),
        ("engine:\n  scale_down_cooldown_seconds: -1\n", "scale_down_cooldown_seconds"),
        ("engine:\n  warmup_seconds: -1\n", "warmup_seconds"),
        ("engine:\n  memory_granularity_bytes: 0\n", "memory_granularity_bytes"),
        ("engine:\n  cpu_granularity_cores: 0\n", "cpu_granularity_cores"),
        ("engine:\n  cpu_change_threshold: -0.1\n", "cpu_change_threshold"),
        ("engine:\n  cpu_change_threshold: 1\n", "cpu_change_threshold"),
        ("engine:\n  cpu_settle_seconds: -1\n", "cpu_settle_seconds"),
        ("engine:\n  cpu_percentile: 0\n", "cpu_percentile"),
        ("engine:\n  cpu_percentile: 100.5\n", "cpu_percentile"),
        ("engine:\n  cpu_headroom: 0.9\n", "cpu_headroom"),
        ("engine:\n  lower_bound_factor: 0\n", "lower_bound_factor"),
        ("engine:\n  lower_bound_factor: 1.1\n", "lower_bound_factor"),
        ("engine:\n  upper_bound_factor: 0.9\n", "upper_bound_factor"),
        ("interval_seconds: 0\n", "interval_seconds"),
        ("metrics_port: 0\n", "metrics_port"),
        ("metrics_port: 70000\n", "metrics_port"),
        ("log_level: LOUD\n", "log_level"),
        ("recommender_name: ''\n", "recommender_name"),
    ],
)
def test_invalid_values_rejected(write, text, match):
    with pytest.raises(ConfigError, match=match):
        load_config(write(text))


@pytest.mark.parametrize(
    "text",
    [
        "engine:\n  cpu_percentile: 100\n",
        "engine:\n  live_set_high_ratio: 1\n  live_set_target_ratio: 0.99\n",
        "engine:\n  live_set_target_ratio: 0.3\n  scale_down_max_live_set_ratio: 0.5\n",
        "engine:\n  max_up_step_factor: 1.2500001\n",
        "prometheus:\n  live_set_source: heap_min\n",
        "prometheus:\n  live_set_source: gauge\n",
        "engine:\n  lower_bound_factor: 1\n  upper_bound_factor: 1\n",
        "engine:\n  gc_low_percent: 0\n",
        "engine:\n  gc_high_percent: 100\n",
        "engine:\n  cooldown_seconds: 0\n  warmup_seconds: 0\n",
        "engine:\n  cpu_headroom: 1\n",
        "engine:\n  scale_down_max_live_set_ratio: 1\n",
        "engine:\n  gc_windows_required: 5\nprometheus:\n  gc_windows: 5\n",
        "prometheus:\n  gc_windows: 10\n",
        "prometheus:\n  cpu_step_seconds: 3600\n",
    ],
)
def test_boundary_values_accepted(write, text):
    load_config(write(text))


def test_all_validation_problems_are_reported_together(write):
    with pytest.raises(ConfigError) as excinfo:
        load_config(write("interval_seconds: 0\nmetrics_port: 0\n"))
    assert "interval_seconds" in str(excinfo.value)
    assert "metrics_port" in str(excinfo.value)


def test_all_structural_problems_are_reported_together(write):
    with pytest.raises(ConfigError) as excinfo:
        load_config(write("bogus: 1\nengine:\n  cooldown_seconds: soon\n"))
    assert "bogus" in str(excinfo.value)
    assert "cooldown_seconds" in str(excinfo.value)


def test_log_level_is_case_insensitive(write):
    assert load_config(write("log_level: warning\n")).log_level == "WARNING"


# --- environment overrides ------------------------------------------------------------


def test_env_overrides_file_and_defaults(write, monkeypatch):
    monkeypatch.setenv("JVM_VPA_PROMETHEUS_URL", "http://env-prom:9090")
    monkeypatch.setenv("JVM_VPA_PROMETHEUS_TOKEN", "envtok")
    monkeypatch.setenv("JVM_VPA_LOG_LEVEL", "error")
    monkeypatch.setenv("JVM_VPA_DRY_RUN", "true")
    cfg = load_config(
        write("log_level: DEBUG\nprometheus:\n  url: http://file:9090\n  token: filetok\n")
    )
    assert cfg.prometheus.url == "http://env-prom:9090"
    assert cfg.prometheus.token == "envtok"
    assert cfg.log_level == "ERROR"
    assert cfg.dry_run is True


def test_env_applies_with_none_path(monkeypatch):
    monkeypatch.setenv("JVM_VPA_PROMETHEUS_URL", "http://env-prom:9090")
    assert load_config(None).prometheus.url == "http://env-prom:9090"


@pytest.mark.parametrize("raw", ["1", "true", "TRUE", "yes", "on"])
def test_env_dry_run_truthy(monkeypatch, raw):
    monkeypatch.setenv("JVM_VPA_DRY_RUN", raw)
    assert load_config(None).dry_run is True


@pytest.mark.parametrize("raw", ["0", "false", "False", "no", "off"])
def test_env_dry_run_falsy_overrides_file(write, monkeypatch, raw):
    monkeypatch.setenv("JVM_VPA_DRY_RUN", raw)
    assert load_config(write("dry_run: true\n")).dry_run is False


def test_env_dry_run_garbage_rejected(monkeypatch):
    monkeypatch.setenv("JVM_VPA_DRY_RUN", "maybe")
    with pytest.raises(ConfigError, match="JVM_VPA_DRY_RUN"):
        load_config(None)


def test_env_invalid_log_level_rejected(monkeypatch):
    monkeypatch.setenv("JVM_VPA_LOG_LEVEL", "LOUD")
    with pytest.raises(ConfigError, match="log_level"):
        load_config(None)


def test_env_invalid_url_rejected(monkeypatch):
    monkeypatch.setenv("JVM_VPA_PROMETHEUS_URL", "nope")
    with pytest.raises(ConfigError, match="url"):
        load_config(None)


def test_empty_env_values_are_ignored(write, monkeypatch):
    monkeypatch.setenv("JVM_VPA_PROMETHEUS_URL", "")
    monkeypatch.setenv("JVM_VPA_PROMETHEUS_TOKEN", "  ")
    monkeypatch.setenv("JVM_VPA_LOG_LEVEL", "")
    monkeypatch.setenv("JVM_VPA_DRY_RUN", "")
    cfg = load_config(write("prometheus:\n  token: filetok\nlog_level: WARNING\n"))
    assert cfg.prometheus.url == PrometheusConfig().url
    assert cfg.prometheus.token == "filetok"
    assert cfg.log_level == "WARNING"
    assert cfg.dry_run is False
