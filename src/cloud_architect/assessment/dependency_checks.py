"""Read metadata for named workload dependencies without accessing contents."""

import re
from collections.abc import Callable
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
