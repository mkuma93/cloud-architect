import json

import pytest

from cloud_architect.assessment import provisioning_agent as agent
from cloud_architect.assessment.deployment_agent import DeploymentRequestError


def plan_for(platform):
    return agent.ProvisioningPlan(
        platform=platform, project="my-project", region="us-central1", resource_id="staging",
        executor="executor@my-project.iam.gserviceaccount.com", project_number="123",
    )


@pytest.mark.parametrize(("platform", "collections"), [
    ("cloud_deploy", ["targets", "deliveryPipelines"]),
    ("vertex_ai", ["endpoints"]),
    ("app_engine", ["apps"]),
])
def test_platform_creates_only_reviewed_resources(platform, collections):
    plan = plan_for(platform)
    sent = []

    def request(method, url, **arguments):
        if "cloudresourcemanager" in url:
            return {"name": "projects/123"}
        if method == "GET":
            raise DeploymentRequestError(404)
        sent.append((url.rsplit("/", 1)[-1], arguments["json"]))
        return {"name": "operations/create", "done": True}

    receipts = agent.apply_provisioning(plan, request)
    assert [name for name, _ in sent] == collections
    assert [body for _, body in sent] == [operation["body"] for operation in plan.operations()]
    assert all(item["status"] == "Created" for item in receipts)


def test_conflicting_existing_pipeline_prevents_target_creation():
    plan = plan_for("cloud_deploy")

    def request(method, url, **arguments):
        assert method == "GET"
        if "cloudresourcemanager" in url:
            return {"name": "projects/123"}
        if "/targets/" in url:
            raise DeploymentRequestError(404)
        return {"serialPipeline": {"stages": [{"targetId": "other"}]}}

    with pytest.raises(ValueError, match="Existing resource differs"):
        agent.apply_provisioning(plan, request)


def test_approval_and_sandbox_output_are_checked_before_credentials(monkeypatch):
    plan = plan_for("vertex_ai")
    seen = []
    monkeypatch.setattr(agent, "run_infrastructure_sandbox", lambda source: seen.append(source) or [])
    with pytest.raises(ValueError, match="Approval"):
        agent.provision_reviewed_plan(plan, "wrong")
    assert not seen
    with pytest.raises(RuntimeError, match="differs from the reviewed plan"):
        agent.provision_reviewed_plan(plan, plan.id)
    assert seen == [agent.infrastructure_program(plan)]


def test_sandbox_runs_program_without_network_or_host_mounts(monkeypatch):
    plan = plan_for("app_engine")
    monkeypatch.setattr(agent.shutil, "which", lambda _: "/usr/bin/docker")

    def run(command, **kwargs):
        assert "--network=none" in command
        assert "--read-only" in command
        assert "--pull=never" in command
        assert all(flag not in command for flag in ("-v", "--mount", "--env-file"))
        assert kwargs["input"] == agent.infrastructure_program(plan)
        return agent.subprocess.CompletedProcess(command, 0, json.dumps(plan.operations()))

    monkeypatch.setattr(agent.subprocess, "run", run)
    assert agent.run_infrastructure_sandbox(agent.infrastructure_program(plan)) == plan.operations()


def pipeline_inputs():
    return agent.PipelineRun(
        compiled_spec=json.dumps({
            "schemaVersion": "2.1.0", "pipelineInfo": {"name": "daily-training"},
            "root": {"inputDefinitions": {"parameters": {"date": {"parameterType": "STRING"}}}},
        }),
        parameter_json='{"date":"2026-12-20"}', output_root="gs://example-bucket/ml/runs",
        service_account="worker@my-project.iam.gserviceaccount.com",
    )


def test_compiled_kubeflow_yaml_is_canonicalized_without_aliases():
    source = b"schemaVersion: 2.1.0\npipelineInfo:\n  name: daily-training\nroot: {}\n"
    assert json.loads(agent.read_compiled_pipeline(source)) == {
        "schemaVersion": "2.1.0", "pipelineInfo": {"name": "daily-training"}, "root": {},
    }
    with pytest.raises(ValueError, match="without YAML anchors"):
        agent.read_compiled_pipeline(b"root: &shared {}\nother: *shared\n")


def test_approved_pipeline_job_submits_inline_spec_and_reports_job_state():
    pipeline = pipeline_inputs()
    plan = agent.ProvisioningPlan(
        **plan_for("vertex_ai").model_dump(exclude={"platform", "pipeline_run"}),
        platform="vertex_pipeline", pipeline_run=pipeline,
    )
    job_name = "projects/123/locations/us-central1/pipelineJobs/staging"

    def request(method, url, **kwargs):
        if "cloudresourcemanager" in url:
            return {"name": "projects/123"}
        if method == "GET":
            raise DeploymentRequestError(404)
        assert url.endswith("/pipelineJobs")
        assert kwargs["params"] == {"pipelineJobId": "staging"}
        assert kwargs["json"]["runtimeConfig"]["parameterValues"] == {"date": "2026-12-20"}
        assert kwargs["json"]["serviceAccount"] == pipeline.service_account
        return {"name": job_name, "state": "PIPELINE_STATE_PENDING"}

    assert agent.apply_provisioning(plan, request) == [{"resource": job_name, "status": "PIPELINE_STATE_PENDING"}]


def test_pipeline_rejects_unapproved_output_root_before_sandbox(monkeypatch):
    plan = agent.ProvisioningPlan(
        **plan_for("vertex_ai").model_dump(exclude={"platform", "pipeline_run"}),
        platform="vertex_pipeline", pipeline_run=pipeline_inputs(),
    )
    monkeypatch.setenv("ASSESSMENT_PIPELINE_RUN_SERVICE_ACCOUNT", plan.pipeline_run.service_account)
    monkeypatch.setenv("ASSESSMENT_PIPELINE_OUTPUT_ROOT", "gs://another-bucket")
    with pytest.raises(ValueError, match="server-configured pipeline root"):
        agent.provision_reviewed_plan(plan, plan.id)
