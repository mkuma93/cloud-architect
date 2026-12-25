"""Read administrator-managed Cloud Run deployment profiles."""

import os
import tomllib
from hashlib import sha256
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from .progressive_delivery import ProgressiveDelivery

Name = Annotated[str, StringConstraints(pattern=r"^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$")]
ProjectNumber = Annotated[str, StringConstraints(pattern=r"^[0-9]+$")]
ServiceAccount = Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com$")]
Bucket = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")]


class DeploymentProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    application: Name
    project: Name
    project_number: ProjectNumber
    region: Name
    pipeline: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,61}[a-z0-9]$")]
    cloud_run_service: Annotated[str, StringConstraints(pattern=r"^[a-z](?:[a-z0-9-]{0,43}[a-z0-9])?$")]
    artifact_bucket: Bucket
    artifact_repository: Name
    image_name: Name
    terraform_state_bucket: Bucket | None = None
    progressive_delivery: ProgressiveDelivery | None = None
    deployer: ServiceAccount
    builder: ServiceAccount
    runner: ServiceAccount
    runtime: ServiceAccount
    approver: ServiceAccount | None = None
    api_executor: ServiceAccount | None = None

    @model_validator(mode="after")
    def separate_execution_identities(self):
        identities = [self.deployer, self.builder, self.runner, self.runtime, self.approver, self.api_executor]
        if policy := self.progressive_delivery:
            identities.append(policy.automation_account)
            if any(path.split("/")[1] not in {self.project, self.project_number} for path in policy.alert_policies):
                raise ValueError("Canary alert policies must belong to the deployment project.")
        configured = [identity for identity in identities if identity]
        if len(set(configured)) != len(configured):
            raise ValueError("Each configured deployment role needs a separate service account within a profile.")
        if not self.builder.endswith(f"@{self.project}.iam.gserviceaccount.com"):
            raise ValueError("The build account must belong to the deployment project.")
        if self.terraform_state_bucket == self.artifact_bucket:
            raise ValueError("Use a separate bucket for Terraform state.")
        return self

    @property
    def label(self) -> str:
        return f"{self.application} · {self.project} · {self.region}"

    @property
    def id(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()

    @property
    def pipeline_name(self) -> str:
        return f"projects/{self.project}/locations/{self.region}/deliveryPipelines/{self.pipeline}"

    @property
    def image_path(self) -> str:
        return f"{self.region}-docker.pkg.dev/{self.project}/{self.artifact_repository}/{self.image_name}"


class DeploymentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profiles: list[DeploymentProfile]

    @model_validator(mode="after")
    def unique_applications(self):
        keys = {(profile.project, profile.application) for profile in self.profiles}
        if not self.profiles or len(keys) != len(self.profiles):
            raise ValueError("Configure at least one profile with a unique project and application pair.")
        return self


def load_deployment_profiles(workspace: Path) -> list[DeploymentProfile]:
    configured = os.getenv("CLOUDARCHITECT_DEPLOYMENT_CONFIG", "").strip()
    path = Path(configured).expanduser() if configured else workspace / ".streamlit" / "deployments.toml"
    if not configured and not path.exists():
        return []
    with path.open("rb") as config:
        return DeploymentConfig.model_validate(tomllib.load(config)).profiles
