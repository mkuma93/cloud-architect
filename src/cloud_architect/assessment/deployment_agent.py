"""Submit an explicitly approved rollout for an existing Cloud Deploy release."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from re import fullmatch
from typing import Annotated
from uuid import UUID

from google.auth import default, impersonated_credentials
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints
from requests import RequestException

from .access_checks import cloud_reader
from .rollout_diagnostics import Identifier
from .rollout_planning import resolve_resource

PART = r"[a-z0-9][a-z0-9-]{0,99}"
ReleaseName = Annotated[str, StringConstraints(pattern=(
    rf"^projects/{PART}/locations/{PART}/deliveryPipelines/{PART}/releases/{PART}$"
))]
RolloutName = Annotated[str, StringConstraints(pattern=(
    rf"^projects/{PART}/locations/{PART}/deliveryPipelines/{PART}/releases/{PART}/rollouts/{PART}$"
))]
CLOUD_DEPLOY_API = "https://clouddeploy.googleapis.com/v1"


class ApprovedDeployment(BaseModel):
    release: ReleaseName
    rollout_id: Identifier
    target_id: Identifier
    expected_revision: str
    dependency_resources: list[str] = Field(default_factory=list, max_length=3)
    request_id: UUID
    assessment_id: UUID | None = None

    @property
    def review_id(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


class SubmittedRollout(BaseModel):
    name: RolloutName
    operation: str
    target_id: Identifier
    expected_revision: str
    dependency_resources: list[str]
    submitted_at: AwareDatetime
    assessment_id: UUID | None = None


def submit_rollout(
    plan: ApprovedDeployment,
    *,
    approved: bool,
    request: Callable[..., dict],
) -> SubmittedRollout:
    if approved is not True:
        raise ValueError("Operator approval is required to submit a rollout.")
    target, _ = resolve_resource(plan.expected_revision)
    if target.resource_type != "cloud_run_revision":
        raise ValueError("The deployment adapter requires a named Cloud Run revision.")
    for dependency in plan.dependency_resources:
        resolve_resource(dependency)
    submitted_at = datetime.now(UTC)
    result = request(
        "POST", f"{CLOUD_DEPLOY_API}/{plan.release}/rollouts",
        params={"rolloutId": plan.rollout_id, "requestId": str(plan.request_id)},
        json={"targetId": plan.target_id},
    )
    if not result.get("name") or result.get("error"):
        raise RuntimeError("Cloud Deploy did not return a valid rollout operation.")
    return SubmittedRollout(
        name=f"{plan.release}/rollouts/{plan.rollout_id}",
        operation=result["name"], target_id=plan.target_id,
        expected_revision=plan.expected_revision, dependency_resources=plan.dependency_resources,
        submitted_at=submitted_at,
        assessment_id=plan.assessment_id,
    )


class DeploymentRequestError(RuntimeError):
    def __init__(self, status: int | None, detail: str = "") -> None:
        self.status = status
        message = f"Google Cloud returned HTTP {status}." if status else "The Google Cloud request failed."
        super().__init__(f"{message} {detail}" if detail else message)


@contextmanager
def deployment_request(executor: str, allowed_project_number: str) -> Iterator[Callable[..., dict]]:
    if not fullmatch(r"[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com", executor):
        raise ValueError("Configure a dedicated Cloud Deploy execution service account.")
    if not fullmatch(r"[0-9]+", allowed_project_number):
        raise ValueError("Configure the permitted Cloud Deploy project number.")
    scope = "https://www.googleapis.com/auth/cloud-platform"
    source, _ = default(scopes=[scope])
    if getattr(source, "service_account_email", None) == executor:
        raise ValueError("Use a deployer separate from the assessment identity.")
    credentials = impersonated_credentials.Credentials(
        source_credentials=source, target_principal=executor, target_scopes=[scope], lifetime=600,
    )
    with AuthorizedSession(credentials) as session:
        def request(method: str, url: str, **kwargs) -> dict:
            try:
                return_bytes = kwargs.pop("return_bytes", False)
                response = session.request(method, url, timeout=10, allow_redirects=False, **kwargs)
                response.raise_for_status()
                return response.content if return_bytes else (response.json() if response.content else {})
            except (GoogleAuthError, RequestException, ValueError) as exc:
                failed_response = getattr(exc, "response", None)
                detail = ""
                if failed_response is not None:
                    try:
                        detail = " ".join(failed_response.json()["error"]["message"].split())[:400]
                    except (AttributeError, KeyError, TypeError, ValueError):
                        pass
                raise DeploymentRequestError(getattr(failed_response, "status_code", None), detail) from exc

        yield request


def require_deployment_project(project: str, allowed_project_number: str, request: Callable[..., dict]) -> None:
    name = f"projects/{project}" if project.isdigit() else request(
        "GET", f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}",
    ).get("name")
    if name != f"projects/{allowed_project_number}":
        raise ValueError("The resource is outside the permitted deployment project.")


def submit_reviewed_rollout(
    plan: ApprovedDeployment, confirmation: str, executor: str, allowed_project_number: str,
) -> SubmittedRollout:
    """Submit the reviewed plan using an operator-configured deployment identity."""
    if confirmation != plan.review_id:
        raise ValueError("Deployment confirmation must match the reviewed plan.")
    with deployment_request(executor, allowed_project_number) as request:
        revision, _ = resolve_resource(plan.expected_revision)
        projects = {plan.release.split("/")[1], revision.project}
        projects.update(resolve_resource(name)[0].project for name in plan.dependency_resources)
        for project in projects:
            require_deployment_project(project, allowed_project_number, request)
        return submit_rollout(plan, approved=True, request=request)


def rollout_phase_status(rollout: dict) -> list[dict]:
    rows = []
    for phase in rollout.get("phases", []):
        jobs = phase.get("deploymentJobs", {})
        rows.append({
            "phase": phase.get("id"),
            "state": phase.get("state"),
            "deploy": jobs.get("deployJob", {}).get("state"),
            "verify": jobs.get("verifyJob", {}).get("state"),
            "analysis": jobs.get("analysisJob", {}).get("state"),
        })
    return rows


def read_rollout_status(receipt: SubmittedRollout) -> dict:
    with cloud_reader("https://www.googleapis.com/auth/cloud-platform.read-only") as get:
        rollout = get(f"{CLOUD_DEPLOY_API}/{receipt.name}")
        state = rollout.get("state", "Unknown")
        cloud_run = rollout.get("metadata", {}).get("cloudRun", {})
        actual = cloud_run.get("revision")
        result = {
            "state": state,
            "revision": actual,
            "expected_revision": receipt.expected_revision,
            "verified": False,
            "failure_reason": rollout.get("deployFailureCause") or rollout.get("failureReason"),
            "phases": rollout_phase_status(rollout),
            "automation": rollout.get("metadata", {}).get("automation", {}),
        }
        if (
            state == "SUCCEEDED" and actual
            and actual.rsplit("/", 1)[-1] == receipt.expected_revision.rsplit("/", 1)[-1]
        ):
            revision = get(f"https://run.googleapis.com/v2/{receipt.expected_revision}")
            result["verified"] = any(
                condition.get("type") == "Ready" and condition.get("state") == "CONDITION_SUCCEEDED"
                for condition in revision.get("conditions", [])
            )
        return result


def approve_cloud_deploy_rollout(
    receipt: SubmittedRollout, confirmation: str, approver: str, allowed_project_number: str,
) -> None:
    if confirmation != receipt.name:
        raise ValueError("Approval must match the exact Cloud Deploy rollout.")
    with deployment_request(approver, allowed_project_number) as request:
        require_deployment_project(receipt.name.split("/")[1], allowed_project_number, request)
        url = f"{CLOUD_DEPLOY_API}/{receipt.name}"
        result = request("GET", url)
        if result.get("state") != "PENDING_APPROVAL" or result.get("targetId") != receipt.target_id:
            raise ValueError("The exact rollout is no longer waiting for approval. Check its status again.")
        request("POST", f"{url}:approve", json={"approved": True})
