import json

import pytest

from cloud_architect.assessment import LocalTermEmbedding, build_assessment_agent
from cloud_architect.assessment.diagrams import build_architecture_diagrams
from cloud_architect.assessment.validation import (
    reconcile_assessment_citations,
    validate_assessment,
)
from cloud_architect.assessment.workspace_expert import (
    WorkspaceTaskBrief,
    investigate_workspace,
)
from cloud_architect.services.search import SearchResult
from cloud_architect.services.workspace import open_workspace


def test_workspace_expert_receives_deployment_commands_without_terraform(tmp_path):
    (tmp_path / "deploy.sh").write_text(
        "#!/bin/bash\ngcloud run deploy demo\ngsutil cp file gs://demo-bucket\ngcloud beta scheduler jobs describe nightly\n"
    )

    def reason(prompt):
        assert "gcloud run deploy demo" in prompt
        assert "gsutil cp file gs://demo-bucket" in prompt
        assert "gcloud beta scheduler jobs describe nightly" in prompt
        return json.dumps({
            "findings": [{"observation": "The script targets Cloud Run and Cloud Storage.",
                          "evidence": ["W1", "W2", "W3"]}],
            "unknowns": ["Active revision is unverified."],
        })

    _, sources = investigate_workspace(
        open_workspace(str(tmp_path), "Assess deployment"),
        lambda: WorkspaceTaskBrief(question="Where does it run?", decision="Assess deployment", scope="Runtime"),
        LocalTermEmbedding(), reason,
    )
    assert {source["citation"]["line_start"] for source in sources.values()} == {2, 3, 4}
    assert all(source["citation"]["status"] == "scripted" for source in sources.values())


def test_workspace_expert_omits_unsupported_citations_without_repeating_valid_work(tmp_path):
    (tmp_path / "app.py").write_text('print("hello")')
    prompts = []

    def reason(prompt):
        prompts.append(prompt)
        return json.dumps({
            "findings": [
                {"observation": "The app prints a message.", "evidence": "[w1]"},
                {"observation": "Unsupported deployment claim.", "evidence": ["W999"]},
                {"observation": "Uncited claim.", "evidence": []},
            ],
            "unknowns": [],
        })

    findings, sources = investigate_workspace(
        open_workspace(str(tmp_path), "Assess deployment"),
        lambda: WorkspaceTaskBrief(question="How does it run?", decision="Assess deployment", scope="Runtime"),
        LocalTermEmbedding(), reason,
    )
    assert len(prompts) == 1
    assert set(sources) == {"W1"}
    assert len(findings.findings) == 1
    assert "omitted" in findings.unknowns[0]


def test_workspace_expert_caps_valid_service_citations_without_retry(tmp_path):
    for number in range(5):
        (tmp_path / f"service{number}.py").write_text(f"service = 'demo-{number}'")
    calls = []

    def reason(prompt):
        calls.append(prompt)
        return json.dumps({
            "findings": [], "unknowns": [],
            "services": [{
                "id": "api", "name": "Demo API", "service_type": "Application",
                "evidence": ["W1", "W2", "W3", "W4", "W5"],
            }],
        })

    findings, sources = investigate_workspace(
        open_workspace(str(tmp_path), "Assess deployment"),
        lambda: WorkspaceTaskBrief(question="How does it run?", decision="Assess deployment", scope="Runtime"),
        LocalTermEmbedding(), reason,
    )
    assert len(calls) == 1
    assert findings.services[0].evidence == ["W1", "W2", "W3", "W4"]
    assert set(sources) == {"W1", "W2", "W3", "W4"}


def test_cited_application_flow_carries_into_cloud_proposal(tmp_path):
    overview = "DINOv2 embeddings are searched against good and bad Qdrant banks."
    (tmp_path / "ARCHITECTURE.md").write_text(f"# Architecture\n\n{overview}\n")
    (tmp_path / "deploy.sh").write_text("gcloud run deploy image-workflow\n")
    calls = []

    def reason(prompt):
        calls.append(prompt)
        context = json.loads(next(line for line in prompt.splitlines() if line.startswith("{")))
        citation = next(key for key, excerpt in context["excerpts"].items() if overview in excerpt["text"])
        return json.dumps({
            "findings": [], "unknowns": [],
            "services": [
                {"id": "embed", "name": "DINOv2 embeddings", "service_type": "Embedding stage",
                 "layer": "application", "evidence": [citation]},
                {"id": "banks", "name": "Good and bad Qdrant banks", "service_type": "Vector search",
                 "evidence": [citation]},
            ],
            "connections": [
                {"source": "embed", "target": "banks", "operation": "Searches both banks",
                 "evidence": [citation]},
                {"source": "banks", "target": "decision", "operation": "Returns matches for scoring",
                 "evidence": [citation]},
            ] if len(calls) > 1 else [],
            "stages": [{
                "id": "decision", "name": "Calibrated decision", "service_type": "Scoring",
                "layer": "application", "evidence": [citation],
            }] if len(calls) > 1 else [],
        })

    findings, evidence = investigate_workspace(
        open_workspace(str(tmp_path), "Assess deployment"),
        lambda: WorkspaceTaskBrief(question="Where does it run?", decision="Assess deployment", scope="Runtime"),
        LocalTermEmbedding(), reason,
    )
    diagrams = build_architecture_diagrams({
        "current_architecture": findings.model_dump(),
        "resources": [{
            "id": "embed", "resource_type": "Cloud Run", "depends_on": [],
            "application_placement": {"embed": [next(iter(evidence))]},
        }],
    })
    assert "Cloud Run" in diagrams["proposed"]
    assert len(calls) == 2 and "Recover application links" in calls[1]
    assert "DINOv2 embeddings" not in diagrams["proposed"]
    assert "DINOv2 embeddings" not in diagrams["current"]
    assert "Hosts (proposed)" in diagrams["proposed_workflow"]
    for diagram in (diagrams["workflow"], diagrams["proposed_workflow"]):
        assert "Good and bad Qdrant banks" in diagram
        assert "Calibrated decision" in diagram
        assert f"Searches both banks · {next(iter(evidence))}" in diagram
        assert " -> " in diagram


def test_workspace_prompt_contains_python_handler_and_transitive_callee(tmp_path):
    (tmp_path / "app.py").write_text(
        'from fastapi import FastAPI\nfrom processing import classify\napp = FastAPI()\n'
        '@app.post("/predict")\nasync def predict(image):\n    return await run_blocking(\n'
        '        classify, image\n    )\n'
    )
    (tmp_path / "processing.py").write_text(
        "from search import find_matches\ndef classify(image):\n    return find_matches(image)\n"
    )
    (tmp_path / "search.py").write_text(
        "def find_matches(image):\n    return client.query(image)\n"
    )
    (tmp_path / "deploy.sh").write_text(
        'gcloud run deploy classifier \\\n  --command=uvicorn \\\n  --args=app:app\n'
    )

    def reason(prompt):
        context = json.loads(next(line for line in prompt.splitlines() if line.startswith('{"task_brief"')))
        code = [value for value in context["excerpts"].values() if value["citation"].get("status") == "code"]
        assert any("classify, image" in value["text"] for value in code)
        assert any(
            "gcloud run deploy classifier" in value["text"] and "--args=app:app" in value["text"]
            for value in context["excerpts"].values()
        )
        search_evidence = next(key for key, item in context["excerpts"].items() if "client.query(image)" in item["text"])
        assert context["excerpts"][search_evidence]["citation"]["source"] == "search.py"
        return json.dumps({
            "findings": [{"observation": "The matcher calls the client.", "evidence": [search_evidence]}],
            "unknowns": [],
        })

    _, evidence = investigate_workspace(
        open_workspace(str(tmp_path), "Assess deployment"),
        lambda: WorkspaceTaskBrief(question="Where does it run?", decision="Assess deployment", scope="Runtime"),
        LocalTermEmbedding(), reason,
    )
    assert {value["citation"]["source"] for value in evidence.values()} == {"search.py"}


def resource(kind, settings):
    return {
        "id": "data",
        "resource_type": kind,
        "purpose": "Store application data",
        "settings": settings,
        "depends_on": [],
        "evidence": ["D1"],
    }


def draft(recommendation):
    return json.dumps({
        "summary": "Proposed data architecture",
        "resources": [recommendation],
        "assumptions": [],
        "verification_steps": ["Confirm workload and retention requirements."],
        "evidence_gaps": [],
    })


def test_proposed_placement_requires_known_component_and_citation():
    recommendation = resource("custom.runtime", {"location": {"value": "US", "rationale": "Near users"}})
    recommendation["application_placement"] = {"embed": ["W1"]}
    known = {"D1", "W1"}
    assert validate_assessment(
        draft(recommendation), known, application_ids={"embed"},
    ).resources[0].application_placement == {"embed": ["W1"]}
    with pytest.raises(ValueError, match="unknown application component"):
        validate_assessment(draft(recommendation), known, application_ids={"other"})
    with pytest.raises(ValueError, match="placement evidence that was not retrieved"):
        validate_assessment(draft(recommendation), {"D1"}, application_ids={"embed"})


def test_greenfield_discovers_analytics_and_validates_bigquery():
    model_calls = []
    search_calls = []

    def search(query):
        search_calls.append(query)
        assert query.startswith("Google Cloud SQL analytics data warehouse")
        assert "private-project-123" not in query
        return [SearchResult("BigQuery", "https://docs.cloud.google.com/bigquery/docs", "Analytics")]

    def reason(prompt):
        if prompt.startswith("You are the Planner Agent"):
            assert '"greenfield": true' in prompt
            return json.dumps({
                "question": "Which analytics runtime fits?",
                "decision": "Choose a data warehouse",
                "scope": "SQL analytics",
                "documentation_topics": ["SQL analytics data warehouse", "private-project-123"],
                "decision_criteria": ["Support SQL analytics."],
                "diagnostic_focus": "Inspect a rollout",
            })
        model_calls.append(prompt)
        assert "https://docs.cloud.google.com/bigquery/docs" in prompt
        assert '"greenfield": true' in prompt
        if len(model_calls) == 1:
            return '{"summary": "missing separator" "resources": []}'
        assert "The first response did not pass validation." in prompt
        assert "Correct these validation issues: assessment: Invalid JSON" in prompt
        assert "missing separator" not in prompt
        proposal = json.loads(draft(resource("bigquery.dataset", {
            "location": {"value": "US", "rationale": "Proposed initial location"},
            "retention": {"value": None, "rationale": "Confirm the retention policy"},
        })))
        proposal["alternatives"] = [{
            "option": "Self-host a warehouse", "trade_off": "Extra maintenance",
            "reason_not_selected": "Managed operations fit the goal", "evidence": ["W999"],
        }]
        return json.dumps(proposal)

    agent = build_assessment_agent(reason=reason, embed_model=LocalTermEmbedding(), search=search)
    result = agent.invoke({
        "workspace": open_workspace(None, "SQL analytics for private-project-123", greenfield=True),
        "question": "",
    })
    assert result["workspace_evidence"] == {}
    assert len(model_calls) == 2 and len(search_calls) == 1
    report = json.loads(result["report"])
    assert report["greenfield"]
    assert report["assessment_plan"]["documentation_topics"] == ["SQL analytics data warehouse"]
    assert report["assessment_plan"]["decision_criteria"] == ["Support SQL analytics."]
    assert report["assessment_plan"]["diagnostic_focus"] is None
    assert report["alternatives"] == []
    assert any("Omitted unsupported review content" in gap for gap in report["evidence_gaps"])
    assert report["architecture_diagrams"]["current"] is None
    assert report["validation_coverage"]["data"] == "common and service-specific checks"


def test_validation_accepts_unknown_resource_types_and_rejects_invented_citations():
    report = draft(resource("another_service.resource", {}))
    assert validate_assessment(report, {"D1"}).resources[0].settings == {}
    with pytest.raises(ValueError, match="evidence that was not retrieved"):
        validate_assessment(report, {"D2"})
    with pytest.raises(ValueError, match="missing settings: max_instances, region"):
        validate_assessment(draft(resource("cloud_run.service", {})), {"D1"})


def test_assessment_repairs_bad_references_without_inventing_support():
    proposal = json.loads(draft(resource("forecasting.runtime", {})))
    proposal["summary"] = "Run forecasts in a managed runtime [W1, W999]."
    proposal["resources"][0].update(
        evidence=["[w1]", "W999", 42],
        depends_on=["dataset"],
        dependency_operations={"dataset": "loads history"},
        dependency_evidence={"dataset": ["W998"]},
        application_placement={"run-forecasts": ["W997"], "unknown-stage": ["W1"]},
    )
    proposal["resources"].append({
        **resource("dataset", {}), "id": "dataset", "evidence": "D1",
    })
    proposal["architecture_decision"] = {
        "recommendation": "Use the forecasting runtime [W999].",
        "decisive_tradeoff": "Managed execution.",
        "rollout_readiness": "rollout_review",
        "readiness_reason": "Proposed configuration reviewed.",
        "next_action": "Review the benchmark plan.",
        "evidence": ["W1", "W999"],
    }
    proposal["access_requirements"] = [{
        "kind": "iam", "resource": "Forecast inputs", "identity": "Batch runtime",
        "access_needed": "Read input objects", "rationale": "Load historical observations.",
        "iam_role": "roles/storage.objectViewer", "evidence": ["W999"],
    }]
    valid_ids = {"W1", "D1"}
    application_ids = {"run-forecasts"}
    raw = reconcile_assessment_citations(json.dumps(proposal), valid_ids, application_ids=application_ids)
    report = validate_assessment(raw, valid_ids, application_ids=application_ids)
    assert report.summary == "Run forecasts in a managed runtime [W1]."
    runtime = report.resources[0]
    assert runtime.evidence == ["W1"] and runtime.evidence_unverified
    assert runtime.depends_on == [] and runtime.dependency_operations == {} and runtime.application_placement == {}
    assert report.architecture_decision.rollout_readiness == "verification_needed"
    assert report.architecture_decision.evidence == ["W1"]
    requirement = report.access_requirements[0]
    assert requirement.iam_role == "roles/storage.objectViewer" and requirement.evidence_unverified
    assert any("proposed connection from data to dataset" in gap for gap in report.evidence_gaps)


@pytest.mark.parametrize(("goal", "resource_type"), [
    ("Deploy and benchmark a Calibrated Eye inference service", "cloud_run.service"),
    ("Run Sift Forecasting as a scheduled batch workload", "vertex_ai.pipeline_job"),
])
def test_citation_errors_do_not_repeat_or_block_the_assessment(goal, resource_type):
    drafts = []

    def reason(prompt):
        if prompt.startswith("You are the Planner Agent"):
            return json.dumps({
                "question": "What is the smallest useful deployment?",
                "decision": "Choose the workload runtime",
                "scope": "Deployment design",
            })
        drafts.append(prompt)
        proposal = json.loads(draft(resource(resource_type, {
            "region": {"value": "us-central1", "rationale": "Initial proposal [W99]"},
            "max_instances": {"value": None, "rationale": "Measure load."},
        })))
        proposal["resources"][0].update(evidence=["W99"], application_placement={"hallucinated-stage": ["F1"]})
        proposal["access_requirements"] = [{
            "kind": "iam", "resource": "Input artifacts", "identity": "Workload identity",
            "access_needed": "Read input objects", "rationale": "Load runtime inputs.",
            "iam_role": "roles/storage.objectViewer",
        }]
        return json.dumps(proposal)

    agent = build_assessment_agent(reason=reason, embed_model=LocalTermEmbedding(), search=lambda _: [])
    report = json.loads(agent.invoke({
        "workspace": open_workspace(None, goal, greenfield=True), "question": "",
    })["report"])
    assert len(drafts) == 1
    assert report["resources"][0]["evidence"] == [] and report["resources"][0]["evidence_unverified"]
    assert report["resources"][0]["application_placement"] == {}
    assert report["access_requirements"][0]["evidence_unverified"]
    assert report["access_requirements"][0]["iam_role"] == "roles/storage.objectViewer"
    assert "W99" not in report["resources"][0]["settings"]["region"]["rationale"]


def test_processing_recommendation_distinguishes_event_triggered_batch_and_checks_evidence():
    report = json.loads(draft(resource("vertex_ai.pipeline_job", {})))
    report["processing_recommendations"] = [{
        "stage": "Training", "mode": "event_triggered_batch", "trigger": "New immutable dataset",
        "rationale": "Each event starts one bounded training run.",
        "alternative": "Use a schedule if training can wait until the next window.",
        "validation_check": "Measure time from dataset arrival to a registered model.",
        "evidence": ["W1"],
    }]
    assert validate_assessment(json.dumps(report), {"D1", "W1"}).processing_recommendations[0].mode == (
        "event_triggered_batch"
    )
    with pytest.raises(ValueError, match="evidence that was not retrieved"):
        validate_assessment(json.dumps(report), {"D1"})


def test_deployment_verification_proposal_requires_retrieved_evidence():
    report = json.loads(draft(resource("external.vector_db", {})))
    report["recommended_deployment_target"] = {
        "resource_id": "data",
        "rationale": "Verify the stated latency constraint.",
        "unresolved_requirements": [],
        "verification_checks": [{
            "requirement": "Measure the remote vector store round trip.",
            "proposed_baseline": "Use the existing endpoint for the first measurement.",
            "verification_method": "Time representative queries from the candidate runtime.",
            "success_criterion": "The measured p95 fits the allocated datastore budget.",
            "evidence": ["W1"],
        }],
    }
    target = validate_assessment(json.dumps(report), {"D1", "W1"}).recommended_deployment_target
    assert target.verification_checks[0].proposed_baseline == "Use the existing endpoint for the first measurement."
    with pytest.raises(ValueError, match="deployment verification check cites evidence"):
        validate_assessment(json.dumps(report), {"D1"})


def test_planner_reads_source_before_assessor_receives_cited_findings(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "app.py").write_text("print('raw-workspace-marker')")

    def expert(prompt):
        assert "raw-workspace-marker" in prompt
        assert "Which entry point starts the API?" in prompt
        assert "Choose a deployment unit" in prompt
        assert "Python startup code" in prompt
        return json.dumps({
            "findings": [{"observation": "The app has a Python entry point.", "evidence": ["W1"]}],
            "unknowns": ["Deployment target is unknown."],
        })

    def orchestrator(prompt):
        if "Draft one focused workspace task brief" in prompt:
            assert "Deploy API" in prompt
            assert "src/app.py" in prompt
            assert "raw-workspace-marker" in prompt
            return json.dumps({
                "question": "Which entry point starts the API?",
                "decision": "Choose a deployment unit",
                "scope": "Python startup code",
                "application_objective": "Run a Python application entry point.",
                "application_evidence": ["src/app.py", "unseen.py"],
            })
        assert "raw-workspace-marker" not in prompt
        assert "Run a Python application entry point." in prompt
        assert "unseen.py" not in prompt
        assert "The app has a Python entry point." in prompt
        assert '"planner_follow_up": ["Deployment target is unknown."]' in prompt
        assert '"V2": {"title": "Prior Cloud Run template observation for api"' in prompt
        recommendation = resource("cloud_run.service", {
            "region": {"value": None, "rationale": "Confirm residency"},
            "max_instances": {"value": None, "rationale": "Measure traffic"},
        })
        recommendation["evidence"] = ["W1"]
        return draft(recommendation)

    agent = build_assessment_agent(
        reason=orchestrator, workspace_reason=expert,
        embed_model=LocalTermEmbedding(), search=lambda query: [],
    )
    result = agent.invoke({
        "workspace": open_workspace(str(tmp_path), "Deploy API"), "question": "",
        "prior_verification": {"cloud_run": [
            {"service": "unavailable", "status": "Couldn’t verify"},
            {"service": "api", "status": "Service found", "checked_project": "demo",
             "configured_template": {"vpc_egress": {"configured": False}}},
        ]},
    })
    sources = json.loads(result["report"])["sources"]
    assert sources["W1"]["source"] == "src/app.py"
    assert "V1" not in sources and sources["V2"]["vpc_egress"] == {"configured": False}


def test_planner_replans_from_specialist_feedback_and_waits_for_user(tmp_path):
    (tmp_path / "app.py").write_text("print('checkout')")
    calls = []

    def planner(prompt):
        calls.append("plan")
        brief = {"question": "Check checkout", "decision": "Choose capacity", "scope": "Checkout"}
        if len(calls) == 1:
            return json.dumps({**brief, "tasks": ["retrieve_workspace"], "review_results": True})
        assert "Peak p95 latency is missing." in prompt
        return json.dumps({
            **brief,
            "tasks": [],
            "input_request": {
                "question": "Can you share peak p95 latency?",
                "why_it_matters": "Capacity depends on latency under peak load.",
            },
        })

    def expert(prompt):
        calls.append("workspace")
        return json.dumps({"findings": [], "unknowns": ["Peak p95 latency is missing."]})

    def unexpected_search(query):
        pytest.fail("The orchestrator ran a task that the Planner did not select")

    agent = build_assessment_agent(
        reason=planner, workspace_reason=expert,
        embed_model=LocalTermEmbedding(), search=unexpected_search,
    )
    result = agent.invoke({
        "workspace": open_workspace(str(tmp_path), "Assess checkout"),
        "question": "Can checkout capacity be reduced?",
    })
    assert calls == ["plan", "workspace", "plan"]
    report = json.loads(result["report"])
    assert report["status"] == "awaiting_input"
    assert report["original_question"] == "Can checkout capacity be reduced?"
    assert report["input_request"]["question"] == "Can you share peak p95 latency?"


def test_planner_inspects_known_project_before_asking_about_buckets(tmp_path, monkeypatch):
    from cloud_architect.assessment import dependency_checks

    (tmp_path / "deploy.sh").write_text("gcloud run deploy api --project=demo-project --region=us-central1\n")
    (tmp_path / "config.prod.yaml").write_text('bucket: "demo-app-data"\n')
    events = []

    def get(url):
        if "/iam?" in url:
            events.append("bucket IAM")
            return {"bindings": [{"role": "roles/storage.objectViewer", "members": ["group:ops@example.com"]}]}
        events.append("list buckets")
        return {"items": [{"name": "demo-app-data", "location": "US"}]}

    monkeypatch.setattr(dependency_checks, "verify_project_buckets", lambda project, root:
                        dependency_checks.inspect_project_buckets(project, root, get))

    def reason(prompt):
        if not events:
            events.append("initial plan")
            question = "Which bucket does the app use?"
        else:
            assert "demo-app-data" in prompt
            assert "config.prod.yaml" in prompt
            assert "roles/storage.objectViewer" in prompt
            events.append("replan")
            question = "Should the existing app bucket be imported into Terraform?"
        return json.dumps({
            "question": "Assess buckets",
            "decision": "Define Terraform scope",
            "scope": "Application storage",
            "tasks": [],
            "input_request": {"question": question, "why_it_matters": "This determines Terraform ownership."},
        })

    agent = build_assessment_agent(reason=reason, embed_model=LocalTermEmbedding())
    result = agent.invoke({
        "workspace": open_workspace(str(tmp_path), "Assess existing storage"),
        "question": "What bucket should Terraform manage?",
    })
    report = json.loads(result["report"])
    assert events == ["initial plan", "list buckets", "bucket IAM", "replan"]
    assert report["input_request"]["question"] == "Should the existing app bucket be imported into Terraform?"
    assert report["resource_inspection"]["buckets"][0]["name"] == "demo-app-data"


def test_planner_routes_iam_and_terraform_reviews_before_replanning(tmp_path, monkeypatch):
    from cloud_architect.assessment import orchestrator

    (tmp_path / "deploy.sh").write_text("gcloud run deploy api --project=demo-project --region=us-central1\n")
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps({
        "format_version": "1.2", "complete": True, "resource_changes": [{
            "address": "google_storage_bucket.app", "type": "google_storage_bucket",
            "change": {"actions": ["no-op"], "importing": {"id": "demo-app"}},
        }],
    }))
    events = []

    def verify(report, project, names):
        assert project == "demo-project"
        events.append("iam")
        return {"project": project, "cloud_run": [], "iam": None, "gaps": []}

    monkeypatch.setattr(orchestrator, "verify_assessment_requirements", verify)

    def reason(prompt):
        brief = {"question": "Can we import?", "decision": "Adopt a baseline", "scope": "Existing deployment"}
        if not events:
            events.append("plan")
            return json.dumps({**brief, "tasks": ["review_baseline", "review_iam"]})
        assert events == ["plan", "iam"]
        assert '"status": "import_only"' in prompt
        assert '"iam_review"' in prompt
        return json.dumps({**brief, "tasks": [], "input_request": {
            "question": "Who owns the Terraform state?", "why_it_matters": "Avoid double management.",
        }})

    agent = build_assessment_agent(reason=reason, embed_model=LocalTermEmbedding())
    result = agent.invoke({
        "workspace": open_workspace(str(tmp_path), "Adopt Terraform"),
        "question": "Check IAM and plan", "terraform_plan_path": plan_file,
    })
    assert json.loads(result["report"])["baseline_review"]["status"] == "import_only"
    plan_file.write_text(json.dumps({
        "format_version": "1.2", "complete": True, "resource_changes": [{
            "address": "google_storage_bucket.app", "change": {"actions": ["delete", "create"]},
        }],
    }))
    assert orchestrator.review_baseline_plan(plan_file)["status"] == "changes_detected"


def test_validation_checks_rate_limit_units_and_bigtable_fields():
    rate_limit = resource("cloud_armor.rate_limit", {
        "threshold": {"value": 100, "unit": "seconds", "rationale": "Initial estimate"},
        "interval": {"value": 60, "unit": "seconds", "rationale": "Initial window"},
        "key": {"value": "IP", "rationale": "Apply per client IP"},
    })
    with pytest.raises(ValueError, match="positive integer in requests"):
        validate_assessment(draft(rate_limit), {"D1"})
    with pytest.raises(ValueError, match="row_key_design"):
        validate_assessment(draft(resource("bigtable.instance", {
            "retention": {"value": None, "rationale": "Confirm policy"},
        })), {"D1"})
