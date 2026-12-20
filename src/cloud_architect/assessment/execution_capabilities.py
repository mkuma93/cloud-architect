"""Describe the app's real execution paths to assessment and conversation models."""

import os


def execution_capabilities() -> dict:
    return {
        "configuration": {
            "api_execution_account_and_project_configured": bool(
                os.getenv("ASSESSMENT_EXECUTOR_SERVICE_ACCOUNT", "").strip()
                and os.getenv("ASSESSMENT_EXECUTOR_PROJECT_NUMBER", "").strip()
            ),
            "deployment_account_and_project_configured": bool(
                os.getenv("ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT", "").strip()
                and os.getenv("ASSESSMENT_DEPLOYER_PROJECT_NUMBER", "").strip()
            ),
            "new_cloud_run_runtime_account_configured": bool(
                os.getenv("ASSESSMENT_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT", "").strip()
            ),
        },
        "reviewed_app_actions": {
            "api_enablement": "Enable verified disabled APIs in the permitted project through the configured executor.",
            "cloud_run_deployment": (
                "Create a Cloud Deploy pipeline and Cloud Run target, prepare a release from an immutable image, "
                "submit an approved rollout, and check the resulting revision. A new Cloud Run service can be "
                "declared in that release. Use Prepare image and artifact bucket to review a committed Git snapshot, create missing staging artifacts, "
                "and run a managed Docker build under the configured Cloud Build identity. A verified immutable image "
                "digest and bucket carry into the release form. The operator can also supply existing artifacts. An "
                "administrator configures the build and runtime service accounts."
            ),
            "other_provisioning": "Create a Vertex AI endpoint or App Engine application, or submit a compiled Vertex AI pipeline run.",
        },
        "limits": [
            "Conversation records inputs and recommends actions. Cloud changes are submitted from reviewed app forms.",
            "Configured identities still need effective permissions in the exact target project.",
            "The app does not create Qdrant Cloud clusters or collections, seed test data, or launch workload benchmarks.",
            (
                "The generated Cloud Run release can reuse existing service configuration or declare a minimal new service. "
                "A runnable isolated staging app also needs its own reviewed storage, endpoint, and secret configuration."
            ),
            "A separate collection can isolate vector data, but it shares cluster capacity with production.",
        ],
    }
