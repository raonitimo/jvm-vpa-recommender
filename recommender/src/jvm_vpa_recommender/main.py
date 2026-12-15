# SPDX-License-Identifier: AGPL-3.0-or-later
"""Process entrypoint: parse arguments, wire the real components, run until signalled."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .logging_setup import configure_logging, log_event
from .models import AppConfig

logger = logging.getLogger(__name__)

EXIT_CONFIG_ERROR = 2
PATCH_STATUS_ENV = "JVM_VPA_PATCH_STATUS_SUBRESOURCE"
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})


@dataclass(frozen=True)
class Factories:
    """Injection points for everything ``main`` builds (replaced by fakes in tests)."""

    load_config: Callable[[str | None], AppConfig]
    config_error: type[Exception]
    configure_logging: Callable[[str], None]
    make_metrics: Callable[[], Any]
    registry_of: Callable[[Any], Any]
    make_source: Callable[[Any, Any], Any]
    make_kube: Callable[[bool, Any], Any]
    make_recommender: Callable[[AppConfig, Any, Any, Any], Any]
    start_server: Callable[..., Any]  # (port, registry, is_healthy, is_alive=...)


def _make_kube(patch_status: bool, metrics: Any) -> Any:
    from .kube_client import build_kube_client

    return build_kube_client(patch_status_subresource=patch_status, metrics=metrics)


def default_factories() -> Factories:
    """The real implementations; imported lazily so tests of ``main`` stay light."""
    from .config import ConfigError, load_config
    from .http_server import start_observability_server
    from .loop import Recommender
    from .metrics import PrometheusRecommenderMetrics
    from .prom_client import PromClient

    return Factories(
        load_config=load_config,
        config_error=ConfigError,
        configure_logging=configure_logging,
        make_metrics=PrometheusRecommenderMetrics,
        registry_of=lambda metrics: metrics.registry,
        make_source=lambda prom_config, metrics: PromClient(prom_config, metrics),
        make_kube=_make_kube,
        make_recommender=lambda config, kube, source, metrics: Recommender(
            config, kube, source, metrics
        ),
        start_server=start_observability_server,
    )


def install_signal_handlers(stop: threading.Event) -> Callable[[], None]:
    """Make SIGTERM and SIGINT set ``stop``; return a function restoring the old handlers."""

    def handler(signum: int, _frame: object) -> None:
        log_event(logger, logging.INFO, "signal_received", signal=signal.Signals(signum).name)
        stop.set()

    previous = {s: signal.signal(s, handler) for s in (signal.SIGTERM, signal.SIGINT)}

    def restore() -> None:
        for sig, old in previous.items():
            signal.signal(sig, old)

    return restore


def _patch_status_subresource(environ: dict[str, str] | os._Environ[str]) -> bool:
    return environ.get(PATCH_STATUS_ENV, "true").strip().lower() not in _FALSE_VALUES


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jvm-vpa-recommender",
        description="VPA recommender: memory from GC time, CPU from usage.",
    )
    parser.add_argument("--config", metavar="PATH", default=None, help="YAML config file")
    parser.add_argument(
        "--dry-run", action="store_true", help="compute and log, never patch (overrides config)"
    )
    parser.add_argument(
        "--log-level", default=None, help="DEBUG, INFO, WARNING, ERROR (overrides config)"
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    factories: Factories | None = None,
    stop: threading.Event | None = None,
) -> int:
    args = _parser().parse_args(argv)
    f = factories or default_factories()

    f.configure_logging(args.log_level.upper() if args.log_level else "INFO")
    try:
        config = f.load_config(args.config)
    except f.config_error as exc:
        log_event(logger, logging.ERROR, "config_invalid", error=str(exc), path=args.config)
        return EXIT_CONFIG_ERROR

    if args.dry_run:
        config = replace(config, dry_run=True)
    level = args.log_level.upper() if args.log_level else config.log_level
    f.configure_logging(level)

    metrics = f.make_metrics()
    source = f.make_source(config.prometheus, metrics)
    kube = f.make_kube(_patch_status_subresource(os.environ), metrics)
    recommender = f.make_recommender(config, kube, source, metrics)

    stop = stop if stop is not None else threading.Event()
    restore_signals = install_signal_handlers(stop)
    server = f.start_server(
        config.metrics_port,
        f.registry_of(metrics),
        recommender.is_healthy,
        is_alive=recommender.is_alive,
    )
    log_event(
        logger,
        logging.INFO,
        "started",
        recommender_name=config.recommender_name,
        interval_seconds=config.interval_seconds,
        metrics_port=config.metrics_port,
        dry_run=config.dry_run,
    )
    try:
        recommender.run_forever(stop)
    finally:
        server.shutdown()
        restore_signals()
    log_event(logger, logging.INFO, "stopped")
    return 0
