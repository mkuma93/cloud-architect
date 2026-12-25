"""Plan and apply the reviewed Cloud Deploy infrastructure with Terraform."""

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .deployment_agent import (
    CLOUD_DEPLOY_API,
    DeploymentRequestError,
    deployment_request,
    require_deployment_project,
)
from .deployment_config import DeploymentProfile
from .progressive_delivery import AUTOMATION_ID, terraform_blocks
from .provisioning_agent import ProvisioningPlan

GOOGLE_PROVIDER_VERSION = "7.29.0"
TARGET = "google_clouddeploy_target.application"
PIPELINE = "google_clouddeploy_delivery_pipeline.application"
AUTOMATION = "google_clouddeploy_automation.application"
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
        or plan.progressive_delivery != profile.progressive_delivery
    ):
        raise ValueError("The Terraform infrastructure plan must match the selected deployment profile.")
    policy = profile.progressive_delivery
    config = {
        "terraform": {
            "required_version": ">= 1.6.0, < 2.0.0",
            "required_providers": {"google": {
                "source": "hashicorp/google", "version": "7.31.0" if policy else GOOGLE_PROVIDER_VERSION,
            }},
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
                "execution_configs": [terraform_blocks(policy.execution(profile.runner, profile.artifact_bucket))] if policy else [{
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
                    **({"strategy": terraform_blocks(policy.strategy())} if policy else {}),
                }]},
                "lifecycle": {"prevent_destroy": True},
            }},
        },
    }
    if policy:
        automation = terraform_blocks(policy.automation(profile.pipeline_name, profile.pipeline))
        automation.update(
            name=AUTOMATION_ID, project=profile.project, location=profile.region,
            delivery_pipeline=f"${{{PIPELINE}.name}}", lifecycle={"prevent_destroy": True},
        )
        config["resource"]["google_clouddeploy_automation"] = {"application": automation}
    return json.dumps(config, indent=2, sort_keys=True) + "\n"


@dataclass(frozen=True)
class ReviewedTerraformPlan:
    directory: TemporaryDirectory
    executable: str
    plan_id: str
    config_digest: str
    preview: str
    workspace_directory: Path | None = None
    lock_digest: str | None = None


def save_terraform_project(
    workspace_root: Path, profile: DeploymentProfile, config: str, lock: bytes,
) -> Path:
    """Publish just the reproducible inputs without replacing project-managed files."""
    root = workspace_root.expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Select the target application's project directory.")
    directory = root
    for part in ("infra", "cloudarchitect", profile.project, profile.region, profile.pipeline):
        directory = directory / part
        if directory.is_symlink():
            raise ValueError("The Terraform project path contains a symbolic link.")
        directory.mkdir(exist_ok=True)
    files = {"main.tf.json": config.encode("utf-8"), ".terraform.lock.hcl": lock}
    for name, content in files.items():
        target = directory / name
        if target.is_symlink() or (target.exists() and target.read_bytes() != content):
            raise ValueError(f"Terraform file differs from the reviewed inputs: {target}. Review it before retrying.")
    for name, content in files.items():
        target = directory / name
        if target.exists():
            continue
        with NamedTemporaryFile(dir=directory, delete_on_close=False) as pending:
            pending.write(content)
            pending.flush()
            try:
                os.link(pending.name, target)
            except FileExistsError:
                if target.is_symlink() or target.read_bytes() != content:
                    raise ValueError(f"Terraform file changed while saving: {target}.") from None
    return directory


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


def _inspect_actions(plan_json: str, *, progressive: bool = False) -> set[str]:
    plan = json.loads(plan_json)
    if plan.get("errored") or not plan.get("complete", True) or plan.get("deferred_changes"):
        raise ValueError("Terraform did not produce a complete plan. Generate a new plan after resolving the reported changes.")
    creates = set()
    allowed = {TARGET, PIPELINE, AUTOMATION} if progressive else {TARGET, PIPELINE}
    for change in plan.get("resource_changes", []):
        actions = change["change"]["actions"]
        if change["address"] not in allowed or actions not in (["no-op"], ["create"], ["update"]):
            raise ValueError("The Terraform plan contains a delete, replacement, or resource outside the approved infrastructure.")
        if actions == ["create"]:
            creates.add(change["address"])
    return creates


def _check_unmanaged_resources(profile: DeploymentProfile, creates: set[str]) -> None:
    parent = f"projects/{profile.project}/locations/{profile.region}"
    with deployment_request(profile.deployer, profile.project_number) as request:
        for address, name in (
            (TARGET, f"{parent}/targets/{profile.pipeline}"),
            (PIPELINE, profile.pipeline_name),
            (AUTOMATION, f"{profile.pipeline_name}/automations/{AUTOMATION_ID}"),
        ):
            if address not in creates:
                continue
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


def prepare_terraform_plan(
    plan: ProvisioningPlan, profile: DeploymentProfile, workspace_root: Path | None = None,
) -> ReviewedTerraformPlan:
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
        creates = _inspect_actions(
            _terraform(executable, path, "show", "-json", "review.tfplan"), progressive=bool(profile.progressive_delivery),
        )
        if creates:
            _check_unmanaged_resources(profile, creates)
        preview = _terraform(executable, path, "show", "-no-color", "review.tfplan")
        project_directory = None
        lock_digest = None
        if workspace_root is not None:
            lock = (path / ".terraform.lock.hcl").read_bytes()
            project_directory = save_terraform_project(workspace_root, profile, config, lock)
            lock_digest = sha256(lock).hexdigest()
        return ReviewedTerraformPlan(
            directory, executable, sha256((path / "review.tfplan").read_bytes()).hexdigest(),
            sha256(config.encode()).hexdigest(), preview, project_directory, lock_digest,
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
    if reviewed.workspace_directory is not None:
        directory = reviewed.workspace_directory
        for name, expected in (
            ("main.tf.json", reviewed.config_digest), (".terraform.lock.hcl", reviewed.lock_digest),
        ):
            source = directory / name
            if directory.resolve() != directory or source.is_symlink() or not source.is_file() or (
                sha256(source.read_bytes()).hexdigest() != expected
            ):
                raise ValueError(f"The project Terraform input changed: {source}. Generate a fresh plan.")
    try:
        return _terraform(reviewed.executable, path, "apply", "-input=false", "-no-color", "-lock-timeout=30s", "review.tfplan")
    finally:
        reviewed.directory.cleanup()
