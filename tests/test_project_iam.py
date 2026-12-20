from cloud_architect.assessment.access_checks import project_binding_status
from cloud_architect.assessment.preflight import project_permissions


def test_project_role_status_distinguishes_direct_conditional_and_absent():
    member = "serviceAccount:app@example.iam.gserviceaccount.com"
    role = "roles/run.invoker"
    binding = {"role": role, "members": [member]}
    assert project_binding_status({"bindings": [binding]}, role, member)["status"] == "Direct binding found"
    conditional = {**binding, "condition": {"expression": "request.time < timestamp('2027-01-01T00:00:00Z')"}}
    assert project_binding_status({"bindings": [conditional]}, role, member)["status"] == "Conditional binding found"
    result = project_binding_status({"bindings": [binding]}, "roles/run.viewer", member)
    assert result["status"] == "No direct binding found"
    assert "Inherited" in result["detail"]


def test_preflight_distinguishes_project_grants_from_failed_reads():
    def post(url, *, json):
        assert url.endswith("/projects/demo:testIamPermissions")
        assert "run.services.get" in json["permissions"]
        return {"permissions": ["run.services.get"]}

    checks = {row["Permission"]: row for row in project_permissions("demo", post)}
    assert checks["run.services.get"]["Status"] == "Granted on project"
    assert checks["logging.logEntries.list"]["Status"] == "Not returned for project"

    def denied(*args, **kwargs):
        raise RuntimeError("Permission test returned HTTP 403.")

    assert all(row["Status"] == "Couldn’t verify" for row in project_permissions("demo", denied))
