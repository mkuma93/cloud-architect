# CloudArchitect AI

CloudArchitect AI helps architects assess an existing Google Cloud application
or plan its first deployment. It reads a local workspace, checks selected cloud
resources, and produces a recommendation with evidence, architecture diagrams,
access requirements, and rollout checks. A reviewer can ask follow-up questions,
revise the proposal, and approve a specific version.

The MVP has an approval-gated Cloud Run release path. The assessment flow was
verified live on Google's public Flask sample. The artifact build, release, and
rollout paths have automated tests with simulated cloud responses. A live
staging rollout and application smoke test are still pending.

## Run an assessment

### 1. Install and start

You need Git, Python 3.14, [uv](https://docs.astral.sh/uv/), the Google Cloud CLI,
and a project where your credentials can invoke a Gemini model through Vertex
AI. Docker is needed for infrastructure provisioning and optional Kubeflow
compilation.

```bash
git clone git@github.com:mkuma93/cloud-architect.git
cd cloud-architect
uv sync --extra ui
gcloud auth application-default login
PYTHONPATH=src uv run --extra ui streamlit run streamlit_app.py --server.address 127.0.0.1
```

Open [Streamlit on localhost](http://127.0.0.1:8501). Each reviewer can use their
own Gemini project. Set `GOOGLE_CLOUD_PROJECT` on a managed server to pin the
Gemini project and make it read-only in the UI. That project pays for model
calls. The **application project** is where the workload runs or will be
deployed, and can be different.

| Optional setting | Effect |
| --- | --- |
| `VERTEX_MODEL` | Adds a server-configured model to the picker and selects it by default. |
| `GOOGLE_CLOUD_LOCATION` | Vertex AI location. Defaults to `global`. |
| `BRAVE_SEARCH_API_KEY` | Enables live Google Cloud documentation retrieval. You can alternatively upload a Brave key JSON under **App configuration**. |

### 2. Load the workspace and generate the proposal

1. Choose **Optimize existing infrastructure** or **Plan a first deployment**.
2. Enter the **Local workspace folder**. On macOS, **Browse…** opens the local
   folder picker when Streamlit runs on localhost. A first deployment can also
   start from a goal and constraints.
3. Enter the goal, optional question, and constraints. Select a Gemini project
   and a model available to it.
4. Optionally run **Google Cloud access preflight → Check assessment identity
   and access** against the application project.
5. Select **Generate proposal**. Review the current state, proposed architecture,
   evidence, access gaps, and next actions. Use **Verify project requirements**
   where offered to check live resources and IAM. API enablement, resource
   existence, and runtime access have separate checks.

For a repeatable greenfield demo, use Google's public Cloud Run Flask sample.
Run these commands from the parent directory of your CloudArchitect checkout.

```bash
git clone --depth 1 --filter=blob:none --sparse https://github.com/GoogleCloudPlatform/python-docs-samples.git
git -C python-docs-samples sparse-checkout set run/helloworld
```

Enter the absolute path to `python-docs-samples/run/helloworld` as the workspace.
Use the goal “Deploy this Flask sample as a low-cost managed HTTP service” and
the constraint “Scale to zero when idle.” The live demo recommended a single
Cloud Run service based on the route, dependencies, and Dockerfile.

### 3. Review and approve

Use **Architecture conversation** to ask questions or supply missing
requirements. When the app asks a question under a workflow step, use the
inline **Send to conversation** form. Apply **Update proposal from conversation**
when the new information warrants a revision. A revised proposal needs a new
approval.

Select **Approve this architecture** to open the **Deployment** tab. Return to
**Proposal** and select **Download approved architecture** to save the reviewed
JSON. Cloud changes require separate approval of the resource plan, release, or
rollout.

Selected workspace excerpts are sent to the configured Vertex AI model. The
Streamlit report remains in the session unless downloaded. For diagrams,
install Node.js and Archify and set `CLOUD_ARCHITECT_ARCHIFY_CLI` to the path of
`archify.mjs`, or use the default location
`~/.codex/skills/archify/bin/archify.mjs`. The app falls back to a Graphviz
evidence diagram when Archify is unavailable.

## Deploy an approved Cloud Run architecture

### Map service accounts by project and application

Copy [the example profile](deployment-profiles.example.toml) to
`.streamlit/deployments.toml` or point `CLOUDARCHITECT_DEPLOYMENT_CONFIG` at
an administrator-managed TOML file. Add a `[[profiles]]` entry for each
project/application pair. After architecture approval, select **Deployment
project and application**. The profile fixes the project number, region,
pipeline and target, Cloud Run service, and artifact destinations for that
deployment. It also selects the deployer, builder, Cloud Deploy runner,
runtime, and optional API executor and rollout approver.

The project administrator creates the service accounts in Google Cloud and
enters their email addresses in the config. Existing dedicated accounts can
be reused across application profiles when their IAM grants cover those
applications. Within one profile, each execution role uses a separate account,
and the Cloud Build account belongs to the deployment project. Profiles map
identities and resources. Google Cloud IAM still authorizes the operations.
Keep the file server-managed and out of version control. Reviewers should have
access only to the profiles intended for that installation.

For a new Cloud Deploy target, the app uses the profile's runner and artifact
bucket for rendering and deployment. For an existing target, set both its
`RENDER` and `DEPLOY` execution identities to the profile runner. Cloud Run
profiles prepare a new reviewed release from the configured image and target.
The original single-project environment setup remains available when no
profile file is configured.

### Configure the staging project

Use an isolated staging project for the first live rollout. Give the assessment
identity the cloud read permissions it needs and use separate execution
identities. For a dedicated assessment account, an authorized reviewer can
obtain keyless credentials with
`gcloud auth application-default login --impersonate-service-account ASSESSMENT_SERVICE_ACCOUNT_EMAIL`.

Set the relevant values in the Streamlit server environment before starting it.

| Setting | Purpose |
| --- | --- |
| `ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT` | Dedicated deployer for reviewed provisioning, release, and rollout operations. |
| `ASSESSMENT_DEPLOYER_PROJECT_NUMBER` | Numeric project boundary for the deployer. |
| `ASSESSMENT_CLOUD_BUILD_SERVICE_ACCOUNT` | Dedicated build identity for the managed Docker build. |
| `ASSESSMENT_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT` | Runtime identity for a new Cloud Run service. |
| `ASSESSMENT_DEPLOY_APPROVER_SERVICE_ACCOUNT` | Separate identity for Cloud Deploy approval when the target requires it. |
| `ASSESSMENT_EXECUTOR_SERVICE_ACCOUNT`, `ASSESSMENT_EXECUTOR_PROJECT_NUMBER` | Optional dedicated identity and numeric project boundary for approved API enablement. |
| `ASSESSMENT_SANDBOX_IMAGE` | Trusted local Python image for offline provisioning. Defaults to `python:3.12-alpine`. |

Have a project administrator grant account-specific impersonation and
`actAs` permissions. Scope artifact permissions to the staging bucket and
repository where possible. The build identity needs source-object read, image
push, and log write access. Cloud Deploy's render and deploy identities need
access to the release bundle and target. Configure those identities deliberately
before deploying, since a target without an explicit execution account can use
the project's default Compute Engine service account. Avoid project-wide IAM
administration for the app and avoid granting broad rights to a default
workload account. See [Cloud Build service account setup](https://docs.cloud.google.com/build/docs/securing-builds/configure-user-specified-service-accounts)
and [Cloud Deploy service accounts](https://docs.cloud.google.com/deploy/docs/cloud-deploy-service-account).

The project must expose the APIs used by the selected flow, including Cloud
Resource Manager for project verification, IAM Service Account Credentials for
impersonation, and the Cloud Deploy, Cloud Run, Cloud Build, Artifact Registry,
and Cloud Storage APIs for a new Cloud Run release. The optional API executor
requires `serviceusage.services.get` and `serviceusage.services.enable`. The
app shows the exact verified API changes before submission. IAM grants are
configured by an administrator.

### Provision, release, and verify

| Stage | What to do in Streamlit |
| --- | --- |
| Discover the pipeline | In **Deployment → Cloud Deploy status**, enter the application project and Cloud Deploy region, then select **Use this deployment scope**. Use **Refresh Cloud Deploy status** to repeat discovery. |
| Provision if needed | Open **Create deployment infrastructure**, enter a resource ID, and select **Check provisioning API**. Review the proposed pipeline and target, then **Create approved resources**. If creation is pending, use **Continue approved infrastructure setup**. **Download infrastructure program** saves a plan generator and does not create cloud resources. |
| Prepare the artifact | Select **Prepare a new release** if reusing a pipeline. For a new image, open **Prepare image and artifact bucket**, review the source snapshot and destinations, and approve preparation. The build path uses committed Git content with a root Dockerfile in the selected workspace. **Check image build** fills in the verified digest and bucket. You can also supply an existing digest and bucket. |
| Prepare the release | Set the Cloud Run service name, review the generated manifest, create the approved release, and select **Check whether the release is ready**. A new service starts with internal ingress. |
| Roll out | Review the automatically populated release, target, rollout ID, and Cloud Run revision, then select **Approve and submit rollout**. If the target requires approval, use **Approve rollout in Cloud Deploy** with the configured approver. |
| Verify | Select **Check rollout and revision** to verify the expected revision. Run an application smoke test from an authorized network and record the result before declaring the rollout successful. |

For infrastructure creation, run Docker locally and pre-pull the configured
sandbox image, for example `docker pull python:3.12-alpine`. The infrastructure
generator runs offline without cloud credentials or host mounts. The cloud
adapter checks that its output matches the approved plan before using the
configured deployer. Container image builds run separately in Google Cloud
Build.

If **Create approved resources** is missing, check the warning beside the plan
download. A missing deployment account or mismatched project number prevents
execution. A server environment change requires restarting Streamlit. If release
controls are missing, confirm that the pipeline and target are ready. Once
release preparation is available, use **Deployment view** to switch between
**Cloud Deploy status and infrastructure** and **Release and rollout**.

## Provision with Terraform

For a Cloud Run deployment profile, Terraform can manage the recommended
Cloud Deploy pipeline and its target. Cloud Build and Cloud Deploy still
handle the image and release. The app generates the configuration from the
reviewed resource plan and selected profile.

1. Install the Terraform CLI on the Streamlit server and put it on `PATH`.
   The generated configuration pins the Google provider.
2. Set `terraform_state_bucket` in the [deployment profile](deployment-profiles.example.toml).
   Use a pre-existing, private bucket in the same project, separate from the
   release artifact bucket. Enable object versioning for state recovery and
   give the deployer bucket metadata access and the object permissions needed
   to read and write state and acquire and release its lock. State is scoped
   to the project number, application, region, and pipeline.
3. Approve the architecture. Choose the profile, open **Create deployment
   infrastructure**, verify the APIs, and choose **Terraform** under
   **Provisioning method**.
4. Select **Generate Terraform plan**, review its changes, and explicitly
   approve **Apply approved Terraform plan**. The app applies the same saved
   plan file. If the profile or plan changes, generate and review a new plan.
   Successful apply hands the provisioned target to the existing release flow.

The app blocks deletion, replacement, and changes to resources outside the
generated Terraform configuration. If an existing pipeline or target was
created outside this state's ownership, an administrator must import it into
the intended Terraform state before using this flow. Terraform applies run
on the Streamlit server using the profile's impersonated deployer. The server
keeps binary plans in a private temporary directory and does not offer them
as downloads. Cloud account creation, IAM bootstrap, and the state bucket
remain administrator setup. The tool does not execute Terraform code taken
from a user workspace or generated by the model.

## Other supported workflows

- **Vertex AI and App Engine.** The provisioning panel can create a Vertex AI
  endpoint or an App Engine application. Model deployment to an endpoint and
  App Engine version deployment are outside this MVP. App Engine application
  creation fixes the project's App Engine region.
- **Managed Kubeflow v2.** Upload a compiled JSON or YAML spec or use **Build
  from container stages** to compile a DAG offline. Configure
  `ASSESSMENT_PIPELINE_RUN_SERVICE_ACCOUNT` and
  `ASSESSMENT_PIPELINE_OUTPUT_ROOT` for approved submission. The pipeline
  identity must be separate from the deployer. Scheduling and completion
  monitoring are separate.
- **CLI and rollout events.** The CLI can run assessments, handle a supplied
  Cloud Deploy Pub/Sub notification, and store records in a configured GCS
  bucket. It does not provision or subscribe the Pub/Sub delivery infrastructure.

```bash
docker build -t cloudarchitect-kfp-compiler:2.15.2 - < Dockerfile.kfp-compiler
PYTHONPATH=src uv run python -m cloud_architect.assessment --help
```

Override the compiler image with `ASSESSMENT_KFP_COMPILER_IMAGE`. For an
assessment from the CLI, set `GOOGLE_CLOUD_PROJECT` and `VERTEX_MODEL`, then run:

```bash
PYTHONPATH=src uv run python -m cloud_architect.assessment /path/to/workspace \
  --goal "Evaluate the current architecture and recommend a deployment target"
```

Set `ASSESSMENT_RECORD_BUCKET`, `ASSESSMENT_TENANT_PROJECT_NUMBER`,
`ASSESSMENT_APPLICATION`, and `ASSESSMENT_VERSION` to enable CLI record storage.
Use a dedicated tenant bucket and appropriate IAM. The CLI checks the tenant
project and namespaces records by application and version, with dated
assessment recommendations.

## Read and test the code

1. `streamlit_app.py` handles workspace input, review, and deployment controls.
2. `src/cloud_architect/services/workspace.py`, `workspace_loader.py`, and
   `hybrid_index.py` open, read, and index workspace evidence.
3. `src/cloud_architect/assessment/orchestrator.py`, `planner.py`, and
   `workspace_expert.py` coordinate the assessment and evidence gathering.
4. `src/cloud_architect/assessment/validation.py` defines reports and checks
   citation references.
5. `src/cloud_architect/assessment/provisioning_agent.py`,
   `release_artifacts.py`, `cloud_run_release.py`, `deployment_agent.py`,
   and `rollout_monitor.py` implement reviewed cloud operations and verification.

Tune prompts in `src/cloud_architect/assessment/prompt_registry.json` or set
`CLOUDARCHITECT_PROMPT_REGISTRY` to an operator-managed copy. Bump the prompt
version when changing instructions. Assessment JSON records each active
prompt's version and content digest. Schemas and approval checks are enforced
in code.

```bash
PYTHONPATH=src uv run --extra ui pytest -q
```
