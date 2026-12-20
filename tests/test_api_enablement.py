import pytest

from cloud_architect.assessment.api_enablement import (
    apply_api_enablement,
    build_api_enablement_plan,
)


def test_only_verified_disabled_apis_are_submitted_after_exact_approval():
    verification = {
        "project": "demo-project",
        "apis": {
            "run.googleapis.com": {"status": "Missing", "state": "DISABLED", "project_number": "100"},
            "storage.googleapis.com": {"status": "Couldn’t verify"},
            "pubsub.googleapis.com": {"status": "Missing", "state": "DISABLED", "project_number": "200"},
        },
    }
    executor = "executor@demo-project.iam.gserviceaccount.com"
    plan = build_api_enablement_plan(verification, executor, "100")
    assert plan.services == ("run.googleapis.com",)
    assert build_api_enablement_plan(verification, executor, "300") is None
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url))
        if method == "POST":
            assert url.endswith("/projects/100/services:batchEnable")
            assert kwargs["json"] == {"serviceIds": ["run.googleapis.com"]}
            return {"name": "operations/enable-run"}
        return {"state": "ENABLED" if len(calls) > 1 else "DISABLED"}

    with pytest.raises(ValueError, match="exact API enablement plan"):
        apply_api_enablement(plan, "unapproved", request)
    assert calls == []
    result = apply_api_enablement(plan, plan.id, request)
    assert result["services"] == {"run.googleapis.com": "Enabled (verified)"}
    assert [method for method, _ in calls] == ["GET", "POST", "GET"]
