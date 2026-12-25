"""Read metadata for named workload dependencies without accessing contents."""

import re
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from .access_checks import PROJECT, cloud_reader

KINDS = {
    "bucket": ("Cloud Storage bucket", "storage.buckets.get"),
    "secret": ("Secret Manager secret", "secretmanager.secrets.get"),
    "topic": ("Pub/Sub topic", "pubsub.topics.get"),
}
BUCKET = re.compile(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]")
SECRET = re.compile(r"[A-Za-z0-9_-]{1,255}")
TOPIC = re.compile(r"[A-Za-z][A-Za-z0-9._~+%\-]{2,254}")


def check_dependency_metadata(project: str, names: dict[str, list[str]], get: Callable[[str], dict]) -> list[dict]:
    if not PROJECT.fullmatch(project):
        raise ValueError("Enter a valid application project ID or number.")
    results = []
    for kind, identifiers in names.items():
        label, permission = KINDS[kind]
        for name in list(dict.fromkeys(identifiers))[:8]:
            item = {"kind": label, "name": name, "status": "Couldn’t verify", "permission": permission}
            results.append(item)
            if kind == "bucket" and BUCKET.fullmatch(name):
                url = f"https://storage.googleapis.com/storage/v1/b/{quote(name, safe='')}"
            elif kind == "secret" and SECRET.fullmatch(name):
                url = f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}"
            elif kind == "topic" and TOPIC.fullmatch(name):
                url = f"https://pubsub.googleapis.com/v1/projects/{project}/topics/{quote(name, safe='')}"
            else:
                item["detail"] = "Enter a resource name without a path. Only secrets in the selected project are checked."
                continue
            try:
                metadata = get(url)
                if not metadata.get("name"):
                    raise RuntimeError("The API did not return resource metadata.")
            except RuntimeError as exc:
                item["detail"] = f"{exc} Check the resource name and permission {permission}."
                continue
            item["status"] = "Resource found"
            if kind == "bucket":
                item["configuration"] = {"Location": metadata.get("location"), "Storage class": metadata.get("storageClass")}
            elif kind == "secret":
                replication = metadata.get("replication", {})
                item["configuration"] = {
                    "Replication": "Automatic" if "automatic" in replication else (
                        "User-managed" if "userManaged" in replication else "Unknown"
                    ),
                    "Replica locations": [
                        entry["location"] for entry in replication.get("userManaged", {}).get("replicas", [])
                        if entry.get("location")
                    ],
                }
            else:
                item["configuration"] = {
                    "Topic retention": metadata.get("messageRetentionDuration"),
                    "Allowed storage regions": metadata.get("messageStoragePolicy", {}).get("allowedPersistenceRegions"),
                }
    return results


def verify_dependency_metadata(project: str, names: dict[str, list[str]]) -> list[dict]:
    if not any(names.values()):
        return []
    with cloud_reader("https://www.googleapis.com/auth/cloud-platform") as get:
        return check_dependency_metadata(project.strip(), names, get)


def inspect_project_buckets(project: str, root: Path | None, get: Callable[[str], dict]) -> dict:
    """List project buckets and check policies for buckets referenced by the app."""
    if not PROJECT.fullmatch(project):
        raise ValueError("Enter a valid application project ID or number.")
    endpoint = "https://storage.googleapis.com/storage/v1/b"
    response = get(f"{endpoint}?project={project}&maxResults=100")
    buckets = []
    for item in response.get("items", [])[:100]:
        name = item.get("name", "")
        if not BUCKET.fullmatch(name):
            continue
        access = item.get("iamConfiguration") or {}
        buckets.append({
            "name": name,
            "location": item.get("location"),
            "uniform_bucket_level_access": (access.get("uniformBucketLevelAccess") or {}).get("enabled"),
            "public_access_prevention": access.get("publicAccessPrevention"),
            "workspace_references": [],
            "tenant_path_references": [],
        })
    if root is not None:
        candidates = sorted(root.glob("config*.yaml"))[:24]
        candidates += [root / "deploy" / name for name in (
            "setup_signal_decision_engine.sh", "deploy_cloud_run_api.sh", "deploy_cloud_run_platform.sh",
        )]
        for path in candidates:
            if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                continue
            try:
                with path.open(encoding="utf-8", errors="replace") as handle:
                    lines = handle.read(65536).splitlines()
            except OSError:
                continue
            for bucket in buckets:
                references = bucket["workspace_references"]
                if len(references) >= 8:
                    continue
                matches_bucket = False
                for line_number, line in enumerate(lines, start=1):
                    if re.search(rf"(?<![\w.-]){re.escape(bucket['name'])}(?![\w.-])", line):
                        matches_bucket = True
                        references.append({"file": path.relative_to(root).as_posix(), "line": line_number})
                        if len(references) >= 8:
                            break
                if matches_bucket and path.suffix == ".yaml":
                    tenant_paths = bucket["tenant_path_references"]
                    for line_number, line in enumerate(lines, start=1):
                        if len(tenant_paths) >= 8:
                            break
                        if "tenants/{tenant_id}/" in line and not line.lstrip().startswith("#"):
                            tenant_paths.append({"file": path.relative_to(root).as_posix(), "line": line_number})
    for bucket in [item for item in buckets if item["workspace_references"]][:8]:
        try:
            policy = get(f"{endpoint}/{quote(bucket['name'], safe='')}/iam?optionsRequestedPolicyVersion=3")
        except RuntimeError as exc:
            bucket["iam_status"] = f"Could not read bucket policy: {exc}"
        else:
            bucket["iam_status"] = "Direct bucket policy"
            bucket["direct_bindings"] = policy.get("bindings", [])
    return {"project": project, "buckets": buckets, "truncated": bool(response.get("nextPageToken"))}


def verify_project_buckets(project: str, root: Path | None) -> dict:
    with cloud_reader("https://www.googleapis.com/auth/cloud-platform.read-only") as get:
        return inspect_project_buckets(project, root, get)
