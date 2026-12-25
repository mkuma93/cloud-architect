"""Record authenticated Cloud Deploy notifications for the configured application."""

import os
import re
from collections.abc import Callable
from pathlib import Path

import google.auth
from fastapi import FastAPI, Header, HTTPException
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2 import id_token
from requests import RequestException

from .deployment_agent import CLOUD_DEPLOY_API, PART, rollout_phase_status
from .deployment_config import DeploymentProfile, load_deployment_profiles
from .record_store import CloudRequestError, GCSRecordStore

ROLLOUT = rf"projects/{PART}/locations/{PART}/deliveryPipelines/{PART}/releases/{PART}/rollouts/{PART}"
app = FastAPI(title="CloudArchitect rollout events")


def _rollout_name(attributes: dict) -> str:
    name = attributes.get("Rollout") or attributes.get("Resource", "")
    kind = attributes.get("ResourceType")
    if kind == "JobRun" and isinstance(name, str):
        name, _, _ = name.partition("/jobRuns/")
    return name if isinstance(name, str) and re.fullmatch(ROLLOUT, name) else ""


def record_rollout_event(
    profile: DeploymentProfile, event: dict, store: GCSRecordStore, request: Callable[..., dict],
) -> dict:
    message = event.get("message")
    if not isinstance(message, dict) or not isinstance(attributes := message.get("attributes"), dict):
        raise TypeError("Expected a Pub/Sub message with attributes.")
    name = _rollout_name(attributes)
    if not name:
        return {"outcome": "ignored"}
    _, project, _, region, _, pipeline, _, release_id, _, rollout_id = name.split("/")
    if (
        project not in {profile.project, profile.project_number}
        or (region, pipeline) != (profile.region, profile.pipeline)
    ):
        return {"outcome": "ignored"}
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", message_id := str(message.get("messageId") or "")):
        raise ValueError("Expected a valid Pub/Sub message ID.")
    release_name = f"{profile.pipeline_name}/releases/{release_id}"
    name = f"{release_name}/rollouts/{rollout_id}"
    key = f"{store.prefix}/notifications/{profile.project_number}/{region}/{pipeline}/{release_id}/{rollout_id}/{message_id}.json"
    if prior := store.get(key):
        return prior

    rollout = request("GET", f"{CLOUD_DEPLOY_API}/{name}")
    if rollout.get("targetId") != profile.pipeline:
        return {"outcome": "ignored"}
    release = request("GET", f"{CLOUD_DEPLOY_API}/{release_name}")
    rendered = release.get("targetRenders", {}).get(profile.pipeline, {}).get("metadata", {}).get("cloudRun", {})
    revision = rendered.get("revision", "")
    allowed = (
        f"projects/{profile.project}/locations/{region}/services/{profile.cloud_run_service}/revisions/",
        f"projects/{profile.project_number}/locations/{region}/services/{profile.cloud_run_service}/revisions/",
    )
    state = rollout.get("state", "UNKNOWN")
    if revision and (not revision.startswith(allowed) or not re.fullmatch(PART, revision.rsplit("/", 1)[-1])):
        return {"outcome": "ignored"}
    result = {
        "outcome": "recorded", "rollout": name, "state": state, "expected_revision": revision,
        "phases": rollout_phase_status(rollout),
        "automation": rollout.get("metadata", {}).get("automation", {}),
        "action": attributes.get("Action"), "message_id": message_id,
    }
    if state == "SUCCEEDED" and revision:
        record = request("GET", f"https://run.googleapis.com/v2/{revision}")
        result["revision_ready"] = record.get("name", "").split("/", 2)[-1] == revision.split("/", 2)[-1] and any(
            c.get("type") == "Ready" and c.get("state") == "CONDITION_SUCCEEDED" for c in record.get("conditions", [])
        )
    elif state == "SUCCEEDED":
        result["verification_note"] = "Cloud Deploy did not provide a rendered Cloud Run revision."
    if failure := rollout.get("deployFailureCause") or rollout.get("failureReason"):
        result["failure_reason"] = failure
    try:
        store.create(key, result)
    except CloudRequestError as exc:
        if exc.status != 412:
            raise
        winner = store.get(key)
        if winner is None:
            raise
        return winner
    return result


@app.post("/pubsub/cloud-deploy")
def receive_event(event: dict, authorization: str = Header(default="")) -> dict:
    audience = os.getenv("CLOUDARCHITECT_EVENT_AUDIENCE")
    principal = os.getenv("CLOUDARCHITECT_EVENT_PUSH_ACCOUNT")
    if not (audience and principal):
        raise HTTPException(503, "Configure the expected Pub/Sub audience and service account.")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "A Pub/Sub identity token is required.")
    try:
        claims = id_token.verify_oauth2_token(token, Request(), audience)
    except (ValueError, GoogleAuthError) as exc:
        raise HTTPException(401, "Could not authenticate this Pub/Sub delivery.") from exc
    if claims.get("email") != principal or claims.get("email_verified") is not True:
        raise HTTPException(403, "Unexpected Pub/Sub delivery identity.")

    try:
        profiles = load_deployment_profiles(Path.cwd())
        profile, = [
            item for item in profiles if (item.project, item.application) ==
            (os.getenv("CLOUDARCHITECT_EVENT_PROJECT"), os.getenv("CLOUDARCHITECT_EVENT_APPLICATION"))
        ]
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        with AuthorizedSession(credentials) as session:
            def request(method, url, **kwargs):
                try:
                    response = session.request(method, url, timeout=10, allow_redirects=False, **kwargs)
                    response.raise_for_status()
                    return response.json() if response.content else {}
                except (RequestException, GoogleAuthError, ValueError) as exc:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    raise CloudRequestError("Monitoring request failed.", status) from exc

            store = GCSRecordStore(
                os.environ["CLOUDARCHITECT_EVENT_BUCKET"], profile.project_number, profile.application,
                os.getenv("ASSESSMENT_VERSION", "v1"), request,
            )
            bucket = request("GET", f"https://storage.googleapis.com/storage/v1/b/{store.bucket}")
            if str(bucket.get("projectNumber")) != profile.project_number:
                raise ValueError("Monitoring records must stay in the configured deployment project.")
            result = record_rollout_event(profile, event, store, request)
            return {"outcome": result["outcome"]}
    except TypeError as exc:
        raise HTTPException(400, "Malformed Pub/Sub message.") from exc
    except (OSError, KeyError, ValueError, CloudRequestError, GoogleAuthError) as exc:
        raise HTTPException(503, "Could not record the rollout event.") from exc
