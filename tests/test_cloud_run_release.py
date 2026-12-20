import io
import json
import tarfile
from contextlib import contextmanager

import pytest

from cloud_architect.assessment import cloud_run_release as release
from cloud_architect.assessment.deployment_agent import DeploymentRequestError

PIPELINE = "projects/demo-project/locations/us-central1/deliveryPipelines/staging"
LOCATION = "projects/demo-project/locations/us-central1"
IMAGE = "us-central1-docker.pkg.dev/demo-project/apps/api@sha256:" + "a" * 64


def test_release_image_tag_resolves_to_immutable_digest(monkeypatch):
    @contextmanager
    def reader(_scope):
        def get(url):
            assert url.endswith("/repositories/apps/packages/api/tags/staging")
            return {"version": f"{LOCATION}/repositories/apps/packages/api/versions/sha256:" + "a" * 64}

        yield get

    monkeypatch.setattr(release, "cloud_reader", reader)
    image_path = IMAGE.split("@", 1)[0]
    assert release.resolve_release_image(f"{image_path}:staging", "demo-project") == IMAGE
    assert release.resolve_release_image(IMAGE, "demo-project") == IMAGE
    with pytest.raises(ValueError, match="existing Artifact Registry tag"):
        release.resolve_release_image(image_path, "demo-project")


def prepare(monkeypatch):
    source = {
        "metadata": {"name": "api", "resourceVersion": "123"},
        "spec": {"template": {"spec": {
            "containers": [{"image": "old-image", "resources": {"limits": {"memory": "4Gi"}}}],
            "serviceAccountName": "runtime@demo-project.iam.gserviceaccount.com",
        }}},
    }

    def get_config(url):
        if url.endswith("/deliveryPipelines/staging"):
            return {"serialPipeline": {"stages": [{"targetId": "staging"}]}}
        if url.endswith("/targets/staging"):
            return {"run": {"location": LOCATION}}
        if url.endswith("/services/api"):
            return source
        pytest.fail(f"Unexpected request: {url}")

    @contextmanager
    def read(scope):
        yield get_config

    monkeypatch.setattr(release, "cloud_reader", read)
    inputs = release.ReleaseInputs(
        pipeline=PIPELINE, target="staging", service="api",
        release_id="first-release", image=IMAGE, bucket="approved-bucket",
    )
    return release.prepare_cloud_run_release(inputs), get_config


def test_release_bundle_preserves_cloud_run_runtime_and_creates_no_rollout(monkeypatch):
    plan, get_config = prepare(monkeypatch)
    archive = release.release_bundle(plan)
    assert archive == release.release_bundle(plan)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        assert set(tar.getnames()) == {"skaffold.yaml", "service.yaml"}
        manifest = json.load(tar.extractfile("service.yaml"))
    assert manifest["spec"]["template"]["spec"]["containers"][0]["image"] == IMAGE
    assert manifest["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["memory"] == "4Gi"
    assert manifest["spec"]["template"]["metadata"]["name"] in plan.expected_revision
    writes = []

    @contextmanager
    def credentials(executor, project):
        def call(method, url, **kwargs):
            if method == "POST":
                writes.append((url, kwargs))
                return {"name": "operations/release"}
            if "cloudresourcemanager" in url:
                return {"name": "projects/123"}
            if url.endswith("/releases/first-release"):
                raise DeploymentRequestError(404)
            if url.endswith("/b/approved-bucket"):
                return {"projectNumber": "123"}
            if "/services/api" in url:
                pytest.fail("Cloud Run service revalidation should use the assessment identity")
            return get_config(url)

        yield call

    monkeypatch.setattr(release, "deployment_request", credentials)
    with pytest.raises(ValueError, match="Approval must match"):
        release.submit_cloud_run_release(plan, "wrong", "executor", "123")
    assert not writes
    result = release.submit_cloud_run_release(plan, plan.id, "executor", "123")
    assert result["state"] == "Rendering requested"
    assert writes[0][1]["params"]["ifGenerationMatch"] == 0
    assert writes[1][1]["json"]["skaffoldConfigUri"] == plan.bundle_uri
    assert writes[1][0].endswith("/releases") and len(writes) == 2


def test_create_new_service_requires_absence_and_keeps_private_ingress():
    inputs = release.ReleaseInputs(
        pipeline=PIPELINE, target="staging", service="new-api", release_id="first-release", image=IMAGE,
        bucket="approved-bucket", create_service=True,
        runtime_account="runtime@demo-project.iam.gserviceaccount.com",
    )

    def missing(_url):
        raise release.CloudReadError(404)

    template = release._service_template(inputs, LOCATION, missing)
    manifest = release._release_manifest(template, inputs, "new-api-reviewed")
    assert manifest["metadata"]["annotations"]["run.googleapis.com/ingress"] == "internal"
    assert manifest["spec"]["template"]["spec"]["serviceAccountName"] == inputs.runtime_account
    with pytest.raises(ValueError, match="already exists"):
        release._service_template(inputs, LOCATION, lambda _: {"kind": "Service"})
