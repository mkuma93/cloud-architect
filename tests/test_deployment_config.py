import tomllib
from pathlib import Path

import pytest

from cloud_architect.assessment.cloud_run_release import (
    ReleaseInputs,
    _pipeline_location,
)
from cloud_architect.assessment.deployment_config import (
    DeploymentConfig,
    load_deployment_profiles,
)
from cloud_architect.assessment.provisioning_agent import ProvisioningPlan

EXAMPLE = Path(__file__).resolve().parents[1] / "deployment-profiles.example.toml"


def test_project_application_profiles_can_reuse_service_accounts(tmp_path, monkeypatch):
    original = EXAMPLE.read_text()
    second = original.replace('application = "greeting-staging"', 'application = "second-staging"').replace(
        'pipeline = "greeting-staging"', 'pipeline = "second-staging"',
    )
    config = tmp_path / "profiles.toml"
    config.write_text(original + "\n" + second)
    monkeypatch.setenv("CLOUDARCHITECT_DEPLOYMENT_CONFIG", str(config))

    profiles = load_deployment_profiles(tmp_path)

    assert [profile.application for profile in profiles] == ["greeting-staging", "second-staging"]
    assert profiles[0].deployer == profiles[1].deployer
    assert profiles[0].pipeline_name != profiles[1].pipeline_name
    assert profiles[0].id != profiles[1].id

    config.write_text(original + "\n" + original)
    with pytest.raises(ValueError, match="unique project and application"):
        load_deployment_profiles(tmp_path)


def test_profile_pins_the_pipeline_runner_service_and_artifacts():
    profile = DeploymentConfig.model_validate(tomllib.loads(EXAMPLE.read_text())).profiles[0]
    setup = ProvisioningPlan(
        platform="cloud_deploy", project=profile.project, region=profile.region,
        resource_id=profile.pipeline, executor=profile.deployer, project_number=profile.project_number,
        cloud_deploy_runner=profile.runner, cloud_deploy_artifact_bucket=profile.artifact_bucket,
    )
    target = setup.operations()[0]["body"]
    pipeline = setup.operations()[1]["body"]
    inputs = ReleaseInputs(
        pipeline=profile.pipeline_name, target=profile.pipeline, service=profile.cloud_run_service,
        release_id="release-demo", bucket=profile.artifact_bucket,
        image=f"{profile.image_path}@sha256:" + "1" * 64, create_service=True, runtime_account=profile.runtime,
    )

    def get(url):
        return target if "/targets/" in url else pipeline

    assert _pipeline_location(inputs, get, profile) == f"projects/{profile.project}/locations/{profile.region}"
    with pytest.raises(ValueError, match="must match the deployment profile"):
        _pipeline_location(inputs.model_copy(update={"service": "other-service"}), get, profile)
    target["executionConfigs"][0]["defaultPool"]["serviceAccount"] = profile.builder
    with pytest.raises(ValueError, match="runner and artifact bucket"):
        _pipeline_location(inputs, get, profile)
