from contextlib import contextmanager

import pytest

from cloud_architect.assessment import deployment_discovery


def test_release_lookup_offers_only_rendered_cloud_run_targets(monkeypatch):
    pipeline = "projects/demo/locations/us-central1/deliveryPipelines/app"
    ready = f"{pipeline}/releases/v1"
    release = {
        "name": ready,
        "renderState": "SUCCEEDED",
        "targetSnapshots": [
            {"targetId": "staging", "run": {"location": "projects/demo/locations/us-central1"}},
            {"targetId": "other", "gke": {}},
            {"targetId": "prod", "run": {}},
        ],
        "targetRenders": {
            "staging": {"renderingState": "SUCCEEDED"},
            "other": {"renderingState": "SUCCEEDED"},
            "prod": {"renderingState": "FAILED"},
        },
    }

    @contextmanager
    def reader(scope):
        assert scope.endswith("cloud-platform.read-only")

        def get(url):
            assert f"/{pipeline}/releases?" in url
            return {"releases": [release, {**release, "name": f"{pipeline}/releases/v2", "abandoned": True}]}

        yield get

    monkeypatch.setattr(deployment_discovery, "cloud_reader", reader)
    assert deployment_discovery.discover_ready_releases(pipeline) == {ready: ["staging"]}


@pytest.mark.parametrize(("state", "message"), [
    ("DISABLED", "Cloud Deploy API is disabled"),
    ("ENABLED", "clouddeploy.deliveryPipelines.list"),
])
def test_pipeline_lookup_explains_403(monkeypatch, state, message):
    @contextmanager
    def reader(scope):
        def get(url):
            if "clouddeploy.googleapis.com/v1/" in url:
                raise RuntimeError("Cloud read failed (HTTP 403).")
            assert url.endswith("/projects/123/services/clouddeploy.googleapis.com")
            return {"state": state}

        yield get

    monkeypatch.setattr(deployment_discovery, "cloud_reader", reader)
    with pytest.raises(RuntimeError, match=message):
        deployment_discovery.discover_delivery_pipelines("123", "us-central1")
