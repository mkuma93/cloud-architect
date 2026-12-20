import json
from urllib.parse import unquote

import pytest

from cloud_architect.assessment.deployment_agent import SubmittedRollout
from cloud_architect.assessment.record_store import CloudRequestError, GCSRecordStore


def test_rollout_lookup_is_scoped_to_tenant_application_and_version():
    objects = {}

    def request(method, url, **kwargs):
        if "cloudresourcemanager" in url:
            return {"name": "projects/100"}
        if method == "POST":
            key = kwargs["params"]["name"]
            assert kwargs["params"]["ifGenerationMatch"] == "0"
            if key in objects:
                raise CloudRequestError("Already exists", 412)
            objects[key] = json.loads(kwargs["data"])
            return {}
        key = unquote(url.rsplit("/", 1)[-1])
        if key not in objects:
            raise CloudRequestError("Missing", 404)
        return objects[key]

    store = GCSRecordStore("tenant-bucket", "100", "payments", "v42", request)
    rollout = SubmittedRollout(
        name="projects/demo/locations/us-central1/deliveryPipelines/api/releases/v42/rollouts/staging",
        operation="operations/submission", target_id="staging",
        expected_revision="projects/demo/locations/us-central1/services/api/revisions/api-v42",
        dependency_resources=[], submitted_at="2026-12-17T10:00:00Z",
    )
    uri = store.save_rollout(rollout)
    assert "/payments/v42/2026-12-17/rollouts/" in uri
    assert store.save_rollout(rollout) == uri
    canonical = rollout.name.replace("projects/demo/", "projects/100/")
    assert store.load_rollout(canonical).name == canonical
    other_version = GCSRecordStore("tenant-bucket", "100", "payments", "v43", request)
    assert other_version.load_rollout(canonical) is None
    with pytest.raises(ValueError, match="different tenant"):
        store.load_rollout(canonical.replace("projects/100/", "projects/200/"))
