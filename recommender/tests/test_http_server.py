# SPDX-License-Identifier: AGPL-3.0-or-later
import logging
import urllib.error
import urllib.request

import pytest
from prometheus_client import CollectorRegistry, Gauge

from jvm_vpa_recommender.http_server import start_observability_server


def get(handle, path):
    url = f"http://127.0.0.1:{handle.port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.read().decode(), resp.headers
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode(), err.headers


@pytest.fixture
def registry():
    reg = CollectorRegistry()
    Gauge("test_gauge", "A test gauge.", registry=reg).set(42)
    return reg


@pytest.fixture
def server(registry):
    state = {"healthy": True}
    handle = start_observability_server(0, registry, lambda: state["healthy"])
    handle.state = state
    yield handle
    handle.shutdown()


def test_port_zero_exposes_bound_port(server):
    assert server.port > 0


def test_metrics_serves_registry_exposition(server):
    status, body, headers = get(server, "/metrics")
    assert status == 200
    assert "test_gauge 42.0" in body
    assert headers["Content-Type"].startswith("text/plain")


def test_metrics_only_contains_given_registry(server):
    _, body, _ = get(server, "/metrics")
    assert "python_gc_objects_collected_total" not in body


def test_healthz_ok(server):
    status, body, _ = get(server, "/healthz")
    assert (status, body) == (200, "ok")


def test_healthz_unhealthy(server):
    server.state["healthy"] = False
    status, body, _ = get(server, "/healthz")
    assert (status, body) == (503, "unhealthy")


def test_livez_defaults_to_alive_and_follows_is_alive(registry):
    handle = start_observability_server(0, registry, lambda: False)
    try:
        assert get(handle, "/livez")[0] == 200  # readiness red must not make it not-alive
        assert get(handle, "/healthz")[0] == 503
    finally:
        handle.shutdown()
    state = {"alive": False}
    handle = start_observability_server(0, registry, lambda: True, is_alive=lambda: state["alive"])
    try:
        assert get(handle, "/livez")[0] == 503
        state["alive"] = True
        status, body, _ = get(handle, "/livez")
        assert (status, body) == (200, "ok")
    finally:
        handle.shutdown()


def test_healthz_callback_exception_is_unhealthy(registry):
    def boom():
        raise RuntimeError("x")

    handle = start_observability_server(0, registry, boom)
    try:
        assert get(handle, "/healthz")[0] == 503
    finally:
        handle.shutdown()


def test_unknown_path_is_404(server):
    assert get(server, "/nope")[0] == 404


def test_query_string_is_ignored_for_routing(server):
    assert get(server, "/healthz?x=1")[0] == 200


def test_access_log_goes_through_log_event_at_debug(server, caplog):
    with caplog.at_level(logging.DEBUG):
        get(server, "/healthz")
    records = [r for r in caplog.records if r.getMessage() == "http_request"]
    assert records
    assert records[0].levelno == logging.DEBUG
    assert records[0].structured_fields["path"] == "/healthz"


def test_shutdown_stops_serving_and_is_idempotent(registry):
    handle = start_observability_server(0, registry, lambda: True)
    port = handle.port
    handle.shutdown()
    handle.shutdown()
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2)


def test_server_thread_is_daemon(server):
    assert server.thread.daemon


def test_client_closing_early_is_swallowed_quietly(server, caplog, capfd):
    import socket
    import struct
    import time

    with caplog.at_level(logging.DEBUG):
        for _ in range(5):
            sock = socket.create_connection(("127.0.0.1", server.port))
            sock.sendall(b"GET /metrics HTTP/1.1\r\nHost: x\r\n\r\n")
            # RST on close, so the server's reply raises ConnectionResetError/BrokenPipeError
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.close()
        time.sleep(0.3)
    assert get(server, "/healthz")[0] == 200  # still serving
    assert "Traceback" not in capfd.readouterr().err
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
