import tomllib
from pathlib import Path

from cloud_architect.assessment.deployment_config import DeploymentProfile
from cloud_architect.assessment.record_store import GCSRecordStore
from cloud_architect.assessment.rollout_events import (
    receive_event,
    record_rollout_event,
)


def test_notifications_record_canary_and_verification_once():
    path = Path(__file__).resolve().parents[1] / "deployment-profiles.example.toml"
    profile = DeploymentProfile.model_validate(tomllib.loads(path.read_text())["profiles"][0])
    prefix = f"projects/{profile.project_number}/locations/{profile.region}/deliveryPipelines/{profile.pipeline}"
    revision = f"projects/{profile.project}/locations/{profile.region}/services/{profile.cloud_run_service}/revisions/demo-v2"
    objects = {}
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url))
        if "storage.googleapis.com" in url:
            import json
            from urllib.parse import unquote

            if method == "GET":
                return objects.get(unquote(url.split("/o/")[1]))
            objects[kwargs["params"]["name"]] = json.loads(kwargs["data"])
            return {}
        if url.endswith("/rollouts/r2"):
            return {"targetId": profile.pipeline, "state": "SUCCEEDED", "phases": [{
                "id": "canary-10", "state": "SUCCEEDED", "deploymentJobs": {"verifyJob": {"state": "SUCCEEDED"}},
            }]}
        if url.endswith("/releases/v2"):
            return {"targetRenders": {profile.pipeline: {"metadata": {"cloudRun": {"revision": revision}}}}}
        return {"name": revision, "conditions": [{"type": "Ready", "state": "CONDITION_SUCCEEDED"}]}

    store = GCSRecordStore("test-records", profile.project_number, profile.application, "v1", request)
    event = {"message": {"messageId": "event-1", "attributes": {
        "ResourceType": "JobRun", "Resource": f"{prefix}/releases/v2/rollouts/r2/jobRuns/verify-1", "Action": "Succeed",
    }}}
    result = record_rollout_event(profile, event, store, request)
    assert result["revision_ready"] is True and result["phases"][0]["verify"] == "SUCCEEDED"
    assert record_rollout_event(profile, event, store, request) == result
    assert sum(method == "POST" for method, _ in calls) == 1
    event["message"]["attributes"]["Resource"] = event["message"]["attributes"]["Resource"].replace(
        f"/{profile.pipeline}/", "/foreign-pipeline/",
    )
    assert record_rollout_event(profile, event, store, request) == {"outcome": "ignored"}


def test_event_delivery_checks_the_configured_oidc_identity(monkeypatch):
    import pytest
    from fastapi import HTTPException

    monkeypatch.setenv("CLOUDARCHITECT_EVENT_AUDIENCE", "https://monitor.example")
    monkeypatch.setenv("CLOUDARCHITECT_EVENT_PUSH_ACCOUNT", "push@demo.iam.gserviceaccount.com")
    monkeypatch.setattr(
        "cloud_architect.assessment.rollout_events.id_token.verify_oauth2_token",
        lambda *_args: {"email": "unrecognized@demo.iam.gserviceaccount.com", "email_verified": True},
    )
    with pytest.raises(HTTPException) as denied:
        receive_event({}, "Bearer test-token")
    assert denied.value.status_code == 403
