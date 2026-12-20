"""Handle Cloud Deploy rollout notifications with deterministic readiness checks."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from .deployment_agent import CLOUD_DEPLOY_API, SubmittedRollout
from .rollout_planning import DeploymentRecord

FAILED = {"FAILED", "APPROVAL_REJECTED", "CANCELLED", "HALTED"}


def handle_rollout_event(
    rollout: SubmittedRollout,
    event: dict,
    *,
    request: Callable[..., dict],
    investigate: Callable[[DeploymentRecord], dict],
) -> dict:
    """React to one Pub/Sub notification and read current Cloud Deploy state."""
    message = event.get("message", {})
    if not isinstance(message, dict):
        raise TypeError("Pub/Sub message must be an object.")
    attributes = message.get("attributes", {})
    if not isinstance(attributes, dict):
        raise TypeError("Pub/Sub message attributes must be an object.")
    resource = attributes.get("Resource", "")
    result = {"message_id": message.get("messageId"), "outcome": "ignored"}
    if attributes.get("ResourceType") != "Rollout" or not isinstance(resource, str):
        return result
    # Notifications can use a project number even if the request used a project ID.
    if resource.split("/", 2)[-1] != rollout.name.split("/", 2)[-1]:
        return result
    status = request("GET", f"{CLOUD_DEPLOY_API}/{rollout.name}")
    if resource not in {rollout.name, status.get("name")} or status.get("targetId") != rollout.target_id:
        return result
    state = status.get("state", "UNKNOWN")
    result["pipeline_state"] = state
    if state not in FAILED | {"SUCCEEDED"}:
        return {**result, "outcome": "pending"}

    observed_revision = None
    outcome = "inconclusive"
    if state in FAILED:
        outcome, detail = "fail", f"Cloud Deploy reported {state}."
    else:
        revision = request("GET", f"https://run.googleapis.com/v2/{rollout.expected_revision}")
        detail = "The expected revision could not be confirmed ready for this rollout."
        if revision.get("name") == rollout.expected_revision and _created_during_rollout(
            revision, status, rollout.submitted_at,
        ):
            observed_revision = revision["name"]
            ready = next((c.get("state") for c in revision.get("conditions", [])
                          if c.get("type") == "Ready"), None)
            if ready == "CONDITION_SUCCEEDED":
                outcome, detail = "pass", "Pipeline succeeded and the expected revision is ready."
            elif ready == "CONDITION_FAILED":
                outcome, detail = "fail", "The expected revision failed readiness."

    end = datetime.now(UTC)
    start = max(rollout.submitted_at, end - timedelta(hours=24))
    if start >= end:
        raise ValueError("The rollout submission time must precede the observation time.")
    record = DeploymentRecord(
        target_resource=rollout.expected_revision,
        observed_target_resource=observed_revision,
        dependency_resources=rollout.dependency_resources,
        start=start,
        end=end,
    )
    result = {
        **result,
        "outcome": outcome, "pipeline_state": state, "detail": detail,
        "rollout": rollout.model_dump(mode="json"), "deployment": record.model_dump(mode="json"),
    }
    if outcome != "pass" and state not in {"APPROVAL_REJECTED", "CANCELLED"}:
        try:
            result["diagnosis"] = investigate(record)
        except (ValueError, RuntimeError) as exc:
            result["diagnosis_error"] = str(exc)
    return result


def _created_during_rollout(revision: dict, status: dict, submitted_at: datetime) -> bool:
    try:
        created = datetime.fromisoformat(revision.get("createTime", ""))
        started = datetime.fromisoformat(status["deployStartTime"]) if status.get(
            "deployStartTime",
        ) else submitted_at
        return created.utcoffset() is not None and created >= started
    except (TypeError, ValueError):
        return False
