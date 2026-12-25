"""Local user interface for the CloudArchitect AI assessment workflow."""

import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

import streamlit as st
import streamlit.components.v1 as components
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError
from google.genai.errors import APIError
from pydantic import ValidationError

from cloud_architect.assessment import LocalTermEmbedding, build_assessment_agent
from cloud_architect.assessment.access_approval import (
    AccessReviewStore,
    access_admin,
    access_request_text,
    review_base_url,
    send_access_request,
)
from cloud_architect.assessment.access_checks import verify_workload_apis
from cloud_architect.assessment.api_enablement import (
    build_api_enablement_plan,
    execute_api_enablement,
)
from cloud_architect.assessment.cloud_run_release import (
    ReleaseInputs,
    discover_single_release_target,
    list_release_buckets,
    prepare_cloud_run_release,
    read_release_state,
    release_bundle,
    resolve_release_image,
    submit_cloud_run_release,
)
from cloud_architect.assessment.conversation import ConversationReply
from cloud_architect.assessment.deployment_agent import (
    ApprovedDeployment,
    approve_cloud_deploy_rollout,
    read_rollout_status,
    submit_reviewed_rollout,
)
from cloud_architect.assessment.deployment_config import (
    DeploymentProfile,
    load_deployment_profiles,
)
from cloud_architect.assessment.deployment_discovery import (
    CloudDeployDisabled,
    discover_delivery_pipelines,
    discover_ready_releases,
    read_rendered_cloud_run_revision,
)
from cloud_architect.assessment.diagrams import (
    DIAGRAM_TITLES,
    build_archify_specs,
    build_architecture_diagrams,
)
from cloud_architect.assessment.execution_capabilities import execution_capabilities
from cloud_architect.assessment.folder_picker import pick_folder
from cloud_architect.assessment.kubeflow_compiler import (
    PipelineRecipe,
    compile_pipeline,
)
from cloud_architect.assessment.orchestrator import (
    render_archify_view,
    verify_assessment_requirements,
)
from cloud_architect.assessment.preflight import run_access_preflight
from cloud_architect.assessment.prompts import prompt_text
from cloud_architect.assessment.provisioning_agent import (
    PROVISIONING_APIS,
    PipelineRun,
    ProvisioningPlan,
    infrastructure_program,
    provision_reviewed_plan,
    read_compiled_pipeline,
)
from cloud_architect.assessment.release_artifacts import (
    ArtifactPlan,
    check_artifact_build,
    snapshot_build_source,
    submit_artifact_build,
)
from cloud_architect.assessment.rollout_planning import resolve_resource
from cloud_architect.assessment.terraform_provisioning import (
    apply_terraform_plan,
    prepare_terraform_plan,
    terraform_configuration,
)
from cloud_architect.assessment.validation import AccessRequirement
from cloud_architect.assessment.vertex import request_json, vertex_reasoner
from cloud_architect.services.search import read_brave_key_json, search_gcp_docs
from cloud_architect.services.workspace import open_workspace
from cloud_architect.services.workspace_loader import discover_workspace_files

VERTEX_MODELS = ("gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.5-flash-lite")


def format_input_request(request: dict) -> str:
    parts = [request["question"], request["why_it_matters"]]
    if examples := request.get("answer_examples"):
        parts.append("You can reply with " + "; ".join(examples) + ".")
    return "\n\n".join(parts)


def queue_issue_reply(issue_key: str, issue: str, question: str, input_key: str | None = None) -> None:
    message = st.session_state.get(input_key, "").strip() if input_key else f"Guide me through this check: {issue}"
    if message:
        st.session_state["pending_issue_reply"] = (issue_key, issue, question, message)


def show_issue_conversation(issue: str, request: dict | None, placement: str) -> None:
    version = st.session_state.get("proposal_version", 0)
    key = sha256(f"{version}/{issue}".encode()).hexdigest()[:16]
    widget = f"{key}_{placement}"
    reply = st.session_state.get("inline_issue_replies", {}).get(key)
    if reply:
        st.caption("Architecture conversation")
        st.text(reply["answer"])
        request = reply.get("follow_up")
    if not request:
        if not reply:
            st.button(
                "Get help with this requirement", key=f"guide_issue_{widget}",
                on_click=queue_issue_reply, args=(key, issue, ""),
            )
        return
    question = format_input_request(request)
    st.info(question)
    input_key = f"issue_answer_{widget}"
    with st.form(f"issue_reply_{widget}", clear_on_submit=True):
        st.text_input("Your answer", key=input_key)
        st.form_submit_button(
            "Send to conversation", on_click=queue_issue_reply, args=(key, issue, question, input_key),
        )


def run_assessment(
    folder: str, goal: str, question: str, constraints: str, project: str, model: str, *,
    brave_key: str = "", greenfield: bool = False,
    prior_verification: dict | None = None,
    user_inputs: list[str] | None = None,
    user_input_context: dict[str, str] | None = None,
    progress: Callable[[str], None] | None = None,
    resume_state: dict | None = None,
    capture_state: dict | None = None,
) -> dict:
    workspace = open_workspace(folder, goal, constraints, greenfield=greenfield)
    project, model = project.strip(), model.strip()
    if not project:
        raise ValueError("Enter the Google Cloud project you use for Gemini.")
    if not model:
        raise ValueError("Choose a Vertex AI model in the left panel.")
    location = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
    started = monotonic()
    with vertex_reasoner(project, location, model) as reason:
        search = partial(search_gcp_docs, api_key=brave_key.strip()) if brave_key.strip() else search_gcp_docs
        agent = build_assessment_agent(reason=reason, embed_model=LocalTermEmbedding(), search=search)
        inputs = {
            "workspace": workspace, "question": question.strip(), "prior_verification": prior_verification or {},
            "user_inputs": user_inputs or [],
            "user_input_context": user_input_context or {},
        }
        if resume_state is not None:
            if resume_state.get("workspace") != workspace or resume_state.get("question") != inputs["question"]:
                raise ValueError("The paused run belongs to a different workspace or question.")
            inputs = {**resume_state, **inputs, "plan_round": -1, "resuming": True}
            for transient in ("report", "draft", "draft_error"):
                inputs.pop(transient, None)
        if progress is None:
            final_state = agent.invoke(inputs)
            serialized = final_state["report"]
        else:
            messages = {
                "plan_assessment": "Analyzing workspace code and dependencies…",
                "retrieve_workspace": "Checking Google Cloud guidance…",
                "retrieve_documentation": "Preparing the architecture recommendation…",
                "write_assessment": "Validating the recommendation and evidence…",
            }
            serialized = None
            final_state = {}
            for namespace, mode, event in agent.stream(inputs, stream_mode=["updates", "values"], subgraphs=True):
                if mode == "values":
                    if not namespace:
                        final_state = event
                    continue
                for stage, update in event.items():
                    if stage in messages:
                        progress(messages[stage])
                    if update and "report" in update:
                        serialized = update["report"]
            if serialized is None:
                raise RuntimeError("The assessment finished without a validated report.")
    report = json.loads(serialized)
    if capture_state is not None and report.get("status") == "awaiting_input":
        capture_state.update(final_state)
    report["generation_seconds"] = round(monotonic() - started, 1)
    return report


def vertex_error_message(error: APIError) -> str:
    code = error.code
    advice = {
        400: "Check the project ID, model ID, and configured Vertex AI location.",
        401: "Refresh Application Default Credentials with gcloud auth application-default login.",
        403: "Check that Vertex AI is enabled and your credentials can invoke the model in this project.",
        404: "Check that the model ID is available in the configured Vertex AI location and project.",
        429: "The request hit a quota or capacity limit. Retry shortly or check the project's quota.",
    }.get(code, "Retry the assessment. If the error persists, check Vertex AI service status.")
    return f"Vertex AI returned HTTP {code}. {advice}"


def _requirement_check(item: dict, apis: dict, iam: dict | None) -> dict | None:
    if item["kind"] == "api":
        return apis.get(item["api_service"])
    if item["kind"] == "iam" and iam and item.get("iam_scope") == "project":
        return iam["roles"].get(f"{item.get('iam_role')} | {item.get('iam_member')}")
    return None


def _access_review_store() -> AccessReviewStore:
    default = Path(__file__).resolve().parent / ".streamlit" / "access-reviews.sqlite3"
    return AccessReviewStore(Path(os.getenv("ACCESS_APPROVAL_DB", str(default))))


def show_admin_access_review(token: str) -> None:
    store = _access_review_store()
    st.title("Google Cloud access review")
    request = store.pending_review(token)
    if request is None:
        st.info("This review link is unavailable or has already been used.")
        return
    st.text(f"Assigned administrator: {request['recipient']}")
    st.text(request["body"])
    st.caption("Record the decision here. The requester can then verify the effective access in Google Cloud.")
    approve, decline = st.columns(2)
    decision = None
    if approve.button("Approve access request", type="primary"):
        decision = "approved"
    if decline.button("Decline access request"):
        decision = "declined"
    if decision:
        if store.decide(token, decision):
            st.success(f"Request {decision}.")
        else:
            st.warning("This request is no longer pending.")


def _access_comparison(item: dict, apis: dict, iam: dict | None) -> dict:
    check = _requirement_check(item, apis, iam)
    status = check["status"] if check else "Not checked"
    status = {"Confirmed": "Enabled", "Missing": "Disabled"}.get(status, status)
    if item["kind"] == "api":
        required = "API enabled"
        action = {
            "Enabled": "No enablement needed",
            "Disabled": "Review API enablement",
        }.get(status, "Verify API status")
    elif item["kind"] == "iam":
        required = item.get("iam_role") or item["access_needed"]
        action = {
            "Direct binding found": "Check effective access if needed",
            "Conditional binding found": "Review binding condition",
            "No direct binding found": "Check inherited and resource access",
        }.get(status, "Confirm identity and verify permission")
    else:
        required = item["access_needed"]
        action = "Verify network path with resource owner"
    if item.get("evidence_unverified"):
        action = "Confirm why the proposed access is needed"
    return {
        "Resource": item["api_service"] or item["resource"],
        "Identity": item.get("iam_member") or item["identity"],
        "Current access": status,
        "Required access": required,
        "Next action": action,
    }


@dataclass(frozen=True)
class DeploymentSelection:
    scope: tuple[str, str]
    release: str = ""
    target: str = ""
    missing_pipeline: bool = False


def select_deployment_release(
    report: dict, approval_id: str, resource: dict, profile: DeploymentProfile | None = None,
) -> DeploymentSelection:
    targets = report.get("cloud_run_targets", [])
    projects = {target["project"] for target in targets if target.get("project")}
    regions = {target["region"] for target in targets if target.get("region")}
    project_hint = report.get("access_verification", {}).get("project") or (
        next(iter(projects)) if len(projects) == 1 else ""
    )
    region_hint = resource.get("settings", {}).get("region", {}).get("value") or (
        next(iter(regions)) if len(regions) == 1 else ""
    )
    with st.container():
        st.subheader("Cloud Deploy status")
        scope_key = f"deployment_scope_{approval_id}"
        if profile:
            scope = (profile.project, profile.region)
        else:
            scope = st.session_state.get(scope_key, (project_hint, str(region_hint)))
            with (
                st.expander("Change project or Cloud Deploy region", expanded=not all(scope)),
                st.form(f"deploy_scope_{approval_id}"),
            ):
                project_field, region_field = st.columns(2)
                project = project_field.text_input("Deployment project", value=scope[0])
                region = region_field.text_input("Cloud Deploy region", value=scope[1])
                if st.form_submit_button("Use this deployment scope"):
                    scope = (project.strip(), region.strip())
                    st.session_state[scope_key] = scope
        if not all(scope):
            st.info("Enter the deployment project and Cloud Deploy region so the app can check what already exists.")
            return DeploymentSelection(scope)
        st.caption(f"Project: {scope[0]} · Cloud Deploy region: {scope[1]}")
        pipeline_key = f"deploy_pipelines_{approval_id}"
        release_key = f"deploy_releases_{approval_id}"
        if st.button("Refresh Cloud Deploy status", key=f"refresh_deploy_{approval_id}"):
            st.session_state.pop(pipeline_key, None)
            st.session_state.pop(release_key, None)
        discovered = st.session_state.get(pipeline_key)
        if not discovered or discovered[0] != scope or discovered[1] == "unverified":
            try:
                with st.spinner("Checking for existing delivery pipelines…"):
                    discovered = (scope, "found", discover_delivery_pipelines(*scope))
            except CloudDeployDisabled as exc:
                discovered = (scope, "disabled", exc.verification)
            except (GoogleAuthError, RuntimeError, ValueError) as exc:
                discovered = (scope, "unverified", str(exc))
            if discovered[1] == "unverified":
                st.session_state.pop(pipeline_key, None)
            else:
                st.session_state[pipeline_key] = discovered
        _, discovery_state, discovery_result = discovered
        if discovery_state == "unverified":
            st.error(f"Could not verify whether a Cloud Deploy pipeline exists. {discovery_result}")
            return DeploymentSelection(scope)
        if discovery_state == "disabled":
            verification = discovery_result
            st.warning(f"Cloud Deploy is disabled in {scope[0]}. Enable it if you intend to use Cloud Deploy for rollouts.")
            plan = build_api_enablement_plan(
                verification, (profile.api_executor or "") if profile else os.getenv("ASSESSMENT_EXECUTOR_SERVICE_ACCOUNT", "").strip(),
                profile.project_number if profile else os.getenv("ASSESSMENT_EXECUTOR_PROJECT_NUMBER", "").strip(),
            )
            if plan is None:
                st.caption("Your administrator must configure the API execution account and permit this project for in-app enablement.")
                st.link_button(
                    "Open Cloud Deploy API in Google Cloud Console",
                    f"https://console.cloud.google.com/apis/library/clouddeploy.googleapis.com?project={scope[0]}",
                )
            elif result := st.session_state.get(f"deploy_api_receipt_{plan.id}"):
                for service, status in result["services"].items():
                    st.text(f"{service} · {status}")
                st.caption("Refresh Cloud Deploy status to check enablement again.")
            else:
                st.text(f"Project: {plan.project} ({plan.project_number})\nExecution account: {plan.executor}")
                with st.form(f"enable_deploy_api_{plan.id}", clear_on_submit=True):
                    approved = st.checkbox("I approve enabling clouddeploy.googleapis.com in this exact project.")
                    submit = st.form_submit_button("Enable Cloud Deploy API")
                if submit and not approved:
                    st.warning("Confirm this API change before submitting.")
                elif submit:
                    try:
                        with st.spinner("Enabling Cloud Deploy and checking its status…"):
                            result = execute_api_enablement(plan, plan.id)
                    except (GoogleAuthError, ValueError, RuntimeError) as exc:
                        st.error(f"Cloud Deploy enablement could not be confirmed: {exc}")
                    else:
                        st.session_state[f"deploy_api_receipt_{plan.id}"] = result
                        if result["services"].get("clouddeploy.googleapis.com") == "Enabled (verified)":
                            st.session_state.pop(pipeline_key, None)
                        st.rerun()
            return DeploymentSelection(scope)
        pipelines = discovery_result
        if profile:
            pipelines = [name for name in pipelines if name == profile.pipeline_name]
        if not pipelines:
            st.info(
                f"No active Cloud Deploy pipeline was found in {scope[0]} ({scope[1]}). "
                "Choose another Cloud Deploy region if your pipeline is hosted elsewhere."
            )
            direct_targets = [
                target for target in targets
                if target.get("service") and target.get("project") == scope[0] and target.get("region") == scope[1]
            ]
            if direct_targets:
                st.caption("The workspace declares direct Cloud Run deployment for these services:")
                for target in direct_targets:
                    st.text(f"{target['service']} · {target['source']}:{target['line']}")
            st.caption("Next step for Cloud Deploy: create a pipeline and target.")
            return DeploymentSelection(scope, missing_pipeline=True)
        pipeline = st.selectbox(
            "Delivery pipeline", pipelines, index=0 if len(pipelines) == 1 else None,
            format_func=lambda name: name.rsplit("/", 1)[-1], key=f"deploy_pipeline_{approval_id}_{scope}",
        )
        if pipeline is None:
            st.caption("Choose the pipeline that deploys this application.")
            return DeploymentSelection(scope)
        if profile:
            st.info("Prepare a release for this profile so the app can verify the configured target and runner.")
            if st.button("Prepare a new release", key=f"new_release_{approval_id}"):
                st.session_state[f"release_destination_{approval_id}"] = (pipeline, profile.pipeline)
                st.session_state[f"show_release_view_{approval_id}"] = True
                st.rerun()
            return DeploymentSelection(scope)
        discovered_releases = st.session_state.get(release_key)
        if not discovered_releases or discovered_releases[0] != pipeline:
            try:
                with st.spinner("Checking the selected pipeline for ready releases…"):
                    discovered_releases = (pipeline, discover_ready_releases(pipeline), None)
            except (GoogleAuthError, RuntimeError, ValueError) as exc:
                discovered_releases = (pipeline, {}, str(exc))
            st.session_state[release_key] = discovered_releases
        _, releases, release_error = discovered_releases
        if release_error:
            st.error(f"Could not verify whether this pipeline has a ready release. {release_error}")
            return DeploymentSelection(scope)
        if not releases:
            st.info("The pipeline exists. The next step is to prepare a release.")
        else:
            st.caption("Ready releases are available. Choose one for rollout, or prepare a new release.")
        if st.button("Prepare a new release", disabled=pipeline is None, key=f"new_release_{approval_id}") and pipeline:
            try:
                target_id = discover_single_release_target(pipeline)
            except (GoogleAuthError, RuntimeError, ValueError) as exc:
                st.error(f"Could not prepare a new release for this pipeline: {exc}")
            else:
                st.session_state[f"release_destination_{approval_id}"] = (pipeline, target_id)
                st.session_state[f"show_release_view_{approval_id}"] = True
                st.rerun()
        if not releases:
            return DeploymentSelection(scope)
        release = st.selectbox(
            "Ready release", list(releases), index=0 if len(releases) == 1 else None,
            format_func=lambda name: name.rsplit("/", 1)[-1], key=f"deploy_release_{approval_id}_{pipeline}",
        )
        if not release:
            return DeploymentSelection(scope)
        target = st.selectbox(
            "Release target", releases[release], index=0 if len(releases[release]) == 1 else None,
            key=f"deploy_target_{approval_id}_{release}",
        )
        return DeploymentSelection(scope, release, target or "")


def select_pipeline_spec(report: dict, approval_id: str) -> str | None:
    source = st.radio(
        "Pipeline specification", ("Build from container stages", "Upload compiled JSON or YAML"),
        key=f"pipeline_spec_source_{approval_id}",
    )
    if source == "Upload compiled JSON or YAML":
        compiled = st.file_uploader(
            "Compiled Kubeflow Pipelines v2 specification", type=["json", "yaml", "yml"],
            key=f"pipeline_spec_{approval_id}",
        )
        if compiled is None:
            return None
        try:
            return read_compiled_pipeline(compiled.getvalue())
        except ValueError as exc:
            st.error(str(exc))
            return None

    finite_stages = [
        {"id": "-".join(stage["stage"].lower().split()), "image": "", "command": [], "args": [], "depends_on": []}
        for stage in report.get("processing_recommendations", [])
        if stage["mode"] in {"batch", "event_triggered_batch"}
    ]
    stages = finite_stages or [{"id": "train", "image": "", "command": [], "args": [], "depends_on": []}]
    for number, stage in enumerate(stages, start=1):
        stage["id"] = f"step-{number}-" + "".join(
            char for char in stage["id"][:50] if char in "abcdefghijklmnopqrstuvwxyz0123456789-"
        ).strip("-")
        stage["id"] = stage["id"].rstrip("-")
    default = json.dumps({"name": "managed-pipeline", "stages": stages}, indent=2)
    raw = st.text_area(
        "Container stages and dependencies (JSON)", value=default, height=300, key=f"pipeline_recipe_{approval_id}",
        help="Enter each container image, command, arguments, and the stage IDs that must finish before it runs.",
    )
    digest = sha256(raw.encode("utf-8")).hexdigest()
    compiled_key = f"pipeline_compiled_{approval_id}"
    if st.button("Compile Kubeflow pipeline", key=f"compile_pipeline_{approval_id}"):
        st.session_state.pop(compiled_key, None)
        try:
            recipe = PipelineRecipe.model_validate_json(raw)
            with st.spinner("Compiling Kubeflow v2 in the offline sandbox…"):
                json_spec, yaml_spec = compile_pipeline(recipe)
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_context=False, include_url=False):
                st.error(f"{'.'.join(map(str, error['loc'])) or 'Pipeline'}: {error['msg']}")
        except (RuntimeError, ValueError) as exc:
            st.error(f"Pipeline compilation failed. {exc}")
        else:
            st.session_state[compiled_key] = (digest, json_spec, yaml_spec)
    compiled = st.session_state.get(compiled_key)
    if compiled and compiled[0] == digest:
        _, json_spec, yaml_spec = compiled
        st.caption("Compiled with Kubeflow Pipelines v2. This specification is ready for pipeline run review.")
        json_col, yaml_col = st.columns(2)
        json_col.download_button("Download compiled JSON", json_spec, "pipeline.json", "application/json")
        yaml_col.download_button("Download compiled YAML", yaml_spec, "pipeline.yaml", "application/yaml")
        return json_spec
    return None


def show_terraform_workflow(plan: ProvisioningPlan, profile: DeploymentProfile, approval_id: str) -> None:
    try:
        config = terraform_configuration(plan, profile)
    except ValueError as exc:
        st.info(str(exc))
        return
    st.caption(f"Plan state: gs://{profile.terraform_state_bucket} · Application: {profile.application}")
    st.download_button("Download Terraform configuration", config, "main.tf.json", mime="application/json")
    project_folder = st.session_state.get("assessment_inputs", ("",))[0]
    if not project_folder:
        project_folder = st.text_input(
            "Target application project folder", key=f"terraform_project_folder_{approval_id}",
            help="Terraform configuration and provider lock will be saved under this project's infra folder.",
        ).strip()
    if not project_folder:
        st.info("Select the target application folder before generating a Terraform plan.")
        return
    workspace_root = Path(project_folder).expanduser().resolve()
    key = f"terraform_review_{approval_id}"
    if st.button("Generate Terraform plan", key=f"generate_{key}"):
        st.session_state.pop(key, None)
        try:
            with st.spinner("Planning the reviewed Cloud Deploy pipeline and target…"):
                st.session_state[key] = prepare_terraform_plan(plan, profile, workspace_root)
        except (GoogleAuthError, OSError, RuntimeError, ValueError) as exc:
            st.error(f"Could not generate the Terraform plan. {exc}")
    if reviewed := st.session_state.get(key):
        if reviewed.workspace_directory is None or not reviewed.workspace_directory.is_relative_to(workspace_root):
            st.info("Generate a new plan for the selected target application folder.")
            return
        st.caption(f"Terraform files saved in {reviewed.workspace_directory}")
        st.code(reviewed.preview, language="text")
        with st.form(f"apply_terraform_{reviewed.plan_id}", clear_on_submit=True):
            approved = st.checkbox("I approve applying this exact Terraform plan.")
            submit = st.form_submit_button("Apply approved Terraform plan")
        if submit and not approved:
            st.warning("Approve the displayed Terraform plan before applying.")
        elif submit:
            st.session_state.pop(key, None)
            try:
                with st.spinner("Applying the saved Terraform plan…"):
                    apply_terraform_plan(reviewed, reviewed.plan_id, plan, profile)
            except (GoogleAuthError, OSError, RuntimeError, ValueError) as exc:
                st.error(f"Terraform apply could not be confirmed. {exc} Generate a fresh plan before retrying.")
            else:
                st.session_state[f"pipeline_handoff_{approval_id}"] = (plan, True)
                st.rerun()


def show_provisioning_review(
    report: dict, approval_id: str, selected: dict | None, *, deployment_scope: tuple[str, str] | None = None,
    profile: DeploymentProfile | None = None,
) -> None:
    platforms = {
        "cloud_deploy": "Cloud Deploy pipeline and Cloud Run target",
        "vertex_ai": "Vertex AI prediction endpoint",
        "vertex_pipeline": "Vertex AI Pipelines run (Kubeflow Pipelines)",
        "app_engine": "App Engine application",
    }
    selected_type = selected["resource_type"].lower() if selected else ""
    default = "cloud_deploy"
    if selected_type.startswith("vertex_ai.pipeline"):
        default = "vertex_pipeline"
    elif selected_type.startswith("vertex_ai."):
        default = "vertex_ai"
    elif selected_type.startswith("app_engine."):
        default = "app_engine"
    settings = selected.get("settings", {}) if selected else {}
    targets = report.get("cloud_run_targets", [])
    projects = {target["project"] for target in targets if target.get("project")}
    regions = {target["region"] for target in targets if target.get("region")}
    default_project = report.get("access_verification", {}).get("project") or (
        next(iter(projects)) if len(projects) == 1 else ""
    )
    default_region = settings.get("region", {}).get("value") or settings.get("location", {}).get("value") or (
        next(iter(regions)) if len(regions) == 1 else ""
    )
    if profile:
        default_project, default_region = profile.project, profile.region
        platforms = {"cloud_deploy": platforms["cloud_deploy"]}
        default = "cloud_deploy"
    elif deployment_scope:
        default_project, default_region = deployment_scope
    with st.expander("Create deployment infrastructure", expanded=deployment_scope is not None):
        platform = st.selectbox(
            "Infrastructure to create", tuple(platforms), index=tuple(platforms).index(default),
            format_func=platforms.__getitem__, key=f"provision_platform_{approval_id}",
        )
        project = st.text_input("Provisioning project ID", value=default_project, key=f"provision_project_{approval_id}", disabled=bool(profile)).strip()
        region = st.text_input("Provisioning region", value=str(default_region), key=f"provision_region_{approval_id}", disabled=bool(profile)).strip()
        resource_id = st.text_input(
            "New resource ID", value=profile.pipeline if profile else "", placeholder="application-staging",
            key=f"provision_resource_{approval_id}", disabled=bool(profile),
        ).strip() if platform != "app_engine" else "application"
        if platform == "app_engine":
            st.warning("App Engine application creation permanently sets the project’s App Engine region.")
        if platform == "vertex_pipeline":
            compiled = select_pipeline_spec(report, approval_id)
            parameters = st.text_area("Pipeline parameters (JSON)", value="{}", key=f"pipeline_params_{approval_id}")
            output_root = st.text_input(
                "Pipeline output root", value=os.getenv("ASSESSMENT_PIPELINE_OUTPUT_ROOT", "").strip(),
                key=f"pipeline_root_{approval_id}",
            ).strip()
            worker = os.getenv("ASSESSMENT_PIPELINE_RUN_SERVICE_ACCOUNT", "").strip()
            if worker:
                st.text(f"Pipeline execution account: {worker}")
            else:
                st.caption("The administrator must configure a dedicated pipeline execution account.")
        services = PROVISIONING_APIS[platform]
        if profile and profile.progressive_delivery:
            services = (*services, "monitoring.googleapis.com")
        scope = (project, platform)
        verification_key = f"provision_api_{approval_id}"
        if st.button("Check provisioning API", disabled=not project, key=f"check_provision_{approval_id}"):
            st.session_state.pop(verification_key, None)
            requirements = [
                AccessRequirement(
                    kind="api", resource=platforms[platform], identity="Provisioning executor",
                    access_needed="Use the platform API", rationale="Create the reviewed infrastructure",
                    api_service=service, evidence=[],
                )
                for service in services
            ]
            try:
                with st.spinner("Checking the provisioning API…"):
                    apis = verify_workload_apis(project, requirements)
                    st.session_state[verification_key] = (scope, {"project": project, "apis": apis})
            except (GoogleAuthError, RuntimeError, ValueError) as exc:
                st.error(f"Could not check the provisioning API. {exc}")
        checked = st.session_state.get(verification_key)
        if not checked or checked[0] != scope:
            return
        verification = checked[1]
        apis = verification["apis"]
        missing = [service for service in services if apis.get(service, {}).get("state") == "DISABLED"]
        if missing:
            st.warning(f"Disabled APIs in {project}: {', '.join(missing)}")
            enablement = build_api_enablement_plan(
                verification, (profile.api_executor or "") if profile else os.getenv("ASSESSMENT_EXECUTOR_SERVICE_ACCOUNT", "").strip(),
                profile.project_number if profile else os.getenv("ASSESSMENT_EXECUTOR_PROJECT_NUMBER", "").strip(),
            )
            if enablement is None:
                st.caption("An administrator must configure API execution for this project.")
                return
            with st.form(f"provision_enable_{enablement.id}", clear_on_submit=True):
                st.text(f"Project: {project} ({enablement.project_number})\nAPIs: {', '.join(enablement.services)}")
                approved = st.checkbox("I approve enabling the listed APIs in the displayed project.")
                submit = st.form_submit_button("Enable provisioning APIs")
            if submit and approved:
                try:
                    result = execute_api_enablement(enablement, enablement.id)
                except (GoogleAuthError, ValueError, RuntimeError) as exc:
                    st.error(f"API enablement could not be confirmed: {exc}")
                else:
                    for service, status in result["services"].items():
                        st.text(f"{service} · {status}")
                    st.caption("Select Check provisioning API to verify the latest status.")
            elif submit:
                st.warning("Approve the API change before submitting.")
            return
        unverified = [service for service in services if apis.get(service, {}).get("state") != "ENABLED"]
        if unverified:
            for service in unverified:
                st.warning(f"{service}: {apis.get(service, {}).get('detail', 'Could not verify API state.')}")
            return
        if not (region and resource_id):
            st.caption("Enter the region and resource ID to review the provisioning plan.")
            return
        executor = profile.deployer if profile else os.getenv("ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT", "").strip()
        allowed_number = profile.project_number if profile else os.getenv("ASSESSMENT_DEPLOYER_PROJECT_NUMBER", "").strip()
        pipeline_run = None
        try:
            if platform == "vertex_pipeline":
                if compiled is None or not worker or not output_root:
                    st.caption("Provide the compiled specification, an approved output root, and the configured execution account.")
                    return
                pipeline_run = PipelineRun(
                    compiled_spec=compiled,
                    parameter_json=parameters, output_root=output_root, service_account=worker,
                )
            plan = ProvisioningPlan(
                platform=platform, project=project, region=region, resource_id=resource_id,
                executor=executor, project_number=apis[services[0]].get("project_number", ""),
                pipeline_run=pipeline_run,
                cloud_deploy_runner=profile.runner if profile else None,
                cloud_deploy_artifact_bucket=profile.artifact_bucket if profile else None,
                progressive_delivery=profile.progressive_delivery if profile else None,
            )
        except ValidationError as exc:
            for error in exc.errors(include_input=False, include_context=False, include_url=False):
                st.error(f"{'.'.join(map(str, error['loc'])) or 'Provisioning plan'}: {error['msg']}")
            return
        except ValueError as exc:
            st.error(str(exc))
            return
        if platform == "cloud_deploy" and profile:
            show_terraform_workflow(plan, profile, approval_id)
            return
        if not pipeline_run:
            st.info(
                "Persistent infrastructure requires Terraform. Configure a Cloud Deploy profile "
                "with a Terraform state bucket for Cloud Run delivery infrastructure. "
                "Other persistent resource types need a supported Terraform configuration before this app can create them."
            )
            return
        st.json(plan.operations())
        st.download_button(
            "Download infrastructure program", infrastructure_program(plan),
            file_name="cloudarchitect-provision.py", mime="text/x-python",
        )
        missing_configuration = [
            name for name, value in (
                ("ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT", executor),
                ("ASSESSMENT_DEPLOYER_PROJECT_NUMBER", allowed_number),
            ) if not value
        ]
        if missing_configuration:
            st.warning(
                "Infrastructure plan ready for review. Execution is unavailable until the Streamlit server configures "
                + " and ".join(missing_configuration) + "."
            )
            return
        if allowed_number != plan.project_number:
            st.warning(f"Infrastructure execution is unavailable because {project} is outside the configured deployment project.")
            return
        receipt_key = f"provision_receipt_{plan.id}"
        with st.form(f"provision_{plan.id}", clear_on_submit=True):
            approval = st.checkbox("I approve running this exact pipeline with the displayed inputs and execution account.")
            apply = st.form_submit_button("Submit approved pipeline run")
        if apply and not approval:
            st.warning("Approve this exact plan before provisioning.")
        elif apply:
            try:
                with st.spinner("Submitting the approved pipeline run…"):
                    receipts = provision_reviewed_plan(plan, plan.id)
            except (GoogleAuthError, RuntimeError, ValueError) as exc:
                st.error(f"Provisioning could not be confirmed: {exc}")
            else:
                st.session_state[receipt_key] = receipts
        if receipts := st.session_state.get(receipt_key):
            st.table(receipts)


def show_artifact_preparation(
    project: str, region: str, destination: str, image_hint: str, *, create_service: bool,
    profile: DeploymentProfile | None = None,
) -> tuple[str, str]:
    """Review and prepare build artifacts before filling the release form."""
    key = f"release_artifacts_{destination}"
    active = st.session_state.get("assessment_inputs")
    image_ready = bool(st.session_state.get(key, {}).get("digest"))
    image_default = re.sub(r"[^a-z0-9-]+", "-", image_hint.lower()).lstrip("0123456789-")[:63].rstrip("-")
    with st.expander("Prepare image and artifact bucket", expanded=create_service and not image_ready):
        if create_service and not image_ready:
            st.info("For a new service, prepare an image here or enter an existing image in the release form below.")
        st.caption("Build the committed Dockerfile in Cloud Build using a dedicated identity. The release uses the verified image digest.")
        with st.form(f"artifact_scope_{destination}"):
            bucket = st.text_input("Artifact bucket name", value=profile.artifact_bucket if profile else f"{project}-staging-deploy-artifacts", disabled=bool(profile))
            repository = st.text_input("Artifact Registry repository", value=profile.artifact_repository if profile else "staging-repo", disabled=bool(profile))
            image = st.text_input(
                "Container image name", value=profile.image_name if profile else image_default or "application", disabled=bool(profile),
                key=f"artifact_image_{destination}_{image_default}",
                help="Start with a lowercase letter. Use lowercase letters, digits, and hyphens.",
            )
            review = st.form_submit_button("Review artifact preparation", disabled=not active or not active[0])
        if review:
            try:
                source = snapshot_build_source(active[0])
                plan = ArtifactPlan(
                    project=project, region=region, bucket=bucket.strip(),
                    repository=repository.strip(), image=image.strip(), source_hash=sha256(source).hexdigest(),
                )
                existing = st.session_state.get(key)
                if not existing or existing["plan"] != plan:
                    st.session_state[key] = {"plan": plan, "source": source}
            except ValidationError as exc:
                for issue in exc.errors(include_input=False, include_context=False, include_url=False):
                    if issue["loc"] == ("image",):
                        st.error("Enter an image name of up to 63 characters using lowercase letters, digits, and hyphens. Start with a letter.")
                    else:
                        st.error(f"{'.'.join(map(str, issue['loc']))}: {issue['msg']}")
            except (RuntimeError, ValueError) as exc:
                st.error(str(exc))
        if state := st.session_state.get(key):
            plan = state["plan"]
            executor = profile.deployer if profile else os.getenv("ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT", "").strip()
            project_number = profile.project_number if profile else os.getenv("ASSESSMENT_DEPLOYER_PROJECT_NUMBER", "").strip()
            build_account = profile.builder if profile else os.getenv("ASSESSMENT_CLOUD_BUILD_SERVICE_ACCOUNT", "").strip()
            st.text(f"Source SHA-256 {plan.source_hash}\nBucket gs://{plan.bucket}\nImage {plan.tag}")
            if not all((executor, project_number, build_account)):
                st.info("An administrator must configure the deployer, allowed project number, and Cloud Build service account.")
            if not state.get("build_id") and not state.get("digest") and st.button(
                "Approve and prepare artifacts", key=f"approve_artifacts_{plan.review_id}",
                disabled=not all((executor, project_number, build_account)),
            ):
                try:
                    with st.spinner("Checking resources and submitting the managed Docker build…"):
                        state["build_id"], state["digest"] = submit_artifact_build(
                            plan, state["source"], plan.review_id, executor, project_number, build_account,
                        )
                    if not (state["build_id"] or state["digest"]):
                        st.info("The repository is provisioning. Use the same action again when it is ready.")
                except (GoogleAuthError, RuntimeError, ValueError) as exc:
                    st.error(str(exc))
            if build_id := state.get("build_id"):
                st.text(f"Cloud Build ID {build_id}")
                if not state.get("digest") and st.button("Check image build", key=f"check_build_{plan.review_id}"):
                    try:
                        status, state["digest"] = check_artifact_build(plan, build_id, executor, project_number)
                        if not state["digest"]:
                            st.info(f"Cloud Build status: {status}")
                        if status in {"FAILURE", "INTERNAL_ERROR", "TIMEOUT", "CANCELLED", "EXPIRED"}:
                            state.pop("build_id")
                    except (GoogleAuthError, RuntimeError, ValueError) as exc:
                        st.error(str(exc))
            if digest := state.get("digest"):
                st.success("Artifact bucket and immutable image are ready for release review.")
                return digest, plan.bucket
    return "", ""


def prepare_next_release(
    report: dict, approval_id: str, pipeline: str, target_id: str, profile: DeploymentProfile | None = None,
) -> tuple[str, str, str] | None:
    project, region = pipeline.split("/")[1:4:2]
    destination = sha256(f"{approval_id}/{pipeline}/{target_id}".encode()).hexdigest()
    st.success(f"1. Pipeline and target ready · {pipeline.rsplit('/', 1)[-1]} → {target_id}")
    if st.button("Choose another pipeline or use an existing release", key=f"back_to_releases_{destination}"):
        st.session_state.pop(f"release_destination_{approval_id}", None)
        st.session_state.pop(f"pipeline_handoff_{approval_id}", None)
        st.session_state.pop(f"deploy_pipelines_{approval_id}", None)
        st.session_state.pop(f"deploy_releases_{approval_id}", None)
        st.rerun()
    st.subheader("2. Prepare the Cloud Run release")
    create_service = st.radio(
        "Cloud Run service", ("Create a new service", "Update an existing service"),
        index=0 if report.get("greenfield") else 1, key=f"release_mode_{destination}",
    ) == "Create a new service"
    runtime_account = profile.runtime if profile else os.getenv("ASSESSMENT_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT", "").strip()
    if create_service:
        st.caption("A new service starts with internal ingress and the administrator-configured runtime account.")
        if not runtime_account:
            st.caption("Configure ASSESSMENT_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT before preparing the first release.")
    else:
        st.caption("The tool packages the existing service configuration with the image you choose.")
    services = sorted({
        item["service"] for item in report.get("cloud_run_targets", [])
        if item.get("service") and item.get("project") == project and item.get("region") == region
    })
    bucket_list_key = f"release_buckets_{destination}"
    if st.button("Refresh project buckets", key=f"refresh_buckets_{destination}"):
        st.session_state.pop(bucket_list_key, None)
    if bucket_list_key not in st.session_state:
        try:
            st.session_state[bucket_list_key] = (list_release_buckets(project), None)
        except (GoogleAuthError, RuntimeError, ValueError) as exc:
            st.session_state[bucket_list_key] = ([], str(exc))
    buckets, bucket_error = st.session_state[bucket_list_key]
    if bucket_error:
        st.caption(f"Could not list buckets in {project}. {bucket_error} You can enter a bucket name.")
    target = report.get("recommended_deployment_target") or {}
    prepared_image, prepared_bucket = show_artifact_preparation(
        project, region, destination, target.get("resource_id", "application"),
        create_service=create_service, profile=profile,
    )
    bucket_options = [profile.artifact_bucket] if profile else list(dict.fromkeys(filter(None, [prepared_bucket, *buckets])))
    staging_bucket = f"{project}-staging-deploy-artifacts"
    preferred_bucket = profile.artifact_bucket if profile else prepared_bucket or (staging_bucket if staging_bucket in bucket_options else "")
    bucket_index = bucket_options.index(preferred_bucket) if preferred_bucket else None
    with st.form(f"prepare_first_release_{destination}_{prepared_image}"):
        service_name = st.text_input("Which Cloud Run service should receive this release?",
                                     value=profile.cloud_run_service if profile else (services[0] if not create_service and len(services) == 1 else ""),
                                     disabled=bool(profile))
        image = st.text_input(
            "Container image tag or digest", value=prepared_image,
            placeholder="REGION-docker.pkg.dev/PROJECT/REPO/IMAGE:TAG",
            help=(
                "Use Check image build to fill this in, or enter a pushed Artifact Registry tag or immutable digest."
                if create_service else "Leave blank to reuse the image from the service’s latest ready revision."
            ),
        )
        bucket = st.selectbox(
            "Which project bucket should store the release bundle?",
            bucket_options, index=bucket_index, accept_new_options=not profile, disabled=bool(profile),
            key=f"release_bucket_{destination}_{prepared_bucket}",
            placeholder="Select a bucket or type its name",
        )
        release_id = st.text_input("Release ID", value=f"release-{approval_id[:12]}")
        prepare = st.form_submit_button("Review generated release")
    key = f"prepared_cloud_run_release_{destination}"
    prerequisite_key = f"release_prerequisites_{destination}"
    if prepare:
        st.session_state.pop(key, None)
        st.session_state.pop(prerequisite_key, None)
        try:
            inputs = ReleaseInputs(
                pipeline=pipeline, target=target_id, service=service_name.strip(),
                release_id=release_id.strip(), image=resolve_release_image(image.strip(), project),
                bucket=(bucket or "").strip().removeprefix("gs://").rstrip("/"),
                create_service=create_service, runtime_account=runtime_account if create_service else None,
            )
            with st.spinner("Reading Cloud Run configuration and generating the release…"):
                requirements = [
                    AccessRequirement(
                        kind="api", api_service=service, resource="Cloud Run release",
                        identity="Deployment executor", access_needed="Call the platform API",
                        rationale="Package, render, and deploy the reviewed release", evidence=[],
                    )
                    for service in PROVISIONING_APIS["cloud_deploy"]
                ]
                checks = verify_workload_apis(project, requirements)
                st.session_state[prerequisite_key] = checks
                if all(checks.get(service, {}).get("state") == "ENABLED" for service in PROVISIONING_APIS["cloud_deploy"]):
                    st.session_state[key] = prepare_cloud_run_release(inputs, **({"profile": profile} if profile else {}))
        except ValidationError as exc:
            for issue in exc.errors(include_input=False, include_context=False, include_url=False):
                field = ".".join(map(str, issue["loc"]))
                message = issue["msg"].removeprefix("Value error, ")
                st.error(f"{field}: {message}" if field else message)
        except (GoogleAuthError, RuntimeError, ValueError) as exc:
            st.error(f"Could not prepare the release: {exc}")
    checks = st.session_state.get(prerequisite_key)
    if checks is not None:
        unavailable = [
            service for service in PROVISIONING_APIS["cloud_deploy"]
            if checks.get(service, {}).get("state") != "ENABLED"
        ]
        if unavailable:
            st.warning("Resolve these release prerequisites before uploading the bundle.")
            for service in unavailable:
                st.text(f"{service} · {checks.get(service, {}).get('detail', 'Could not verify API state.')}")
            api_plan = build_api_enablement_plan(
                {"project": project, "apis": checks},
                (profile.api_executor or "") if profile else os.getenv("ASSESSMENT_EXECUTOR_SERVICE_ACCOUNT", "").strip(),
                profile.project_number if profile else os.getenv("ASSESSMENT_EXECUTOR_PROJECT_NUMBER", "").strip(),
            )
            if api_plan:
                with st.form(f"enable_release_prerequisites_{api_plan.id}", clear_on_submit=True):
                    st.text(f"Project: {project} · Enable {', '.join(api_plan.services)}")
                    approved = st.checkbox("I approve enabling these release APIs in this project.")
                    enable = st.form_submit_button("Enable approved release APIs")
                if enable and not approved:
                    st.warning("Approve the API changes before submitting.")
                elif enable:
                    try:
                        result = execute_api_enablement(api_plan, api_plan.id)
                    except (GoogleAuthError, RuntimeError, ValueError) as exc:
                        st.error(f"Could not confirm release API enablement: {exc}")
                    else:
                        for name, status in result["services"].items():
                            st.text(f"{name} · {status}")
                        st.caption("Select Review generated release to verify the APIs again.")
            else:
                st.caption("The project administrator can verify these API permissions or configure in-app enablement.")
            return None
    release = st.session_state.get(key)
    if release is None:
        return None
    st.text(
        f"Release: {release.release_name}\nRevision: {release.expected_revision}\n"
        f"Image: {release.inputs.image}\nBundle: {release.bundle_uri}"
    )
    with st.expander("Review generated Cloud Run configuration"):
        st.json(json.loads(release.manifest_json))
        st.download_button("Download generated release bundle", release_bundle(release),
                           file_name="cloud-run-release.tar.gz", mime="application/gzip")
    receipt_key = f"release_receipt_{release.id}"
    receipt = st.session_state.get(receipt_key)
    if receipt is None:
        executor = profile.deployer if profile else os.getenv("ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT", "").strip()
        permitted_project = profile.project_number if profile else os.getenv("ASSESSMENT_DEPLOYER_PROJECT_NUMBER", "").strip()
        if not (executor and permitted_project):
            st.caption("Release creation requires the administrator-configured deployment identity and permitted project.")
            return None
        with st.form(f"create_release_{release.id}", clear_on_submit=True):
            approved = st.checkbox("I approve uploading this bundle and creating this exact release.")
            create = st.form_submit_button("Create approved release")
        if create and not approved:
            st.warning("Approve the release before submitting.")
        elif create:
            try:
                with st.spinner("Uploading the bundle and requesting Cloud Deploy rendering…"):
                    receipt = submit_cloud_run_release(
                        release, release.id, executor, permitted_project, **({"profile": profile} if profile else {}),
                    )
                    st.session_state[receipt_key] = receipt
            except (GoogleAuthError, RuntimeError, ValueError) as exc:
                st.error(f"Could not confirm release creation: {exc}")
    if receipt is None:
        return None
    rendered_key = f"ready_cloud_run_release_{release.id}"
    if st.button("Check whether the release is ready", key=f"check_release_{release.id}"):
        st.session_state.pop(rendered_key, None)
        try:
            with st.spinner("Checking release rendering…"):
                state, rendered = read_release_state(release)
            receipt["state"] = state
            if rendered:
                st.session_state[rendered_key] = True
            else:
                st.info("The release target is not ready. Check Cloud Deploy render status and retry this check.")
        except (GoogleAuthError, RuntimeError, ValueError) as exc:
            st.error(f"Could not check release rendering: {exc}")
    st.text(f"Release status: {receipt['state']}")
    if st.session_state.get(rendered_key):
        st.success("2. Release rendered for the selected target.")
        return release.release_name, target_id, release.expected_revision
    return None


def show_deployment_verification_checks(target: dict, placement: str) -> None:
    checks = target.get("verification_checks", [])
    if not checks:
        return
    st.subheader("Recommended deployment checks")
    for number, check in enumerate(checks, start=1):
        st.text(check["requirement"])
        st.text(f"Starting point: {check['proposed_baseline']}")
        st.text(f"Measure: {check['verification_method']}")
        st.text(f"Pass criteria: {check['success_criterion']}")
        if check["evidence"]:
            st.caption("Evidence: " + ", ".join(check["evidence"]))
        show_issue_conversation(check["requirement"], check.get("input_request"), f"{placement}-{number}")


def show_deployment_review(approved: str) -> None:
    report = json.loads(approved)
    target = report.get("recommended_deployment_target")
    selected = next((item for item in report["resources"] if target and item["id"] == target["resource_id"]), None)
    st.subheader("Deployment")
    approval_id = sha256(approved.encode()).hexdigest()
    if target:
        show_deployment_verification_checks(target, "rollout-check")
    if not selected or selected["resource_type"].lower() != "cloud_run.service":
        show_provisioning_review(report, approval_id, selected)
        return
    try:
        profiles = load_deployment_profiles(Path(__file__).resolve().parent)
    except (OSError, ValueError) as exc:
        st.error(f"Could not load deployment profiles. {exc}")
        return
    profile = None
    if profiles:
        profile = st.selectbox(
            "Deployment project and application", profiles, format_func=lambda item: item.label,
            index=0 if len(profiles) == 1 else None, key=f"deployment_profile_{approval_id}",
        )
        if profile is None:
            st.info("Select the project and application before preparing a deployment.")
            return
        approval_id = sha256(f"{approval_id}/{profile.id}".encode()).hexdigest()
        st.caption(f"Configured service: {profile.cloud_run_service} · Pipeline and target: {profile.pipeline}")
        if policy := profile.progressive_delivery:
            percentages = ", ".join(f"{value}%" for value in policy.percentages)
            st.caption(f"Canary traffic phases: {percentages}, then 100% after verification and analysis.")
    if target["unresolved_requirements"]:
        st.warning(f"Unresolved deployment requirements for {selected['id']}")
        for number, requirement in enumerate(target["unresolved_requirements"], start=1):
            st.text(f"{number}. {requirement}")
            show_issue_conversation(requirement, None, f"rollout-requirement-{number}")
    handoff = st.session_state.get(f"pipeline_handoff_{approval_id}")
    destination = st.session_state.get(f"release_destination_{approval_id}")
    if st.session_state.pop(f"show_release_view_{approval_id}", False):
        st.session_state[f"deployment_view_{approval_id}"] = "Release and rollout"
    if destination or (handoff and handoff[1]):
        view = st.radio(
            "Deployment view", ("Release and rollout", "Cloud Deploy status and infrastructure"),
            horizontal=True, key=f"deployment_view_{approval_id}",
        )
        if view == "Cloud Deploy status and infrastructure":
            selection = select_deployment_release(report, approval_id, selected, profile)
            show_provisioning_review(
                report, approval_id, selected,
                deployment_scope=selection.scope if selection.missing_pipeline else None, profile=profile,
            )
            return
    if not destination and handoff:
        plan, ready = handoff
        if not ready:
            st.info("Review existing pipeline and target resources before managing them through Terraform.")
            show_provisioning_review(report, approval_id, selected, profile=profile)
            return
        pipeline = next(
            operation["name"] for operation in plan.operations() if "/deliveryPipelines/" in operation["name"]
        )
        destination = (pipeline, plan.resource_id)
    revision_hint = ""
    if destination:
        release_ready = prepare_next_release(report, approval_id, *destination, profile)
        if not release_ready:
            return
        release_hint, target_hint, revision_hint = release_ready
        st.subheader("3. Review and submit the rollout")
    else:
        selection = select_deployment_release(report, approval_id, selected, profile)
        if selection.missing_pipeline or profile:
            if selection.missing_pipeline:
                st.caption("Release and rollout becomes available after Cloud Deploy confirms an active pipeline and its target.")
            show_provisioning_review(report, approval_id, selected, deployment_scope=selection.scope, profile=profile)
            return
        if not (selection.release and selection.target):
            return
        release_hint, target_hint = selection.release, selection.target
        st.subheader("Review rollout")
    selection_id = sha256(f"{release_hint}\n{target_hint}".encode()).hexdigest()[:12]
    if not destination:
        revision_key = f"rendered_revision_{approval_id}_{selection_id}"
        if revision_key not in st.session_state:
            try:
                st.session_state[revision_key] = read_rendered_cloud_run_revision(release_hint, target_hint)
            except (GoogleAuthError, RuntimeError, ValueError) as exc:
                st.error(f"Could not read the rendered revision. {exc}")
                return
        revision_hint = st.session_state[revision_key]
        if not revision_hint:
            st.button(
                "Recheck rendered revision", key=f"recheck_{revision_key}",
                on_click=st.session_state.pop, args=(revision_key, None),
            )
    if not revision_hint:
        st.info("Cloud Deploy has not returned a rendered Cloud Run revision for this release and target. Recheck or select another release.")
        return
    try:
        resource, _ = resolve_resource(revision_hint)
        if resource.resource_type != "cloud_run_revision":
            raise ValueError("The release did not provide a Cloud Run revision.")
        plan = ApprovedDeployment(
            release=release_hint, target_id=target_hint, rollout_id=f"rollout-{selection_id}",
            expected_revision=revision_hint, request_id=uuid5(NAMESPACE_URL, f"{release_hint}/{target_hint}/{revision_hint}"),
        )
    except ValueError as exc:
        st.error(f"Could not prepare the rollout from the release. {exc}")
        return
    with st.expander("Rollout details", expanded=True):
        st.caption("Review the release details below and approve submission.")
        st.text(f"Release: {plan.release}\nTarget: {plan.target_id}\nRollout: {plan.rollout_id}")
        st.text(f"Expected revision: {plan.expected_revision}")
        st.download_button(
            "Download deployment plan", plan.model_dump_json(indent=2),
            file_name="cloudarchitect-deployment-plan.json", mime="application/json",
        )
        executor = profile.deployer if profile else os.getenv("ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT", "").strip()
        allowed_project = profile.project_number if profile else os.getenv("ASSESSMENT_DEPLOYER_PROJECT_NUMBER", "").strip()
        if not (executor and allowed_project):
            st.caption("In-app submission requires an administrator-configured deployment account and permitted project.")
            return
        receipt_key = f"deployment_receipt_{plan.review_id}"
        if receipt_key not in st.session_state:
            st.text(f"Execution account: {executor}\nPermitted project number: {allowed_project}")
            with st.form(f"confirm_deployment_{plan.review_id}", clear_on_submit=True):
                confirmation = st.checkbox("I approve submitting this exact rollout to the displayed target.")
                submit = st.form_submit_button("Approve and submit rollout", type="primary")
            if submit and not confirmation:
                st.warning("Confirm the deployment plan before submitting.")
            elif submit:
                try:
                    with st.spinner("Submitting the approved rollout…"):
                        st.session_state[receipt_key] = submit_reviewed_rollout(
                            plan, plan.review_id, executor, allowed_project,
                        )
                except (GoogleAuthError, ValueError, RuntimeError) as exc:
                    st.error(f"Rollout submission could not be confirmed: {exc} Check Cloud Deploy before retrying.")
        if receipt := st.session_state.get(receipt_key):
            st.success("Rollout submitted to Cloud Deploy.")
            st.text(receipt.name)
            status_key = f"rollout_status_{plan.review_id}"
            if st.button("Check rollout and revision", key=f"check_rollout_{plan.review_id}"):
                st.session_state.pop(status_key, None)
                try:
                    with st.spinner("Reading rollout and Cloud Run revision status…"):
                        st.session_state[status_key] = read_rollout_status(receipt)
                except (GoogleAuthError, RuntimeError, ValueError) as exc:
                    st.error(f"Could not verify the rollout: {exc}")
            if status := st.session_state.get(status_key):
                st.text(f"Rollout state: {status['state']}")
                if phases := status.get("phases"):
                    st.table(phases)
                if operations := status.get("automation"):
                    st.json(operations)
                if status.get("verified"):
                    st.success("Cloud Deploy succeeded and the expected Cloud Run revision is ready.")
                elif status["state"] == "SUCCEEDED":
                    st.warning("Cloud Deploy succeeded. The expected Cloud Run revision is still unverified.")
                if status.get("failure_reason") and status["state"] in {"FAILED", "HALTED"}:
                    st.warning(f"Cloud Deploy failure: {status['failure_reason']}")
                if status["state"] == "PENDING_APPROVAL":
                    st.info(
                        "Cloud Deploy accepted the rollout. This target requires a separate approval before deployment starts."
                    )
                    approver = (profile.approver or "") if profile else os.getenv("ASSESSMENT_DEPLOY_APPROVER_SERVICE_ACCOUNT", "").strip()
                    if not approver or approver == executor:
                        project, region, pipeline, release, rollout = receipt.name.split("/")[1::2]
                        st.link_button(
                            "Open rollout in Cloud Deploy",
                            f"https://console.cloud.google.com/deploy/delivery-pipelines/{region}/{pipeline}"
                            f"/releases/{release}/rollouts/{rollout}?project={project}",
                        )
                        st.caption("An authorized Google Cloud user can review the rollout in the console.")
                    else:
                        with st.form(f"approve_cloud_deploy_{plan.review_id}", clear_on_submit=True):
                            st.text(f"Approver: {approver}\nTarget: {receipt.target_id}")
                            confirm = st.checkbox("I approve this exact rollout in Cloud Deploy.")
                            approve = st.form_submit_button("Approve rollout in Cloud Deploy")
                        if approve and not confirm:
                            st.warning("Confirm approval of the displayed rollout.")
                        elif approve:
                            try:
                                approve_cloud_deploy_rollout(receipt, receipt.name, approver, allowed_project)
                                status["state"] = "Approval submitted"
                            except (GoogleAuthError, ValueError, RuntimeError) as exc:
                                st.error(f"Could not approve the rollout: {exc}")
            st.download_button(
                "Download rollout record", receipt.model_dump_json(indent=2),
                file_name="cloudarchitect-rollout.json", mime="application/json",
            )


def show_report(report: dict) -> None:
    if decision := report.get("architecture_decision"):
        st.subheader("Architecture decision")
        st.text(decision["recommendation"])
        st.text(decision["decisive_tradeoff"])
        readiness = {
            "design_review": "Design review",
            "verification_needed": "Verification needed before rollout",
            "blocked": "Rollout blocked",
            "rollout_review": "Ready for rollout review",
        }[decision["rollout_readiness"]]
        status = st.warning if decision["rollout_readiness"] in {"verification_needed", "blocked"} else st.info
        status(f"{readiness}. {decision['readiness_reason']}")
        st.text(f"Next action: {decision['next_action']}")
        if decision["evidence"]:
            st.caption("Evidence: " + ", ".join(decision["evidence"]))
    else:
        st.subheader("Architecture recommendation")
        st.text(report["summary"])
    if request := report.get("input_request"):
        show_issue_conversation(request["question"], request, "architecture-decision")
    diagrams_panel = st.container()
    current_state, resources, access, tradeoffs, evidence, review = st.tabs([
        "Current state", "Proposed state", "Access needed", "Architecture review", "Evidence", "Verification",
    ])
    with access:
        if inventory := report.get("resource_inspection"):
            with st.expander(f"Discovered buckets in {inventory['project']}"):
                if gap := inventory.get("gap"):
                    st.warning(gap)
                for bucket in inventory["buckets"]:
                    st.text(f"{bucket['name']} · {bucket.get('location') or 'Location unknown'}")
                    if references := bucket["workspace_references"]:
                        st.caption("Referenced in " + ", ".join(
                            f"{reference['file']}:{reference['line']}" for reference in references
                        ))
                    if status := bucket.get("iam_status"):
                        st.caption(status)
                    if bindings := bucket.get("direct_bindings"):
                        st.json(bindings)
        targets = report.get("cloud_run_targets", [])
        kinds = {item["kind"] for item in report.get("access_requirements", [])}
        if targets or kinds:
            st.caption(
                "Enter the project where this application runs or will be deployed. "
                "Use the project from the left panel if it also hosts your application."
            )
            with st.form("workload_access"):
                workload_project = st.text_input(
                    "Application’s Google Cloud project",
                    placeholder="e.g. calibrated-eye-prod",
                    value=report.get("access_verification", {}).get("project", ""),
                    help="Enter the project ID or number where the application runs or will be deployed.",
                )
                dependency_fields = {}
                with st.expander("Check specific buckets, secrets, or topics"):
                    st.caption("Enter known resource names, separated by commas. Cloud Run secret references are checked automatically.")
                    dependency_fields["bucket"] = st.text_input("Cloud Storage bucket names")
                    dependency_fields["secret"] = st.text_input("Secret Manager names", help="Enter names only, never secret values.")
                    dependency_fields["topic"] = st.text_input("Pub/Sub topic names")
                check_submitted = st.form_submit_button(
                    "Verify project requirements" if targets or "iam" in kinds else "Check APIs in this project",
                )
            if check_submitted:
                try:
                    dependency_names = {
                        kind: [name.strip() for name in value.split(",") if name.strip()]
                        for kind, value in dependency_fields.items()
                    }
                    with st.spinner("Checking application resources…"):
                        verification = verify_assessment_requirements(report, workload_project, dependency_names)
                except ValueError as exc:
                    st.error(f"Could not check workload access: {exc}")
                else:
                    if report.get("access_verification") != verification:
                        st.session_state.pop("approved_assessment", None)
                    report["access_verification"] = verification
                    report["architecture_diagrams"] = build_architecture_diagrams(report)
                    report["archify_specs"] = build_archify_specs(report)
        verification = report.get("access_verification", {})
        iam_check = verification.get("iam")
        requirements = report.get("access_requirements", [])
        if not requirements:
            st.info("The assessment did not identify specific access requirements. Review the evidence gaps.")
        apis = verification.get("apis", {})
        if requirements:
            st.subheader("Current vs. required access")
            st.table([
                _access_comparison(item, apis, iam_check) for item in requirements
            ])
            st.caption("API enablement, identity permissions, and network access are checked separately.")
        supported_apis = {
            item.get("api_service") for item in requirements
            if item["kind"] == "api" and not item.get("evidence_unverified")
        }
        apis_eligible_for_enablement = {name: check for name, check in apis.items() if name in supported_apis}
        if any(item["status"] == "Missing" for item in apis_eligible_for_enablement.values()):
            st.subheader("Review API enablement")
            plan = build_api_enablement_plan(
                {**verification, "apis": apis_eligible_for_enablement},
                os.getenv("ASSESSMENT_EXECUTOR_SERVICE_ACCOUNT", "").strip(),
                os.getenv("ASSESSMENT_EXECUTOR_PROJECT_NUMBER", "").strip(),
            )
            if plan is None:
                st.caption("Ask your administrator to configure API execution for this project.")
            elif report.get("api_enablement", {}).get("plan_id") != plan.id:
                st.text(f"Project: {plan.project} ({plan.project_number})\nExecution account: {plan.executor}")
                st.text("Enable " + ", ".join(plan.services))
                with st.form(f"enable_apis_{plan.id}", clear_on_submit=True):
                    approved = st.checkbox("I approve enabling the listed APIs in this exact project.")
                    submit = st.form_submit_button("Enable approved APIs")
                if submit and not approved:
                    st.warning("Confirm approval of this plan before submitting.")
                elif submit:
                    try:
                        with st.spinner("Enabling approved APIs and checking their status…"):
                            report["api_enablement"] = execute_api_enablement(plan, plan.id)
                    except (GoogleAuthError, ValueError, RuntimeError) as exc:
                        st.error(f"API enablement could not be confirmed: {exc} Recheck status before retrying.")
        if applied := report.get("api_enablement"):
            st.subheader("API enablement result")
            st.text(f"Project: {applied['project']} · Operation: {applied['operation'] or 'No submission needed'}")
            for service, status in applied["services"].items():
                if verification.get("project") == applied["project"] and apis.get(service, {}).get("state") == "ENABLED":
                    status = "Enabled (verified)"
                st.text(f"{service} · {status}")
            if "Submitted — not yet verified" in applied["services"].values():
                st.caption("Use the read-only project requirements check again to confirm pending APIs.")
        if requirements:
            st.caption("Expand an item for its evidence or why it could not be checked.")
        for number, item in enumerate(sorted(requirements, key=lambda requirement: requirement["kind"] == "api")):
            check = _requirement_check(item, apis, iam_check)
            status = (
                {"Confirmed": "Enabled", "Missing": "Disabled"}.get(check["status"], check["status"])
                if check else "Not checked"
            )
            detail, next_step = {
                "api": ("No API enablement check has been run for this item.",
                        "Enter the application project above and click Check APIs in this project."),
                "iam": ("Direct project checks require an exact IAM role, principal, and project scope.",
                        "Run Verify project requirements for project bindings. Ask the resource owner to check other scopes."),
                "network": ("This screen does not test the live network path.",
                            "Ask the network owner to confirm connectivity from the workload to the target."),
            }[item["kind"]]
            with st.expander(f"{item['api_service'] or item['resource']} · {status}"):
                st.text(f"Resource: {item['resource']}\nIdentity: {item['identity']}\nAccess: {item['access_needed']}")
                if item["kind"] == "iam":
                    st.text(f"Role: {item.get('iam_role') or 'Unresolved'}")
                    st.text(f"Principal: {item.get('iam_member') or 'Unresolved'}")
                    st.text(f"Policy scope: {item.get('iam_scope', 'unknown')}")
                st.text(item["rationale"])
                st.text("Evidence: " + (", ".join(item["evidence"]) or "None cited"))
                if item.get("evidence_unverified"):
                    st.warning("Proposed access. The assessment could not confirm the source supporting this requirement.")
                    show_issue_conversation(
                        f"Confirm the proposed {item['access_needed']} for {item['identity']} on {item['resource']}.",
                        None, f"access-requirement-{number}",
                    )
                st.text(check["detail"] if check else detail)
                action = check.get("next_step") if check else next_step
                if action:
                    st.caption(action)
                project = verification.get("project")
                request_key = (
                    project, item["kind"], item.get("api_service"), item["resource"],
                    item.get("iam_role"), item.get("iam_member"), item["identity"],
                    item["access_needed"], item.get("iam_scope"),
                )
                requests = st.session_state.setdefault("access_review_requests", {})
                if request_id := requests.get(request_key):
                    review_status = _access_review_store().status(request_id)
                    if review_status == "approved":
                        st.info("Admin approved the request. Verify the project's access to confirm the grant.")
                        if st.button("Verify approved access", key=f"verify-admin-access-{number}"):
                            fresh = verify_assessment_requirements(report, project, {})
                            fresh_check = _requirement_check(item, fresh.get("apis", {}), fresh.get("iam"))
                            if fresh_check and fresh_check["status"] in {"Confirmed", "Direct binding found"}:
                                st.success("Admin approval recorded and requested access confirmed in Google Cloud.")
                            else:
                                st.warning("Admin approval recorded. The requested access is still unverified.")
                    elif review_status == "declined":
                        st.warning("The administrator declined this request.")
                    elif review_status == "pending":
                        st.info("Awaiting administrator decision.")
                        st.button("Refresh approval status", key=f"refresh-admin-access-{number}")
                    else:
                        st.caption("This request expired. You can submit a new request.")
                        if st.button("Clear expired request", key=f"clear-admin-access-{number}"):
                            requests.pop(request_key, None)
                            st.rerun()
                elif project and status in {"Disabled", "No direct binding found", "Couldn’t verify", "Not checked"}:
                    service = item.get("api_service") or item["resource"]
                    try:
                        admin = access_admin(Path(__file__).resolve().with_name("config.yaml"), service)
                    except ValueError as exc:
                        st.error(str(exc))
                    else:
                        if admin is None:
                            st.caption("Set the administrator for this service in the app’s config.yaml.")
                        else:
                            body = access_request_text(project, item, status)
                            st.text(f"Access review recipient: {admin}")
                            st.text(body)
                            if st.button("Email admin for access review", key=f"email-access-{number}"):
                                try:
                                    url = review_base_url()
                                    request_id, token = _access_review_store().create(admin, body)
                                    send_access_request(admin, f"{body}\n\nReview request: {url}?access_review={token}")
                                except (ValueError, RuntimeError) as exc:
                                    st.error(str(exc))
                                else:
                                    requests[request_key] = request_id
                                    st.rerun()
    with current_state:
        if verification:
            st.subheader("What we verified")
            st.caption(f"Application project checked: {verification['project']}")
            for gap in verification.get("gaps", []):
                st.warning(gap)
        if targets:
            st.subheader("Cloud Run services")
            verified = verification.get("cloud_run") or targets
            readiness_labels = {
                "CONDITION_SUCCEEDED": "Ready",
                "CONDITION_FAILED": "Readiness check failed",
                "CONDITION_PENDING": "Readiness pending",
                "CONDITION_RECONCILING": "Updating",
            }
            st.table([
                {
                    "Service": item["service"] or "Name unresolved",
                    "Region": item["region"] or "Unknown",
                    "Status": (
                        readiness_labels.get(item.get("readiness"), "Found · readiness unknown")
                        if item.get("status") == "Service found" else item.get("status", "Not checked")
                    ),
                    "Latest ready revision": (item.get("latest_ready_revision") or "—").rsplit("/", 1)[-1],
                }
                for item in verified
            ])
            for target in verified:
                with st.expander(f"Source and check details for {target['service'] or 'unresolved service'}"):
                    st.text(f"Script: {target['source']}:{target['line']}")
                    st.text(f"Script project: {target['project'] or 'Unresolved'}")
                    if target.get("checked_project"):
                        st.text(target["detail"])
                    if target.get("latest_ready_revision"):
                        st.text(f"Revision resource: {target['latest_ready_revision']}")
                    if settings := target.get("script_settings"):
                        st.caption("Settings declared in the deployment script")
                        st.json(settings)
                    if template := target.get("configured_template"):
                        st.caption("Current Cloud Run service template. This can differ from the revision serving traffic.")
                        st.json(template)
            st.caption("Readiness does not verify application behavior or access to dependencies.")
        if dependencies := verification.get("dependencies"):
            st.subheader("Dependency resource checks")
            for item in dependencies:
                with st.expander(f"{item['kind']} · {item['name']} · {item['status']}"):
                    if "configuration" in item:
                        for field, value in item["configuration"].items():
                            st.text(f"{field}: {value if value is not None else 'Not reported'}")
                    else:
                        st.text(item["detail"])
            st.caption("These read-only checks verify metadata. They do not test runtime IAM, access secret values, or measure latency.")
        if not verification:
            st.info("Run verification in Access needed to compare workspace evidence with Google Cloud.")
        if iam_check:
            st.caption(f"Assessment authentication: {iam_check['authentication']}")
    with diagrams_panel:
        st.subheader("Architecture diagrams")
        architecture = report.get("current_architecture", {})
        if len(architecture.get("services", [])) > 1 and not architecture.get("connections"):
            st.warning("The assessment identified components but found no connections it could cite.")
        specs = build_archify_specs(report)
        views = [key for key in ("workflow", "proposed_workflow", "current", "proposed") if key in specs]
        if not views:
            st.info("There is no architecture evidence to display yet.")
        else:
            titles = dict(DIAGRAM_TITLES)
            if report.get("greenfield"):
                titles["current"] = "Declared infrastructure"
            view = st.selectbox("Diagram view", views, format_func=titles.__getitem__)
            spec = json.dumps(specs[view], ensure_ascii=False, indent=2)
            digest = sha256(spec.encode("utf-8")).hexdigest()
            renders = st.session_state.setdefault("archify_views", {})
            if digest not in renders:
                try:
                    with st.spinner("Rendering with Archify…"):
                        renders[digest] = (render_archify_view(report, view), None)
                except (RuntimeError, ValueError) as exc:
                    renders[digest] = (None, str(exc))
                if len(renders) > 4:
                    del renders[next(iter(renders))]
            html, error = renders[digest]
            if html is not None:
                components.html(html.decode("utf-8"), height=720, scrolling=True)
                st.download_button("Download interactive HTML", html, f"{view}.html", "text/html")
            else:
                st.caption(error)
                if fallback := build_architecture_diagrams(report).get(view):
                    st.graphviz_chart(fallback)
            if not specs[view]["connections"]:
                st.caption("No connections were established for this view by the available evidence.")
            if view == "workflow":
                st.caption("Stage labels show the evidenced host. Arrows identify the service each stage calls.")
            elif view == "proposed_workflow":
                st.caption("Proposed hosts and their dependencies are shown alongside the workspace-backed application flow.")
            st.download_button("Download Archify specification", spec, f"{view}.json", "application/json")
    with resources:
        st.text(report["summary"])
        if recommendations := report.get("processing_recommendations"):
            st.subheader("Pipeline processing recommendations")
            names = {
                "batch": "Batch", "event_triggered_batch": "Event-triggered batch",
                "streaming": "Streaming", "synchronous": "Synchronous",
                "undetermined": "Needs evidence",
            }
            for item in recommendations:
                with st.expander(f"{item['stage']} · {names[item['mode']]}"):
                    st.text(f"Trigger: {item['trigger']}")
                    st.text(item["rationale"])
                    st.text(f"Alternative: {item['alternative']}")
                    st.text(f"Verify: {item['validation_check']}")
                    st.caption("Evidence: " + (", ".join(item["evidence"]) or "Evidence needed"))
        target = report.get("recommended_deployment_target")
        if target:
            selected = next(resource for resource in report["resources"] if resource["id"] == target["resource_id"])
            st.subheader("Recommended deployment target")
            st.text(f"{selected['resource_type']} ({selected['id']})")
            st.text(target["rationale"])
            show_deployment_verification_checks(target, "proposal-check")
            for number, requirement in enumerate(target["unresolved_requirements"], start=1):
                st.warning(requirement)
                show_issue_conversation(requirement, None, f"proposal-requirement-{number}")
        st.subheader("Prioritized improvements")
        improvements = report.get("improvement_plan", [])
        priority_order = {"high": 0, "medium": 1, "low": 2}
        for item in sorted(improvements, key=lambda entry: priority_order[entry["priority"]]):
            with st.expander(f"{item['priority'].capitalize()} priority · {item['title']}", expanded=True):
                st.text(f"Current: {item['current_state']}")
                st.text(f"Proposed: {item['proposed_change']}")
                st.text(f"Expected benefit: {item['expected_benefit']}")
                st.text(f"Success check: {item['success_check']}")
                if item["affected_resources"]:
                    st.caption("Affected resources: " + ", ".join(item["affected_resources"]))
                st.caption("Evidence: " + (", ".join(item["evidence"]) or "Evidence needed"))
        if not improvements:
            st.caption("No prioritized improvements were supplied. Review the recommendations and evidence gaps below.")
        for resource in report["resources"]:
            with st.expander(f"{resource['id']} · {resource['resource_type']}"):
                st.text(resource["purpose"])
                if resource["settings"]:
                    st.dataframe([
                        {
                            "Setting": name,
                            "Value": "Needs input" if setting["value"] is None else str(setting["value"]),
                            "Unit": setting.get("unit") or "",
                            "Rationale": setting["rationale"],
                        }
                        for name, setting in resource["settings"].items()
                    ], hide_index=True)
                st.text("Dependencies: " + (", ".join(resource["depends_on"]) or "None listed"))
                st.text("Evidence: " + (", ".join(resource["evidence"]) or "None cited"))
                if resource.get("evidence_unverified"):
                    st.caption("Proposed resource. Some cited support could not be verified.")
                coverage = report.get("validation_coverage", {}).get(resource["id"])
                if coverage:
                    st.caption(coverage)
    with tradeoffs:
        st.subheader("Alternatives considered")
        for item in report.get("alternatives", []):
            with st.expander(item["option"]):
                st.text(item["trade_off"])
                st.text(f"Why it was not selected: {item['reason_not_selected']}")
                st.caption("Evidence: " + (", ".join(item["evidence"]) or "Evidence needed"))
        if not report.get("alternatives"):
            st.caption("The assessment did not document an alternative.")
        st.subheader("Well-Architected review")
        by_pillar = {item["pillar"]: item for item in report.get("framework_review", [])}
        for pillar in ("operations", "security", "reliability", "cost", "performance", "sustainability"):
            item = by_pillar.get(pillar)
            with st.expander(pillar.capitalize()):
                if item:
                    st.text(item["assessment"])
                    st.text(f"Verify: {item['verification_needed']}")
                    st.caption("Evidence: " + (", ".join(item["evidence"]) or "Evidence needed"))
                else:
                    st.caption("This pillar was not assessed.")
    with evidence:
        sources = report.get("sources", {})
        if not sources:
            st.info("No evidence sources were retrieved.")
        for source_id, source in sources.items():
            label = source.get("title") or source.get("source") or source_id
            with st.expander(f"{source_id} · {label}"):
                if source.get("snippet"):
                    st.text(source["snippet"])
                if source.get("url", "").startswith("https://docs.cloud.google.com/"):
                    st.link_button("Open Google Cloud documentation", source["url"])
                else:
                    st.json(source)
    with review:
        if plan := report.get("assessment_plan"):
            with st.expander("Assessment plan"):
                st.text(plan["question"])
                st.text(f"Decision: {plan['decision']}")
                st.text(f"Workspace scope: {plan['scope']}")
                for criterion in plan["decision_criteria"]:
                    st.text(criterion)
                if plan.get("diagnostic_focus"):
                    st.text(f"Diagnostics: {plan['diagnostic_focus']}")
                for follow_up in report.get("planner_follow_up", []):
                    st.text(f"Follow-up: {follow_up}")
        for title, key in (
            ("Verification steps", "verification_steps"),
            ("Assumptions", "assumptions"),
            ("Evidence gaps", "evidence_gaps"),
        ):
            st.subheader(title)
            for number, item in enumerate(report[key], start=1):
                st.text(item)
                if key == "evidence_gaps":
                    show_issue_conversation(item, None, f"evidence-gap-{number}")
            if not report[key]:
                st.caption("None reported.")

def browse_workspace() -> None:
    st.session_state.pop("workspace_browse_error", None)
    try:
        entered = Path(st.session_state.get("workspace_path") or Path.cwd()).expanduser()
        selected = pick_folder(entered.resolve() if entered.is_dir() else Path.cwd())
        if selected is None:
            return
        preview_workspace(str(selected))
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        st.session_state["workspace_browse_error"] = (
            "Could not select a folder. Check for a macOS dialog or enter the path manually."
        )
        return
    st.session_state["workspace_path"] = str(selected)


def preview_workspace(folder: str | None = None) -> None:
    st.session_state.pop("workspace_preview", None)
    folder = folder if folder is not None else st.session_state.get("workspace_path", "")
    if not folder.strip():
        return
    try:
        files = discover_workspace_files(Path(folder.strip()).expanduser())
    except OSError:
        return
    counts = Counter(item.category for item in files)
    st.session_state["workspace_preview"] = (folder, dict(counts), [item.source for item in files[:25]])


def main() -> None:
    st.set_page_config(page_title="CloudArchitect AI", layout="wide")
    if (Path(__file__).resolve().parent / ".streamlit" / "secrets.toml").is_file():
        # Accessing Streamlit secrets loads root-level server settings into the environment.
        st.secrets.get("ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT")
    if token := st.query_params.get("access_review"):
        show_admin_access_review(token)
        return
    st.title("CloudArchitect AI")
    st.caption("Assess an existing application or propose an initial GCP architecture.")
    inputs, content = st.columns([1, 2])
    with inputs:
        st.subheader("Workspace inputs")
        greenfield = st.radio(
            "Starting point", ("Optimize existing infrastructure", "Plan a first deployment"),
            help="Choose first deployment when the application has no infrastructure deployed.",
        ) == "Plan a first deployment"
        path_field, picker = st.columns([4, 1], vertical_alignment="bottom")
        folder = path_field.text_input(
            "Local workspace folder",
            help="Optional for a first deployment. Add a folder to assess existing code or design documents.",
            key="workspace_path", on_change=preview_workspace,
        )
        native_picker = sys.platform == "darwin" and st.get_option("server.address") in {"127.0.0.1", "::1"}
        picker.button(
            "Browse…", on_click=browse_workspace, disabled=not native_picker,
            help="Open the macOS folder chooser" if native_picker else "Available on macOS when run on localhost.",
        )
        if error := st.session_state.pop("workspace_browse_error", None):
            st.error(error)
    brave_key = ""
    brave_key_error = None
    with inputs.expander("App configuration"):
        uploaded_key = st.file_uploader("Brave Search API key JSON", type=["json"])
        if uploaded_key is not None:
            try:
                brave_key = read_brave_key_json(uploaded_key.getvalue())
            except ValueError as exc:
                brave_key_error = str(exc)
                st.error(brave_key_error)
            else:
                st.success("Using the uploaded key for this session.")
        elif os.getenv("BRAVE_SEARCH_API_KEY", "").strip():
            st.caption("Brave Search uses the server-configured key.")
        else:
            st.caption("Upload a Brave key to retrieve current Google Cloud documentation.")
    with inputs, st.form("assessment"):
        goal = st.text_input("Architecture goal", placeholder="Deploy this API with low operational overhead")
        question = st.text_input("Specific question (optional)")
        constraints = st.text_area("Constraints (optional)", placeholder="Budget, region, or services to keep")
        project = os.getenv("GOOGLE_CLOUD_PROJECT", "").strip()
        if project:
            st.caption("IT-managed Gemini project")
            st.text(project)
        else:
            project = st.text_input(
                "Your Google Cloud project for Gemini",
                placeholder="e.g. my-assessment-project",
                help="Use a project where you have Vertex AI access. The app uses credentials configured on this machine.",
            )
        st.caption("This project runs the assistant. Choose the application project separately when checking APIs.")
        configured_model = os.getenv("VERTEX_MODEL", "").strip()
        model_options = list(dict.fromkeys(filter(None, (configured_model, *VERTEX_MODELS))))
        model = st.selectbox(
            "Vertex AI model", model_options,
            help="Choose a Gemini model available in your Google Cloud project and location.",
        )
        submitted = st.form_submit_button("Generate proposal", type="primary", disabled=bool(brave_key_error))

    with inputs.expander("Google Cloud access preflight"):
        st.caption("Check what this app’s credentials can read before running an assessment.")
        with st.form("access_preflight"):
            preflight_project = st.text_input(
                "Project to check", placeholder="e.g. signal-decision-engine",
                help="Use the project that hosts the application, which may differ from the Gemini project.",
            )
            preflight_requested = st.form_submit_button("Check assessment identity and access")
        if preflight_requested:
            st.session_state.pop("access_preflight_result", None)
            try:
                with st.spinner("Checking project permissions…"):
                    st.session_state["access_preflight_result"] = run_access_preflight(preflight_project)
            except (GoogleAuthError, ValueError) as exc:
                st.error(f"Could not run access preflight: {exc}")
        if result := st.session_state.get("access_preflight_result"):
            st.text(f"Identity: {result['identity']}\nProject checked: {result['project']}")
            if not result["service_account"]:
                st.caption("Use your team’s service-account impersonation setup to verify a dedicated identity.")
            st.dataframe(result["checks"], hide_index=True)
            st.caption("Project permission checks do not establish access to every individual resource.")

    if (preview := st.session_state.get("workspace_preview")) and preview[0] == folder:
        root, counts, samples = preview
        inputs.success(f"Workspace loaded: {root}")
        if counts:
            inputs.caption("Files found: " + ", ".join(f"{count} {kind}" for kind, count in sorted(counts.items())))
            with inputs.expander("Preview discovered files"):
                st.text("\n".join(samples))
                if sum(counts.values()) > len(samples):
                    st.caption(f"Showing the first {len(samples)} files.")
        else:
            inputs.caption("No supported files found. The assessment may need more evidence about the current deployment.")

    def assess(
        folder: str, goal: str, question: str, constraints: str, project: str, model: str, *,
        answer_only: bool = False, greenfield: bool = False,
        prior_verification: dict | None = None,
        conversation_update: bool = False,
        resume_planner: bool = False,
        issue_context: tuple[str, str] | None = None,
    ) -> bool:
        try:
            if answer_only:
                with st.spinner("Reviewing the proposal and evidence…"), vertex_reasoner(
                    project.strip(), os.environ.get("GOOGLE_CLOUD_LOCATION", "global"), model.strip(),
                ) as reason:
                    context = {
                        "goal": goal, "constraints": constraints, "question": question,
                        "proposal": st.session_state["assessment_report"],
                        "execution_capabilities": execution_capabilities(),
                        "user_reported_inputs": st.session_state.get("conversation_inputs", []),
                        "user_input_context": st.session_state.get("conversation_input_context", {}),
                        "conversation": [
                            (role, message[:1200]) for role, message in st.session_state["conversation"][-12:]
                        ],
                    }
                    if issue_context:
                        context["deployment_issue"], context["question_shown_to_user"] = issue_context
                    raw = request_json(
                        reason, prompt_text("conversation") + "\n" + json.dumps(context),
                        ConversationReply.model_json_schema(),
                    )
                    reply = ConversationReply.model_validate_json(raw)
            else:
                if brave_key_error:
                    raise ValueError(brave_key_error)
                paused_state = {}
                with st.status("Planning the architecture assessment…", expanded=False) as progress:
                    report = run_assessment(
                        folder, goal, question, constraints, project, model,
                        brave_key=brave_key, greenfield=greenfield,
                        prior_verification=prior_verification,
                        user_inputs=st.session_state.get("conversation_inputs", []) if conversation_update else [],
                        user_input_context=(
                            st.session_state.get("conversation_input_context", {}) if conversation_update else {}
                        ),
                        progress=lambda message: progress.update(label=message),
                        resume_state=st.session_state.get("paused_assessment") if resume_planner else None,
                        capture_state=paused_state,
                    )
                    progress.update(label=f"Assessment ready in {report['generation_seconds']:g} seconds", state="complete")
        except ValueError as exc:
            st.error(f"Assessment could not complete: {exc}")
        except APIError as exc:
            st.error(vertex_error_message(exc))
            if exc.message:
                with st.expander("Vertex AI error details", expanded=True):
                    st.text(exc.message[:2000])
        except DefaultCredentialsError:
            st.error("Application Default Credentials were not found. Run gcloud auth application-default login.")
        except GoogleAuthError:
            st.error("Google Cloud credentials could not be used. Check your Application Default Credentials.")
        except OSError:
            st.error("Could not read the workspace or reach a required service. Check the folder and connection.")
        except RuntimeError as exc:
            st.error(f"Assessment could not complete: {exc}")
        else:
            if answer_only:
                inputs_added = reply.inputs_from(question)
                if inputs_added:
                    existing = st.session_state.get("conversation_inputs", [])
                    retained = list(dict.fromkeys([*existing, *inputs_added]))[-16:]
                    context = st.session_state.get("conversation_input_context", {})
                    thread = st.session_state["conversation"]
                    if issue_context and issue_context[1]:
                        context = {**context, **dict.fromkeys(inputs_added, issue_context[1][:1200])}
                    elif thread and thread[-1][0] == "assistant":
                        context = {**context, **dict.fromkeys(inputs_added, thread[-1][1][:1200])}
                    st.session_state["conversation_inputs"] = retained
                    st.session_state["conversation_input_context"] = {
                        item: context[item] for item in retained if item in context
                    }
                if reply.proposal_update:
                    st.session_state["conversation_update"] = (question, reply.proposal_update)
                elif inputs_added and "conversation_update" not in st.session_state:
                    st.session_state["conversation_update"] = (question, "Incorporate the new user-reported inputs.")
                message = reply.answer
                if reply.follow_up:
                    message += "\n\n" + format_input_request(reply.follow_up.model_dump())
                if issue_context and issue_context[1]:
                    original_question = ("assistant", issue_context[1])
                    if not st.session_state["conversation"] or not (
                        st.session_state["conversation"][-1][0] == "assistant"
                        and st.session_state["conversation"][-1][1].endswith(issue_context[1])
                    ):
                        st.session_state["conversation"].append(original_question)
                if issue_context:
                    st.session_state["last_conversation_reply"] = reply.model_dump()
                st.session_state["conversation"].extend([("user", question), ("assistant", message)])
                return True
            st.session_state["assessment_report"] = report
            if paused_state:
                st.session_state["paused_assessment"] = paused_state
            else:
                st.session_state.pop("paused_assessment", None)
            st.session_state["proposal_version"] = st.session_state.get("proposal_version", 0) + 1
            if not conversation_update:
                st.session_state["conversation"].append(("user", question or goal))
                st.session_state["conversation_start"] = 1 if report.get("status") == "awaiting_input" else 2
            message = report["summary"]
            if report.get("status") == "awaiting_input":
                message = format_input_request(report["input_request"])
            st.session_state["conversation"].append(("assistant", message))
            return True
        return False

    if inputs.button("Clear assessment", disabled="assessment_report" not in st.session_state):
        for key in (
            "assessment_report", "assessment_inputs", "conversation", "approved_assessment",
            "proposal_version", "archify_views", "conversation_inputs", "conversation_update",
            "conversation_input_context",
            "pending_issue_reply", "inline_issue_replies", "paused_assessment",
        ):
            st.session_state.pop(key, None)

    with content:
        if submitted:
            for key in (
                "assessment_report", "assessment_inputs", "approved_assessment", "proposal_version",
                "archify_views", "conversation_inputs", "conversation_update",
                "conversation_input_context",
                "pending_issue_reply", "inline_issue_replies", "paused_assessment",
            ):
                st.session_state.pop(key, None)
            st.session_state["conversation"] = []
            if assess(folder, goal, question, constraints, project, model, greenfield=greenfield):
                st.session_state["assessment_inputs"] = (folder, goal, constraints, project, model)

        results_panel = st.container()
        review_panel = st.container()
        active_inputs = st.session_state.get("assessment_inputs")
        if active_inputs:
            active_folder, active_goal, active_constraints, active_project, active_model = active_inputs
            with review_panel:
                st.subheader("Architecture conversation")
                thread = st.container()
                if inline := st.session_state.pop("pending_issue_reply", None):
                    issue_key, issue, original_question, answer = inline
                    if assess(
                        active_folder, active_goal, answer, active_constraints, active_project, active_model,
                        answer_only=True, issue_context=(issue, original_question),
                    ):
                        st.session_state.setdefault("inline_issue_replies", {})[issue_key] = (
                            st.session_state.pop("last_conversation_reply")
                        )
                current_report = st.session_state.get("assessment_report") or {}
                awaiting_input = current_report.get("status") == "awaiting_input"
                request = current_report.get("input_request") or {}
                placeholder = (
                    "Reply with your decision about the proposed next step"
                    if awaiting_input and request.get("request_type") == "risk_permission"
                    else "Reply to the Planner or tell it what you don’t know"
                    if awaiting_input else "Ask a question, add details, or request a change"
                )
                question_text = st.chat_input(placeholder, key="architecture_chat")
                if question_text and question_text.strip():
                    answer = question_text.strip()
                    if awaiting_input:
                        request = current_report["input_request"]
                        prior = st.session_state.get("conversation_inputs", [])
                        st.session_state["conversation_inputs"] = list(dict.fromkeys([*prior, answer]))[-16:]
                        context = st.session_state.get("conversation_input_context", {})
                        st.session_state["conversation_input_context"] = {
                            **context, answer: request["question"],
                        }
                        st.session_state["conversation"].append(("user", answer))
                        if assess(
                            active_folder, active_goal, current_report.get("original_question", ""), active_constraints,
                            active_project, active_model, greenfield=current_report.get("greenfield", False),
                            prior_verification=current_report.get("access_verification"), conversation_update=True,
                            resume_planner=True,
                        ):
                            st.session_state.pop("approved_assessment", None)
                            st.session_state.pop("conversation_update", None)
                            st.rerun()
                    else:
                        assess(
                            active_folder, active_goal, answer, active_constraints,
                            active_project, active_model, answer_only=True,
                        )
                if not awaiting_input and (pending := st.session_state.get("conversation_update")):
                    request, change = pending
                    st.caption(change)
                    if st.button("Update proposal from conversation"):
                        previous = st.session_state["assessment_report"]
                        prior_design = {
                            "summary": previous["summary"],
                            "target": previous.get("recommended_deployment_target"),
                            "resources": previous["resources"],
                        }
                        contextual_question = (
                            f"{prompt_text('revision')}\nUser message: {request}\nSuggested change: {change}\n\n"
                            f"Previous recommendation (for reference): {json.dumps(prior_design)[:6000]}"
                        )
                        if assess(
                            active_folder, active_goal, contextual_question, active_constraints,
                            active_project, active_model, greenfield=previous.get("greenfield", False),
                            prior_verification=previous.get("access_verification"), conversation_update=True,
                        ):
                            st.session_state.pop("conversation_update", None)
                            st.session_state.pop("approved_assessment", None)
                            st.session_state.pop("inline_issue_replies", None)
                            st.rerun()
            with thread:
                for role, message in st.session_state["conversation"][st.session_state.get("conversation_start", 2):]:
                    with st.chat_message(role):
                        st.text(message)

        with results_panel:
            report = st.session_state.get("assessment_report")
            if report and report.get("status") == "awaiting_input":
                if report["input_request"].get("request_type") == "risk_permission":
                    st.header("Assessment paused for your decision")
                else:
                    st.header("Assessment needs input")
                st.info("Reply in Architecture conversation to continue the assessment.")
            elif report:
                version = st.session_state["proposal_version"]
                st.header("Architecture proposal")
                approved = st.session_state.get("approved_assessment")
                if approved:
                    st.success(f"Version {version} · Approved")
                    proposal_panel, deployment_panel = st.tabs(
                        ("Proposal", "Deployment"), default="Deployment",
                    )
                    with deployment_panel:
                        show_deployment_review(approved)
                else:
                    st.info(f"Version {version} · Ready for review")
                    proposal_panel = st.container()
                with proposal_panel:
                    show_report(report)
                    st.caption("Architecture approval opens deployment review. Cloud changes require separate approval.")
                    actions = st.columns(2)
                    if not approved and actions[0].button(
                        "Approve this architecture", key=f"approve-{version}", type="primary",
                    ):
                        st.session_state["approved_assessment"] = json.dumps(report)
                        st.rerun()
                    actions[1].download_button(
                        "Download approved architecture" if approved else "Download proposal",
                        approved or json.dumps(report, indent=2),
                        file_name=f"cloudarchitect-proposal-v{version}.json", mime="application/json",
                    )
            else:
                st.subheader("Architecture proposal")
                st.caption("Run an assessment to see the proposal and supporting evidence.")


if __name__ == "__main__":
    main()
