"""Plan and apply the reviewed Cloud Deploy infrastructure with Terraform."""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from .deployment_agent import (
    CLOUD_DEPLOY_API,
    DeploymentRequestError,
    deployment_request,
    require_deployment_project,
)
from .deployment_config import DeploymentProfile
from .provisioning_agent import ProvisioningPlan

GOOGLE_PROVIDER_VERSION = "7.29.0"
TARGET = "google_clouddeploy_target.application"
PIPELINE = "google_clouddeploy_delivery_pipeline.application"
ALLOWED_ENV = (
    "PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "TMPDIR", "TMP", "TEMP", "APPDATA",
    "GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR",
)


def terraform_configuration(plan: ProvisioningPlan, profile: DeploymentProfile) -> str:
    if not profile.terraform_state_bucket:
        raise ValueError("Configure a dedicated Terraform state bucket in the deployment profile.")
    if (
        plan.platform != "cloud_deploy"
        or (plan.project, plan.project_number, plan.region, plan.resource_id, plan.executor)
        != (profile.project, profile.project_number, profile.region, profile.pipeline, profile.deployer)
        or (plan.cloud_deploy_runner, plan.cloud_deploy_artifact_bucket) != (profile.runner, profile.artifact_bucket)
    ):
        raise ValueError("The Terraform infrastructure plan must match the selected deployment profile.")
    return json.dumps({
        "terraform": {
            "required_version": ">= 1.6.0, < 2.0.0",
            "required_providers": {"google": {"source": "hashicorp/google", "version": GOOGLE_PROVIDER_VERSION}},
            "backend": {"gcs": {
                "bucket": profile.terraform_state_bucket,
                "prefix": f"cloudarchitect/{profile.project_number}/{profile.application}/{profile.region}/{profile.pipeline}",
                "impersonate_service_account": profile.deployer,
            }},
        },
        "provider": {"google": {
            "project": profile.project, "region": profile.region, "impersonate_service_account": profile.deployer,
        }},
        "resource": {
            "google_clouddeploy_target": {"application": {
                "name": profile.pipeline, "project": profile.project, "location": profile.region,
                "require_approval": True,
                "run": {"location": f"projects/{profile.project}/locations/{profile.region}"},
                "execution_configs": [{
                    "usages": ["RENDER", "DEPLOY"],
                    "service_account": profile.runner,
                    "artifact_storage": f"gs://{profile.artifact_bucket}/cloudarchitect/rendered",
                }],
                "lifecycle": {"prevent_destroy": True},
            }},
            "google_clouddeploy_delivery_pipeline": {"application": {
                "name": profile.pipeline, "project": profile.project, "location": profile.region,
                "serial_pipeline": {"stages": [{
                    "target_id": f"${{{TARGET}.name}}",
                }]},
                "lifecycle": {"prevent_destroy": True},
            }},
        },
    }, indent=2, sort_keys=True) + "\n"


@dataclass(frozen=True)
class ReviewedTerraformPlan:
    directory: TemporaryDirectory
    executable: str
    plan_id: str
    config_digest: str
    preview: str


def _terraform(executable: str, directory: Path, *args: str, accepted: tuple[int, ...] = (0,)) -> str:
    env = {name: os.environ[name] for name in ALLOWED_ENV if name in os.environ}
    env.update(TF_IN_AUTOMATION="1", TF_INPUT="0", TF_CLI_CONFIG_FILE=str(directory / "cli.tfrc"))
    try:
        process = subprocess.run(
            [executable, *args], cwd=directory, env=env, capture_output=True, text=True, timeout=180, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Terraform timed out. Check state and cloud status before retrying.") from exc
    except OSError as exc:
        raise RuntimeError("Terraform could not start on the app server.") from exc
    if process.returncode not in accepted:
        detail = (process.stderr or process.stdout).strip()[-3000:]
        raise RuntimeError(f"Terraform {args[0]} failed. {detail}")
    return process.stdout


def _inspect_actions(plan_json: str) -> set[str]:
    plan = json.loads(plan_json)
    if plan.get("errored") or not plan.get("complete", True) or plan.get("deferred_changes"):
        raise ValueError("Terraform did not produce a complete plan. Generate a new plan after resolving the reported changes.")
    creates = set()
    for change in plan.get("resource_changes", []):
        actions = change["change"]["actions"]
        if change["address"] not in {TARGET, PIPELINE} or actions not in (["no-op"], ["create"], ["update"]):
            raise ValueError("The Terraform plan contains a delete, replacement, or resource outside the approved infrastructure.")
        if actions == ["create"]:
            creates.add(change["address"])
    return creates


def _check_unmanaged_resources(profile: DeploymentProfile, creates: set[str]) -> None:
    parent = f"projects/{profile.project}/locations/{profile.region}"
    with deployment_request(profile.deployer, profile.project_number) as request:
        for address, collection in ((TARGET, "targets"), (PIPELINE, "deliveryPipelines")):
            if address not in creates:
                continue
            name = f"{parent}/{collection}/{profile.pipeline}"
            try:
                request("GET", f"{CLOUD_DEPLOY_API}/{name}")
            except DeploymentRequestError as exc:
                if exc.status != 404:
                    raise
            else:
                raise ValueError(
                    f"{name} already exists outside this Terraform state. Import it into the configured "
                    "state through your administrator, or select a different deployment profile."
                )


def prepare_terraform_plan(plan: ProvisioningPlan, profile: DeploymentProfile) -> ReviewedTerraformPlan:
    config = terraform_configuration(plan, profile)
    executable = shutil.which("terraform")
    if not executable:
        raise RuntimeError("Install the Terraform CLI on the Streamlit server and make it available on PATH.")
    with deployment_request(profile.deployer, profile.project_number) as request:
        require_deployment_project(profile.project, profile.project_number, request)
        state_bucket = request("GET", f"https://storage.googleapis.com/storage/v1/b/{profile.terraform_state_bucket}")
    if str(state_bucket.get("projectNumber")) != profile.project_number:
        raise ValueError("The Terraform state bucket must belong to the deployment profile project.")
    directory = TemporaryDirectory(prefix="cloudarchitect-terraform-")
    path = Path(directory.name)
    try:
        (path / "main.tf.json").write_text(config, encoding="utf-8")
        (path / "cli.tfrc").write_text("", encoding="utf-8")
        _terraform(executable, path, "init", "-input=false", "-no-color")
        _terraform(
            executable, path, "plan", "-input=false", "-no-color", "-lock-timeout=30s",
            "-detailed-exitcode", "-out=review.tfplan", accepted=(0, 2),
        )
        creates = _inspect_actions(_terraform(executable, path, "show", "-json", "review.tfplan"))
        if creates:
            _check_unmanaged_resources(profile, creates)
        preview = _terraform(executable, path, "show", "-no-color", "review.tfplan")
        return ReviewedTerraformPlan(
            directory, executable, sha256((path / "review.tfplan").read_bytes()).hexdigest(),
            sha256(config.encode()).hexdigest(), preview,
        )
    except (OSError, ValueError, RuntimeError):
        directory.cleanup()
        raise


def apply_terraform_plan(
    reviewed: ReviewedTerraformPlan, confirmation: str, plan: ProvisioningPlan, profile: DeploymentProfile,
) -> str:
    if confirmation != reviewed.plan_id or sha256(terraform_configuration(plan, profile).encode()).hexdigest() != reviewed.config_digest:
        raise ValueError("Generate and approve a new Terraform plan for the current infrastructure and profile.")
    path = Path(reviewed.directory.name)
    try:
        saved = (path / "review.tfplan").read_bytes()
    except OSError as exc:
        raise RuntimeError("The saved Terraform plan is unavailable. Generate a fresh plan.") from exc
    if sha256(saved).hexdigest() != reviewed.plan_id:
        raise ValueError("The saved Terraform plan has changed. Generate and review a fresh plan.")
    try:
        return _terraform(reviewed.executable, path, "apply", "-input=false", "-no-color", "-lock-timeout=30s", "review.tfplan")
    finally:
        reviewed.directory.cleanup()
