# SPDX-License-Identifier: AGPL-3.0-or-later
import json
import logging
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import responses

from jvm_vpa_recommender.models import PodInfo, PrometheusConfig
from jvm_vpa_recommender.prom_client import PromClient, PromError

BASE = "http://prom.test:9090"
NOW = 100_000.0
PODS = [PodInfo("app-1", 1.0), PodInfo("app-2", 2.0)]


def vector(*values):
    result = [{"metric": {}, "value": [NOW, str(v)]} for v in values]
    return {"status": "success", "data": {"resultType": "vector", "result": result}}


def matrix(*series):
    result = [
        {"metric": {"pod": f"p{i}"}, "values": [[NOW, str(v)] for v in vals]}
        for i, vals in enumerate(series)
    ]
    return {"status": "success", "data": {"resultType": "matrix", "result": result}}


EMPTY_VECTOR = vector()
EMPTY_MATRIX = matrix()


class FakeProm:
    """Registers callbacks on /api/v1/query[_range] and records every request."""

    def __init__(self, rsps, gc=None, live=None, heap=None, cpu=None, oom=None, oome=None):
        self.requests = []  # (path, params, headers)
        self.gc = gc or (lambda t: EMPTY_VECTOR)
        self.live = live if live is not None else EMPTY_VECTOR
        self.heap = heap if heap is not None else EMPTY_VECTOR
        self.cpu = cpu if cpu is not None else EMPTY_MATRIX
        self.oom = oom if oom is not None else EMPTY_VECTOR
        self.oome = oome if oome is not None else EMPTY_VECTOR
        rsps.add_callback(responses.GET, f"{BASE}/api/v1/query", self._instant)
        rsps.add_callback(responses.GET, f"{BASE}/api/v1/query_range", self._range)

    def _record(self, request):
        parts = urlsplit(request.url)
        params = {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.requests.append((parts.path, params, request.headers))
        return params

    def _instant(self, request):
        params = self._record(request)
        q, t = params["query"], float(params["time"])
        if "jvm_gc_pause_seconds_sum" in q:
            body = self.gc(t)
        elif "jvm_gc_live_data_size_bytes" in q or "jvm_memory_used_bytes" in q:
            body = self.live(t) if callable(self.live) else self.live
        elif "jvm_gc_max_data_size_bytes" in q:
            body = self.heap
        elif "last_terminated_exitcode" in q:
            body = self.oome
        elif "kube_pod_container_status_restarts_total" in q:
            body = self.oom
        else:
            raise AssertionError(q)
        return 200, {}, json.dumps(body)

    def _range(self, request):
        self._record(request)
        return 200, {}, json.dumps(self.cpu)

    def queries(self, needle):
        return [r for r in self.requests if needle in r[1]["query"]]


class RecordingMetrics:
    def __init__(self):
        self.queries = []

    def observe_prom_query(self, name, seconds):
        self.queries.append((name, seconds))


@pytest.fixture
def rsps():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as r:
        yield r


def client(**overrides):
    overrides.setdefault("gc_window_seconds", 300)
    overrides.setdefault("live_set_source", "gauge")  # the heap_min tests ask for it explicitly
    cfg = PrometheusConfig(url=BASE, **overrides)
    return PromClient(cfg)


def gc_by_age(values_newest_first):
    """gc callback: value depends on how many windows before NOW the query time is."""

    def cb(t):
        k = round((NOW - t) / 300)
        if k < len(values_newest_first) and values_newest_first[k] is not None:
            return vector(values_newest_first[k])
        return EMPTY_VECTOR

    return cb


def test_empty_pods_returns_empty_signals_without_querying(rsps):
    prom = FakeProm(rsps)
    sig = client().fetch_signals("demo", [], "app", NOW)
    assert prom.requests == []
    assert sig.container_name == "app"
    assert sig.gc_percent_windows == ()
    assert sig.pod_count == 0
    assert sig.live_set_bytes is None and sig.heap_max_bytes is None
    assert sig.cpu_samples_cores == () and sig.oom_kill_events == 0


def test_gc_windows_ordered_oldest_to_newest(rsps):
    FakeProm(rsps, gc=gc_by_age([3.0, 2.0, 1.0]))  # k=0 newest ... k=2 oldest
    sig = client(gc_windows=3, gc_window_seconds=300).fetch_signals("demo", PODS, "app", NOW)
    # the PromQL already multiplies by 100: values are used as returned
    assert sig.gc_percent_windows == pytest.approx((1.0, 2.0, 3.0))


def test_gc_queries_use_contract_text_and_times(rsps):
    prom = FakeProm(rsps, gc=gc_by_age([1.0, 1.0, 1.0]))
    client(gc_windows=3, gc_window_seconds=300).fetch_signals("demo", PODS, "app", NOW)
    reqs = prom.queries("jvm_gc_pause_seconds_sum")
    assert len(reqs) == 3
    assert all(r[0] == "/api/v1/query" for r in reqs)
    assert sorted(float(r[1]["time"]) for r in reqs) == [NOW - 600, NOW - 300, NOW]
    expected = (
        "100 * max(sum by (pod) (rate(jvm_gc_pause_seconds_sum"
        '{namespace="demo",pod=~"app-1|app-2",container="app"}[300s])))'
    )
    assert {r[1]["query"] for r in reqs} == {expected}


def test_incomplete_history_drops_windows_from_the_left(rsps):
    FakeProm(rsps, gc=gc_by_age([4.0, 5.0, None]))
    sig = client(gc_windows=3).fetch_signals("demo", PODS, "app", NOW)
    assert sig.gc_percent_windows == pytest.approx((5.0, 4.0))


def test_gap_in_history_keeps_only_newest_contiguous_run(rsps):
    FakeProm(rsps, gc=gc_by_age([4.0, None, 6.0]))
    sig = client(gc_windows=3).fetch_signals("demo", PODS, "app", NOW)
    assert sig.gc_percent_windows == pytest.approx((4.0,))


def test_no_gc_data_gives_empty_windows_never_zeros(rsps):
    FakeProm(rsps)
    sig = client(gc_windows=3).fetch_signals("demo", PODS, "app", NOW)
    assert sig.gc_percent_windows == ()


def test_nan_sample_counts_as_no_data(rsps):
    FakeProm(rsps, gc=lambda t: vector("NaN"))
    sig = client(gc_windows=2).fetch_signals("demo", PODS, "app", NOW)
    assert sig.gc_percent_windows == ()


def by_age(values_newest_first, window=300):
    """Callback returning a vector whose value depends on the window index (None = no data)."""

    def cb(t):
        k = round((NOW - t) / window)
        if k < len(values_newest_first) and values_newest_first[k] is not None:
            return vector(values_newest_first[k])
        return EMPTY_VECTOR

    return cb


def test_live_set_windows_ordered_oldest_to_newest_and_live_set_is_newest(rsps):
    prom = FakeProm(rsps, live=by_age([3e8, 2e8, 1e8]), heap=vector(5e8))
    sig = client(gc_windows=3).fetch_signals("demo", PODS, "app", NOW)
    assert sig.live_set_bytes_windows == (1e8, 2e8, 3e8)
    assert sig.live_set_bytes == 3e8
    assert sig.heap_max_bytes == 5e8
    live = prom.queries("jvm_gc_live_data_size_bytes")
    assert sorted(float(r[1]["time"]) for r in live) == [NOW - 600, NOW - 300, NOW]
    assert {r[1]["query"] for r in live} == {
        'max(jvm_gc_live_data_size_bytes{namespace="demo",pod=~"app-1|app-2",container="app"})'
    }
    assert len(prom.queries("jvm_gc_max_data_size_bytes")) == 1


def test_live_set_windows_drop_from_the_left(rsps):
    FakeProm(rsps, live=by_age([3e8, 2e8, None]))
    sig = client(gc_windows=3).fetch_signals("demo", PODS, "app", NOW)
    assert sig.live_set_bytes_windows == (2e8, 3e8)
    assert sig.live_set_bytes == 3e8


def test_live_set_gap_keeps_newest_contiguous_run(rsps):
    FakeProm(rsps, live=by_age([3e8, None, 1e8]))
    sig = client(gc_windows=3).fetch_signals("demo", PODS, "app", NOW)
    assert sig.live_set_bytes_windows == (3e8,)


def test_no_live_set_data(rsps):
    FakeProm(rsps)
    sig = client().fetch_signals("demo", PODS, "app", NOW)
    assert sig.live_set_bytes_windows == () and sig.live_set_bytes is None


def test_heap_min_source_query(rsps):
    prom = FakeProm(rsps, live=by_age([3e8, 2e8], window=60))
    sig = client(live_set_source="heap_min", gc_windows=2, gc_window_seconds=60).fetch_signals(
        "demo", PODS, "app", NOW
    )
    assert sig.live_set_bytes_windows == (2e8, 3e8)
    reqs = prom.queries("jvm_memory_used_bytes")
    assert {r[1]["query"] for r in reqs} == {
        "max(min_over_time(sum by (pod) (jvm_memory_used_bytes"
        '{area="heap",namespace="demo",pod=~"app-1|app-2",container="app"})[60s:15s])'
        " and on(pod) (sum by (pod) (increase(jvm_gc_pause_seconds_count"
        '{namespace="demo",pod=~"app-1|app-2",container="app"}[60s])) > 0))'
    }
    assert prom.queries("jvm_gc_live_data_size_bytes") == []


def test_unknown_live_set_source_is_rejected():
    with pytest.raises(ValueError, match="live_set_source.*bogus"):
        client(live_set_source="bogus")


def test_heap_max_is_a_single_instant_query(rsps):
    prom = FakeProm(rsps, heap=vector(5e8))
    client(gc_windows=3).fetch_signals("demo", PODS, "app", NOW)
    assert len(prom.queries("jvm_gc_max_data_size_bytes")) == 1


def test_cpu_range_query_and_pooled_samples(rsps):
    prom = FakeProm(rsps, cpu=matrix([0.1, 0.2], [0.3]))
    sig = client(cpu_lookback_seconds=1800, cpu_step_seconds=30).fetch_signals(
        "demo", PODS, "app", NOW
    )
    assert sorted(sig.cpu_samples_cores) == pytest.approx([0.1, 0.2, 0.3])
    (path, params, _) = [r for r in prom.requests if r[0].endswith("query_range")][0]
    assert params["query"] == (
        "sum by (pod) (rate(container_cpu_usage_seconds_total"
        '{namespace="demo",pod=~"app-1|app-2",container="app"}[1m]))'
    )
    assert float(params["start"]) == NOW - 1800
    assert float(params["end"]) == NOW
    assert params["step"] in ("30", "30s")


def test_cpu_query_is_skipped_when_cpu_is_not_wanted(rsps):
    prom = FakeProm(rsps, cpu=matrix([0.1]))
    sig = client().fetch_signals("demo", PODS, "app", NOW, with_cpu=False)
    assert sig.cpu_samples_cores == ()
    assert prom.queries("container_cpu_usage_seconds_total") == []


def test_cpu_nan_points_are_skipped(rsps):
    FakeProm(rsps, cpu=matrix([0.1, "NaN"]))
    sig = client().fetch_signals("demo", PODS, "app", NOW)
    assert sig.cpu_samples_cores == (0.1,)


SEL = 'namespace="demo",pod=~"app-1|app-2",container="app"'
RESTARTS = f"kube_pod_container_status_restarts_total{{{SEL}}}"


def test_oom_query_and_rounding(rsps):
    prom = FakeProm(rsps, oom=vector(1.6))
    sig = client(oom_lookback_seconds=900).fetch_signals("demo", PODS, "app", NOW)
    assert sig.oom_kill_events == 2
    (req,) = prom.queries("last_terminated_reason")
    assert req[1]["query"] == (
        f"sum(sum_over_time((({RESTARTS} - {RESTARTS} offset 1m)"
        " * on(namespace,pod,container) group_left "
        f'kube_pod_container_status_last_terminated_reason{{reason="OOMKilled",{SEL}}})'
        "[900s:1m]))"
    )
    assert float(req[1]["time"]) == NOW


def test_oome_query_and_rounding(rsps):
    prom = FakeProm(rsps, oome=vector(2.0))
    sig = client(oom_lookback_seconds=600).fetch_signals("demo", PODS, "app", NOW)
    assert sig.oome_events == 2
    (req,) = prom.queries("last_terminated_exitcode")
    assert req[1]["query"] == (
        f"sum(sum_over_time((({RESTARTS} - {RESTARTS} offset 1m)"
        " and on(namespace,pod,container) "
        f"(kube_pod_container_status_last_terminated_exitcode{{{SEL}}} == 3))"
        "[600s:1m]))"
    )


def test_oome_missing_series_is_zero(rsps):
    FakeProm(rsps)
    assert client().fetch_signals("demo", PODS, "app", NOW).oome_events == 0


def test_oom_missing_series_is_zero(rsps):
    FakeProm(rsps)
    assert client().fetch_signals("demo", PODS, "app", NOW).oom_kill_events == 0


def test_pod_count_is_len_pods(rsps):
    FakeProm(rsps)
    assert client().fetch_signals("demo", PODS, "app", NOW).pod_count == 2


def test_pod_regex_and_label_values_are_escaped(rsps):
    prom = FakeProm(rsps, live=vector(1))
    pods = [PodInfo("a.b", 1.0), PodInfo("c+d(1)", 1.0), PodInfo('e"f\\g', 1.0)]
    client().fetch_signals('de"mo', pods, "ap\\p", NOW)
    q = prom.queries("jvm_gc_live_data_size_bytes")[0][1]["query"]
    assert 'namespace="de\\"mo"' in q
    assert 'container="ap\\\\p"' in q
    # regex escape first, then PromQL string escape (backslashes doubled, quotes escaped)
    assert 'pod=~"a\\\\.b|c\\\\+d\\\\(1\\\\)|e\\"f\\\\\\\\g"' in q


def test_bearer_token_sent_only_when_configured(rsps):
    prom = FakeProm(rsps)
    PromClient(PrometheusConfig(url=BASE, token="s3cr3t")).fetch_signals("demo", PODS, "app", NOW)
    assert all(r[2]["Authorization"] == "Bearer s3cr3t" for r in prom.requests)
    prom.requests.clear()
    client().fetch_signals("demo", PODS, "app", NOW)
    assert prom.requests and all("Authorization" not in r[2] for r in prom.requests)


def test_trailing_slash_in_url(rsps):
    FakeProm(rsps)
    PromClient(PrometheusConfig(url=BASE + "/")).fetch_signals("demo", PODS, "app", NOW)


def test_timeout_comes_from_config():
    seen = []

    class Sess(requests.Session):
        def get(self, url, **kwargs):
            seen.append(kwargs.get("timeout"))
            raise requests.Timeout("slow")

    c = PromClient(PrometheusConfig(url=BASE, timeout_seconds=3.5), session=Sess())
    with pytest.raises(PromError):
        c.fetch_signals("demo", PODS, "app", NOW)
    assert seen == [3.5]


def test_transport_error_becomes_prom_error_with_query_name(rsps):
    rsps.add(responses.GET, f"{BASE}/api/v1/query", body=requests.ConnectionError("refused"))
    with pytest.raises(PromError, match="gc_percent"):
        client().fetch_signals("demo", PODS, "app", NOW)


def test_http_error_status(rsps):
    rsps.add(responses.GET, f"{BASE}/api/v1/query", status=503, body="overloaded")
    with pytest.raises(PromError, match=r"503.*overloaded|overloaded.*503"):
        client().fetch_signals("demo", PODS, "app", NOW)


def test_status_error_in_body(rsps):
    rsps.add(
        responses.GET,
        f"{BASE}/api/v1/query",
        json={"status": "error", "errorType": "bad_data", "error": "parse failure"},
    )
    with pytest.raises(PromError, match="parse failure"):
        client().fetch_signals("demo", PODS, "app", NOW)


def test_malformed_json(rsps):
    rsps.add(responses.GET, f"{BASE}/api/v1/query", body="<html>nope</html>")
    with pytest.raises(PromError, match="JSON"):
        client().fetch_signals("demo", PODS, "app", NOW)


def test_unexpected_shape(rsps):
    rsps.add(responses.GET, f"{BASE}/api/v1/query", json={"status": "success", "data": {}})
    with pytest.raises(PromError):
        client().fetch_signals("demo", PODS, "app", NOW)


def test_range_query_failure_names_query(rsps):
    FakeProm(rsps)
    rsps.replace(responses.GET, f"{BASE}/api/v1/query_range", status=500, body="x")
    with pytest.raises(PromError, match="cpu"):
        client().fetch_signals("demo", PODS, "app", NOW)


def test_token_never_appears_in_error_message(rsps):
    rsps.add(responses.GET, f"{BASE}/api/v1/query", status=401, body="denied")
    c = PromClient(PrometheusConfig(url=BASE, token="s3cr3t"))
    with pytest.raises(PromError) as exc:
        c.fetch_signals("demo", PODS, "app", NOW)
    assert "s3cr3t" not in str(exc.value)


def test_query_durations_reported_to_metrics(rsps):
    FakeProm(rsps, gc=gc_by_age([1.0, 1.0]), live=by_age([1e8, 1e8]))
    m = RecordingMetrics()
    PromClient(
        PrometheusConfig(url=BASE, gc_windows=2, gc_window_seconds=300, live_set_source="gauge"),
        metrics=m,
    ).fetch_signals("demo", PODS, "app", NOW)
    names = [n for n, _ in m.queries]
    assert names.count("gc_percent") == 2
    assert names.count("live_set_windows") == 2
    for n in ("heap_max", "cpu_usage", "oom_kills", "oome_events"):
        assert names.count(n) == 1
    assert all(s >= 0 for _, s in m.queries)


def test_failed_query_duration_is_still_reported(rsps):
    rsps.add(responses.GET, f"{BASE}/api/v1/query", status=500, body="x")
    m = RecordingMetrics()
    with pytest.raises(PromError):
        PromClient(PrometheusConfig(url=BASE), metrics=m).fetch_signals("demo", PODS, "app", NOW)
    assert [n for n, _ in m.queries] == ["gc_percent"]


def test_debug_log_per_query_and_error_log_on_failure(rsps, caplog):
    FakeProm(rsps, live=vector(1, 2))
    with caplog.at_level(logging.DEBUG, logger="jvm_vpa_recommender.prom_client"):
        client(gc_windows=1).fetch_signals("demo", PODS, "app", NOW)
    debug = [r for r in caplog.records if r.getMessage() == "prom_query"]
    assert len(debug) == 6  # gc, live set, heap max, cpu, oom kills, oome
    assert all(r.levelno == logging.DEBUG for r in debug)
    live = next(r for r in debug if r.structured_fields["name"] == "live_set_windows")
    assert live.structured_fields["results"] == 2
    assert "jvm_gc_live_data_size_bytes" in live.structured_fields["query"]
    assert live.structured_fields["duration_seconds"] >= 0

    caplog.clear()
    rsps.replace(responses.GET, f"{BASE}/api/v1/query", status=500, body="x")
    with caplog.at_level(logging.DEBUG), pytest.raises(PromError):
        client().fetch_signals("demo", PODS, "app", NOW)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors and errors[0].structured_fields["name"] == "gc_percent"


def test_infinite_values_are_ignored(rsps):
    FakeProm(rsps, live=vector("+Inf"))
    assert client().fetch_signals("demo", PODS, "app", NOW).live_set_bytes is None


def test_gc_window_takes_the_worst_pod_when_several_samples_come_back(rsps):
    FakeProm(rsps, gc=lambda t: vector(1.0, 4.5, 2.0))
    sig = client(gc_windows=1).fetch_signals("demo", PODS, "app", NOW)
    assert sig.gc_percent_windows == (4.5,)


@pytest.mark.parametrize("source", ["gauge", "heap_min"])
@pytest.mark.parametrize("bad", [0.0, -1.0, "NaN"])
def test_invalid_live_set_samples_are_no_data(rsps, source, bad):
    FakeProm(rsps, live=by_age([3e8, 2e8, bad]))
    sig = client(gc_windows=3, live_set_source=source).fetch_signals("demo", PODS, "app", NOW)
    assert sig.live_set_bytes_windows == (2e8, 3e8)


@pytest.mark.parametrize("source", ["gauge", "heap_min"])
def test_invalid_newest_live_set_means_no_live_set(rsps, source):
    FakeProm(rsps, live=by_age([0.0, 2e8, 3e8]))
    sig = client(gc_windows=3, live_set_source=source).fetch_signals("demo", PODS, "app", NOW)
    assert sig.live_set_bytes_windows == ()
    assert sig.live_set_bytes is None


def test_zero_gc_percent_is_still_valid_data(rsps):
    FakeProm(rsps, gc=gc_by_age([0.0, 0.0]))
    sig = client(gc_windows=2).fetch_signals("demo", PODS, "app", NOW)
    assert sig.gc_percent_windows == (0.0, 0.0)


def test_default_live_set_source_is_heap_min_and_gated(rsps):
    prom = FakeProm(rsps, live=by_age([3e8]))
    sig = PromClient(PrometheusConfig(url=BASE, gc_windows=1)).fetch_signals(
        "demo", PODS, "app", NOW
    )
    assert sig.live_set_bytes == 3e8
    (req,) = prom.queries("jvm_memory_used_bytes")
    assert "jvm_gc_pause_seconds_count" in req[1]["query"]
    assert "> 0" in req[1]["query"]
