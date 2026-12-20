from cloud_architect.assessment.diagrams import (
    build_archify_specs,
    build_architecture_diagrams,
)


def test_current_state_and_proposed_dependencies_are_rendered_separately():
    target = {"source": "deploy/api.sh", "line": 8, "service": "image-workflow"}
    diagram = build_architecture_diagrams({
        "cloud_run_targets": [target, {"source": "deploy/ui.sh", "line": 10, "service": "platform"}],
        "access_verification": {"cloud_run": [
            {**target, "status": "Service found", "checked_project": "demo-project"},
        ]},
        "resources": [
            {"id": "api", "resource_type": "cloud_run.service", "depends_on": ["database"]},
            {"id": "database", "resource_type": "cloud_sql.instance", "depends_on": []},
        ],
    })
    assert "Service found in demo-project" in diagram["current"]
    assert "From deployment script" in diagram["current"]
    assert "->" not in diagram["current"]
    assert 'n0 -> n1 [label="depends on\\nEvidence needed"]' in diagram["proposed"]


def test_diagrams_show_named_services_and_labeled_operations():
    diagrams = build_architecture_diagrams({
        "current_architecture": {
            "services": [
                {"id": "api", "name": "image-workflow", "service_type": "Cloud Run", "evidence": ["W1"]},
                {"id": "events", "name": "events", "service_type": "Pub/Sub topic", "evidence": ["W2"]},
            ],
            "connections": [
                {"source": "api", "target": "events", "operation": "publishes events", "evidence": ["W2"]},
            ],
        },
        "resources": [
            {"id": "api", "resource_type": "Cloud Run", "depends_on": ["images"],
             "dependency_operations": {"images": "writes processed objects"},
             "dependency_evidence": {"images": ["D1"]}, "evidence": ["W1"]},
            {"id": "images", "resource_type": "Cloud Storage", "depends_on": []},
        ],
    })
    assert "Pub/Sub topic" in diagrams["current"]
    assert 'n0 -> n1 [label="publishes events · W2"]' in diagrams["current"]
    assert "Cloud Storage" in diagrams["proposed"]
    assert 'n0 -> n1 [label="writes processed objects\\nEvidence: D1"]' in diagrams["proposed"]
    assert "Evidence: W1" in diagrams["proposed"]


def test_topology_preserves_hosted_connections_and_live_configuration():
    target = {"source": "deploy/api.sh", "line": 8, "service": "image-workflow"}
    diagrams = build_architecture_diagrams({
        "cloud_run_targets": [target],
        "access_verification": {"cloud_run": [{
            **target, "status": "Service found", "checked_project": "demo-project",
            "secret_references": ["qdrant-api-key"],
            "configured_template": {"runtime_service_account": "runtime@example.org"},
        }]},
        "current_architecture": {
            "services": [
                {"id": "run", "name": "image-workflow", "service_type": "Cloud Run", "evidence": ["W1"]},
                {"id": "search", "name": "Classifier", "service_type": "Stage", "layer": "application",
                 "evidence": ["W2"]},
                {"id": "retrieve", "name": "Retrieval", "service_type": "Stage", "layer": "application",
                 "evidence": ["W4"]},
                {"id": "unplaced", "name": "Unplaced step", "service_type": "Stage", "layer": "application",
                 "evidence": ["W2"]},
                {"id": "db", "name": "Qdrant", "service_type": "Vector database", "evidence": ["W3"]},
            ],
            "connections": [
                {"source": "run", "target": "search", "operation": "runs", "kind": "hosting", "evidence": ["W1"]},
                {"source": "search", "target": "retrieve", "operation": "invokes retrieval",
                 "kind": "local_call", "evidence": ["W4"]},
                {"source": "retrieve", "target": "db", "operation": "searches reference banks", "evidence": ["W2"]},
                {"source": "unplaced", "target": "db", "operation": "updates references", "evidence": ["W3"]},
            ],
        },
        "resources": [],
    })
    assert 'n0 -> n1 [label="searches reference banks · W2, W1, W4"]' in diagrams["current"]
    assert "updates references" not in diagrams["current"]
    assert "updates references" in diagrams["workflow"]
    assert "Runs on image-workflow (W1, W4)" in diagrams["workflow"]
    assert "Hosting unverified" in diagrams["workflow"]
    assert "qdrant-api-key" in diagrams["current"]
    assert "Configured to run as" in diagrams["current"]


def test_archify_keeps_the_proposed_operation_and_evidence():
    specs = build_archify_specs({
        "resources": [
            {"id": "worker", "resource_type": "Cloud Run", "depends_on": ["events"],
             "dependency_operations": {"events": "Publishes results"},
             "dependency_evidence": {"events": ["D1"]}},
            {"id": "events", "resource_type": "Pub/Sub", "depends_on": []},
        ],
    })
    assert set(specs) == {"proposed"}
    proposed = specs["proposed"]
    assert [item["label"] for item in proposed["components"]] == ["worker", "events"]
    assert proposed["connections"][0]["label"] == "Publishes results · Evidence: D1"
