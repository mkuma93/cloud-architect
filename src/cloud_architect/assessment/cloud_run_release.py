"""Assemble a reviewed Cloud Run release and submit it to Cloud Deploy."""

import gzip
import io
import json
import os
import re
import tarfile
from collections.abc import Callable
from hashlib import sha256
from typing import Annotated
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from .access_checks import CloudReadError, cloud_reader
from .deployment_agent import (
    CLOUD_DEPLOY_API,
    DeploymentRequestError,
    deployment_request,
    require_deployment_project,
)
from .deployment_discovery import PIPELINE, READ_ONLY
from .provisioning_agent import ResourceID

IMAGE = r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}"
BUCKET = r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]"
RUN_LOCATION = re.compile(r"projects/([a-z0-9-]+)/locations/([a-z0-9-]+)")
SERVER_ANNOTATIONS = {
    "autoscaling.knative.dev/metric",
    "run.googleapis.com/client-name", "run.googleapis.com/client-version",
    "run.googleapis.com/ingress-status", "run.googleapis.com/operation-id",
    "run.googleapis.com/urls", "serving.knative.dev/creator", "serving.knative.dev/lastModifier",
    "run.googleapis.com/creator", "run.googleapis.com/lastModifier",
}


class ReleaseInputs(BaseModel):
    model_config = ConfigDict(frozen=True)

    pipeline: Annotated[str, StringConstraints(pattern=rf"^{PIPELINE}$")]
    target: ResourceID
    service: ResourceID
    release_id: ResourceID
    image: Annotated[str, StringConstraints(pattern=f"^{IMAGE}$", max_length=512)] | None = None
    bucket: Annotated[str, StringConstraints(pattern=f"^{BUCKET}$")]
    create_service: bool = False
    runtime_account: str | None = None

    @model_validator(mode="after")
    def validate_new_service(self):
        if self.create_service and (
            not self.image or not self.runtime_account
            or not re.fullmatch(r"[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com", self.runtime_account)
        ):
            raise ValueError("A new service needs an immutable image and a configured Cloud Run runtime account.")
        return self

    @property
    def project(self) -> str:
        return self.pipeline.split("/")[1]

    @property
    def parent(self) -> str:
        return self.pipeline.split("/deliveryPipelines/")[0]


class CloudRunReleasePlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    inputs: ReleaseInputs
    run_location: Annotated[str, StringConstraints(pattern=r"^projects/[a-z0-9-]+/locations/[a-z0-9-]+$")]
    revision: ResourceID
    manifest_json: str

    @model_validator(mode="after")
    def check_manifest(self):
        if self.inputs.image is None:
            raise ValueError("The release plan must contain a resolved immutable image.")
        manifest = json.loads(self.manifest_json)
        if manifest != _release_manifest(manifest, self.inputs, self.revision):
            raise ValueError("Cloud Run manifest differs from the reviewed release inputs.")
        return self

    @property
    def id(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()

    @property
    def expected_revision(self) -> str:
        return f"{self.run_location}/services/{self.inputs.service}/revisions/{self.revision}"

    @property
    def release_name(self) -> str:
        return f"{self.inputs.pipeline}/releases/{self.inputs.release_id}"

    @property
    def object_name(self) -> str:
        return f"cloudarchitect/releases/{self.id}/source.tar.gz"

    @property
    def bundle_uri(self) -> str:
        return f"gs://{self.inputs.bucket}/{self.object_name}"


def _metadata(data: dict) -> dict:
    # Exclude API-managed metadata and the kubectl last-applied snapshot.
    annotations = {
        key: value for key, value in data.get("annotations", {}).items()
        if key not in SERVER_ANNOTATIONS and not key.startswith("kubectl.kubernetes.io/")
    }
    labels = {key: value for key, value in data.get("labels", {}).items() if key != "cloud.googleapis.com/location"}
    return {key: values for key, values in (("annotations", annotations), ("labels", labels)) if values}


def _release_manifest(service: dict, inputs: ReleaseInputs, revision: str) -> dict:
    metadata = _metadata(service.get("metadata", {}))
    spec = service.get("spec", {})
    template = spec.get("template", {})
    revision_spec = template.get("spec", {})
    containers = revision_spec.get("containers", [])
    if len(containers) != 1:
        raise ValueError("This release flow supports an existing Cloud Run service with one container.")
    traffic = spec.get("traffic") or [{"latestRevision": True, "percent": 100}]
    if len(traffic) != 1 or traffic[0].get("latestRevision") is not True or traffic[0].get("percent") != 100:
        raise ValueError("The current service uses pinned or split traffic. Review its traffic strategy before creating this release.")
    for entry in containers[0].get("env", []):
        if "value" in entry and re.search(r"PASSWORD|SECRET|TOKEN|(?:^|_)KEY(?:_|$)", entry.get("name", ""), re.IGNORECASE):
            raise ValueError("Move credential-like inline environment values to secret references before bundling this service.")
    return {
        "apiVersion": "serving.knative.dev/v1", "kind": "Service",
        "metadata": {"name": inputs.service, **metadata},
        "spec": {
            **spec,
            "traffic": [{"latestRevision": True, "percent": 100}],
            "template": {
                **template,
                "metadata": {"name": revision, **_metadata(template.get("metadata", {}))},
                "spec": {**revision_spec, "containers": [{**containers[0], "image": inputs.image}]},
            },
        },
    }


def _pipeline_location(inputs: ReleaseInputs, get: Callable[[str], dict]) -> str:
    pipeline = get(f"{CLOUD_DEPLOY_API}/{inputs.pipeline}")
    stages = pipeline.get("serialPipeline", {}).get("stages", [])
    if pipeline.get("suspended") or len(stages) != 1 or stages[0].get("targetId") != inputs.target:
        raise ValueError("Automatic release preparation requires an active pipeline with the selected Cloud Run target as its only stage.")
    target = get(f"{CLOUD_DEPLOY_API}/{inputs.parent}/targets/{inputs.target}")
    location = target.get("run", {}).get("location", "")
    if not RUN_LOCATION.fullmatch(location):
        raise ValueError("The selected Cloud Deploy target is missing its Cloud Run location.")
    return location


def discover_single_release_target(pipeline: str) -> str:
    if not re.fullmatch(PIPELINE, pipeline):
        raise ValueError("Choose a valid Cloud Deploy pipeline.")
    with cloud_reader(READ_ONLY) as get:
        item = get(f"{CLOUD_DEPLOY_API}/{pipeline}")
        stages = item.get("serialPipeline", {}).get("stages", [])
        target = stages[0].get("targetId", "") if len(stages) == 1 else ""
        if item.get("suspended") or not re.fullmatch(r"[a-z][a-z0-9-]{0,61}[a-z0-9]", target):
            raise ValueError("Automatic release preparation needs an active pipeline with one Cloud Run target.")
        parent = pipeline.split("/deliveryPipelines/")[0]
        target_details = get(f"{CLOUD_DEPLOY_API}/{parent}/targets/{target}")
        if not RUN_LOCATION.fullmatch(target_details.get("run", {}).get("location", "")):
            raise ValueError("The pipeline target is not configured for Cloud Run.")
    return target


def read_release_state(plan: CloudRunReleasePlan) -> tuple[str, bool]:
    with cloud_reader(READ_ONLY) as get:
        release = get(f"{CLOUD_DEPLOY_API}/{plan.release_name}")
    state = release.get("renderState", "Unknown")
    target_state = release.get("targetRenders", {}).get(plan.inputs.target, {}).get("renderingState")
    if release.get("abandoned"):
        return "Abandoned", False
    return state, state == "SUCCEEDED" and target_state == "SUCCEEDED"


def _service_url(location: str, service: str) -> str:
    project, region = location.split("/")[1:4:2]
    return f"https://{region}-run.googleapis.com/apis/serving.knative.dev/v1/namespaces/{project}/services/{service}"


def _service_template(inputs: ReleaseInputs, location: str, get: Callable[[str], dict]) -> dict:
    try:
        service = get(_service_url(location, inputs.service))
    except (CloudReadError, DeploymentRequestError) as exc:
        if exc.status != 404 or not inputs.create_service:
            raise
        return {
            "metadata": {"annotations": {"run.googleapis.com/ingress": "internal"}},
            "spec": {"template": {"spec": {
                "serviceAccountName": inputs.runtime_account,
                "containers": [{"image": inputs.image}],
            }}},
        }
    if inputs.create_service:
        raise ValueError("That Cloud Run service already exists. Choose the update workflow or a new service name.")
    return service


def prepare_cloud_run_release(inputs: ReleaseInputs) -> CloudRunReleasePlan:
    with cloud_reader(READ_ONLY) as get:
        location = _pipeline_location(inputs, get)
        service_url = _service_url(location, inputs.service)
        service = _service_template(inputs, location, get)
        if inputs.image is None:
            name = service.get("status", {}).get("latestReadyRevisionName", "")
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name):
                raise ValueError("No ready revision was found. Enter an immutable container image digest.")
            revision_url = service_url.rsplit("/services/", 1)[0] + f"/revisions/{name}"
            ready = get(revision_url)
            digest = ready.get("status", {}).get("imageDigest", "")
            if re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                containers = ready.get("spec", {}).get("containers", [])
                image = containers[0].get("image", "") if len(containers) == 1 else ""
                repository = re.sub(r":[^/:]+$", "", image.split("@", 1)[0])
                digest = f"{repository}@{digest}"
            if not re.fullmatch(IMAGE, digest):
                raise ValueError("The ready revision did not return an immutable image. Enter the container image digest.")
            inputs = inputs.model_copy(update={"image": digest})
    revision = f"{inputs.service[:45].rstrip('-')}-{sha256(inputs.model_dump_json().encode()).hexdigest()[:12]}"
    if not revision.startswith(f"{inputs.service}-"):
        raise ValueError("Use a Cloud Run service name of at most 45 characters for generated revision names.")
    manifest = _release_manifest(service, inputs, revision)
    return CloudRunReleasePlan(
        inputs=inputs, run_location=location, revision=revision, manifest_json=json.dumps(manifest, sort_keys=True),
    )


def release_bundle(plan: CloudRunReleasePlan) -> bytes:
    files = {
        "skaffold.yaml": json.dumps({
            "apiVersion": "skaffold/v4beta7", "kind": "Config",
            "metadata": {"name": plan.inputs.service},
            "manifests": {"rawYaml": ["service.yaml"]},
            "deploy": {"cloudrun": {}},
        }).encode("utf-8"),
        "service.yaml": plan.manifest_json.encode("utf-8"),
    }
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(archive.getvalue(), mtime=0)


def submit_cloud_run_release(
    plan: CloudRunReleasePlan, approval_id: str, executor: str, permitted_project: str,
) -> dict:
    if approval_id != plan.id:
        raise ValueError("Approval must match the reviewed release.")
    request_id = str(uuid5(NAMESPACE_URL, plan.id))
    inputs = plan.inputs
    if inputs.create_service and inputs.runtime_account != os.getenv("ASSESSMENT_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT", "").strip():
        raise ValueError("The first-deployment runtime identity must match the server-configured account.")
    with deployment_request(executor, permitted_project) as request:
        require_deployment_project(inputs.project, permitted_project, request)
        require_deployment_project(plan.run_location.split("/")[1], permitted_project, request)
        if _pipeline_location(inputs, lambda url: request("GET", url)) != plan.run_location:
            raise ValueError("The pipeline target changed. Prepare and approve a new release plan.")
        try:
            existing = request("GET", f"{CLOUD_DEPLOY_API}/{plan.release_name}")
        except DeploymentRequestError as exc:
            if exc.status != 404:
                raise
        else:
            if existing.get("skaffoldConfigUri") != plan.bundle_uri:
                raise ValueError("This release ID already refers to a different bundle. Choose a new release ID.")
            return {"release": plan.release_name, "state": existing.get("renderState", "Unknown")}
        current = _service_template(inputs, plan.run_location, lambda url: request("GET", url))
        if json.dumps(_release_manifest(current, inputs, plan.revision), sort_keys=True) != plan.manifest_json:
            raise ValueError("The service configuration changed. Prepare and approve a new release plan.")
        bucket = request("GET", f"https://storage.googleapis.com/storage/v1/b/{inputs.bucket}")
        if str(bucket.get("projectNumber")) != permitted_project:
            raise ValueError("The artifact bucket is outside the permitted deployment project.")
        bundle = release_bundle(plan)
        try:
            request(
                "POST", f"https://storage.googleapis.com/upload/storage/v1/b/{inputs.bucket}/o",
                params={"uploadType": "media", "name": plan.object_name, "ifGenerationMatch": 0},
                headers={"Content-Type": "application/gzip"}, data=bundle,
            )
        except DeploymentRequestError as exc:
            if exc.status != 412:
                raise
            name = quote(plan.object_name, safe="")
            if bundle != request(
                "GET", f"https://storage.googleapis.com/storage/v1/b/{inputs.bucket}/o/{name}",
                params={"alt": "media"}, return_bytes=True,
            ):
                raise ValueError("The existing release bundle differs from the approved archive.") from exc
        result = request(
            "POST", f"{CLOUD_DEPLOY_API}/{inputs.pipeline}/releases",
            params={"releaseId": inputs.release_id, "requestId": request_id},
            json={"skaffoldConfigUri": plan.bundle_uri, "skaffoldConfigPath": "skaffold.yaml"},
        )
        if result.get("error") or not result.get("name"):
            raise RuntimeError("Cloud Deploy did not confirm release creation. Check the release before retrying.")
        return {"release": plan.release_name, "operation": result["name"], "state": "Rendering requested"}
