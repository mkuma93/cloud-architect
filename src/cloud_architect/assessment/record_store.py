"""Persist assessment and rollout handoff records in an existing GCS bucket."""

import json
import re
from collections.abc import Callable
from hashlib import sha256
from urllib.parse import quote

from pydantic import TypeAdapter

from .deployment_agent import RolloutName, SubmittedRollout


class CloudRequestError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GCSRecordStore:
    def __init__(
        self, bucket: str, tenant_project_number: str, application: str, version: str,
        request: Callable[..., dict],
    ) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", bucket):
            raise ValueError("Specify an existing GCS bucket name without gs://.")
        self.bucket = bucket
        if not re.fullmatch(r"[0-9]+", tenant_project_number):
            raise ValueError("Set the trusted tenant's Google Cloud project number.")
        self.tenant_project_number = tenant_project_number
        for segment in (application, version):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}", segment):
                raise ValueError("Application and version must be valid storage key segments.")
        self.prefix = f"cloud-architect/{application}/{version}"
        self.request = request

    def create(self, key: str, payload: dict) -> str:
        self.request(
            "POST", f"https://storage.googleapis.com/upload/storage/v1/b/{self.bucket}/o",
            params={"uploadType": "media", "name": key, "ifGenerationMatch": "0"},
            headers={"Content-Type": "application/json"}, data=json.dumps(payload),
        )
        return f"gs://{self.bucket}/{key}"

    def get(self, key: str) -> dict | None:
        try:
            return self.request(
                "GET", f"https://storage.googleapis.com/storage/v1/b/{self.bucket}/o/{quote(key, safe='')}",
                params={"alt": "media"},
            )
        except CloudRequestError as exc:
            if exc.status != 404:
                raise
            return None

    def canonical_rollout(self, name: str) -> str:
        name = TypeAdapter(RolloutName).validate_python(name)
        _, project, suffix = name.split("/", 2)
        self.require_project(project)
        return f"projects/{self.tenant_project_number}/{suffix}"

    def require_project(self, project: str) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", project):
            raise ValueError("Invalid Google Cloud project identifier.")
        expected = f"projects/{self.tenant_project_number}"
        actual = f"projects/{project}"
        if not project.isdigit():
            actual = self.request(
                "GET", f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}",
            ).get("name")
        if actual != expected:
            raise ValueError("The resource belongs to a different tenant project.")

    def rollout_key(self, name: str) -> str:
        return f"{self.prefix}/rollout-index/{name}.json"

    def save_rollout(self, rollout: SubmittedRollout) -> str:
        name = self.canonical_rollout(rollout.name)
        payload = rollout.model_copy(update={"name": name}).model_dump(mode="json")
        key = f"{self.prefix}/{rollout.submitted_at.date().isoformat()}/rollouts/{name}.json"
        uri = self.create_once(key, payload)
        self.create_once(self.rollout_key(name), {"object": key})
        return uri

    def load_rollout(self, name: str) -> SubmittedRollout | None:
        canonical = self.canonical_rollout(name)
        index = self.get(self.rollout_key(canonical))
        if index is None:
            return None
        key = index.get("object", "")
        expected = rf"{re.escape(self.prefix)}/\d{{4}}-\d{{2}}-\d{{2}}/rollouts/{re.escape(canonical)}\.json"
        if not isinstance(key, str) or not re.fullmatch(expected, key):
            raise ValueError("Saved rollout pointer is outside the application and version scope.")
        payload = self.get(key)
        if payload is None:
            raise RuntimeError("The indexed rollout record is missing.")
        rollout = SubmittedRollout.model_validate(payload)
        if rollout.name != canonical:
            raise ValueError("Saved rollout name does not match the event.")
        return rollout

    def event_key(self, rollout: SubmittedRollout, message_id: str) -> str:
        digest = sha256(message_id.encode()).hexdigest()
        day = rollout.submitted_at.date().isoformat()
        return f"{self.prefix}/{day}/events/{rollout.name}/{digest}.json"

    def create_once(self, key: str, payload: dict) -> str:
        try:
            return self.create(key, payload)
        except CloudRequestError as exc:
            if exc.status != 412 or self.get(key) != payload:
                raise
            return f"gs://{self.bucket}/{key}"
