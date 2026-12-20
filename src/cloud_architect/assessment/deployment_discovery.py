"""Read existing Cloud Deploy releases and their recorded target IDs."""

import re
from collections.abc import Callable
from urllib.parse import urlencode

from pydantic import TypeAdapter

from .access_checks import check_api_requirements, cloud_reader
from .deployment_agent import CLOUD_DEPLOY_API, PART, ReleaseName
from .rollout_planning import resolve_resource
from .validation import AccessRequirement

PIPELINE = rf"projects/{PART}/locations/{PART}/deliveryPipelines/{PART}"
READ_ONLY = "https://www.googleapis.com/auth/cloud-platform.read-only"
CLOUD_DEPLOY_REQUIREMENT = AccessRequirement(
    kind="api",
    resource="Cloud Deploy",
    identity="Assessment credentials",
    access_needed="Read existing delivery pipelines",
    rationale="Find eligible releases for the deployment review",
    api_service="clouddeploy.googleapis.com",
    evidence=[],
)


class CloudDeployDisabled(RuntimeError):
    def __init__(self, project: str, check: dict) -> None:
        super().__init__(f"The Cloud Deploy API is disabled in {project}.")
        self.verification = {"project": project, "apis": {"clouddeploy.googleapis.com": check}}


def _list(get: Callable[[str], dict], parent: str, collection: str) -> list[dict]:
    items = []
    token = ""
    for _ in range(3):
        query = urlencode({"pageSize": 25, **({"pageToken": token} if token else {})})
        page = get(f"{CLOUD_DEPLOY_API}/{parent}/{collection}?{query}")
        if page.get("unreachable"):
            raise RuntimeError("Cloud Deploy could not reach all locations in this lookup.")
        items.extend(page.get(collection, []))
        token = page.get("nextPageToken")
        if not token:
            return items
    raise RuntimeError("Cloud Deploy returned partial results. The complete resource list could not be verified.")


def discover_delivery_pipelines(project: str, region: str) -> list[str]:
    if not all(re.fullmatch(PART, value) for value in (project, region)):
        raise ValueError("Enter a valid project ID or number and a Cloud Deploy region.")
    parent = f"projects/{project}/locations/{region}"
    with cloud_reader(READ_ONLY) as get:
        try:
            items = _list(get, parent, "deliveryPipelines")
        except RuntimeError as exc:
            if "HTTP 403" not in str(exc):
                raise
            api = check_api_requirements(project, [CLOUD_DEPLOY_REQUIREMENT], get)["clouddeploy.googleapis.com"]
            if api.get("state") == "DISABLED":
                raise CloudDeployDisabled(project, api) from exc
            if api.get("state") == "ENABLED":
                response = getattr(exc.__cause__, "response", None)
                detail = ""
                if response is not None:
                    try:
                        detail = " ".join(response.json()["error"]["message"].split())[:400]
                    except (AttributeError, KeyError, TypeError, ValueError):
                        pass
                raise RuntimeError(
                    f"Cloud Deploy is enabled in {project}. Listing pipelines in {region} returned HTTP 403. "
                    + (f"Google Cloud reported: {detail}" if detail else
                       "Check clouddeploy.deliveryPipelines.list for the assessment identity.")
                ) from exc
            raise RuntimeError(
                f"Listing pipelines returned HTTP 403, and the API state could not be verified in {project}. "
                f"{api['detail']} Ask the project owner to check API enablement and pipeline read access."
            ) from exc
    return [
        name for item in items
        if (name := item.get("name")) and re.fullmatch(PIPELINE, name)
        and name.split("/")[3] == region and not item.get("suspended")
    ]


def discover_ready_releases(pipeline: str) -> dict[str, list[str]]:
    if not re.fullmatch(PIPELINE, pipeline):
        raise ValueError("Choose a Cloud Deploy delivery pipeline.")
    with cloud_reader(READ_ONLY) as get:
        items = _list(get, pipeline, "releases")
    releases = {}
    for release in items:
        name = release.get("name", "")
        if not re.fullmatch(rf"{re.escape(pipeline)}/releases/{PART}", name):
            continue
        if release.get("abandoned") or release.get("renderState") != "SUCCEEDED":
            continue
        cloud_run_targets = {
            target.get("targetId") or target.get("name", "").rsplit("/", 1)[-1]
            for target in release.get("targetSnapshots", []) if "run" in target
        }
        targets = [
            target for target, render in release.get("targetRenders", {}).items()
            if target in cloud_run_targets and re.fullmatch(PART, target)
            and render.get("renderingState") == "SUCCEEDED"
        ]
        if targets:
            releases[name] = sorted(targets)
    return releases


def read_rendered_cloud_run_revision(release: str, target: str) -> str:
    release = TypeAdapter(ReleaseName).validate_python(release)
    if not re.fullmatch(PART, target):
        raise ValueError("Select a valid Cloud Deploy target.")
    with cloud_reader(READ_ONLY) as get:
        record = get(f"{CLOUD_DEPLOY_API}/{release}")
    render = record.get("targetRenders", {}).get(target, {})
    if record.get("abandoned") or record.get("renderState") != "SUCCEEDED" or render.get("renderingState") != "SUCCEEDED":
        raise ValueError("This release is not ready for the selected target.")
    revision = render.get("metadata", {}).get("cloudRun", {}).get("revision", "")
    if revision and resolve_resource(revision)[0].resource_type != "cloud_run_revision":
        raise ValueError("Cloud Deploy returned an unexpected Cloud Run revision reference.")
    return revision
