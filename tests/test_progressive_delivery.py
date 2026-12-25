import io
import json
import tarfile
import tomllib
from pathlib import Path

import pytest

from cloud_architect.assessment.cloud_run_release import (
    ReleaseInputs,
    prepare_cloud_run_release,
    release_bundle,
)
from cloud_architect.assessment.deployment_config import DeploymentProfile
from cloud_architect.assessment.progressive_delivery import (
    AUTOMATION_ID,
    VERIFY_TAG,
    ProgressiveDelivery,
)
from cloud_architect.assessment.provisioning_agent import ProvisioningPlan
from cloud_architect.assessment.terraform_provisioning import (
    AUTOMATION,
    _inspect_actions,
    terraform_configuration,
)


@pytest.fixture
def progressive_profile():
    example = Path(__file__).resolve().parents[1] / "deployment-profiles.example.toml"
    data = tomllib.loads(example.read_text())["profiles"][0]
    return DeploymentProfile.model_validate({
        **data,
        "terraform_state_bucket": "demo-terraform-state",
        "progressive_delivery": {
            "percentages": [10, 25, 50],
            "verification_image": "asia-south1-docker.pkg.dev/demo/staging/verifier@sha256:" + "a" * 64,
            "alert_policies": [f"projects/{data['project']}/alertPolicies/123"],
            "automation_account": f"automation@{data['project']}.iam.gserviceaccount.com",
        },
    })


def provision(profile):
    return ProvisioningPlan(
        platform="cloud_deploy", project=profile.project, region=profile.region,
        resource_id=profile.pipeline, executor=profile.deployer, project_number=profile.project_number,
        cloud_deploy_runner=profile.runner, cloud_deploy_artifact_bucket=profile.artifact_bucket,
        progressive_delivery=profile.progressive_delivery,
    )


def test_deployment_configures_smoke_alert_advance_and_rollback(progressive_profile):
    p = progressive_profile
    plan = provision(p)
    target, pipeline, automation = (item["body"] for item in plan.operations())
    assert target["requireApproval"] is True
    assert target["executionConfigs"][0]["usages"] == ["RENDER", "DEPLOY", "VERIFY", "ANALYSIS"]
    strategy = pipeline["serialPipeline"]["stages"][0]["strategy"]["canary"]
    assert strategy["runtimeConfig"]["cloudRun"]["canaryRevisionTags"] == [VERIFY_TAG]
    assert strategy["canaryDeployment"]["verify"] is True
    assert strategy["canaryDeployment"]["analysis"]["duration"] == "300s"
    assert automation["selector"]["targets"] == [{"id": p.pipeline}]
    assert automation["rules"][0]["advanceRolloutRule"]["sourcePhases"] == ["canary-10", "canary-25", "canary-50"]
    assert automation["rules"][1]["repairRolloutRule"]["repairPhases"] == [{
        "rollback": {"destinationPhase": "stable", "disableRollbackIfRolloutPending": True},
    }]
    tf = json.loads(terraform_configuration(plan, p))["resource"]
    assert tf["google_clouddeploy_automation"]["application"]["name"] == AUTOMATION_ID
    assert tf["google_clouddeploy_automation"]["application"]["rules"][1]["repair_rollout_rule"]["repair_phases"]
    tf_plan = json.dumps({"resource_changes": [{"address": AUTOMATION, "change": {"actions": ["create"]}}]})
    assert _inspect_actions(tf_plan, progressive=True) == {AUTOMATION}
    with pytest.raises(ValueError, match="outside the approved infrastructure"):
        _inspect_actions(tf_plan)


def test_release_carries_the_exact_verifier_and_leaves_traffic_to_cloud_deploy(monkeypatch, progressive_profile):
    from contextlib import contextmanager

    p = progressive_profile
    target, pipeline, automation = (item["body"] for item in provision(p).operations())

    @contextmanager
    def reader(_scope):
        def get(url):
            if "/automations/" in url:
                return automation
            if "/targets/" in url:
                return target
            if "/deliveryPipelines/" in url:
                return pipeline
            return {"spec": {"traffic": [{"revisionName": "stable", "percent": 100}, {"tag": "old", "percent": 0}],
                             "template": {"spec": {"containers": [{"image": "old"}]}}}}

        yield get

    monkeypatch.setattr("cloud_architect.assessment.cloud_run_release.cloud_reader", reader)
    inputs = ReleaseInputs(
        pipeline=p.pipeline_name, target=p.pipeline, service=p.cloud_run_service, release_id="new-release",
        bucket=p.artifact_bucket, image=p.image_path + "@sha256:" + "b" * 64,
    )
    plan = prepare_cloud_run_release(inputs, profile=p)
    with tarfile.open(fileobj=io.BytesIO(release_bundle(plan))) as archive:
        manifest = json.load(archive.extractfile("service.yaml"))
        skaffold = json.load(archive.extractfile("skaffold.yaml"))
    assert "traffic" not in manifest["spec"]
    verify = skaffold["verify"][0]["container"]
    assert verify["image"] == p.progressive_delivery.verification_image
    assert {"name": "CLOUDARCHITECT_EXPECTED_REVISION", "value": plan.expected_revision} in verify["env"]
    automation["suspended"] = True
    with pytest.raises(ValueError, match="promotion and rollback automation"):
        prepare_cloud_run_release(inputs, profile=p)


def test_rejects_unordered_or_final_phase(progressive_profile):
    data = progressive_profile.progressive_delivery.model_dump()
    for percentages in ([100], [25, 10], [10, 10]):
        with pytest.raises(ValueError):
            ProgressiveDelivery.model_validate({**data, "percentages": percentages})
