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
from urllib.parse import quote, urlencode
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from .access_checks import CloudReadError, cloud_reader
from .deployment_agent import (
    CLOUD_DEPLOY_API,
    PART,
    DeploymentRequestError,
    deployment_request,
    require_deployment_project,
)
from .deployment_config import DeploymentProfile
from .deployment_discovery import PIPELINE, READ_ONLY
from .progressive_delivery import AUTOMATION_ID, ProgressiveDelivery
from .provisioning_agent import ResourceID, _matches

IMAGE = r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}"
TAGGED_ARTIFACT_IMAGE = re.compile(
    rf"(?P<location>{PART})-docker\.pkg\.dev/(?P<project>{PART})/(?P<repository>{PART})/"
    r"(?P<package>[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*):(?P<tag>[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})"
)
BUCKET = r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]"
RUN_LOCATION = re.compile(r"projects/([a-z0-9-]+)/locations/([a-z0-9-]+)")
SERVER_ANNOTATIONS = {
    "autoscaling.knative.dev/metric",
    "run.googleapis.com/client-name", "run.googleapis.com/client-version",
    "run.googleapis.com/ingress-status", "run.googleapis.com/operation-id",
    "run.googleapis.com/urls", "serving.knative.dev/creator", "serving.knative.dev/lastModifier",
    "run.googleapis.com/creator", "run.googleapis.com/lastModifier",
}


def list_release_buckets(project: str) -> list[str]:
    """List bucket names in the deployment project using the assessment identity."""
    if not re.fullmatch(PART, project):
        raise ValueError("Enter a valid deployment project.")
    params = {"project": project, "fields": "items(name),nextPageToken"}
    names = set()
    with cloud_reader(READ_ONLY) as get:
        for _ in range(10):
            page = get(f"https://storage.googleapis.com/storage/v1/b?{urlencode(params)}")
            names.update(
                name for item in page.get("items", [])
                if (name := item.get("name")) and re.fullmatch(BUCKET, name)
            )
            if not (token := page.get("nextPageToken")):
                return sorted(names)
            params["pageToken"] = token
    raise RuntimeError("The project bucket listing exceeded the available page limit.")


def resolve_release_image(image: str, project: str) -> str | None:
    if not image or re.fullmatch(IMAGE, image):
        return image or None
    match = TAGGED_ARTIFACT_IMAGE.fullmatch(image)
    if not match:
        raise ValueError(
            "Enter an image with an existing Artifact Registry tag (for example, :staging) or a full "
            "@sha256 digest. If you are building a new image, use Check image build to fill in the digest."
        )
    if match["project"] != project:
        raise ValueError("Use a tagged image from the deployment project, or supply the full immutable image digest.")
    package = (
        f"projects/{project}/locations/{match['location']}/repositories/{match['repository']}/"
        f"packages/{quote(match['package'], safe='')}"
    )
    try:
        with cloud_reader(READ_ONLY) as get:
            version = get(f"https://artifactregistry.googleapis.com/v1/{package}/tags/{match['tag']}").get("version", "")
    except CloudReadError as exc:
        if exc.status == 404:
            raise ValueError("Artifact Registry could not find that image tag. Push the image or use a build that succeeded.") from exc
        raise
    digest = version.removeprefix(f"{package}/versions/")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("Artifact Registry did not return a usable digest for that tag.")
    return f"{image.rsplit(':', 1)[0]}@{digest}"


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
        if self.create_service:
            if not self.runtime_account or not re.fullmatch(
                r"[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com", self.runtime_account,
            ):
                raise ValueError("Configure ASSESSMENT_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT for the new Cloud Run service.")
            if not self.image:
                raise ValueError("The new Cloud Run service needs a built image. Use Check image build or enter a pushed image tag.")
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
    progressive_delivery: ProgressiveDelivery | None = None

    @model_validator(mode="after")
    def check_manifest(self):
        if self.inputs.image is None:
            raise ValueError("The release plan must contain a resolved immutable image.")
        manifest = json.loads(self.manifest_json)
        if manifest != _release_manifest(manifest, self.inputs, self.revision, canary=bool(self.progressive_delivery)):
            raise ValueError("Cloud Run manifest differs from the reviewed release inputs.")
        return self

    @property
    def id(self) -> str:
        exclude = {"progressive_delivery"} if self.progressive_delivery is None else None
        return sha256(self.model_dump_json(exclude=exclude).encode()).hexdigest()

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


def _release_manifest(service: dict, inputs: ReleaseInputs, revision: str, *, canary: bool = False) -> dict:
    metadata = _metadata(service.get("metadata", {}))
    spec = service.get("spec", {})
    template = spec.get("template", {})
    revision_spec = template.get("spec", {})
    containers = revision_spec.get("containers", [])
    if len(containers) != 1:
        raise ValueError("This release flow supports an existing Cloud Run service with one container.")
    traffic = spec.get("traffic") or [{"latestRevision": True, "percent": 100}]
    if canary:
        if [entry.get("percent", 0) for entry in traffic if entry.get("percent", 0) > 0] != [100]:
            raise ValueError("Wait for the current traffic split to settle before preparing another canary.")
        spec = {key: value for key, value in spec.items() if key != "traffic"}
    elif len(traffic) != 1 or traffic[0].get("latestRevision") is not True or traffic[0].get("percent") != 100:
        raise ValueError("The current service uses pinned or split traffic. Review its traffic strategy before creating this release.")
    for entry in containers[0].get("env", []):
        if "value" in entry and re.search(r"PASSWORD|SECRET|TOKEN|(?:^|_)KEY(?:_|$)", entry.get("name", ""), re.IGNORECASE):
            raise ValueError("Move credential-like inline environment values to secret references before bundling this service.")
    return {
        "apiVersion": "serving.knative.dev/v1", "kind": "Service",
        "metadata": {"name": inputs.service, **metadata},
        "spec": {
            **spec,
            **({} if canary else {"traffic": [{"latestRevision": True, "percent": 100}]}),
            "template": {
                **template,
                "metadata": {"name": revision, **_metadata(template.get("metadata", {}))},
                "spec": {**revision_spec, "containers": [{**containers[0], "image": inputs.image}]},
            },
        },
    }


def _pipeline_location(
    inputs: ReleaseInputs, get: Callable[[str], dict], profile: DeploymentProfile | None = None,
) -> str:
    pipeline = get(f"{CLOUD_DEPLOY_API}/{inputs.pipeline}")
    stages = pipeline.get("serialPipeline", {}).get("stages", [])
    if pipeline.get("suspended") or len(stages) != 1 or stages[0].get("targetId") != inputs.target:
        raise ValueError("Automatic release preparation requires an active pipeline with the selected Cloud Run target as its only stage.")
    target = get(f"{CLOUD_DEPLOY_API}/{inputs.parent}/targets/{inputs.target}")
    location = target.get("run", {}).get("location", "")
    if not RUN_LOCATION.fullmatch(location):
        raise ValueError("The selected Cloud Deploy target is missing its Cloud Run location.")
    if profile:
        if (
            inputs.pipeline != profile.pipeline_name or inputs.target != profile.pipeline
            or location != f"projects/{profile.project}/locations/{profile.region}"
            or inputs.bucket != profile.artifact_bucket or inputs.service != profile.cloud_run_service
        ):
            raise ValueError("The release destination and artifact bucket must match the deployment profile.")
        if inputs.image and inputs.image.split("@", 1)[0] != profile.image_path:
            raise ValueError("The selected image must match the deployment profile's Artifact Registry image.")
        policy = profile.progressive_delivery
        usages = set()
        for config in target.get("executionConfigs", []):
            pool = config.get("defaultPool") or config.get("privatePool") or {}
            account = config.get("serviceAccount") or pool.get("serviceAccount")
            storage = config.get("artifactStorage") or pool.get("artifactStorage") or ""
            bucket = storage.removeprefix("gs://").split("/", 1)[0]
            worker_pool = config.get("workerPool") or pool.get("workerPool")
            if account == profile.runner and bucket == profile.artifact_bucket and (
                not policy or worker_pool == policy.worker_pool
            ):
                usages.update(config.get("usages", []))
        required = {"RENDER", "DEPLOY", "VERIFY", "ANALYSIS"} if policy else {"RENDER", "DEPLOY"}
        if not required <= usages:
            raise ValueError("Configure the target's render and deploy operations to use the profile's runner and artifact bucket.")
        if policy:
            if not _matches(stages[0].get("strategy", {}), policy.strategy()):
                raise ValueError("Provision the Cloud Deploy canary strategy from this deployment profile before creating a release.")
            automation = get(f"{CLOUD_DEPLOY_API}/{inputs.pipeline}/automations/{AUTOMATION_ID}")
            if automation.get("suspended") or not _matches(automation, policy.automation(inputs.pipeline, inputs.target)):
                raise ValueError("Provision the matching Cloud Deploy promotion and rollback automation before creating a release.")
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
    target_render = release.get("targetRenders", {}).get(plan.inputs.target, {})
    target_state = target_render.get("renderingState")
    if release.get("abandoned"):
        return "Abandoned", False
    rendered_revision = target_render.get("metadata", {}).get("cloudRun", {}).get("revision")
    if rendered_revision and rendered_revision != plan.expected_revision:
        raise ValueError(f"Cloud Deploy rendered {rendered_revision}, which differs from the reviewed revision.")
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


def prepare_cloud_run_release(inputs: ReleaseInputs, *, profile: DeploymentProfile | None = None) -> CloudRunReleasePlan:
    with cloud_reader(READ_ONLY) as get:
        location = _pipeline_location(inputs, get, profile)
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
            if profile and digest.split("@", 1)[0] != profile.image_path:
                raise ValueError("The ready revision uses a different image. Enter a digest from the deployment profile.")
    revision = f"{inputs.service[:45].rstrip('-')}-{sha256(inputs.model_dump_json().encode()).hexdigest()[:12]}"
    if not revision.startswith(f"{inputs.service}-"):
        raise ValueError("Use a Cloud Run service name of at most 45 characters for generated revision names.")
    policy = profile.progressive_delivery if profile else None
    manifest = _release_manifest(service, inputs, revision, canary=bool(policy))
    return CloudRunReleasePlan(
        inputs=inputs, run_location=location, revision=revision, manifest_json=json.dumps(manifest, sort_keys=True),
        progressive_delivery=policy,
    )


def release_bundle(plan: CloudRunReleasePlan) -> bytes:
    skaffold = {
        "apiVersion": "skaffold/v4beta7", "kind": "Config",
        "metadata": {"name": plan.inputs.service},
        "manifests": {"rawYaml": ["service.yaml"]},
        "deploy": {"cloudrun": {}},
    }
    if plan.progressive_delivery:
        skaffold["verify"] = plan.progressive_delivery.skaffold_verification(plan.expected_revision)
    files = {
        "skaffold.yaml": json.dumps(skaffold).encode("utf-8"),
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
    *, profile: DeploymentProfile | None = None,
) -> dict:
    if approval_id != plan.id:
        raise ValueError("Approval must match the reviewed release.")
    if profile and (executor, permitted_project) != (profile.deployer, profile.project_number):
        raise ValueError("Use the deployer and project number from the selected deployment profile.")
    if plan.progressive_delivery != (profile.progressive_delivery if profile else None):
        raise ValueError("The rollout policy changed. Review a new release.")
    request_id = str(uuid5(NAMESPACE_URL, plan.id))
    inputs = plan.inputs
    runtime = profile.runtime if profile else os.getenv("ASSESSMENT_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT", "").strip()
    if inputs.create_service and inputs.runtime_account != runtime:
        raise ValueError("The first-deployment runtime identity must match the server-configured account.")
    with deployment_request(executor, permitted_project) as request:
        require_deployment_project(inputs.project, permitted_project, request)
        require_deployment_project(plan.run_location.split("/")[1], permitted_project, request)
        if _pipeline_location(inputs, lambda url: request("GET", url), profile) != plan.run_location:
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
        with cloud_reader(READ_ONLY) as get:
            current = _service_template(inputs, plan.run_location, get)
        if json.dumps(_release_manifest(
            current, inputs, plan.revision, canary=bool(plan.progressive_delivery),
        ), sort_keys=True) != plan.manifest_json:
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
