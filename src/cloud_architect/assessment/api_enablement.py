"""Execute explicitly approved API enablement through a dedicated identity."""

import re
from collections.abc import Callable
from hashlib import sha256
from typing import Annotated

from google.auth import default, impersonated_credentials
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from requests import RequestException

from .access_checks import PROJECT
from .validation import ServiceName

ProjectNumber = Annotated[str, StringConstraints(pattern=r"^[0-9]+$")]
EXECUTOR_EMAIL = re.compile(r"[a-z0-9-]+@[a-z0-9.-]+\.iam\.gserviceaccount\.com")
BASE = "https://serviceusage.googleapis.com/v1"
SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class ApiEnablementPlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    project: str
    project_number: ProjectNumber
    executor: str
    services: tuple[ServiceName, ...] = Field(min_length=1, max_length=15)

    @property
    def id(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


def build_api_enablement_plan(
    verification: dict, executor: str, allowed_project_number: str,
) -> ApiEnablementPlan | None:
    project = verification.get("project", "")
    services = tuple(sorted(
        name for name, item in verification.get("apis", {}).items()
        if item.get("status") == "Missing" and item.get("state") == "DISABLED"
        and item.get("project_number") == allowed_project_number
    ))
    if not services or not EXECUTOR_EMAIL.fullmatch(executor):
        return None
    if not PROJECT.fullmatch(project):
        return None
    return ApiEnablementPlan(
        project=project, project_number=allowed_project_number, executor=executor, services=services,
    )


def apply_api_enablement(
    plan: ApiEnablementPlan,
    approved_plan_id: str,
    request: Callable[..., dict],
) -> dict:
    if approved_plan_id != plan.id:
        raise ValueError("Approval must match the exact API enablement plan.")
    parent = f"projects/{plan.project_number}"
    service_urls = {name: f"{BASE}/{parent}/services/{name}" for name in plan.services}
    pending = []
    for name, url in service_urls.items():
        state = request("GET", url).get("state")
        if state == "DISABLED":
            pending.append(name)
        elif state != "ENABLED":
            raise RuntimeError(f"Current enablement is unknown for {name}. The plan was not submitted.")
    operation = None
    if pending:
        response = request(
            "POST", f"{BASE}/{parent}/services:batchEnable", json={"serviceIds": pending},
        )
        if response.get("error"):
            raise RuntimeError("Google Cloud rejected API enablement. Recheck the project before retrying.")
        operation = response.get("name")
        if not operation:
            raise RuntimeError("Google Cloud did not return an operation ID. Recheck API status before retrying.")
    results = {}
    for name, url in service_urls.items():
        try:
            enabled = request("GET", url).get("state") == "ENABLED"
        except RuntimeError:
            enabled = False
        results[name] = "Enabled (verified)" if enabled else "Submitted — not yet verified"
    return {
        "plan_id": plan.id, "project": plan.project, "project_number": plan.project_number,
        "executor": plan.executor, "operation": operation, "services": results,
    }


def execute_api_enablement(plan: ApiEnablementPlan, approved_plan_id: str) -> dict:
    source, _ = default(scopes=[SCOPE])
    if getattr(source, "service_account_email", None) == plan.executor:
        raise ValueError("Configure a separate execution identity from the assessment account.")
    credentials = impersonated_credentials.Credentials(
        source_credentials=source, target_principal=plan.executor,
        target_scopes=[SCOPE], lifetime=600,
    )
    with AuthorizedSession(credentials) as session:
        def request(method: str, url: str, **kwargs) -> dict:
            try:
                response = session.request(method, url, timeout=10, allow_redirects=False, **kwargs)
                response.raise_for_status()
                return response.json()
            except (GoogleAuthError, RequestException, ValueError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                detail = f"Service Usage returned HTTP {status}." if status else "The Google Cloud request failed."
                raise RuntimeError(detail) from exc

        return apply_api_enablement(plan, approved_plan_id, request)
