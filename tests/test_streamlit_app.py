import json
import shutil
from contextlib import contextmanager
from pathlib import Path

import pytest


@pytest.fixture
def isolated_streamlit_app(tmp_path_factory, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "streamlit_app.py"
    app = tmp_path_factory.mktemp("streamlit-app") / source.name
    shutil.copyfile(source, app)
    monkeypatch.delenv("CLOUDARCHITECT_DEPLOYMENT_CONFIG", raising=False)
    return app


def test_planner_asks_and_follows_up_in_chat(tmp_path, monkeypatch, isolated_streamlit_app):
    from cloud_architect.assessment import vertex

    app_test = pytest.importorskip("streamlit.testing.v1").AppTest
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo")
    monkeypatch.delenv("VERTEX_MODEL", raising=False)
    prompts = []

    @contextmanager
    def model(*args):
        def reason(prompt):
            prompts.append(prompt)
            brief = {
                "question": "Assess the application.",
                "decision": "Choose a baseline.",
                "scope": "Runtime and data.",
            }
            if len(prompts) == 1:
                return json.dumps({**brief, "tasks": ["review_baseline"]})
            assert "No Terraform plan JSON was supplied" in prompt
            return json.dumps({
                **brief,
                "input_request": {
                    "question": (
                        "Where must data stay? What peak traffic do you expect?"
                        if len(prompts) == 2 else "Which Australian region should we use?"
                    ),
                    "why_it_matters": "These answers affect the deployment baseline.",
                    "request_type": "clarification" if len(prompts) == 2 else "risk_permission",
                },
            })
        yield reason

    monkeypatch.setattr(vertex, "vertex_reasoner", model)
    app = app_test.from_file(isolated_streamlit_app).run()
    app.text_input[0].set_value(str(tmp_path))
    app.text_input[1].set_value("Deploy an API")
    next(field for field in app.selectbox if field.label == "Vertex AI model").set_value("gemini-3.7-flash")
    next(button for button in app.button if button.label == "Generate proposal").click().run()
    assert not app.exception and not app.error
    assert "Where must data stay?" in app.chat_message[0].text[0].value
    before_reply = app.session_state["paused_assessment"]["baseline_review"]
    app.chat_input[0].set_value("Australia, 20 requests per second.").run()
    assert not app.exception and not app.error
    assert len(prompts) == 3
    assert app.session_state["paused_assessment"]["baseline_review"] == before_reply
    assert "Australia, 20 requests per second." in prompts[-1]
    assert "Which Australian region" in app.chat_message[-1].text[0].value
    assert any(item.value == "Assessment paused for your decision" for item in app.header)
    assert all(button.label != "Resume assessment" for button in app.button)


def test_greenfield_assessment_form_runs_graph_and_displays_report(tmp_path, monkeypatch, isolated_streamlit_app):
    app_test = pytest.importorskip("streamlit.testing.v1").AppTest
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "demo")
    monkeypatch.setenv("ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT", "deployer@demo.iam.gserviceaccount.com")
    monkeypatch.setenv("ASSESSMENT_DEPLOYER_PROJECT_NUMBER", "123")
    monkeypatch.setenv("ASSESSMENT_EXECUTOR_SERVICE_ACCOUNT", "executor@demo.iam.gserviceaccount.com")
    monkeypatch.setenv("ASSESSMENT_EXECUTOR_PROJECT_NUMBER", "123")
    monkeypatch.delenv("VERTEX_MODEL", raising=False)
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)

    @contextmanager
    def model(*args):
        assert args[0] == "demo" and args[2] == "gemini-3.7-flash"
        def reason(prompt):
            assert "Deploy an API" in prompt
            if prompt.startswith("You are the Planner Agent"):
                return json.dumps({
                    "question": "How should the API be deployed?",
                    "decision": "Choose a hosting service",
                    "scope": "API runtime",
                    "decision_criteria": ["Minimize operations."],
                })
            if prompt.startswith("Answer questions"):
                assert "Why Cloud Run?" in prompt
                assert "Start with a direct answer in plain language" in prompt
                assert "without opening the evidence panel" in prompt
                assert '"deployment_account_and_project_configured": true' in prompt
                assert "Create a Cloud Deploy pipeline and Cloud Run target" in prompt
                assert "does not create Qdrant Cloud clusters or collections" in prompt
                if '"deployment_issue": "Confirm the staging runtime service account."' in prompt:
                    return json.dumps({
                        "answer": "Use the runtime identity configured for the staging service.",
                        "follow_up": {
                            "question": "Which staging service account should the API run as?",
                            "why_it_matters": "The identity determines its artifact bucket access.",
                        },
                    })
                if '"question": "20 requests per second."' in prompt:
                    assert '"deployment_issue": "Size the inference runtime."' in prompt
                    assert '"question_shown_to_user": "What peak request rate should I use' in prompt
                    return json.dumps({
                        "answer": "I’ll use 20 requests per second as the user-reported peak load.",
                        "user_inputs": ["20 requests per second.", "The API uses 64 CPUs."],
                        "proposal_update": "Size the benchmark for 20 requests per second.",
                    })
                if '"question": "How should I verify it?"' in prompt:
                    assert '"user_reported_inputs": ["20 requests per second."]' in prompt
                    assert "What peak request rate should I use for the staging benchmark?" in prompt
                    return json.dumps({"answer": "Run a representative load test at the supplied peak rate."})
                if "What about costs?" in prompt:
                    assert "Cloud Run fits the managed deployment goal." in prompt
                    return json.dumps({
                        "answer": "Review request volume and instance sizing. What peak request rate should I plan for?",
                    })
                return json.dumps({"answer": "Cloud Run fits the managed deployment goal."})
            assert "https://docs.cloud.google.com/architecture/framework" in prompt
            if "Suggested change:" in prompt:
                assert '"U1": {"title": "User-supplied conversation input"' in prompt
            return json.dumps({
                "summary": "Deploy the API as a Cloud Run service.",
                "input_request": None if "Suggested change:" in prompt else {
                    "question": "What peak request rate should I plan for?",
                    "why_it_matters": "This sets the load test target.",
                },
                "architecture_decision": {
                    "recommendation": "Start with one Cloud Run service for the API.",
                    "decisive_tradeoff": "A single runtime keeps operations simple while traffic is unmeasured.",
                    "rollout_readiness": "verification_needed",
                    "readiness_reason": "Latency under representative load is unmeasured.",
                    "next_action": "Benchmark the proposed service with representative requests.",
                    "evidence": ["F1"],
                },
                "resources": [{
                    "id": "api", "resource_type": "cloud_run.service", "purpose": "Serve requests",
                    "settings": {
                        "region": {"value": "us-central1", "rationale": "Initial location"},
                        "max_instances": {"rationale": "Confirm load requirements"},
                    },
                    "depends_on": [], "evidence": [],
                }],
                "recommended_deployment_target": {
                    "resource_id": "api", "rationale": "Managed deployment",
                    "unresolved_requirements": [
                        "Confirm the staging runtime service account.",
                        "Verify the API can read its artifact bucket.",
                    ],
                    "verification_checks": [{
                        "requirement": "Size the inference runtime.",
                        "proposed_baseline": "Benchmark the current service configuration.",
                        "verification_method": "Measure p95 on representative requests at expected concurrency.",
                        "success_criterion": "The measured p95 stays within the request budget.",
                        "evidence": ["F1"],
                        "input_request": {
                            "question": "What peak request rate should I use for the staging benchmark?",
                            "why_it_matters": "The peak rate determines realistic test concurrency.",
                            "answer_examples": ["20 requests per second", "unknown"],
                        },
                    }],
                },
                "assumptions": [], "verification_steps": ["Run a smoke test."], "evidence_gaps": [],
                "alternatives": [{
                    "option": "Operate a VM", "trade_off": "More host control with patching overhead",
                    "reason_not_selected": "Greater operational effort for this API", "evidence": ["F1"],
                }],
                "framework_review": [{
                    "pillar": "operations", "assessment": "Managed hosting reduces host maintenance.",
                    "verification_needed": "Confirm rollout and monitoring ownership.", "evidence": ["F1"],
                }],
                "improvement_plan": [{
                    "title": "Measure API response time", "priority": "high", "affected_resources": ["api"],
                    "current_state": "Latency is unmeasured.", "proposed_change": "Run a baseline load test.",
                    "expected_benefit": "Identify the slowest path.", "success_check": "Record warm and cold p95.",
                    "evidence": [],
                }],
                "access_requirements": [{
                    "kind": "api", "resource": "Cloud Run", "identity": "Deployment operator",
                    "access_needed": "Use the Cloud Run API", "rationale": "Deploy the proposed service",
                    "evidence": [], "api_service": "run.googleapis.com",
                }, {
                    "kind": "api", "resource": "Cloud SQL", "identity": "Runtime service account",
                    "access_needed": "Call the Cloud SQL Admin API", "rationale": "Candidate database administration",
                    "evidence": ["W999"], "api_service": "sqladmin.googleapis.com",
                }],
            })

        yield reason

    monkeypatch.setattr("cloud_architect.assessment.vertex.vertex_reasoner", model)
    rendered = []

    def render_archify(report, view):
        rendered.append(view)
        assert report["resources"][0]["id"] == "api"
        return b"<html><body>Interactive deployment view</body></html>"

    monkeypatch.setattr("cloud_architect.assessment.orchestrator.render_archify_view", render_archify)
    release_name = "projects/demo/locations/us-central1/deliveryPipelines/api/releases/v1"
    pipeline_name = release_name.rsplit("/releases/", 1)[0]
    from cloud_architect.assessment.deployment_discovery import CloudDeployDisabled

    enabled = []
    pipeline_present = []
    release_present = []
    pipeline_lookups = []

    def find_pipelines(project, region):
        pipeline_lookups.append((project, region))
        if not enabled:
            raise CloudDeployDisabled(project, {"status": "Missing", "state": "DISABLED", "project_number": "123"})
        return [pipeline_name] if pipeline_present else []

    def enable_apis(plan, confirmation):
        assert confirmation == plan.id
        assert plan.services == ("clouddeploy.googleapis.com",)
        enabled.append(plan)
        return {"services": {"clouddeploy.googleapis.com": "Enabled (verified)"}}

    monkeypatch.setattr(
        "cloud_architect.assessment.deployment_discovery.discover_delivery_pipelines",
        find_pipelines,
    )
    monkeypatch.setattr("cloud_architect.assessment.api_enablement.execute_api_enablement", enable_apis)
    monkeypatch.setattr(
        "cloud_architect.assessment.deployment_discovery.discover_ready_releases",
        lambda pipeline: {release_name: ["staging"]} if release_present else {},
    )
    existing_revision = "projects/demo/locations/us-central1/services/api/revisions/api-v1"
    rendered_revisions = []
    monkeypatch.setattr(
        "cloud_architect.assessment.deployment_discovery.read_rendered_cloud_run_revision",
        lambda release, target: rendered_revisions[-1] if rendered_revisions else "",
    )
    from cloud_architect.assessment.cloud_run_release import (
        CloudRunReleasePlan,
        _release_manifest,
    )

    created_releases = []

    def prepare_release(inputs):
        inputs = inputs.model_copy(update={"image": "registry.example/api@sha256:" + "a" * 64})
        manifest = _release_manifest(
            {"spec": {"template": {"spec": {"containers": [{"image": "old"}]}}}},
            inputs, "api-reviewed",
        )
        return CloudRunReleasePlan(
            inputs=inputs, run_location="projects/demo/locations/us-central1",
            revision="api-reviewed", manifest_json=json.dumps(manifest),
        )

    def create_release(plan, confirmation, executor, permitted_project):
        assert plan.id == confirmation and permitted_project == "123"
        created_releases.append(plan)
        return {"state": "Rendering requested"}

    monkeypatch.setattr("cloud_architect.assessment.cloud_run_release.discover_single_release_target", lambda _: "staging")
    monkeypatch.setattr("cloud_architect.assessment.cloud_run_release.prepare_cloud_run_release", prepare_release)
    monkeypatch.setattr(
        "cloud_architect.assessment.cloud_run_release.list_release_buckets",
        lambda project: ["approved-bucket", "another-bucket"],
    )
    monkeypatch.setattr("cloud_architect.assessment.cloud_run_release.submit_cloud_run_release", create_release)
    monkeypatch.setattr("cloud_architect.assessment.cloud_run_release.read_release_state", lambda _: ("SUCCEEDED", True))
    from cloud_architect.assessment.deployment_agent import SubmittedRollout

    submissions = []

    def submit(plan, confirmation, executor, project):
        assert confirmation == plan.review_id and project == "123"
        submissions.append(plan)
        return SubmittedRollout(
            name=f"{plan.release}/rollouts/{plan.rollout_id}", operation="operations/demo",
            target_id=plan.target_id, expected_revision=plan.expected_revision, dependency_resources=[],
            submitted_at="2026-12-20T09:00:00Z",
        )

    monkeypatch.setattr("cloud_architect.assessment.deployment_agent.submit_reviewed_rollout", submit)
    monkeypatch.setattr(
        "cloud_architect.assessment.deployment_agent.read_rollout_status",
        lambda receipt: {
            "state": "PENDING_APPROVAL" if receipt.expected_revision == existing_revision else "SUCCEEDED",
            "expected_revision": receipt.expected_revision, "verified": receipt.expected_revision != existing_revision,
        },
    )
    provisioned = []

    def provision(plan, confirmation):
        assert confirmation == plan.id
        provisioned.append(plan)
        if plan.platform == "cloud_deploy" and len(provisioned) == 2:
            return [{"resource": plan.operations()[0]["name"], "status": "Submitted — pending verification"}]
        return [{"resource": item["name"], "status": "Created"} for item in plan.operations()]

    monkeypatch.setattr("cloud_architect.assessment.provisioning_agent.provision_reviewed_plan", provision)
    compiled_recipes = []

    def compile_pipeline(recipe):
        compiled_recipes.append(recipe)
        return '{"schemaVersion":"2.1.0","pipelineInfo":{"name":"training"},"root":{}}', "schemaVersion: 2.1.0\n"

    monkeypatch.setattr("cloud_architect.assessment.kubeflow_compiler.compile_pipeline", compile_pipeline)
    monkeypatch.setattr(
        "cloud_architect.assessment.access_checks.verify_workload_apis",
        lambda project, requirements: {
            item.api_service: (
                {"status": "Confirmed", "state": "ENABLED", "project_number": "123"}
                if any(entry.api_service == "clouddeploy.googleapis.com" for entry in requirements)
                or item.api_service == "aiplatform.googleapis.com"
                else {
                    "status": "Missing", "state": "DISABLED", "project_number": "123",
                    "detail": "The candidate API is disabled.",
                }
                if item.api_service == "sqladmin.googleapis.com"
                else {"status": "Missing", "detail": f"Disabled in {project}"}
            )
            for item in requirements
        },
    )
    monkeypatch.setattr("cloud_architect.assessment.folder_picker.pick_folder", lambda _: tmp_path)
    streamlit = pytest.importorskip("streamlit")
    get_option = streamlit.get_option
    monkeypatch.setattr(
        streamlit, "get_option", lambda key: "127.0.0.1" if key == "server.address" else get_option(key),
    )
    monkeypatch.setattr("sys.platform", "darwin")
    app = app_test.from_file(
        isolated_streamlit_app, default_timeout=20,
    ).run()
    next(button for button in app.button if button.label == "Browse…").click().run()
    assert app.session_state["workspace_preview"][1] == {}
    assert app.text_input[0].value == str(tmp_path)
    assert "assessment_report" not in app.session_state
    app.text_input[1].set_value("Deploy an API")
    assert any(item.value == "demo" for item in app.text)
    assert all(field.label != "Google Cloud project ID" for field in app.text_input)
    next(field for field in app.selectbox if field.label == "Vertex AI model").set_value("gemini-3.7-flash")
    next(button for button in app.button if button.label == "Generate proposal").click().run()
    assert not app.exception and not app.error
    assert rendered == ["proposed"]
    assert next(field for field in app.selectbox if field.label == "Diagram view").value == "proposed"
    assert app.session_state["assessment_report"]["recommended_deployment_target"]["resource_id"] == "api"
    assert any(item.value == "Deploy the API as a Cloud Run service." for item in app.text)
    assert any("What peak request rate should I plan for?" in item.value for item in app.info)
    assert any(item.value == "Start with one Cloud Run service for the API." for item in app.text)
    assert any("Verification needed before rollout" in item.value for item in app.warning)
    assert any("Next action: Benchmark the proposed service" in item.value for item in app.text)
    assert any("Confirm rollout and monitoring ownership." in item.value for item in app.text)
    assert any("did not cover all six pillars" in item.value for item in app.text)
    assert [tab.label for tab in app.tabs[:3]] == ["Current state", "Proposed state", "Access needed"]
    assert any("Record warm and cold p95." in item.value for item in app.text)
    assert any("Call the Cloud SQL Admin API" in item.value for item in app.text)
    assert any("Proposed access" in item.value for item in app.warning)
    candidate = app.session_state["assessment_report"]["access_requirements"][1]
    assert candidate["evidence_unverified"] is True and candidate["evidence"] == []
    next(field for field in app.text_input if field.label == "Application’s Google Cloud project").set_value("workload")
    next(button for button in app.button if button.label == "Check APIs in this project").click().run()
    check = app.session_state["assessment_report"]["access_verification"]
    assert check["project"] == "workload"
    assert check["apis"]["run.googleapis.com"]["status"] == "Missing"
    assert check["apis"]["sqladmin.googleapis.com"]["state"] == "DISABLED"
    assert all(button.label != "Enable approved APIs" for button in app.button)
    row = app.table[0].value.iloc[0].to_dict()
    assert row["Resource"] == "run.googleapis.com"
    assert row["Current access"] == "Disabled" and row["Required access"] == "API enabled"
    assert row["Next action"] == "Review API enablement"
    assert all(tab.label != "Deployment" for tab in app.tabs)
    next(button for button in app.button if button.label == "Approve this architecture").click().run()
    assert {"Proposal", "Deployment"} <= {tab.label for tab in app.tabs}
    assert json.loads(app.session_state["approved_assessment"])["recommended_deployment_target"]["resource_id"] == "api"
    assert any("Version 1 · Approved" in item.value for item in app.success)
    assert any(item.value == "Unresolved deployment requirements for api" for item in app.warning)
    assert any(item.value == "1. Confirm the staging runtime service account." for item in app.text)
    assert any(item.value == "2. Verify the API can read its artifact bucket." for item in app.text)
    assert any(item.value == "Starting point: Benchmark the current service configuration." for item in app.text)
    assert not submissions
    assert len(pipeline_lookups) == 1
    assert all(field.label != "Infrastructure to create" for field in app.selectbox)
    next(button for button in app.button if button.label == "Enable Cloud Deploy API").click().run()
    assert not enabled
    next(field for field in app.checkbox if "clouddeploy.googleapis.com" in field.label).check()
    next(button for button in app.button if button.label == "Enable Cloud Deploy API").click().run()
    assert len(enabled) == 1
    assert len(pipeline_lookups) == 2
    assert any("No active Cloud Deploy pipeline" in item.value for item in app.info)
    assert all(button.label != "Review deployment plan" for button in app.button)
    next(field for field in app.selectbox if field.label == "Infrastructure to create").set_value("vertex_ai").run()
    next(field for field in app.text_input if field.label == "New resource ID").set_value("staging-model")
    next(button for button in app.button if button.label == "Check provisioning API").click().run()
    assert all(button.label != "Create approved resources" for button in app.button)
    assert any("Persistent infrastructure requires Terraform" in item.value for item in app.info)
    assert not provisioned
    assert not submissions
    next(field for field in app.selectbox if field.label == "Infrastructure to create").set_value("vertex_pipeline").run()
    next(field for field in app.text_area if field.label == "Container stages and dependencies (JSON)").set_value(
        '{"name":"training","stages":[{"id":"train","image":"registry.example/train:v1"}]}'
    )
    next(button for button in app.button if button.label == "Compile Kubeflow pipeline").click().run()
    assert len(compiled_recipes) == 1 and compiled_recipes[0].stages[0].id == "train"
    assert not app.error and not provisioned and not submissions
    assert len(pipeline_lookups) == 2
    next(field for field in app.selectbox if field.label == "Infrastructure to create").set_value("cloud_deploy").run()
    next(field for field in app.text_input if field.label == "New resource ID").set_value("new-pipeline")
    next(button for button in app.button if button.label == "Check provisioning API").click().run()
    assert any("Persistent infrastructure requires Terraform" in item.value for item in app.info)
    assert not provisioned
    pipeline_present.append(True)
    next(button for button in app.button if button.label == "Refresh Cloud Deploy status").click().run()
    assert next(field for field in app.selectbox if field.label == "Delivery pipeline").value == pipeline_name
    assert any("The pipeline exists. The next step is to prepare a release." in item.value for item in app.info)
    assert all(button.label != "Review deployment plan" for button in app.button)
    assert all(field.label != "Infrastructure to create" for field in app.selectbox)
    release_present.append(True)
    next(button for button in app.button if button.label == "Refresh Cloud Deploy status").click().run()
    assert next(field for field in app.selectbox if field.label == "Ready release").value == release_name
    assert next(field for field in app.selectbox if field.label == "Release target").value == "staging"
    assert all(field.label != "Infrastructure to create" for field in app.selectbox)
    assert all(field.label != "Expected Cloud Run revision resource name" for field in app.text_input)
    assert all(button.label != "Approve and submit rollout" for button in app.button)
    rendered_revisions.append(existing_revision)
    next(button for button in app.button if button.label == "Recheck rendered revision").click().run()
    assert any(item.value == f"Expected revision: {existing_revision}" for item in app.text)
    assert all(button.label != "Review deployment plan" for button in app.button)
    assert not submissions
    next(button for button in app.button if button.label == "Approve and submit rollout").click().run()
    assert not submissions
    next(item for item in app.checkbox if item.label.startswith("I approve submitting")).check()
    next(button for button in app.button if button.label == "Approve and submit rollout").click().run()
    assert len(submissions) == 1 and submissions[0].target_id == "staging"
    next(button for button in app.button if button.label == "Check rollout and revision").click().run()
    assert any("separate approval before deployment starts" in item.value for item in app.info)
    assert any(link.proto.label == "Open rollout in Cloud Deploy" for link in app.get("link_button"))
    next(button for button in app.button if button.label == "Prepare a new release").click().run()
    for label, value in {
        "Which Cloud Run service should receive this release?": "api",
    }.items():
        next(field for field in app.text_input if field.label == label).set_value(value)
    bucket = next(field for field in app.selectbox if field.label == "Which project bucket should store the release bundle?")
    assert set(bucket.options) == {"approved-bucket", "another-bucket"}
    bucket.set_value("approved-bucket")
    next(button for button in app.button if button.label == "Review generated release").click().run()
    next(button for button in app.button if button.label == "Create approved release").click().run()
    assert not created_releases
    next(item for item in app.checkbox if "uploading this bundle" in item.label).check()
    next(button for button in app.button if button.label == "Create approved release").click().run()
    assert len(created_releases) == 1 and len(submissions) == 1
    assert all(button.label != "Approve and submit rollout" for button in app.button)
    next(button for button in app.button if button.label == "Check whether the release is ready").click().run()
    assert any(item.value == "2. Release rendered for the selected target." for item in app.success)
    next(item for item in app.checkbox if item.label.startswith("I approve submitting")).check()
    next(button for button in app.button if button.label == "Approve and submit rollout").click().run()
    assert len(submissions) == 2
    assert submissions[1].release == created_releases[0].release_name
    assert submissions[1].expected_revision == created_releases[0].expected_revision
    next(button for button in app.button if button.label == "Check rollout and revision").click().run()
    assert any(
        "expected Cloud Run revision is ready" in message.value for message in app.success
    )
    app.chat_input[0].set_value("Why Cloud Run?").run()
    assert app.session_state["conversation"][-1] == ("assistant", "Cloud Run fits the managed deployment goal.")
    app.chat_input[0].set_value("What about costs?").run()
    assert app.session_state["conversation"][-1] == (
        "assistant", "Review request volume and instance sizing. What peak request rate should I plan for?"
    )
    assert len(app.chat_message) == 4
    assert app.session_state["proposal_version"] == 1
    assert "approved_assessment" in app.session_state
    next(
        button for button in app.button
        if button.key and button.key.endswith("_proposal-requirement-1")
    ).click().run()
    assert any("Which staging service account should the API run as?" in item.value for item in app.info)
    assert any("What peak request rate should I use for the staging benchmark?" in item.value for item in app.info)
    next(field for field in app.text_input if field.key and field.key.endswith("_proposal-check-1")).set_value(
        "20 requests per second."
    )
    next(button for button in app.button if button.key and "_proposal-check-1-Send to conversation" in button.key).click().run()
    assert app.session_state["conversation_inputs"] == ["20 requests per second."]
    assert any("user-reported peak load" in item.value for item in app.text)
    assert all(
        field.key is None or not field.key.endswith(("_proposal-check-1", "_rollout-check-1"))
        for field in app.text_input
    )
    assert all(
        button.key is None or "-check-1-Send to conversation" not in button.key
        for button in app.button
    )
    assert any("Which staging service account should the API run as?" in item.value for item in app.info)
    assert app.session_state["proposal_version"] == 1
    app.chat_input[0].set_value("How should I verify it?").run()
    assert app.session_state["conversation"][-1] == (
        "assistant", "Run a representative load test at the supplied peak rate."
    )
    assert "approved_assessment" in app.session_state
    next(button for button in app.button if button.label == "Update proposal from conversation").click().run()
    assert not app.exception and not app.error
    assert app.session_state["conversation"][-1] == ("assistant", "Deploy the API as a Cloud Run service.")
    assert app.session_state["assessment_report"]["sources"]["U1"]["status"] == "user_reported"
    assert "What peak request rate" in app.session_state["assessment_report"]["sources"]["U1"]["conversation_context"]
    assert "approved_assessment" not in app.session_state
    assert any("Version 2 · Ready for review" in item.value for item in app.info)


def test_local_reviewers_can_enter_their_own_project(monkeypatch, isolated_streamlit_app):
    app_test = pytest.importorskip("streamlit.testing.v1").AppTest
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    app = app_test.from_file(
        isolated_streamlit_app, default_timeout=20,
    ).run()
    project = next(field for field in app.text_input if field.label == "Your Google Cloud project for Gemini")
    assert project.value == ""
    assert not app.exception
