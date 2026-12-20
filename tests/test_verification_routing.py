from cloud_architect.assessment import access_checks, dependency_checks
from cloud_architect.assessment.orchestrator import verify_assessment_requirements


def test_verification_delegates_and_preserves_partial_evidence(monkeypatch):
    monkeypatch.setattr(access_checks, "verify_cloud_run_targets", lambda project, targets: [
        {"service": targets[0]["service"], "secret_references": [f"projects/{project}/secrets/runtime-key"]},
    ])

    def denied(*args):
        raise RuntimeError("Service Usage returned HTTP 403.")

    monkeypatch.setattr(access_checks, "verify_workload_apis", denied)

    def dependencies(project, names):
        assert project == "demo-project"
        assert names == {"bucket": ["demo-artifacts"], "secret": ["runtime-key"], "topic": []}
        return [{"name": "runtime-key", "status": "Resource found"}]

    monkeypatch.setattr(dependency_checks, "verify_dependency_metadata", dependencies)
    verification = verify_assessment_requirements({
        "cloud_run_targets": [{"service": "api"}],
        "access_requirements": [{
            "kind": "api", "resource": "Cloud Run", "identity": "Deployment operator",
            "access_needed": "Use Cloud Run", "rationale": "Host the API",
            "evidence": [], "api_service": "run.googleapis.com",
        }],
    }, "demo-project", {"bucket": ["demo-artifacts"]})
    assert verification["dependencies"][0]["status"] == "Resource found"
    assert verification["cloud_run"][0]["service"] == "api"
    assert verification["gaps"] == ["Project APIs: Service Usage returned HTTP 403."]
