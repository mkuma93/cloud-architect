"""Build Cloud Deploy's native canary, verification, and recovery configuration."""

import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

AUTOMATION_ID = "cloudarchitect-progressive"
VERIFY_TAG = "cloudarchitect-canary"
STABLE_VERIFY_TAG = "cloudarchitect-stable"
PinnedImage = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9._:/-]*@sha256:[a-f0-9]{64}$")]
Account = Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com$")]
AlertPolicy = Annotated[str, StringConstraints(pattern=r"^projects/[a-z0-9-]+/alertPolicies/[0-9]+$")]


class ProgressiveDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    percentages: Annotated[tuple[Annotated[int, Field(ge=1, le=99)], ...], Field(min_length=1, max_length=8)]
    verification_image: PinnedImage
    verification_path: Annotated[str, StringConstraints(pattern=r"^/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]*$")] = "/"
    alert_policies: Annotated[tuple[AlertPolicy, ...], Field(min_length=1, max_length=8)]
    automation_account: Account
    worker_pool: Annotated[str, StringConstraints(pattern=r"^projects/[a-z0-9-]+/locations/[a-z0-9-]+/workerPools/[a-z0-9-]+$")] | None = None
    analysis_seconds: int = Field(default=300, ge=60, le=172800)
    phase_wait_seconds: int = Field(default=0, ge=0, le=1209600)

    @model_validator(mode="after")
    def validate_percentages(self):
        if tuple(sorted(set(self.percentages))) != self.percentages:
            raise ValueError("Canary percentages must be unique and increasing. Cloud Deploy supplies the final 100% phase.")
        if ".." in self.verification_path.split("/"):
            raise ValueError("Use a direct smoke-test path.")
        return self

    def strategy(self) -> dict:
        return {"canary": {
            "runtimeConfig": {"cloudRun": {
                "automaticTrafficControl": True,
                "canaryRevisionTags": [VERIFY_TAG],
                "stableRevisionTags": [STABLE_VERIFY_TAG],
            }},
            "canaryDeployment": {
                "percentages": list(self.percentages),
                "verify": True,
                "analysis": {
                    "duration": f"{self.analysis_seconds}s",
                    "googleCloud": {"alertPolicyChecks": [{"id": "application-health", "alertPolicies": list(self.alert_policies)}]},
                },
            },
        }}

    def execution(self, runner: str, artifact_bucket: str) -> dict:
        pool = {"serviceAccount": runner, "artifactStorage": f"gs://{artifact_bucket}/cloudarchitect/rendered"}
        if self.worker_pool:
            return {"usages": ["RENDER", "DEPLOY", "VERIFY", "ANALYSIS"],
                    "privatePool": {**pool, "workerPool": self.worker_pool}}
        return {"usages": ["RENDER", "DEPLOY", "VERIFY", "ANALYSIS"], "defaultPool": pool}

    def automation(self, pipeline_name: str, target: str) -> dict:
        return {
            "name": f"{pipeline_name}/automations/{AUTOMATION_ID}",
            "serviceAccount": self.automation_account,
            "selector": {"targets": [{"id": target}]},
            "rules": [
                {"advanceRolloutRule": {
                    "id": "advance-verified-phase", "sourcePhases": [f"canary-{p}" for p in self.percentages],
                    "wait": f"{self.phase_wait_seconds}s",
                }},
                {"repairRolloutRule": {"id": "rollback-failed-phase",
                                       "repairPhases": [{"rollback": {
                                           "destinationPhase": "stable", "disableRollbackIfRolloutPending": True,
                                       }}]}},
            ],
        }

    def skaffold_verification(self, revision: str) -> list[dict]:
        return [{
            "name": "verify-cloud-run",
            "container": {
                "name": "verify-cloud-run",
                "image": self.verification_image,
                "env": [
                    {"name": "CLOUDARCHITECT_EXPECTED_REVISION", "value": revision},
                    {"name": "CLOUDARCHITECT_VERIFY_TAG", "value": f"{VERIFY_TAG},{STABLE_VERIFY_TAG}"},
                    {"name": "CLOUDARCHITECT_VERIFY_PATH", "value": self.verification_path},
                ],
            },
        }]


def terraform_blocks(value: dict | list | str | bool | int):
    """Translate the reviewed Cloud Deploy REST fields to Google provider field names."""
    if isinstance(value, dict):
        return {re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower(): terraform_blocks(item) for key, item in value.items()}
    if isinstance(value, list):
        return [terraform_blocks(item) for item in value]
    return value
