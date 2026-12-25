import json
import tomllib
from contextlib import contextmanager
from pathlib import Path

import pytest

from cloud_architect.assessment import terraform_provisioning as terraform
from cloud_architect.assessment.deployment_agent import DeploymentRequestError
from cloud_architect.assessment.deployment_config import DeploymentProfile
from cloud_architect.assessment.provisioning_agent import ProvisioningPlan


@pytest.fixture
def scoped_infrastructure():
    example = Path(__file__).resolve().parents[1] / "deployment-profiles.example.toml"
    profile = DeploymentProfile.model_validate({
        **tomllib.loads(example.read_text())["profiles"][0],
        "terraform_state_bucket": "demo-terraform-state",
    })
    plan = ProvisioningPlan(
        platform="cloud_deploy", project=profile.project, project_number=profile.project_number,
        region=profile.region, resource_id=profile.pipeline, executor=profile.deployer,
        cloud_deploy_runner=profile.runner, cloud_deploy_artifact_bucket=profile.artifact_bucket,
    )
    return plan, profile


def test_configuration_targets_one_project_and_application(scoped_infrastructure):
    plan, profile = scoped_infrastructure
    result = json.loads(terraform.terraform_configuration(plan, profile))
    backend = result["terraform"]["backend"]["gcs"]
    assert backend["bucket"] == "demo-terraform-state"
    assert backend["prefix"] == f"cloudarchitect/{profile.project_number}/{profile.application}/{profile.region}/{profile.pipeline}"
    assert backend["impersonate_service_account"] == profile.deployer
    target = result["resource"]["google_clouddeploy_target"]["application"]
    assert target["require_approval"]
    assert target["execution_configs"][0]["service_account"] == profile.runner
    with pytest.raises(ValueError, match="must match the selected deployment profile"):
        terraform.terraform_configuration(plan.model_copy(update={"project_number": "999"}), profile)


@pytest.mark.parametrize("actions,address", [
    (["delete"], terraform.TARGET),
    (["delete", "create"], terraform.PIPELINE),
    (["create"], "google_project_iam_binding.unreviewed"),
])
def test_unapproved_actions_cannot_be_applied(actions, address):
    with pytest.raises(ValueError, match="outside the approved infrastructure"):
        terraform._inspect_actions(json.dumps({
            "resource_changes": [{"address": address, "change": {"actions": actions}}],
        }))


def test_apply_uses_exact_saved_plan(monkeypatch, scoped_infrastructure, tmp_path):
    plan, profile = scoped_infrastructure
    calls = []

    @contextmanager
    def request_for(executor, project_number):
        assert (executor, project_number) == (profile.deployer, profile.project_number)

        def request(method, url):
            assert method == "GET"
            if url.endswith(f"/projects/{profile.project}"):
                return {"name": f"projects/{profile.project_number}"}
            if url.endswith(f"/targets/{profile.pipeline}"):
                raise DeploymentRequestError(404)
            assert url.endswith("/b/demo-terraform-state")
            return {"projectNumber": profile.project_number}

        yield request

    def run(executable, directory, *args, **kwargs):
        assert executable == "/trusted/terraform"
        calls.append(args)
        if args[0] == "init":
            (directory / ".terraform.lock.hcl").write_bytes(b"locked provider")
        if args[0] == "plan":
            (directory / "review.tfplan").write_bytes(b"saved planned operations")
        if args[:2] == ("show", "-json"):
            return json.dumps({"resource_changes": [
                {"address": terraform.TARGET, "change": {"actions": ["create"]}},
            ]})
        if args[0] == "apply":
            assert (directory / args[-1]).read_bytes() == b"saved planned operations"
        return "Plan: 1 to add."

    monkeypatch.setattr(terraform, "deployment_request", request_for)
    monkeypatch.setattr(terraform.shutil, "which", lambda name: "/trusted/terraform")
    monkeypatch.setattr(terraform, "_terraform", run)
    reviewed = terraform.prepare_terraform_plan(plan, profile, tmp_path)
    project_files = tmp_path / "infra" / "cloudarchitect" / profile.project / profile.region / profile.pipeline
    assert reviewed.workspace_directory == project_files
    assert {file.name for file in project_files.iterdir()} == {"main.tf.json", ".terraform.lock.hcl"}
    assert (project_files / "main.tf.json").read_text() == terraform.terraform_configuration(plan, profile)
    assert [command[0] for command in calls] == ["init", "plan", "show", "show"]
    with pytest.raises(ValueError, match="Generate and approve"):
        terraform.apply_terraform_plan(reviewed, "wrong-plan", plan, profile)
    assert not any(command[0] == "apply" for command in calls)
    plan_path = Path(reviewed.directory.name) / "review.tfplan"
    plan_path.write_bytes(b"unreviewed operations")
    with pytest.raises(ValueError, match="saved Terraform plan has changed"):
        terraform.apply_terraform_plan(reviewed, reviewed.plan_id, plan, profile)
    assert not any(command[0] == "apply" for command in calls)
    plan_path.write_bytes(b"saved planned operations")
    lock = project_files / ".terraform.lock.hcl"
    lock.write_bytes(b"changed provider")
    with pytest.raises(ValueError, match="project Terraform input changed"):
        terraform.apply_terraform_plan(reviewed, reviewed.plan_id, plan, profile)
    assert not any(command[0] == "apply" for command in calls)
    lock.write_bytes(b"locked provider")
    terraform.apply_terraform_plan(reviewed, reviewed.plan_id, plan, profile)
    assert calls[-1] == ("apply", "-input=false", "-no-color", "-lock-timeout=30s", "review.tfplan")
    assert not plan_path.exists()
    assert lock.read_bytes() == b"locked provider"
