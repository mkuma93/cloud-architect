"""Check workload API prerequisites using read-only Service Usage calls."""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from urllib.parse import urlsplit

from google.auth import default
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession, Request
from requests import RequestException

from .validation import AccessRequirement

PROJECT = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
QDRANT_CLOUD_HOST = re.compile(r"[a-z0-9-]+\.([a-z0-9-]+)\.(aws|gcp|azure)\.cloud\.qdrant\.io")


class CloudReadError(RuntimeError):
    def __init__(self, status: int | None) -> None:
        self.status = status
        super().__init__(f"Cloud read failed (HTTP {status})." if status else "Cloud read failed.")


def _qdrant_location(containers: list[dict]) -> dict:
    # Only retain region and provider labels. Never retain the hostname, URL, or credentials.
    locations = set()
    endpoint_declared = False
    for container in containers:
        for variable in container.get("env", []):
            if variable.get("name") != "QDRANT_URL":
                continue
            endpoint_declared = True
            if not isinstance(variable.get("value"), str):
                continue
            try:
                parsed = urlsplit(variable["value"])
                match = QDRANT_CLOUD_HOST.fullmatch(parsed.hostname or "") if parsed.scheme == "https" else None
            except ValueError:
                continue
            if match:
                locations.add(match.groups())
    if len(locations) > 1:
        return {"basis": "Multiple Qdrant Cloud region labels found in this template"}
    if not locations:
        return {
            "basis": (
                "QDRANT_URL is declared but the template does not expose a recognized Qdrant Cloud region label"
                if endpoint_declared else "No QDRANT_URL environment entry found in this template"
            ),
        }
    region, provider = next(iter(locations))
    return {"region": region, "provider": provider, "basis": "Region label in configured Qdrant Cloud endpoint"}


def check_api_requirements(
    project: str,
    requirements: list[AccessRequirement],
    get: Callable[[str], dict],
) -> dict[str, dict]:
    project = project.strip()
    if not PROJECT.fullmatch(project):
        raise ValueError("Enter a valid workload project ID or number.")
    names = sorted({item.api_service for item in requirements if item.api_service})
    if not names:
        return {}
    try:
        project_path = f"projects/{project}" if project.isdigit() else get(
            f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}"
        ).get("name", "")
        if not re.fullmatch(r"projects/[0-9]+", project_path):
            raise RuntimeError("Could not resolve the workload project number.")
    except RuntimeError as exc:
        return {
            name: {
                "status": "Couldn’t verify",
                "detail": f"Could not look up the application project number. {exc}",
                "next_step": "Check the project ID or enter its numeric project number to skip this lookup.",
            }
            for name in names
        }

    checks = {}
    for name in names:
        endpoint = f"https://serviceusage.googleapis.com/v1/{project_path}/services/{name}"
        try:
            state = get(endpoint).get("state")
            status = {"ENABLED": "Confirmed", "DISABLED": "Missing"}.get(state, "Couldn’t verify")
            checks[name] = {
                "status": status, "detail": f"Service Usage state: {state or 'unknown'}",
                "state": state, "project_number": project_path.split("/", 1)[1],
            }
            if state not in {"ENABLED", "DISABLED"}:
                checks[name]["next_step"] = "Check this API in Google Cloud Console or rerun the check."
            elif state == "DISABLED":
                checks[name]["next_step"] = "Ask the project owner to review whether to enable this API."
        except RuntimeError as exc:
            checks[name] = {
                "status": "Couldn’t verify",
                "detail": f"Service Usage did not return the API’s status. {exc}",
                "next_step": (
                    "For HTTP 403, ask the project owner to confirm that your credentials have "
                    "serviceusage.services.get in this project. Otherwise, confirm the project and API name and retry."
                ),
            }
    return checks


@contextmanager
def cloud_reader(scope: str) -> Iterator[Callable[[str], dict]]:
    credentials, _ = default(scopes=[scope])
    with AuthorizedSession(credentials) as client:
        def get(url: str) -> dict:
            try:
                response = client.get(url, timeout=5, allow_redirects=False)
                response.raise_for_status()
                return response.json()
            except (GoogleAuthError, RequestException, ValueError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                raise CloudReadError(status) from exc

        yield get


def verify_workload_apis(project: str, requirements: list[AccessRequirement]) -> dict[str, dict]:
    with cloud_reader("https://www.googleapis.com/auth/cloud-platform.read-only") as get:
        return check_api_requirements(project, requirements, get)


def check_cloud_run_targets(project: str, targets: list[dict], get: Callable[[str], dict]) -> list[dict]:
    project = project.strip()
    if not PROJECT.fullmatch(project):
        raise ValueError("Enter a valid application project ID or number.")
    results = []
    for target in targets:
        service, region = target.get("service"), target.get("region")
        result = {**target, "checked_project": project, "status": "Couldn’t verify"}
        if not all(isinstance(value, str) and PROJECT.fullmatch(value) for value in (service, region)):
            result["detail"] = "The script does not specify a service name and region we can resolve."
        else:
            path = f"projects/{project}/locations/{region}/services/{service}"
            try:
                current = get(f"https://run.googleapis.com/v2/{path}")
                if not current.get("name"):
                    raise RuntimeError("Cloud Run did not return a service resource.")
                template = current.get("template", {})
                vpc = template.get("vpcAccess", {})
                containers = []
                secret_references = set()
                for container in template.get("containers", [])[:8]:
                    resources = container.get("resources", {})
                    limits = resources.get("limits", {})
                    for variable in container.get("env", []):
                        secret = variable.get("valueSource", {}).get("secretKeyRef", {}).get("secret")
                        if secret:
                            secret_references.add(secret)
                    containers.append({
                        "name": container.get("name"),
                        "cpu": limits.get("cpu"),
                        "memory": limits.get("memory"),
                        "cpu_idle": resources.get("cpuIdle"),
                        "startup_cpu_boost": resources.get("startupCpuBoost"),
                    })
                result.update({
                    "status": "Service found",
                    "checked_at": datetime.now(UTC).isoformat(),
                    "readiness": current.get("terminalCondition", {}).get("state", "Unknown"),
                    "latest_ready_revision": current.get("latestReadyRevision"),
                    "secret_references": sorted(secret_references),
                    "configured_template": {
                        "runtime_service_account": template.get("serviceAccount"),
                        "concurrency": template.get("maxInstanceRequestConcurrency"),
                        "request_timeout": template.get("timeout"),
                        "service_scaling": current.get("scaling", {}),
                        "revision_scaling": template.get("scaling", {}),
                        "vpc_egress": {
                            "configured": bool(vpc),
                            "mode": vpc.get("egress"),
                            "connector": vpc.get("connector"),
                            "interfaces": [
                                {"network": item.get("network"), "subnetwork": item.get("subnetwork")}
                                for item in vpc.get("networkInterfaces", [])[:4]
                            ],
                        },
                        "qdrant_location_hint": _qdrant_location(template.get("containers", [])[:8]),
                        "containers": containers,
                    },
                    "detail": "Cloud Run returned the service in the selected project and region.",
                })
            except RuntimeError as exc:
                result["detail"] = (
                    f"Cloud Run could not confirm this service. {exc} "
                    "For 403, check run.services.get. For 404, confirm the project, region, and service name."
                )
        results.append(result)
    return results


def verify_cloud_run_targets(project: str, targets: list[dict]) -> list[dict]:
    if not targets:
        return []
    with cloud_reader("https://www.googleapis.com/auth/cloud-platform") as get:
        return check_cloud_run_targets(project, targets, get)


def project_binding_status(policy: dict, role: str, member: str) -> dict:
    matches = [
        binding for binding in policy.get("bindings", [])
        if binding.get("role") == role and member in binding.get("members", [])
    ]
    if any(not binding.get("condition") for binding in matches):
        return {"status": "Direct binding found", "detail": "The project policy grants this role to this identity."}
    if matches:
        return {
            "status": "Conditional binding found",
            "detail": "The project policy includes this binding with a condition. The condition was not evaluated.",
        }
    return {
        "status": "No direct binding found",
        "detail": "This role and identity were not paired in the project policy. Inherited and resource grants may apply.",
    }


def verify_project_iam(project: str, requirements: list[AccessRequirement]) -> dict:
    project = project.strip()
    if not PROJECT.fullmatch(project):
        raise ValueError("Enter a valid application project ID or number.")
    credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform.read-only"])
    try:
        credentials.refresh(Request())
    except GoogleAuthError:
        return {"authentication": "Couldn’t refresh Google Cloud credentials", "roles": {}}
    result = {"authentication": "Google Cloud credentials refreshed", "roles": {}}
    pairs = {
        (item.iam_role, item.iam_member) for item in requirements
        if item.kind == "iam" and item.iam_scope == "project" and item.iam_role and item.iam_member
    }
    if not pairs:
        return result
    try:
        with AuthorizedSession(credentials) as client:
            response = client.post(
                f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}:getIamPolicy",
                json={"options": {"requestedPolicyVersion": 3}},
                timeout=8, allow_redirects=False,
            )
            response.raise_for_status()
            policy = response.json()
    except (GoogleAuthError, RequestException, ValueError):
        result["roles"] = {
            f"{role} | {member}": {
                "status": "Couldn’t verify",
                "detail": "The project policy could not be read. Confirm project access and resourcemanager.projects.getIamPolicy.",
            }
            for role, member in pairs
        }
    else:
        result["roles"] = {
            f"{role} | {member}": project_binding_status(policy, role, member) for role, member in pairs
        }
    return result
