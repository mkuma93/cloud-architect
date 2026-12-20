"""Check the assessment identity and its project-scoped read permissions."""

from collections.abc import Callable

from google.auth import default
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from requests import RequestException

from .access_checks import PROJECT

PROJECT_CHECKS = {
    "Read project metadata": "resourcemanager.projects.get",
    "Inspect API enablement": "serviceusage.services.get",
    "Read project IAM policy": "resourcemanager.projects.getIamPolicy",
    "Read Cloud Run services": "run.services.get",
    "Read logs": "logging.logEntries.list",
    "Read monitoring metrics": "monitoring.timeSeries.list",
}


def project_permissions(project: str, post: Callable[..., dict]) -> list[dict]:
    if not PROJECT.fullmatch(project):
        raise ValueError("Enter a valid application project ID or number.")
    try:
        response = post(
            f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}:testIamPermissions",
            json={"permissions": list(PROJECT_CHECKS.values())},
        )
        granted = set(response.get("permissions", []))
    except RuntimeError as exc:
        return [
            {"Check": label, "Permission": permission, "Status": "Couldn’t verify", "Detail": str(exc)}
            for label, permission in PROJECT_CHECKS.items()
        ]
    return [
        {
            "Check": label, "Permission": permission,
            "Status": "Granted on project" if permission in granted else "Not returned for project",
            "Detail": "" if permission in granted else "Confirm the project and ask its owner to review this permission.",
        }
        for label, permission in PROJECT_CHECKS.items()
    ]


def run_access_preflight(project: str) -> dict:
    project = project.strip()
    if not PROJECT.fullmatch(project):
        raise ValueError("Enter a valid application project ID or number.")
    credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    with AuthorizedSession(credentials) as session:
        def post(url: str, **kwargs) -> dict:
            try:
                response = session.post(url, timeout=8, allow_redirects=False, **kwargs)
                response.raise_for_status()
                return response.json()
            except GoogleAuthError as exc:
                raise RuntimeError("Google Cloud credentials could not authenticate or impersonate the account.") from exc
            except (RequestException, ValueError) as exc:
                status = getattr(getattr(exc, "response", None), "status_code", None)
                detail = f"Permission test returned HTTP {status}." if status else "Permission test did not complete."
                raise RuntimeError(detail) from exc

        checks = project_permissions(project, post)
    email = getattr(credentials, "service_account_email", None)
    account = email if isinstance(email, str) and "@" in email else None
    return {
        "project": project,
        "identity": account or "Application Default Credentials (principal email unavailable)",
        "service_account": account is not None,
        "checks": checks,
    }
