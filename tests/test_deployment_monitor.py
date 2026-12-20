from datetime import UTC, datetime

import pytest

from cloud_architect.assessment.deployment_agent import (
    ApprovedDeployment,
    submit_rollout,
)
from cloud_architect.assessment.rollout_monitor import handle_rollout_event


def test_approved_submission_and_rollout_monitoring():
    plan = ApprovedDeployment(
        release="projects/demo/locations/us-central1/deliveryPipelines/api/releases/v42",
        rollout_id="staging-v42", target_id="staging",
        expected_revision="projects/demo/locations/us-central1/services/api/revisions/api-v42",
        request_id="aae1660f-ea60-422a-9eae-4b9a4f741184",
    )
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if method == "POST":
            return {"name": "operations/create-v42"}
        if "clouddeploy.googleapis.com" in url:
            return {"state": "SUCCEEDED", "targetId": "staging"}
        return {
            "name": plan.expected_revision, "createTime": datetime.now(UTC).isoformat(),
            "conditions": [{"type": "Ready", "state": "CONDITION_SUCCEEDED"}],
        }

    with pytest.raises(ValueError, match="Operator approval"):
        submit_rollout(plan, approved=False, request=request)
    assert not calls
    rollout = submit_rollout(plan, approved=True, request=request)
    assert calls[0][2]["params"]["requestId"] == str(plan.request_id)
    event = {"message": {"messageId": "42", "attributes": {
        "ResourceType": "Rollout", "Resource": rollout.name, "Action": "Succeed",
    }}}
    result = handle_rollout_event(
        rollout, event, request=request, investigate=lambda _: pytest.fail("Unexpected diagnosis"),
    )
    assert result["outcome"] == "pass"
    assert result["message_id"] == "42"
    assert [call[0] for call in calls] == ["POST", "GET", "GET"]
    assert result["deployment"]["observed_target_resource"] == plan.expected_revision

    def investigate(record):
        assert record.target_resource == plan.expected_revision
        assert record.observed_target_resource is None
        return {"summary": "Inspect rollout failure."}

    failed = handle_rollout_event(
        rollout, event, request=lambda *args: {"state": "FAILED", "targetId": "staging"},
        investigate=investigate,
    )
    assert failed["outcome"] == "fail"
    assert "diagnosis" in failed

    ignored = handle_rollout_event(
        rollout, {"message": {"attributes": {"ResourceType": "Release"}}},
        request=lambda *args: pytest.fail("Unrelated event should not trigger a read"),
        investigate=investigate,
    )
    assert ignored["outcome"] == "ignored"
