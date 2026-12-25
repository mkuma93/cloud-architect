from cloud_architect.assessment.access_checks import check_cloud_run_targets
from cloud_architect.assessment.cloud_run_discovery import discover_cloud_run_access, discover_cloud_run_targets


def test_resolves_service_from_script_and_checks_exact_cloud_run_target(tmp_path):
    script = tmp_path / "deploy_cloud_run_api.sh"
    script.write_text(
        'SERVICE="${CLOUD_RUN_SERVICE_API:-image-workflow}"\n'
        'PROJECT_ID="${GCP_PROJECT:-demo-project}"\n'
        'REGION="${GCP_REGION:-australia-southeast1}"\n'
        'gcloud run deploy "${SERVICE}" \\\n'
        '  --project="${PROJECT_ID}" --region "${REGION}"\n'
    )
    targets = discover_cloud_run_targets(tmp_path)
    assert targets[0]["service"] == "image-workflow"
    assert targets[0]["line"] == 4

    def get(url):
        assert url.endswith("/projects/demo-project/locations/australia-southeast1/services/image-workflow")
        return {
            "name": url.rsplit("/v2/", 1)[-1],
            "terminalCondition": {"state": "CONDITION_SUCCEEDED"},
            "latestReadyRevision": "image-workflow-00001",
            "template": {
                "serviceAccount": "runtime@demo-project.iam.gserviceaccount.com",
                "maxInstanceRequestConcurrency": 4,
                "scaling": {"minInstanceCount": 0},
                "vpcAccess": {"egress": "ALL_TRAFFIC", "connector": "projects/demo-project/locations/australia-southeast1/connectors/egress"},
                "containers": [{
                    "resources": {"limits": {"cpu": "2", "memory": "4Gi"}},
                    "env": [
                        {"name": "PRIVATE", "value": "do-not-copy"},
                        {"name": "QDRANT_URL", "value": "https://cluster-secret.australia-southeast1-0.gcp.cloud.qdrant.io:6333"},
                    ],
                }],
            },
        }

    checked = check_cloud_run_targets("demo-project", targets, get)
    assert checked[0]["status"] == "Service found"
    assert checked[0]["latest_ready_revision"] == "image-workflow-00001"
    assert checked[0]["configured_template"]["revision_scaling"]["minInstanceCount"] == 0
    assert checked[0]["configured_template"]["containers"][0]["memory"] == "4Gi"
    assert checked[0]["configured_template"]["vpc_egress"]["mode"] == "ALL_TRAFFIC"
    assert checked[0]["configured_template"]["qdrant_location_hint"]["region"] == "australia-southeast1-0"
    assert "cluster-secret" not in str(checked)
    assert "do-not-copy" not in str(checked)


def test_discovers_runtime_identity_and_bootstrap_role_loop(tmp_path):
    (tmp_path / "deploy.sh").write_text(
        'PROJECT_ID="${PROJECT_ID:-demo-project}"\n'
        'SA_NAME="${SERVICE_ACCOUNT:-demo-runtime}"\n'
        'SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"\n'
        'gcloud run deploy api --project="$PROJECT_ID" --region=us-central1 --service-account="$SA_EMAIL"\n'
        'for ROLE in \\\n'
        '  roles/storage.objectViewer \\\n'
        '  roles/pubsub.publisher\n'
        'do\n'
        '  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$SA_EMAIL" --role="$ROLE"\n'
        'done\n'
    )
    targets, grants = discover_cloud_run_access(tmp_path)
    account = "demo-runtime@demo-project.iam.gserviceaccount.com"
    assert targets[0]["runtime_service_account"] == account
    assert {grant["role"] for grant in grants} == {"roles/storage.objectViewer", "roles/pubsub.publisher"}
    assert all(grant["member"] == f"serviceAccount:{account}" and grant["line"] == 9 for grant in grants)
