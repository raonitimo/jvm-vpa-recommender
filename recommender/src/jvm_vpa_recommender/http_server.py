# SPDX-License-Identifier: AGPL-3.0-or-later
"""Observability HTTP server: ``/metrics`` (Prometheus), ``/healthz`` (readiness) and ``/livez``."""

from __future__ import annotations

import logging
import sys
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest

from .logging_setup import log_event

logger = logging.getLogger(__name__)


class ObservabilityServer:
    """Handle of a running server; ``shutdown()`` stops it (idempotent)."""

    def __init__(self, httpd: ThreadingHTTPServer, thread: threading.Thread) -> None:
        self._httpd = httpd
        self.thread = thread
        self._stopped = False
        self._lock = threading.Lock()

    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    def shutdown(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        self._httpd.shutdown()
        self._httpd.server_close()
        self.thread.join(timeout=5)


class _QuietServer(ThreadingHTTPServer):
    """Swallows clients that hang up early (e.g. kubelet probes timing out under load)."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, BrokenPipeError | ConnectionResetError):
            log_event(
                logger,
                logging.DEBUG,
                "http_client_disconnected",
                client=str(client_address[0]),
                error=type(exc).__name__,
            )
            return
        super().handle_error(request, client_address)


def _make_handler(
    registry: CollectorRegistry,
    is_healthy: Callable[[], bool],
    is_alive: Callable[[], bool],
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _check(self, probe: Callable[[], bool]) -> bool:
            try:
                return bool(probe())
            except Exception as exc:
                log_event(logger, logging.ERROR, "health_check_failed", error=repr(exc))
                return False

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/metrics":
                self._reply(200, generate_latest(registry), CONTENT_TYPE_LATEST)
            elif path in ("/healthz", "/livez"):
                # /healthz = readiness (recent success); /livez = liveness (loop still running).
                probe = is_healthy if path == "/healthz" else is_alive
                if self._check(probe):
                    self._reply(200, b"ok", "text/plain; charset=utf-8")
                else:
                    self._reply(503, b"unhealthy", "text/plain; charset=utf-8")
            else:
                self._reply(404, b"not found", "text/plain; charset=utf-8")

        do_HEAD = do_GET

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            log_event(
                logger,
                logging.DEBUG,
                "http_request",
                method=self.command,
                path=urlsplit(self.path).path,
                client=self.client_address[0],
                detail=format % args,
            )

    return Handler


def start_observability_server(
    port: int,
    registry: CollectorRegistry,
    is_healthy: Callable[[], bool],
    host: str = "0.0.0.0",  # noqa: S104 - the pod must be scrapable from outside
    is_alive: Callable[[], bool] | None = None,
) -> ObservabilityServer:
    """Serve ``/metrics``, ``/healthz`` and ``/livez`` in a daemon thread (``port=0``: free port).

    ``is_alive`` defaults to "always alive": liveness must not depend on external services.
    """
    httpd = _QuietServer(
        (host, port), _make_handler(registry, is_healthy, is_alive or (lambda: True))
    )
    httpd.daemon_threads = True
    thread = threading.Thread(
        target=httpd.serve_forever,
        kwargs={"poll_interval": 0.05},
        name="observability-http",
        daemon=True,
    )
    thread.start()
    return ObservabilityServer(httpd, thread)
