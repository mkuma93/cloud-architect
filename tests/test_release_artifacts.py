from contextlib import contextmanager
from hashlib import sha256

import pytest

from cloud_architect.assessment import release_artifacts

SOURCE = b"reviewed source"
BUILD_ACCOUNT = "builder@demo-project.iam.gserviceaccount.com"
BUILD_ID = "12f1052c-a9f7-4542-891f-01a7812de982"
DIGEST = "sha256:" + "c" * 64


def artifact_plan():
    return release_artifacts.ArtifactPlan(
        project="demo-project", region="asia-south1", bucket="demo-artifacts",
        repository="staging-repo", image="greeting", source_hash=sha256(SOURCE).hexdigest(),
    )


def test_artifact_submission_rejects_changed_source_before_cloud_access():
    plan = artifact_plan()
    with pytest.raises(ValueError, match="exact artifact plan"):
        release_artifacts.submit_artifact_build(
            plan, b"changed source", plan.review_id, "deployer", "123", BUILD_ACCOUNT,
        )


def test_artifacts_create_missing_bucket_and_submit_build(monkeypatch):
    from base64 import b64encode
    from hashlib import md5

    plan = artifact_plan()
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/projects/demo-project"):
            return {"name": "projects/123"}
        if url.endswith("/b/demo-artifacts") and method == "GET":
            raise release_artifacts.DeploymentRequestError(404)
        if url.endswith("/b") and method == "POST":
            return {"projectNumber": "123", "location": "ASIA-SOUTH1"}
        if url.endswith("/repositories/staging-repo"):
            return {"format": "DOCKER"}
        if "/tags/" in url:
            raise release_artifacts.DeploymentRequestError(404)
        if "/o/" in url:
            return {"generation": "7", "md5Hash": b64encode(md5(SOURCE, usedforsecurity=False).digest()).decode()}
        if url.endswith("/builds"):
            return {"metadata": {"build": {"id": BUILD_ID}}}
        if url.endswith(BUILD_ID):
            return {"status": "SUCCESS", "results": {"images": [{"name": plan.tag, "digest": DIGEST}]}}
        return {}

    @contextmanager
    def deployment_request(*_args):
        yield request

    monkeypatch.setattr(release_artifacts, "deployment_request", deployment_request)
    assert release_artifacts.submit_artifact_build(
        plan, SOURCE, plan.review_id, "deployer", "123", BUILD_ACCOUNT,
    ) == (BUILD_ID, None)
    build = next(kwargs["json"] for method, url, kwargs in calls if method == "POST" and url.endswith("/builds"))
    assert build["source"]["storageSource"]["generation"] == "7"
    assert build["images"] == [plan.tag]
    assert release_artifacts.check_artifact_build(
        plan, BUILD_ID, "deployer", "123",
    ) == ("SUCCESS", f"{plan.image_path}@{DIGEST}")
