import json

from cloud_architect.assessment import LocalTermEmbedding, build_assessment_agent
from cloud_architect.assessment.rollout_diagnostics import (
    CloudRunDiagnosticsTools,
    MultiResourceRollout,
    RolloutScope,
    diagnose_rollout,
)
from cloud_architect.assessment.rollout_planning import DeploymentRecord
from cloud_architect.services.search import SearchResult
from cloud_architect.services.workspace import open_workspace


def test_rollout_scope_followup_and_orchestrator_handoff(tmp_path):
    scope = RolloutScope(
        project="demo-project", region="us-central1", service="api", revision="api-42",
        start="2026-12-17T10:00:00Z", end="2026-12-17T10:10:00Z",
    )
    calls = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if "logging.googleapis.com" in url:
            assert 'resource.labels.revision_name="api-42"' in kwargs["json"]["filter"]
            return {"entries": [{"textPayload": "raw-log-marker", "insertId": "startup-1"}]}
        if "monitoring.googleapis.com" in url:
            raise RuntimeError("Metric data unavailable.")
        assert url.endswith("/revisions/api-42")
        return {"conditions": [{"type": "Ready", "state": "CONDITION_FAILED"}]}

    def diagnostic_reason(prompt):
        assert "raw-log-marker" in prompt
        assert "Metric data unavailable" in prompt
        return json.dumps({
            "findings": [{"observation": "Revision did not become ready.", "evidence": ["T1", "T2"]}],
            "likely_cause": None,
            "next_check": "Inspect container startup.",
            "follow_up": "recent_logs" if len(calls) == 3 else "none",
        })

    def diagnose(target, question):
        assert "Inspect the failed startup." in question
        return diagnose_rollout(
            target, question, tools=CloudRunDiagnosticsTools(request), reason=diagnostic_reason,
        )

    def orchestrator(prompt):
        if prompt.startswith("You are the Planner Agent"):
            return json.dumps({
                "question": "Why did the rollout fail?",
                "decision": "Assess rollout readiness",
                "scope": "The deployed revision",
                "diagnostic_focus": "Inspect the failed startup.",
            })
        assert "Revision did not become ready." in prompt
        assert "raw-log-marker" not in prompt
        return json.dumps({
            "summary": "Review the failed rollout.",
            "resources": [{
                "id": "api", "resource_type": "cloud_run.service", "purpose": "Serve the API.",
                "settings": {
                    "region": {"value": "us-central1", "rationale": "Keep current region."},
                    "max_instances": {"rationale": "Confirm traffic."},
                },
                "depends_on": [], "evidence": ["T1", "T2"],
            }],
            "assumptions": [], "verification_steps": ["Check revision readiness."], "evidence_gaps": [],
        })

    agent = build_assessment_agent(
        reason=orchestrator, embed_model=LocalTermEmbedding(), search=lambda _: [], diagnose=diagnose,
    )
    state = agent.invoke({
        "workspace": open_workspace(str(tmp_path), "Review rollout"),
        "question": "", "rollout": scope,
    })
    report = json.loads(state["report"])
    assert report["sources"]["T2"]["log_references"][0]["insert_id"] == "startup-1"
    assert "severity>=WARNING" in calls[1][2]["json"]["filter"]
    assert "severity>=WARNING" not in calls[3][2]["json"]["filter"]


def test_queries_app_engine_target_and_cloud_sql_dependency():
    scope = MultiResourceRollout.model_validate({
        "start": "2026-12-17T10:00:00Z",
        "end": "2026-12-17T10:10:00Z",
        "target": {
            "project": "app-project", "resource_type": "gae_app",
            "labels": {"module_id": "api", "version_id": "v2"},
        },
        "dependencies": [{
            "project": "data-project", "resource_type": "cloudsql_database",
            "labels": {"database_id": "data-project:orders"},
            "metric": "cloudsql.googleapis.com/database/cpu/utilization",
        }],
    })
    calls = []

    def request(method, url, **kwargs):
        calls.append((url, kwargs))
        return {}

    report = diagnose_rollout(
        scope, "Investigate database errors", tools=CloudRunDiagnosticsTools(request),
        reason=lambda _: json.dumps({
            "findings": [], "likely_cause": None, "next_check": "Confirm log availability.",
            "follow_up": "none",
        }),
    )
    assert 'resource.labels.version_id="v2"' in calls[0][1]["json"]["filter"]
    assert calls[1][1]["json"]["resourceNames"] == ["projects/data-project"]
    assert 'resource.labels.database_id="data-project:orders"' in calls[2][1]["params"]["filter"]
    assert set(report["sources"]) == {"T1L", "T2L", "T2M"}


def test_orchestrator_resolves_deployment_and_searches_before_diagnostics(tmp_path):
    record = DeploymentRecord(
        target_resource="apps/private-app/services/api/versions/planned",
        observed_target_resource="apps/private-app/services/api/versions/actual",
        dependency_resources=["projects/private-data/instances/orders"],
        start="2026-12-17T10:00:00Z", end="2026-12-17T10:10:00Z",
    )
    queries = []

    def search(query):
        queries.append(query)
        assert "private-" not in query and "orders" not in query
        return [SearchResult("GCP guide", "https://docs.cloud.google.com/appengine/docs", "Check version logs")]

    def diagnose(scope, question):
        assert scope.target.labels["version_id"] == "actual"
        assert scope.dependencies[0].labels["database_id"] == "private-data:orders"
        assert any("App Engine version" in query for query in queries)
        assert any("Cloud SQL instance" in query for query in queries)
        assert "Check version logs" in question
        assert "Prioritize version logs." in question
        return {"scope": scope.model_dump(mode="json"), "sources": {}, "gaps": []}

    def reason(prompt):
        if prompt.startswith("You are the Planner Agent"):
            return json.dumps({
                "question": "Why is the deployed version unhealthy?",
                "decision": "Assess deployment readiness",
                "scope": "App Engine version and dependencies",
                "diagnostic_focus": "Prioritize version logs.",
            })
        assert "observed_target_resource" in prompt
        return json.dumps({
            "summary": "Investigate deployment.", "assumptions": [], "evidence_gaps": [],
            "verification_steps": ["Check the actual version."],
            "resources": [{
                "id": "api", "resource_type": "app_engine.service", "purpose": "Serve API",
                "settings": {key: {"rationale": "Confirm deployed setting."}
                             for key in ("environment", "runtime", "scaling")},
                "depends_on": [], "evidence": ["D1"],
            }],
        })

    agent = build_assessment_agent(
        reason=reason, embed_model=LocalTermEmbedding(), search=search, diagnose=diagnose,
    )
    result = agent.invoke({
        "workspace": open_workspace(str(tmp_path), "Investigate rollout"),
        "question": "", "deployment": record,
    })
    assert json.loads(result["report"])["rollout_diagnosis"]["deployment"]["target_resource"] == (
        record.target_resource
    )
