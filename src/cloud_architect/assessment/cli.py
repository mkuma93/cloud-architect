"""Run one architecture assessment from the command line."""

import argparse
import json
import os
import sys
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from ..services.workspace import open_workspace
from .deployment_agent import ApprovedDeployment, SubmittedRollout, submit_rollout
from .embeddings import LocalTermEmbedding
from .orchestrator import AssessmentState, build_assessment_agent
from .record_store import CloudRequestError, GCSRecordStore
from .rollout_diagnostics import (
    CloudRunDiagnosticsTools,
    DiagnosticScope,
    diagnose_rollout,
)
from .rollout_monitor import handle_rollout_event
from .rollout_planning import DeploymentRecord, resolve_resource
from .vertex import vertex_reasoner


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace")
    parser.add_argument("--goal", required=True)
    parser.add_argument("--question", default="")
    parser.add_argument("--constraints", default="")
    parser.add_argument("--terraform-plan-json", type=Path, help="Review an operator-exported Terraform plan JSON.")
    parser.add_argument("--model", default=os.environ.get("VERTEX_MODEL"))
    scope_args = parser.add_mutually_exclusive_group()
    scope_args.add_argument("--rollout", help="Explicit monitored resource scope as JSON")
    scope_args.add_argument("--deployment", help="Deployment resource names and observation window as JSON")
    scope_args.add_argument("--submit-approved", help="Operator-approved Cloud Deploy plan as JSON")
    scope_args.add_argument("--watch-rollout", help="Stored rollout record for a rollout event")
    parser.add_argument("--rollout-event", help="Cloud Deploy Pub/Sub message envelope as JSON")
    parser.add_argument("--approve-deployment", action="store_true", help="Authorize the supplied submission")
    args = parser.parse_args()
    if bool(args.submit_approved) != args.approve_deployment:
        parser.error("--submit-approved and --approve-deployment must be supplied together.")
    bucket = os.environ.get("ASSESSMENT_RECORD_BUCKET")
    if args.watch_rollout and not args.rollout_event:
        parser.error("--watch-rollout requires --rollout-event.")
    if args.rollout_event and (args.submit_approved or args.rollout or args.deployment):
        parser.error("A rollout event cannot be combined with submission or direct diagnostics.")
    if args.rollout_event and not (args.watch_rollout or bucket):
        parser.error("Supply a stored rollout record or configure ASSESSMENT_RECORD_BUCKET.")
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if not project or not args.model:
        parser.error("Set GOOGLE_CLOUD_PROJECT and VERTEX_MODEL, or supply --model.")
    try:
        workspace = open_workspace(args.workspace, args.goal, args.constraints)
        rollout = TypeAdapter(DiagnosticScope).validate_json(args.rollout) if args.rollout else None
        deployment = DeploymentRecord.model_validate_json(args.deployment) if args.deployment else None
        plan = ApprovedDeployment.model_validate_json(args.submit_approved) if args.submit_approved else None
        submitted = SubmittedRollout.model_validate_json(args.watch_rollout) if args.watch_rollout else None
        event = json.loads(args.rollout_event) if args.rollout_event else None
        if args.rollout_event and not isinstance(event, dict):
            raise ValueError("The Pub/Sub event envelope must be a JSON object.")
    except ValueError as exc:
        parser.error(str(exc))

    with ExitStack() as stack:
        reason = stack.enter_context(vertex_reasoner(
            project, os.environ.get("GOOGLE_CLOUD_LOCATION", "global"), args.model,
        ))

        state: AssessmentState = {"workspace": workspace, "question": args.question.strip()}
        if args.terraform_plan_json is not None:
            state["terraform_plan_path"] = args.terraform_plan_json
        diagnostics = None
        store = None
        if rollout is not None or deployment is not None or plan is not None or event is not None or bucket:
            from google.auth import default
            from google.auth.exceptions import GoogleAuthError
            from google.auth.transport.requests import AuthorizedSession
            from requests import RequestException

            try:
                credentials, _ = default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            except GoogleAuthError as exc:
                parser.exit(1, f"Could not load Google Cloud credentials: {exc}\n")
            session = stack.enter_context(AuthorizedSession(credentials))

            def request(method: str, url: str, **kwargs) -> dict:
                try:
                    response = session.request(method, url, timeout=10, **kwargs)
                    response.raise_for_status()
                    return response.json()
                except (GoogleAuthError, RequestException, ValueError) as exc:
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    message = f"Google Cloud API returned HTTP {status}." if status else "Google Cloud request failed."
                    raise CloudRequestError(message, status) from exc

            if bucket:
                try:
                    store = GCSRecordStore(
                        bucket, os.environ.get("ASSESSMENT_TENANT_PROJECT_NUMBER", ""),
                        os.environ.get("ASSESSMENT_APPLICATION", ""),
                        os.environ.get("ASSESSMENT_VERSION", ""), request,
                    )
                    store.require_project(project)
                except (ValueError, RuntimeError) as exc:
                    parser.exit(1, f"Tenant storage could not be configured: {exc}\n")

            tools = CloudRunDiagnosticsTools(request)

            def diagnostics(scope: DiagnosticScope, question: str) -> dict:
                if store:
                    projects = [scope.project] if hasattr(scope, "project") else [
                        resource.project for resource in [scope.target, *scope.dependencies]
                    ]
                    for resource_project in dict.fromkeys(projects):
                        store.require_project(resource_project)
                return diagnose_rollout(scope, question, tools=tools, reason=reason)

            if rollout is not None:
                state["rollout"] = rollout
            if deployment is not None:
                state["deployment"] = deployment

        agent = build_assessment_agent(
            reason=reason, embed_model=LocalTermEmbedding(), diagnose=diagnostics,
        )
        try:
            if plan is not None:
                if store:
                    store.canonical_rollout(f"{plan.release}/rollouts/{plan.rollout_id}")
                    for resource in [plan.expected_revision, *plan.dependency_resources]:
                        store.require_project(resolve_resource(resource)[0].project)
                submitted = submit_rollout(plan, approved=args.approve_deployment, request=request)
                if store:
                    # Preserve the handoff even if storage fails after submission.
                    print(submitted.model_dump_json(), file=sys.stderr, flush=True)
                    uri = store.save_rollout(submitted)
                    print(json.dumps({"rollout": submitted.model_dump(mode="json"), "record_uri": uri}))
                    return
                print(submitted.model_dump_json())
                return
            if event is not None:
                event_key = None
                if store:
                    message = event.get("message", {})
                    if not isinstance(message, dict):
                        raise TypeError("Pub/Sub message must be an object.")
                    attributes = message.get("attributes", {})
                    if not isinstance(attributes, dict):
                        raise TypeError("Pub/Sub message attributes must be an object.")
                    if attributes.get("ResourceType") != "Rollout":
                        print(json.dumps({"outcome": "ignored"}))
                        return
                    name = attributes.get("Resource")
                    message_id = message.get("messageId")
                    if not isinstance(message_id, str) or not message_id:
                        raise ValueError("A stored rollout event requires a Pub/Sub message ID.")
                    if submitted is None:
                        submitted = store.load_rollout(name)
                    if submitted is None:
                        raise ValueError("No rollout record was found for this application and version.")
                    canonical_name = store.canonical_rollout(name)
                    if canonical_name != store.canonical_rollout(submitted.name):
                        raise ValueError("The event does not match the supplied rollout.")
                    for resource in [submitted.expected_revision, *submitted.dependency_resources]:
                        store.require_project(resolve_resource(resource)[0].project)
                    submitted = submitted.model_copy(update={"name": canonical_name})
                    event = {"message": {**message, "attributes": {**attributes, "Resource": canonical_name}}}
                    event_key = store.event_key(submitted, message_id)
                    existing = store.get(event_key)
                    if existing is not None:
                        print(json.dumps(existing, indent=2))
                        return

                def investigate(record: DeploymentRecord) -> dict:
                    return json.loads(agent.invoke({**state, "deployment": record})["report"])

                outcome = handle_rollout_event(
                    submitted, event, request=request, investigate=investigate,
                )
                if store and event_key and "diagnosis_error" not in outcome:
                    try:
                        store.create(event_key, outcome)
                    except CloudRequestError as exc:
                        if exc.status != 412:
                            raise
                        outcome = store.get(event_key)
                        if outcome is None:
                            raise
                print(json.dumps(outcome, indent=2))
                return
            result = agent.invoke(state)
            report = result["report"]
            if store:
                assessment_id = str(uuid4())
                day = datetime.now(UTC).date().isoformat()
                payload = {**json.loads(report), "assessment_id": assessment_id}
                uri = store.create(f"{store.prefix}/{day}/recommendations/{assessment_id}.json", payload)
                report = json.dumps({**payload, "record_uri": uri}, indent=2)
        except (TypeError, ValueError, RuntimeError) as exc:
            parser.exit(1, f"Workflow could not complete: {exc}\n")
    print(report)
