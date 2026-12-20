"""Prepare reviewed Cloud Run release artifacts with a scoped deployer and Cloud Build."""

import base64
import io
import tarfile
from hashlib import md5, sha256
from pathlib import Path
from re import fullmatch
from subprocess import CalledProcessError, TimeoutExpired, check_output
from typing import Annotated
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, StringConstraints

from .deployment_agent import (
    DeploymentRequestError,
    deployment_request,
    require_deployment_project,
)

PART = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
STORAGE = "https://storage.googleapis.com/storage/v1"


class ArtifactPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    project: PART
    region: PART
    bucket: PART
    repository: PART
    image: PART
    source_hash: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]

    @property
    def review_id(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()

    @property
    def image_path(self) -> str:
        return f"{self.region}-docker.pkg.dev/{self.project}/{self.repository}/{self.image}"

    @property
    def tag(self) -> str:
        return f"{self.image_path}:{self.review_id[:16]}"


def snapshot_build_source(folder: str) -> bytes:
    """Package Git-tracked source from HEAD, excluding Git metadata and local edits."""
    root = Path(folder).resolve()
    try:
        prefix = check_output(["git", "rev-parse", "--show-prefix"], cwd=root, text=True, timeout=5).strip()
        tree = f"HEAD:{prefix.rstrip('/')}" if prefix else "HEAD"
        source = check_output(["git", "archive", "--format=tar.gz", tree], cwd=root, timeout=20)
    except (OSError, CalledProcessError, TimeoutExpired) as exc:
        raise ValueError("Choose a workspace with a committed Git revision and a root Dockerfile.") from exc
    if len(source) > 32 * 1024 * 1024:
        raise ValueError("The committed build source exceeds the 32 MiB upload limit.")
    with tarfile.open(fileobj=io.BytesIO(source), mode="r:gz") as archive:
        files = archive.getmembers()
        if not any(file.name == "Dockerfile" and file.isfile() for file in files):
            raise ValueError("The committed workspace needs a root Dockerfile.")
        if any(not (file.isfile() or file.isdir()) for file in files):
            raise ValueError("The build snapshot contains links or unsupported file types.")
    return source


def _ensure_resource(request, url, create_url, body, *, params=None):
    try:
        return request("GET", url)
    except DeploymentRequestError as exc:
        if exc.status != 404:
            raise
    try:
        return request("POST", create_url, json=body, params=params)
    except DeploymentRequestError as exc:
        if exc.status != 409:
            raise
        return request("GET", url)


def submit_artifact_build(plan, source, confirmation, executor, project_number, build_account):
    if confirmation != plan.review_id or sha256(source).hexdigest() != plan.source_hash:
        raise ValueError("Approve the exact artifact plan and committed source snapshot.")
    if build_account == executor or not build_account.endswith(f"@{plan.project}.iam.gserviceaccount.com"):
        raise ValueError("Configure a dedicated Cloud Build service account in the deployment project.")
    with deployment_request(executor, project_number) as request:
        require_deployment_project(plan.project, project_number, request)
        bucket = _ensure_resource(
            request, f"{STORAGE}/b/{plan.bucket}", f"{STORAGE}/b",
            {"name": plan.bucket, "location": plan.region, "iamConfiguration": {
                "uniformBucketLevelAccess": {"enabled": True}, "publicAccessPrevention": "enforced",
            }}, params={"project": plan.project},
        )
        if str(bucket.get("projectNumber")) != project_number or bucket.get("location", "").lower() != plan.region:
            raise ValueError("The bucket must belong to the permitted project and match the deployment region.")
        parent = f"projects/{plan.project}/locations/{plan.region}"
        repositories = f"https://artifactregistry.googleapis.com/v1/{parent}/repositories"
        repo = _ensure_resource(
            request, f"{repositories}/{plan.repository}", repositories,
            {"format": "DOCKER"}, params={"repositoryId": plan.repository},
        )
        if repo.get("name", "").startswith("projects/") and "/operations/" in repo["name"]:
            if repo.get("error"):
                raise RuntimeError("Artifact Registry repository creation failed.")
            return None, None
        if repo.get("format") != "DOCKER":
            raise ValueError("The selected Artifact Registry repository must use Docker format.")
        try:
            tag = request("GET", f"{repositories}/{plan.repository}/packages/{plan.image}/tags/"
                          f"{plan.review_id[:16]}")
        except DeploymentRequestError as exc:
            if exc.status != 404:
                raise
        else:
            digest = tag.get("version", "").rsplit("/", 1)[-1]
            if not fullmatch(r"sha256:[a-f0-9]{64}", digest):
                raise RuntimeError("Artifact Registry returned no valid digest for the reviewed tag.")
            return None, f"{plan.image_path}@{digest}"
        object_name = f"cloudarchitect/builds/{plan.source_hash}.tar.gz"
        try:
            request("POST", f"https://storage.googleapis.com/upload/storage/v1/b/{plan.bucket}/o",
                    params={"uploadType": "media", "name": object_name, "ifGenerationMatch": "0"},
                    data=source, headers={"Content-Type": "application/gzip"})
        except DeploymentRequestError as exc:
            if exc.status != 412:
                raise
        obj = request("GET", f"{STORAGE}/b/{plan.bucket}/o/{quote(object_name, safe='')}")
        upload_checksum = base64.b64encode(md5(source, usedforsecurity=False).digest()).decode()
        if obj.get("md5Hash") != upload_checksum:
            raise RuntimeError("The stored build source differs from the reviewed snapshot.")
        if not obj.get("generation"):
            raise RuntimeError("The build source object has no verified generation.")
        result = request("POST", f"https://cloudbuild.googleapis.com/v1/{parent}/builds", json={
            "serviceAccount": f"projects/{plan.project}/serviceAccounts/{build_account}",
            "source": {"storageSource": {"bucket": plan.bucket, "object": object_name,
                                         "generation": obj["generation"]}},
            "steps": [{"name": "gcr.io/cloud-builders/docker", "args": ["build", "-t", plan.tag, "."]}],
            "images": [plan.tag],
            "options": {"logging": "CLOUD_LOGGING_ONLY"},
        })
        if not (build_id := result.get("metadata", {}).get("build", {}).get("id")):
            raise RuntimeError("Cloud Build returned no build ID. Check build history before retrying.")
        return build_id, None


def check_artifact_build(plan, build_id, executor, project_number):
    if not fullmatch(r"[a-f0-9-]{36}", build_id):
        raise ValueError("Invalid Cloud Build ID.")
    with deployment_request(executor, project_number) as request:
        require_deployment_project(plan.project, project_number, request)
        build = request("GET", f"https://cloudbuild.googleapis.com/v1/projects/{plan.project}"
                        f"/locations/{plan.region}/builds/{build_id}")
    status = build.get("status", "UNKNOWN")
    if status != "SUCCESS":
        return status, None
    for image in build.get("results", {}).get("images", []):
        digest = image.get("digest", "")
        if image.get("name") == plan.tag and fullmatch(r"sha256:[a-f0-9]{64}", digest):
            return status, f"{plan.image_path}@{digest}"
    raise RuntimeError("Cloud Build succeeded but returned no digest for the reviewed image.")
