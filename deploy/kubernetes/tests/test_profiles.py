from copy import deepcopy
from pathlib import Path

import pytest
from deploy.kubernetes.validate import InvalidProfile, phase_resources, render, validate
from yaml import safe_load_all

KUBERNETES = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module", params=("eks", "aks", "gke"))
def rendered(request):
    provider = request.param
    manifest = render(KUBERNETES / "v1" / "overlays" / provider)
    return provider, list(safe_load_all(manifest))


@pytest.fixture
def profile(rendered):
    provider, documents = rendered
    return provider, deepcopy(documents)


def resource(documents, kind, name):
    return next(doc for doc in documents if (doc["kind"], doc["metadata"]["name"]) == (kind, name))


def test_profile_renders_and_separates_release_phases(profile):
    provider, documents = profile
    validate(documents, provider, allow_examples=True)
    assert {doc["kind"] for doc in phase_resources(documents, "migrate")} == {"Job"}
    assert {doc["kind"] for doc in phase_resources(documents, "runtime")} == {
        "Deployment",
        "HorizontalPodAutoscaler",
        "PodDisruptionBudget",
    }
    assert any(doc["kind"] == "SecretStore" for doc in phase_resources(documents, "foundation"))


def test_example_placeholders_fail_release_validation(profile):
    provider, documents = profile
    with pytest.raises(InvalidProfile, match="placeholder"):
        validate(documents, provider)


def test_missing_runtime_secret_must_block_container_start(profile):
    provider, documents = profile
    api = resource(documents, "Deployment", "lumen-api")
    container = api["spec"]["template"]["spec"]["containers"][0]
    required_key = next(env for env in container["env"] if env["name"] == "S3_ACCESS_KEY")
    required_key["valueFrom"]["secretKeyRef"]["optional"] = True
    with pytest.raises(InvalidProfile, match="required Secret"):
        validate(documents, provider, allow_examples=True)


def test_incompatible_storage_never_uses_development_endpoint(profile):
    provider, documents = profile
    config = next(
        doc
        for doc in documents
        if doc["kind"] == "ConfigMap" and doc["metadata"]["name"].startswith("lumen-settings-")
    )
    config["data"]["S3_ENDPOINT_URL"] = "http://minio:9000"
    with pytest.raises(InvalidProfile, match="S3_ENDPOINT_URL"):
        validate(documents, provider, allow_examples=True)


def test_public_edge_is_rejected(profile):
    provider, documents = profile
    service = resource(documents, "Service", "lumen-frontend")
    service["spec"]["loadBalancerSourceRanges"] = ["0.0.0.0/0"]
    with pytest.raises(InvalidProfile, match="edge CIDR"):
        validate(documents, provider, allow_examples=True)


def test_second_scheduler_is_rejected(profile):
    provider, documents = profile
    scheduler = resource(documents, "Deployment", "lumen-scheduler")
    scheduler["spec"]["replicas"] = 2
    with pytest.raises(InvalidProfile, match="singleton"):
        validate(documents, provider, allow_examples=True)


def test_secret_material_cannot_be_embedded_in_profile(profile):
    provider, documents = profile
    documents.append(
        {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "lumen-runtime"}, "data": {}}
    )
    with pytest.raises(InvalidProfile, match="inline Secret"):
        validate(documents, provider, allow_examples=True)


def test_scheduler_egress_uses_only_postgres_and_redis(profile):
    provider, documents = profile
    backend = resource(documents, "NetworkPolicy", "lumen-backend-data")["spec"]
    assert "lumen-scheduler" not in backend["podSelector"]["matchExpressions"][0]["values"]
    scheduler = resource(documents, "NetworkPolicy", "lumen-scheduler-data")["spec"]
    assert scheduler["podSelector"] == {
        "matchLabels": {"app.kubernetes.io/name": "lumen-scheduler"}
    }
    assert scheduler["egress"] == backend["egress"][:2]

    scheduler["egress"].append(backend["egress"][-1])
    with pytest.raises(InvalidProfile, match="scheduler egress"):
        validate(documents, provider, allow_examples=True)
