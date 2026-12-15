# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the entrypoint wiring, using injected fakes."""

from __future__ import annotations

import signal
import threading
from dataclasses import replace

import pytest

from jvm_vpa_recommender.main import Factories, install_signal_handlers, main
from jvm_vpa_recommender.models import AppConfig


class FakeConfigError(Exception):
    pass


class FakeServer:
    def __init__(self):
        self.shut_down = False

    def shutdown(self):
        self.shut_down = True


class FakeRecommender:
    def __init__(self, config, kube, source, metrics):
        self.config = config
        self.kube = kube
        self.source = source
        self.metrics = metrics
        self.stop_seen = None
        self.ran = False

    def run_forever(self, stop):
        self.ran = True
        self.stop_seen = stop

    def is_alive(self):
        return True

    def is_healthy(self):
        return True


class Wiring:
    """Records how main built its collaborators."""

    def __init__(self, config: AppConfig | None = None, error: Exception | None = None):
        self.config = config or AppConfig()
        self.error = error
        self.loaded_path = "unset"
        self.log_levels: list[str] = []
        self.patch_status = None
        self.server = FakeServer()
        self.server_args = None
        self.recommender: FakeRecommender | None = None
        self.metrics = object()
        self.registry = object()

    def factories(self) -> Factories:
        def load_config(path):
            self.loaded_path = path
            if self.error:
                raise self.error
            return self.config

        def make_recommender(config, kube, source, metrics):
            self.recommender = FakeRecommender(config, kube, source, metrics)
            return self.recommender

        def start_server(port, registry, is_healthy, is_alive=None):
            self.server_args = (port, registry, is_healthy)
            self.alive_fn = is_alive
            return self.server

        def make_kube(patch_status, metrics):
            self.patch_status = patch_status
            self.kube_metrics = metrics
            return "kube"

        return Factories(
            load_config=load_config,
            config_error=type(self.error) if self.error else FakeConfigError,
            configure_logging=self.log_levels.append,
            make_metrics=lambda: self.metrics,
            registry_of=lambda metrics: self.registry,
            make_source=lambda prom_config, metrics: "source",
            make_kube=make_kube,
            make_recommender=make_recommender,
            start_server=start_server,
        )


def test_config_error_exits_with_code_2():
    w = Wiring(error=FakeConfigError("bad"))
    assert main(["--config", "x.yaml"], factories=w.factories()) == 2
    assert w.recommender is None
    assert w.server_args is None


def test_happy_path_wires_everything_and_returns_zero(monkeypatch):
    monkeypatch.delenv("JVM_VPA_PATCH_STATUS_SUBRESOURCE", raising=False)
    w = Wiring(AppConfig(metrics_port=9999, log_level="WARNING"))
    stop = threading.Event()

    code = main(["--config", "/etc/c.yaml"], factories=w.factories(), stop=stop)

    assert code == 0
    assert w.loaded_path == "/etc/c.yaml"
    rec = w.recommender
    assert rec.ran and rec.stop_seen is stop
    assert (rec.kube, rec.source, rec.metrics) == ("kube", "source", w.metrics)
    assert w.patch_status is True
    port, registry, is_healthy = w.server_args
    assert (port, registry) == (9999, w.registry)
    assert is_healthy == rec.is_healthy
    assert w.alive_fn == rec.is_alive
    assert w.server.shut_down
    assert w.log_levels[-1] == "WARNING"


def test_shared_metrics_object_is_passed_to_the_kube_client():
    w = Wiring()
    main([], factories=w.factories(), stop=threading.Event())
    assert w.kube_metrics is w.metrics


def test_config_path_defaults_to_none():
    w = Wiring()
    main([], factories=w.factories(), stop=threading.Event())
    assert w.loaded_path is None


def test_dry_run_flag_overrides_config():
    w = Wiring(AppConfig(dry_run=False))
    main(["--dry-run"], factories=w.factories(), stop=threading.Event())
    assert w.recommender.config.dry_run is True


def test_config_dry_run_is_kept_without_flag():
    w = Wiring(AppConfig(dry_run=True))
    main([], factories=w.factories(), stop=threading.Event())
    assert w.recommender.config.dry_run is True


def test_log_level_flag_overrides_config():
    w = Wiring(AppConfig(log_level="INFO"))
    main(["--log-level", "debug"], factories=w.factories(), stop=threading.Event())
    assert w.log_levels[-1] == "DEBUG"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("false", False), ("0", False), ("No", False), ("true", True), ("1", True), ("", True)],
)
def test_patch_status_subresource_from_env(monkeypatch, value, expected):
    monkeypatch.setenv("JVM_VPA_PATCH_STATUS_SUBRESOURCE", value)
    w = Wiring()
    main([], factories=w.factories(), stop=threading.Event())
    assert w.patch_status is expected


def test_server_is_shut_down_even_if_the_loop_crashes():
    w = Wiring()
    factories = w.factories()

    def crashing(config, kube, source, metrics):
        rec = FakeRecommender(config, kube, source, metrics)
        rec.run_forever = lambda stop: (_ for _ in ()).throw(RuntimeError("boom"))
        return rec

    with pytest.raises(RuntimeError):
        main([], factories=replace(factories, make_recommender=crashing), stop=threading.Event())
    assert w.server.shut_down


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_handlers_set_the_stop_event_and_are_restorable(sig):
    stop = threading.Event()
    before = signal.getsignal(sig)
    restore = install_signal_handlers(stop)
    try:
        signal.raise_signal(sig)
        assert stop.is_set()
    finally:
        restore()
    assert signal.getsignal(sig) == before


def test_main_installs_signal_handlers_and_restores_them():
    before = signal.getsignal(signal.SIGTERM)
    w = Wiring()
    seen = {}

    def run_and_signal(config, kube, source, metrics):
        rec = FakeRecommender(config, kube, source, metrics)

        def run(stop):
            signal.raise_signal(signal.SIGTERM)
            seen["stopped"] = stop.is_set()

        rec.run_forever = run
        return rec

    code = main([], factories=replace(w.factories(), make_recommender=run_and_signal))
    assert code == 0
    assert seen["stopped"] is True
    assert signal.getsignal(signal.SIGTERM) == before
