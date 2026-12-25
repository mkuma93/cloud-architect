"""Build and apply reviewed, platform-specific GCP infrastructure plans."""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from hashlib import sha256
from time import sleep
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

import yaml
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from .deployment_agent import (
    CLOUD_DEPLOY_API,
    DeploymentRequestError,
    deployment_request,
    require_deployment_project,
)
from .progressive_delivery import AUTOMATION_ID, ProgressiveDelivery

ResourceID = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,61}[a-z0-9]$")]
Project = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
Region = Annotated[str, StringConstraints(pattern=r"^[a-z]+(?:-[a-z0-9]+)+$")]
Platform = Literal["cloud_deploy", "vertex_ai", "vertex_pipeline", "app_engine"]
PLATFORM_API = {
    "cloud_deploy": "clouddeploy.googleapis.com",
    "vertex_ai": "aiplatform.googleapis.com",
    "vertex_pipeline": "aiplatform.googleapis.com",
    "app_engine": "appengine.googleapis.com",
}
PROVISIONING_APIS = {
    "cloud_deploy": (PLATFORM_API["cloud_deploy"], "run.googleapis.com", "cloudbuild.googleapis.com", "storage.googleapis.com"),
    "vertex_ai": (PLATFORM_API["vertex_ai"],),
    "vertex_pipeline": (PLATFORM_API["vertex_pipeline"], "storage.googleapis.com"),
    "app_engine": (PLATFORM_API["app_engine"],),
}
PIPELINE_SERVICE_ACCOUNT = re.compile(r"[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com")
GCS_ROOT = re.compile(r"gs://[a-z0-9][a-z0-9._-]{1,220}[a-z0-9](?:/[a-zA-Z0-9._/-]+)?/?")


def read_compiled_pipeline(data: bytes) -> str:
    if len(data) > 262_144:
        raise ValueError("Upload a compiled pipeline specification no larger than 256 KiB.")
    try:
        text = data.decode("utf-8")
        try:
            document = json.loads(text)
        except ValueError:
            if any(getattr(event, "anchor", None) for event in yaml.parse(text)):
                raise ValueError("Upload a compiled pipeline without YAML anchors or aliases.")
            document = yaml.safe_load(text)
        return json.dumps(document, ensure_ascii=False, allow_nan=False)
    except (UnicodeDecodeError, yaml.YAMLError, TypeError, RecursionError) as exc:
        raise ValueError("Upload a valid compiled Kubeflow Pipelines v2 JSON or YAML file.") from exc


class PipelineRun(BaseModel):
    model_config = ConfigDict(frozen=True)

    compiled_spec: Annotated[str, StringConstraints(max_length=262_144)]
    parameter_json: Annotated[str, StringConstraints(max_length=16_384)] = "{}"
    output_root: str
    service_account: str

    @model_validator(mode="after")
    def validate_pipeline(self):
        if not PIPELINE_SERVICE_ACCOUNT.fullmatch(self.service_account):
            raise ValueError("Configure a dedicated Vertex AI pipeline service account.")
        if not GCS_ROOT.fullmatch(self.output_root) or any(part == ".." for part in self.output_root.split("/")):
            raise ValueError("Enter a valid gs:// pipeline output root.")
        spec = json.loads(self.compiled_spec)
        if isinstance(spec, dict):
            spec = spec.get("pipelineSpec", spec)
        if not (
            isinstance(spec, dict) and isinstance(spec.get("pipelineInfo"), dict)
            and isinstance(spec.get("root"), dict) and str(spec.get("schemaVersion", "")).startswith("2.")
        ):
            raise ValueError("Upload a compiled Kubeflow Pipelines v2 JSON specification.")
        parameters = json.loads(self.parameter_json)
        if not isinstance(parameters, dict):
            raise ValueError("Pipeline parameters must be a JSON object.")  # noqa: TRY004 - Pydantic wraps ValueError.
        inputs = spec["root"].get("inputDefinitions", {})
        definitions = inputs.get("parameters", {}) if isinstance(inputs, dict) else None
        if not isinstance(definitions, dict) or any(not isinstance(value, dict) for value in definitions.values()):
            raise ValueError("The compiled pipeline has invalid parameter definitions.")
        missing = {
            key for key, definition in definitions.items()
            if key not in parameters and not definition.get("isOptional") and "defaultValue" not in definition
        }
        if missing:
            raise ValueError("Supply required pipeline parameters: " + ", ".join(sorted(missing)) + ".")
        if set(parameters) - definitions.keys():
            raise ValueError("The parameter JSON contains names absent from the compiled pipeline.")
        return self

    def request_body(self, display_name: str) -> dict:
        spec = json.loads(self.compiled_spec)
        return {
            "displayName": display_name,
            "pipelineSpec": spec.get("pipelineSpec", spec),
            "runtimeConfig": {
                "gcsOutputDirectory": self.output_root, "parameterValues": json.loads(self.parameter_json),
            },
            "serviceAccount": self.service_account,
        }


class ProvisioningPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    platform: Platform
    project: Project
    region: Region
    resource_id: ResourceID
    executor: str
    project_number: Annotated[str, StringConstraints(pattern=r"^[0-9]+$")]
    pipeline_run: PipelineRun | None = None
    cloud_deploy_runner: str | None = None
    cloud_deploy_artifact_bucket: str | None = None
    progressive_delivery: ProgressiveDelivery | None = None

    @model_validator(mode="after")
    def validate_platform(self):
        if self.platform == "app_engine" and self.project.isdigit():
            raise ValueError("Enter the project ID for App Engine application creation.")
        if (self.platform == "vertex_pipeline") != (self.pipeline_run is not None):
            raise ValueError("Pipeline inputs are required only for a Vertex AI pipeline run.")
        if self.pipeline_run and self.pipeline_run.service_account == self.executor:
            raise ValueError("Use a separate execution identity for pipeline components.")
        if self.cloud_deploy_runner or self.cloud_deploy_artifact_bucket:
            if self.platform != "cloud_deploy" or not (self.cloud_deploy_runner and self.cloud_deploy_artifact_bucket):
                raise ValueError("Set both a runner and artifact bucket for a Cloud Deploy target.")
            if not re.fullmatch(r"[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com", self.cloud_deploy_runner):
                raise ValueError("Set a valid Cloud Deploy runner account.")
            if self.cloud_deploy_runner == self.executor:
                raise ValueError("Use a Cloud Deploy runner separate from the deployer.")
            if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", self.cloud_deploy_artifact_bucket):
                raise ValueError("Set a valid Cloud Deploy artifact bucket name.")
        if self.progressive_delivery and (self.platform != "cloud_deploy" or not self.cloud_deploy_runner):
            raise ValueError("Progressive delivery requires an explicit Cloud Deploy execution account.")
        return self

    @property
    def id(self) -> str:
        exclude = {"progressive_delivery"} if self.progressive_delivery is None else None
        return sha256(self.model_dump_json(exclude=exclude).encode()).hexdigest()

    def operations(self) -> list[dict]:
        parent = f"projects/{self.project}/locations/{self.region}"
        if self.platform == "app_engine":
            return [{
                "api": "https://appengine.googleapis.com/v1",
                "collection": "apps", "name": f"apps/{self.project}",
                "params": {}, "body": {"id": self.project, "locationId": self.region},
            }]
        if self.platform == "vertex_ai":
            collection = f"{parent}/endpoints"
            return [{
                "api": f"https://{self.region}-aiplatform.googleapis.com/v1",
                "collection": collection, "name": f"{collection}/{self.resource_id}",
                "params": {"endpointId": self.resource_id},
                "body": {"displayName": self.resource_id},
            }]
        if self.pipeline_run:
            collection = f"{parent}/pipelineJobs"
            return [{
                "api": f"https://{self.region}-aiplatform.googleapis.com/v1",
                "collection": collection, "name": f"{collection}/{self.resource_id}",
                "params": {"pipelineJobId": self.resource_id},
                "body": self.pipeline_run.request_body(self.resource_id),
            }]
        target_id = self.resource_id
        target = f"{parent}/targets/{target_id}"
        pipeline = f"{parent}/deliveryPipelines/{self.resource_id}"
        target_body = {"name": target, "run": {"location": parent}, "requireApproval": True}
        if self.progressive_delivery:
            target_body["executionConfigs"] = [self.progressive_delivery.execution(
                self.cloud_deploy_runner or "", self.cloud_deploy_artifact_bucket or "",
            )]
        elif self.cloud_deploy_runner:
            target_body["executionConfigs"] = [{
                "usages": ["RENDER", "DEPLOY"],
                "defaultPool": {
                    "serviceAccount": self.cloud_deploy_runner,
                    "artifactStorage": f"gs://{self.cloud_deploy_artifact_bucket}/cloudarchitect/rendered",
                },
            }]
        stage = {"targetId": target_id}
        if self.progressive_delivery:
            stage["strategy"] = self.progressive_delivery.strategy()
        operations = [
            {
                "api": CLOUD_DEPLOY_API, "collection": f"{parent}/targets", "name": target,
                "params": {"targetId": target_id, "requestId": str(uuid5(NAMESPACE_URL, self.id + "/target"))},
                "body": target_body,
            },
            {
                "api": CLOUD_DEPLOY_API, "collection": f"{parent}/deliveryPipelines", "name": pipeline,
                "params": {
                    "deliveryPipelineId": self.resource_id,
                    "requestId": str(uuid5(NAMESPACE_URL, self.id + "/pipeline")),
                },
                "body": {"name": pipeline, "serialPipeline": {"stages": [stage]}},
            },
        ]
        if self.progressive_delivery:
            operation = self.progressive_delivery.automation(pipeline, target_id)
            operations.append({
                "api": CLOUD_DEPLOY_API, "collection": f"{pipeline}/automations", "name": operation["name"],
                "params": {"automationId": AUTOMATION_ID, "requestId": str(uuid5(NAMESPACE_URL, self.id + "/automation"))},
                "body": operation,
            })
        return operations


def infrastructure_program(plan: ProvisioningPlan) -> str:
    """Generate the reviewable, offline program from a typed resource plan."""
    payload = json.dumps(plan.operations(), sort_keys=True)
    return (
        "# Generated CloudArchitect infrastructure plan. No credentials or cloud writes.\n"
        "import json\n"
        f"operations = json.loads({payload!r})\n"
        "print(json.dumps(operations))\n"
    )


def run_offline_python(program: str, image: str, *, writable_tmp: bool = False) -> str:
    docker = shutil.which("docker")
    if not docker:
        raise RuntimeError("Docker is required to run the infrastructure sandbox.")
    if not image or image.startswith("-"):
        raise RuntimeError("Configure a trusted local Python sandbox image.")
    name = f"cloudarchitect-{uuid4().hex}"
    command = [
        docker, "run", "--rm", "--name", name, "--pull=never", "--network=none",
        "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "--pids-limit=32", f"--memory={'256m' if writable_tmp else '128m'}", "--cpus=0.5", "--user=65534:65534",
        *(["--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m,mode=1777"] if writable_tmp else []),
        "--entrypoint=python", "-i", image, "-I", "-",
    ]
    try:
        result = subprocess.run(command, input=program, capture_output=True, text=True, timeout=20, check=False)
    except subprocess.TimeoutExpired as exc:
        try:
            subprocess.run([docker, "rm", "-f", name], capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise RuntimeError("The isolated infrastructure execution timed out.") from exc
    except OSError as exc:
        raise RuntimeError("Docker could not start the infrastructure sandbox.") from exc
    if result.returncode:
        raise RuntimeError("The sandbox could not run. Check that Docker is running and the configured image is local.")
    return result.stdout


def run_infrastructure_sandbox(program: str) -> list[dict]:
    image = os.getenv("ASSESSMENT_SANDBOX_IMAGE", "python:3.12-alpine").strip()
    try:
        return json.loads(run_offline_python(program, image))
    except ValueError as exc:
        raise RuntimeError("The sandbox returned an invalid infrastructure plan.") from exc


def _matches(observed: dict, expected: dict) -> bool:
    if not isinstance(observed, dict):
        return False
    for key, value in expected.items():
        if key == "name":
            continue
        actual = observed.get(key)
        if isinstance(value, dict):
            if not isinstance(actual, dict) or not _matches(actual, value):
                return False
        elif isinstance(value, list):
            if not isinstance(actual, list) or len(actual) != len(value):
                return False
            if not all(
                _matches(item, desired) if isinstance(desired, dict) else item == desired
                for item, desired in zip(actual, value, strict=True)
            ):
                return False
        elif actual != value:
            return False
    return True


def apply_provisioning(
    plan: ProvisioningPlan, request: Callable[..., dict], *, wait: Callable[[float], None] = sleep,
) -> list[dict]:
    require_deployment_project(plan.project, plan.project_number, request)
    operations = plan.operations()
    pending = []
    receipts = []
    for operation in operations:
        try:
            resource = request("GET", f"{operation['api']}/{operation['name']}")
        except DeploymentRequestError as exc:
            if exc.status != 404:
                raise
            pending.append(operation)
        else:
            if not _matches(resource, operation["body"]):
                raise ValueError(f"Existing resource differs from the reviewed plan: {operation['name']}.")
            status = resource.get("state") if plan.platform == "vertex_pipeline" else None
            receipts.append({"resource": operation["name"], "status": status or "Already present"})
    for operation in pending:
        result = request(
            "POST", f"{operation['api']}/{operation['collection']}",
            params=operation["params"], json=operation["body"],
        )
        if plan.platform == "vertex_pipeline":
            name = result.get("name", "")
            pattern = rf"projects/[^/]+/locations/{re.escape(plan.region)}/pipelineJobs/{re.escape(plan.resource_id)}"
            if not re.fullmatch(pattern, name):
                raise RuntimeError("Vertex AI did not return the expected pipeline job. Recheck before retrying.")
            receipts.append({
                "resource": name,
                "status": result.get("state") or "Submitted — pending verification",
            })
            continue
        operation_name = result.get("name", "")
        if not re.fullmatch(r"(?:[a-zA-Z0-9_-]+/)*operations/[a-zA-Z0-9_-]+", operation_name):
            raise RuntimeError("Google Cloud did not return a usable operation name. Recheck before retrying.")
        for _ in range(5):
            if result.get("done"):
                break
            wait(1)
            result = request("GET", f"{operation['api']}/{operation_name}")
        if result.get("error"):
            raise RuntimeError(f"Provisioning failed for {operation['name']}. Check operation {operation_name}.")
        done = bool(result.get("done"))
        receipts.append({
            "resource": operation["name"], "operation": operation_name,
            "status": "Created" if done else "Submitted — pending verification",
        })
        if not done:
            break
    return receipts


def provision_reviewed_plan(plan: ProvisioningPlan, confirmation: str) -> list[dict]:
    if confirmation != plan.id:
        raise ValueError("Approval must match the exact provisioning plan.")
    if run := plan.pipeline_run:
        allowed_identity = os.getenv("ASSESSMENT_PIPELINE_RUN_SERVICE_ACCOUNT", "").strip()
        allowed_root = os.getenv("ASSESSMENT_PIPELINE_OUTPUT_ROOT", "").strip().rstrip("/")
        if not allowed_identity or run.service_account != allowed_identity:
            raise ValueError("The pipeline service account does not match the server-configured execution identity.")
        root = run.output_root.rstrip("/")
        if not allowed_root or (root != allowed_root and not root.startswith(allowed_root + "/")):
            raise ValueError("The output location is outside the server-configured pipeline root.")
    if run_infrastructure_sandbox(infrastructure_program(plan)) != plan.operations():
        raise RuntimeError("The infrastructure emitted by the sandbox differs from the reviewed plan.")
    with deployment_request(plan.executor, plan.project_number) as request:
        return apply_provisioning(plan, request)
