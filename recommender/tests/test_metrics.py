# SPDX-License-Identifier: AGPL-3.0-or-later
import pytest
from prometheus_client import CollectorRegistry

from jvm_vpa_recommender.metrics import PrometheusRecommenderMetrics
from jvm_vpa_recommender.models import Reason, Resource

P = "jvm_vpa_recommender_"


@pytest.fixture
def m():
    return PrometheusRecommenderMetrics(CollectorRegistry())


def val(m, name, **labels):
    return m.registry.get_sample_value(P + name, labels or None)


def test_default_registry_is_private_and_not_shared():
    a, b = PrometheusRecommenderMetrics(), PrometheusRecommenderMetrics()
    assert a.registry is not b.registry


def test_observe_loop_success_and_failure(m):
    m.observe_loop(0.5, True)
    m.observe_loop(2.0, False)
    m.observe_loop(1.0, False)
    assert val(m, "loop_total", result="success") == 1
    assert val(m, "loop_total", result="error") == 2
    assert val(m, "loop_duration_seconds_count") == 3
    assert val(m, "loop_duration_seconds_sum") == pytest.approx(3.5)


def test_loop_total_series_exist_before_first_loop(m):
    assert val(m, "loop_total", result="success") == 0
    assert val(m, "loop_total", result="error") == 0


def test_mark_success(m):
    m.mark_success(1234.5)
    assert val(m, "last_success_timestamp_seconds") == 1234.5


def test_set_vpa_targets(m):
    m.set_vpa_targets(4)
    assert val(m, "vpa_targets") == 4


@pytest.mark.parametrize("bound", ["target", "lower", "upper", "uncapped"])
def test_set_recommendation(m, bound):
    m.set_recommendation("ns/v", "app", Resource.MEMORY, bound, 1024.0)
    assert (
        val(m, "recommendation", vpa="ns/v", container="app", resource="memory", bound=bound)
        == 1024.0
    )


def test_set_recommendation_overwrites(m):
    m.set_recommendation("ns/v", "app", Resource.CPU, "target", 0.25)
    m.set_recommendation("ns/v", "app", Resource.CPU, "target", 0.5)
    assert (
        val(m, "recommendation", vpa="ns/v", container="app", resource="cpu", bound="target") == 0.5
    )


def test_set_recommendation_rejects_unknown_bound(m):
    with pytest.raises(ValueError):
        m.set_recommendation("ns/v", "app", Resource.CPU, "median", 1.0)


def test_set_observed_sets_values(m):
    m.set_observed("ns/v", "app", 2.5, 100.0)
    assert val(m, "observed_gc_percent", vpa="ns/v", container="app") == 2.5
    assert val(m, "observed_live_set_bytes", vpa="ns/v", container="app") == 100.0


def test_set_observed_none_removes_series(m):
    m.set_observed("ns/v", "app", 2.5, 100.0)
    m.set_observed("ns/v", "app", None, None)
    assert val(m, "observed_gc_percent", vpa="ns/v", container="app") is None
    assert val(m, "observed_live_set_bytes", vpa="ns/v", container="app") is None


def test_set_observed_none_without_prior_series_is_noop(m):
    m.set_observed("ns/v", "app", None, None)


def test_inc_decision(m):
    m.inc_decision("ns/v", "app", Resource.MEMORY, Reason.SCALE_UP_GC)
    m.inc_decision("ns/v", "app", Resource.MEMORY, Reason.SCALE_UP_GC)
    assert (
        val(
            m,
            "decisions_total",
            vpa="ns/v",
            container="app",
            resource="memory",
            reason="scale_up_gc",
        )
        == 2
    )


def test_observe_prom_query(m):
    m.observe_prom_query("gc_percent", 0.2)
    assert val(m, "prom_query_duration_seconds_count", query="gc_percent") == 1
    assert val(m, "prom_query_duration_seconds_sum", query="gc_percent") == pytest.approx(0.2)


def test_inc_error(m):
    m.inc_error("prometheus")
    m.inc_error("prometheus")
    assert val(m, "errors_total", type="prometheus") == 2


def test_build_info(m):
    from jvm_vpa_recommender import __version__

    assert val(m, "build_info", version=__version__) == 1


def test_custom_version_in_build_info():
    m = PrometheusRecommenderMetrics(CollectorRegistry(), version="9.9")
    assert val(m, "build_info", version="9.9") == 1


@pytest.mark.parametrize("kind", ["prometheus", "kube_api", "patch", "config", "internal"])
def test_inc_error_accepted_types(m, kind):
    m.inc_error(kind)
    assert val(m, "errors_total", type=kind) == 1
