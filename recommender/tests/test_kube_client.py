# SPDX-License-Identifier: AGPL-3.0-or-later
from datetime import UTC, datetime

import pytest
from kubernetes import client as k8s
from kubernetes.client.rest import ApiException

from jvm_vpa_recommender import kube_client as kc
from jvm_vpa_recommender.kube_client import KubeClient, KubeError, build_kube_client
from jvm_vpa_recommender.models import (
    ContainerPolicy,
    ContainerRecommendation,
    PodInfo,
    Resource,
    VpaTarget,
)

CPU, MEM = Resource.CPU, Resource.MEMORY


class FakeCustom:
    def __init__(self, items=None, pages=None, error=None):
        self.items = items or []
        self.pages = pages
        self.error = error
        self.list_calls = []
        self.patches = []  # (method, kwargs)

    def list_cluster_custom_object(self, group, version, plural, **kwargs):
        self.list_calls.append((group, version, plural, kwargs))
        if self.error:
            raise self.error
        if self.pages:
            token = kwargs.get("_continue")
            page = self.pages[int(token) if token else 0]
            return page
        return {"items": self.items, "metadata": {}}

    def patch_namespaced_custom_object_status(self, **kwargs):
        self._patch("status", kwargs)

    def patch_namespaced_custom_object(self, **kwargs):
        self._patch("object", kwargs)

    def _patch(self, kind, kwargs):
        if self.error:
            raise self.error
        self.patches.append((kind, kwargs))


class FakeApps:
    def __init__(self, workloads=None, error=None):
        self.workloads = workloads or {}  # (kind, ns, name) -> model
        self.error = error
        self.calls = []

    def _read(self, kind, name, namespace):
        self.calls.append((kind, namespace, name))
        if self.error:
            raise self.error
        return self.workloads[(kind, namespace, name)]

    def read_namespaced_deployment(self, name, namespace):
        return self._read("Deployment", name, namespace)

    def read_namespaced_stateful_set(self, name, namespace):
        return self._read("StatefulSet", name, namespace)

    def read_namespaced_daemon_set(self, name, namespace):
        return self._read("DaemonSet", name, namespace)

    def read_namespaced_replica_set(self, name, namespace):
        return self._read("ReplicaSet", name, namespace)


class FakeCore:
    def __init__(self, pods=None, error=None):
        self.pods = pods or []
        self.error = error
        self.calls = []

    def list_namespaced_pod(self, namespace, **kwargs):
        self.calls.append((namespace, kwargs))
        if self.error:
            raise self.error
        return k8s.V1PodList(items=self.pods)


def vpa_obj(name="v1", ns="demo", recommenders=("jvm-vpa-recommender",), **spec):
    spec_d = {"targetRef": {"kind": "Deployment", "name": "demo-app"}}
    if recommenders is not None:
        spec_d["recommenders"] = [{"name": r} for r in recommenders]
    spec_d.update(spec)
    return {"metadata": {"name": name, "namespace": ns}, "spec": spec_d}


def make(custom=None, apps=None, core=None, status=True):
    return KubeClient(
        core or FakeCore(),
        apps or FakeApps(),
        custom or FakeCustom(),
        patch_status_subresource=status,
    )


# ------------------------------------------------------------------ list_vpas


def test_list_vpas_queries_all_namespaces_v1_resource():
    custom = FakeCustom()
    make(custom).list_vpas("jvm-vpa-recommender")
    group, version, plural, _ = custom.list_calls[0]
    assert (group, version, plural) == ("autoscaling.k8s.io", "v1", "verticalpodautoscalers")


def test_list_vpas_selects_by_recommender_name():
    items = [
        vpa_obj("mine"),
        vpa_obj("other", recommenders=("something-else",)),
        vpa_obj("default", recommenders=None),
        vpa_obj("both", recommenders=("x", "jvm-vpa-recommender")),
    ]
    vpas = make(FakeCustom(items)).list_vpas("jvm-vpa-recommender")
    assert [v.name for v in vpas] == ["mine", "both"]


def test_list_vpas_basic_fields():
    (v,) = make(FakeCustom([vpa_obj("v1", "demo")])).list_vpas("jvm-vpa-recommender")
    assert (v.namespace, v.name, v.target_kind, v.target_name) == (
        "demo",
        "v1",
        "Deployment",
        "demo-app",
    )
    assert v.key == "demo/v1"


def test_list_vpas_pagination_is_followed():
    pages = [
        {"items": [vpa_obj("a")], "metadata": {"continue": "1"}},
        {"items": [vpa_obj("b")], "metadata": {}},
    ]
    custom = FakeCustom(pages=pages)
    vpas = make(custom).list_vpas("jvm-vpa-recommender")
    assert [v.name for v in vpas] == ["a", "b"]
    assert len(custom.list_calls) == 2


def test_resource_policy_is_converted():
    policy = {
        "containerPolicies": [
            {
                "containerName": "app",
                "minAllowed": {"cpu": "100m", "memory": "256Mi"},
                "maxAllowed": {"memory": "2Gi"},
                "controlledResources": ["memory"],
            },
            {"containerName": "*"},
        ]
    }
    (v,) = make(FakeCustom([vpa_obj(resourcePolicy=policy)])).list_vpas("jvm-vpa-recommender")
    first, second = v.container_policies
    assert first == ContainerPolicy(
        "app",
        controlled_resources=(MEM,),
        min_allowed={CPU: 0.1, MEM: 256 * 1024**2},
        max_allowed={MEM: 2 * 1024**3},
    )
    assert second.container_name == "*"
    assert second.controlled_resources == (CPU, MEM)
    assert dict(second.min_allowed) == {} and dict(second.max_allowed) == {}


@pytest.mark.parametrize("policy", [None, {}, {"containerPolicies": []}])
def test_vpa_without_resource_policy_gets_default_star_policy(policy):
    extra = {} if policy is None else {"resourcePolicy": policy}
    (v,) = make(FakeCustom([vpa_obj(**extra)])).list_vpas("jvm-vpa-recommender")
    assert v.container_policies == (ContainerPolicy("*", (CPU, MEM), {}, {}),)


def test_unknown_controlled_resources_are_ignored():
    policy = {"containerPolicies": [{"containerName": "*", "controlledResources": ["cpu", "gpu"]}]}
    (v,) = make(FakeCustom([vpa_obj(resourcePolicy=policy)])).list_vpas("jvm-vpa-recommender")
    assert v.container_policies[0].controlled_resources == (CPU,)


def test_current_recommendations_are_parsed():
    status = {
        "recommendation": {
            "containerRecommendations": [
                {
                    "containerName": "app",
                    "target": {"cpu": "250m", "memory": "512Mi"},
                    "lowerBound": {"cpu": "200m", "memory": "400Mi"},
                    "upperBound": {"cpu": "1", "memory": "1Gi"},
                    "uncappedTarget": {"cpu": "250m", "memory": "512Mi"},
                }
            ]
        }
    }
    obj = vpa_obj()
    obj["status"] = status
    (v,) = make(FakeCustom([obj])).list_vpas("jvm-vpa-recommender")
    rec = v.current_recommendations["app"]
    assert rec.container_name == "app"
    assert rec.target == {CPU: 0.25, MEM: 512 * 1024**2}
    assert rec.lower_bound == {CPU: 0.2, MEM: 400 * 1024**2}
    assert rec.upper_bound == {CPU: 1.0, MEM: 1024**3}
    assert rec.uncapped_target == {CPU: 0.25, MEM: 512 * 1024**2}


def test_partial_recommendation_has_empty_maps_for_missing_fields():
    obj = vpa_obj()
    obj["status"] = {
        "recommendation": {
            "containerRecommendations": [{"containerName": "app", "target": {"memory": "1Gi"}}]
        }
    }
    (v,) = make(FakeCustom([obj])).list_vpas("jvm-vpa-recommender")
    rec = v.current_recommendations["app"]
    assert rec.target == {MEM: 1024**3}
    assert dict(rec.lower_bound) == {} and dict(rec.upper_bound) == {}


def test_no_status_means_no_current_recommendations():
    (v,) = make(FakeCustom([vpa_obj()])).list_vpas("jvm-vpa-recommender")
    assert dict(v.current_recommendations) == {}


def test_malformed_vpa_is_skipped_not_fatal(caplog):
    bad = vpa_obj(
        "bad",
        resourcePolicy={
            "containerPolicies": [{"containerName": "*", "minAllowed": {"cpu": "lots"}}]
        },
    )
    no_target = vpa_obj("notarget")
    del no_target["spec"]["targetRef"]
    vpas = make(FakeCustom([bad, no_target, vpa_obj("good")])).list_vpas("jvm-vpa-recommender")
    assert [v.name for v in vpas] == ["good"]
    assert sum(r.levelno >= 40 for r in caplog.records) == 2


class RecordingMetrics:
    def __init__(self):
        self.errors = []

    def inc_error(self, error_type):
        self.errors.append(error_type)


def test_skipped_malformed_vpa_increments_config_error_metric():
    bad = vpa_obj("bad", resourcePolicy={"containerPolicies": [{"minAllowed": {"cpu": "lots"}}]})
    no_target = vpa_obj("notarget")
    del no_target["spec"]["targetRef"]
    m = RecordingMetrics()
    client = KubeClient(
        FakeCore(), FakeApps(), FakeCustom([bad, no_target, vpa_obj("ok")]), metrics=m
    )
    assert [v.name for v in client.list_vpas("jvm-vpa-recommender")] == ["ok"]
    assert m.errors == ["config", "config"]


def test_no_metrics_is_fine_for_malformed_vpa():
    bad = vpa_obj("bad")
    del bad["spec"]["targetRef"]
    assert make(FakeCustom([bad])).list_vpas("jvm-vpa-recommender") == []


def test_list_vpas_api_error_becomes_kube_error():
    err = ApiException(status=403, reason="Forbidden")
    with pytest.raises(KubeError, match="403"):
        make(FakeCustom(error=err)).list_vpas("jvm-vpa-recommender")


def test_list_vpas_transport_error_becomes_kube_error():
    with pytest.raises(KubeError, match="refused"):
        make(FakeCustom(error=ConnectionRefusedError("refused"))).list_vpas("jvm-vpa-recommender")


# ------------------------------------------------------------------- list_pods


def target(kind="Deployment", name="demo-app", ns="demo"):
    return VpaTarget(namespace=ns, name="v1", target_kind=kind, target_name=name)


def selector(match_labels=None, match_expressions=None):
    return k8s.V1LabelSelector(match_labels=match_labels, match_expressions=match_expressions)


def deployment(sel, containers=("app",)):
    tmpl = k8s.V1PodTemplateSpec(
        spec=k8s.V1PodSpec(containers=[k8s.V1Container(name=c) for c in containers])
    )
    return k8s.V1Deployment(spec=k8s.V1DeploymentSpec(selector=sel, template=tmpl))


def pod(name, created, requests=None, phase="Running", container="app"):
    res = k8s.V1ResourceRequirements(requests=requests) if requests is not None else None
    return k8s.V1Pod(
        metadata=k8s.V1ObjectMeta(name=name, creation_timestamp=created),
        spec=k8s.V1PodSpec(containers=[k8s.V1Container(name=container, resources=res)]),
        status=k8s.V1PodStatus(phase=phase),
    )


def test_list_pods_uses_workload_match_labels():
    apps = FakeApps(
        {
            ("Deployment", "demo", "demo-app"): deployment(
                selector({"app": "demo-app", "tier": "web"})
            )
        }
    )
    core = FakeCore([])
    make(apps=apps, core=core).list_pods(target())
    ns, kwargs = core.calls[0]
    assert ns == "demo"
    assert kwargs["label_selector"] == "app=demo-app,tier=web"


@pytest.mark.parametrize(
    ("kind", "reader_kind"),
    [
        ("Deployment", "Deployment"),
        ("StatefulSet", "StatefulSet"),
        ("DaemonSet", "DaemonSet"),
        ("ReplicaSet", "ReplicaSet"),
    ],
)
def test_list_pods_supports_workload_kinds(kind, reader_kind):
    apps = FakeApps({(reader_kind, "demo", "w"): deployment(selector({"a": "b"}))})
    core = FakeCore([])
    make(apps=apps, core=core).list_pods(target(kind=kind, name="w"))
    assert apps.calls == [(reader_kind, "demo", "w")]


def test_list_pods_unsupported_kind():
    with pytest.raises(KubeError, match="CronJob"):
        make().list_pods(target(kind="CronJob"))


def test_match_expressions_build_a_selector_string():
    exprs = [
        k8s.V1LabelSelectorRequirement(key="env", operator="In", values=["prod", "stage"]),
        k8s.V1LabelSelectorRequirement(key="tier", operator="NotIn", values=["db"]),
        k8s.V1LabelSelectorRequirement(key="canary", operator="DoesNotExist"),
        k8s.V1LabelSelectorRequirement(key="app", operator="Exists"),
    ]
    apps = FakeApps({("Deployment", "demo", "demo-app"): deployment(selector({"a": "b"}, exprs))})
    core = FakeCore([])
    make(apps=apps, core=core).list_pods(target())
    assert core.calls[0][1]["label_selector"] == (
        "a=b,env in (prod,stage),tier notin (db),!canary,app"
    )


def test_unknown_match_expression_operator_is_an_error():
    exprs = [k8s.V1LabelSelectorRequirement(key="env", operator="Weird", values=["x"])]
    apps = FakeApps({("Deployment", "demo", "demo-app"): deployment(selector(None, exprs))})
    with pytest.raises(KubeError, match="Weird"):
        make(apps=apps).list_pods(target())


def test_empty_selector_is_refused():
    apps = FakeApps({("Deployment", "demo", "demo-app"): deployment(selector())})
    core = FakeCore([])
    with pytest.raises(KubeError, match="selector"):
        make(apps=apps, core=core).list_pods(target())
    assert core.calls == []


def test_pods_are_converted():
    created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    pods = [
        pod("p1", created, {"cpu": "250m", "memory": "512Mi", "ephemeral-storage": "1Gi"}),
        pod("p2", created, None),
    ]
    apps = FakeApps({("Deployment", "demo", "demo-app"): deployment(selector({"a": "b"}))})
    result = make(apps=apps, core=FakeCore(pods)).list_pods(target())
    assert result[0] == PodInfo("p1", created.timestamp(), {"app": {CPU: 0.25, MEM: 512 * 1024**2}})
    assert result[1].requests == {"app": {}}


def test_finished_pods_are_excluded():
    created = datetime(2026, 1, 2, tzinfo=UTC)
    pods = [
        pod("ok", created, {}),
        pod("evicted", created, {}, phase="Failed"),
        pod("done", created, {}, phase="Succeeded"),
    ]
    apps = FakeApps({("Deployment", "demo", "demo-app"): deployment(selector({"a": "b"}))})
    result = make(apps=apps, core=FakeCore(pods)).list_pods(target())
    assert [p.name for p in result] == ["ok"]


def test_list_pods_api_errors_are_wrapped():
    err = ApiException(status=404, reason="Not Found")
    with pytest.raises(KubeError, match="demo/demo-app.*404"):
        make(apps=FakeApps(error=err)).list_pods(target())
    apps = FakeApps({("Deployment", "demo", "demo-app"): deployment(selector({"a": "b"}))})
    with pytest.raises(KubeError, match="500"):
        make(apps=apps, core=FakeCore(error=ApiException(status=500, reason="boom"))).list_pods(
            target()
        )


# ------------------------------------------------------- list_container_names


def test_list_container_names_from_pod_template():
    apps = FakeApps(
        {("Deployment", "demo", "demo-app"): deployment(selector({"a": "b"}), ("app", "sidecar"))}
    )
    assert make(apps=apps).list_container_names(target()) == ["app", "sidecar"]


def test_list_container_names_error():
    with pytest.raises(KubeError):
        make(apps=FakeApps(error=ApiException(status=404, reason="nf"))).list_container_names(
            target()
        )


# ------------------------------------------------------------ patch_recommendation


def rec(name="app"):
    return ContainerRecommendation(
        container_name=name,
        target={CPU: 0.25, MEM: 536870912.0},
        lower_bound={CPU: 0.2, MEM: 402653184.0},
        upper_bound={CPU: 1.0, MEM: 1073741824.0},
        uncapped_target={CPU: 0.25, MEM: 700000000.0},
    )


def expected_body():
    return {
        "status": {
            "recommendation": {
                "containerRecommendations": [
                    {
                        "containerName": "app",
                        "target": {"cpu": "250m", "memory": "536870912"},
                        "lowerBound": {"cpu": "200m", "memory": "402653184"},
                        "upperBound": {"cpu": "1", "memory": "1073741824"},
                        "uncappedTarget": {"cpu": "250m", "memory": "700000000"},
                    }
                ]
            }
        }
    }


def test_patch_uses_status_subresource_by_default():
    custom = FakeCustom()
    make(custom).patch_recommendation(target(), [rec()])
    ((kind, kwargs),) = custom.patches
    assert kind == "status"
    assert kwargs["group"] == "autoscaling.k8s.io" and kwargs["version"] == "v1"
    assert kwargs["namespace"] == "demo" and kwargs["name"] == "v1"
    assert kwargs["plural"] == "verticalpodautoscalers"
    assert kwargs["body"] == expected_body()


def test_patch_uses_main_object_when_status_subresource_disabled():
    custom = FakeCustom()
    make(custom, status=False).patch_recommendation(target(), [rec()])
    ((kind, kwargs),) = custom.patches
    assert kind == "object"
    assert kwargs["body"] == expected_body()


def test_patch_omits_resources_that_are_not_set():
    only_mem = ContainerRecommendation("app", {MEM: 1024.0}, {}, {}, {MEM: 1024.0})
    custom = FakeCustom()
    make(custom).patch_recommendation(target(), [only_mem])
    entry = custom.patches[0][1]["body"]["status"]["recommendation"]["containerRecommendations"][0]
    assert entry["target"] == {"memory": "1024"}
    assert "lowerBound" not in entry and "upperBound" not in entry


def test_patch_with_several_containers_in_one_call():
    custom = FakeCustom()
    make(custom).patch_recommendation(target(), [rec("a"), rec("b")])
    recs = custom.patches[0][1]["body"]["status"]["recommendation"]["containerRecommendations"]
    assert [r["containerName"] for r in recs] == ["a", "b"]


def test_patch_with_no_recommendations_is_a_noop():
    custom = FakeCustom()
    make(custom).patch_recommendation(target(), [])
    assert custom.patches == []


def test_patch_api_error_is_wrapped_with_name_and_status():
    err = ApiException(status=422, reason="Unprocessable")
    with pytest.raises(KubeError, match=r"demo/v1.*422"):
        make(FakeCustom(error=err)).patch_recommendation(target(), [rec()])


def test_patch_transport_error_is_wrapped():
    with pytest.raises(KubeError, match=r"demo/v1.*reset"):
        make(FakeCustom(error=ConnectionResetError("reset"))).patch_recommendation(
            target(), [rec()]
        )


# ------------------------------------------------------------ build_kube_client


@pytest.fixture
def fake_config(monkeypatch):
    calls = []
    monkeypatch.setattr(kc.k8s_config, "load_incluster_config", lambda: calls.append("incluster"))
    monkeypatch.setattr(kc.k8s_config, "load_kube_config", lambda: calls.append("kubeconfig"))
    return calls


def test_build_uses_incluster_config_when_env_is_set(monkeypatch, fake_config):
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    c = build_kube_client()
    assert fake_config == ["incluster"]
    assert isinstance(c, KubeClient)


def test_build_uses_kubeconfig_otherwise_and_passes_flag(monkeypatch, fake_config):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    c = build_kube_client(patch_status_subresource=False)
    assert fake_config == ["kubeconfig"]
    assert c._patch_status is False


def test_build_passes_metrics(monkeypatch, fake_config):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    m = RecordingMetrics()
    assert build_kube_client(metrics=m)._metrics is m


def test_build_wraps_config_errors(monkeypatch):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)

    def boom():
        raise kc.k8s_config.ConfigException("no config")

    monkeypatch.setattr(kc.k8s_config, "load_kube_config", boom)
    with pytest.raises(KubeError, match="no config"):
        build_kube_client()
