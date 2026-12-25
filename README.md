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

### Configure access request emails

Set `access_approval.default_admin` in the app’s `config.yaml`. Add
`access_approval.service_admins` entries to route individual requirements to
their owners. Use an exact API identifier such as `run.googleapis.com` for an
API requirement or the resource name displayed in the report for IAM and network
requirements. Unmapped services use the default administrator.

Configure a STARTTLS SMTP relay through `ACCESS_APPROVAL_SMTP_HOST`,
`ACCESS_APPROVAL_SMTP_FROM`, and optionally `ACCESS_APPROVAL_SMTP_PORT`
(default 587). Set `ACCESS_APPROVAL_SMTP_USER` and
`ACCESS_APPROVAL_SMTP_PASSWORD` together if the relay requires authentication.
Set `ACCESS_APPROVAL_APP_URL` to the HTTPS address the administrator can
reach. Requests and decisions use a local SQLite database. Set
`ACCESS_APPROVAL_DB` to a writable persistent file location if needed.
Run the requester and admin views on the same app instance and protect the
deployment with your normal access controls. Treat emailed review links as
private credentials. Each link expires after 24 hours and supports one decision.

In **Access needed**, check the workload project, expand the requirement, and
review the recipient and email text before choosing **Email admin for access
review**. The administrator records approval or decline from the link in
Cloud Architect AI. After any required change is applied in Google Cloud, use
**Verify approved access** to confirm what the tool can check. An approval on
its own records a decision. API status and direct project IAM bindings are
currently eligible for automatic confirmation.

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

### First-time setup

Start with [Install and start](#1-install-and-start) if you are setting up this computer for the first time. Use the sign-in command below for the service account your administrator provides.

1. **Ask your Google Cloud administrator for two things.** Copy this message:

   > Please send me the CloudArchitect assessment service account email and a
   > ready-to-use `deployments.toml` file for my application. Please also give
   > my Google account permission to sign in as that service account and set up
   > the IAM permissions the deployment needs.

2. **Put the file in the app folder.** Save it as `.streamlit/deployments.toml`
   inside the CloudArchitect repo. If the `.streamlit` folder is missing, run
   `mkdir -p .streamlit` from the repo root first.
3. **Sign in and open CloudArchitect.** From the repo root, run the two
   commands below. Replace `YOUR_ASSESSMENT_ACCOUNT_EMAIL` with the email your
   administrator sent. In the browser sign-in window, pick the Google account
   you gave your administrator.

   ```sh
   gcloud auth application-default login --impersonate-service-account=YOUR_ASSESSMENT_ACCOUNT_EMAIL
   PYTHONPATH=src uv run --extra ui streamlit run streamlit_app.py --server.address 127.0.0.1
   ```

4. **Choose your application.** Generate a proposal and select **Approve this
   architecture**. Open **Deployment** and choose your entry under
   **Deployment project and application**. Check that it shows your
   application and Google Cloud project. If the entry is missing, check that
   the file is named `deployments.toml` and is inside `.streamlit`, then restart
   Streamlit. If Google denies access, send the full error to your administrator.

### Administrator setup

#### Before setup: the project administrator provisions IAM

The project administrator creates or assigns the MVP's **assessment service
account**, creates or selects the deployment accounts, and grants their IAM
roles in Google Cloud. The current MVP uses those preconfigured identities.
Service account creation and IAM role assignment are administrator tasks.

| Grant or configuration | What the administrator sets up |
| --- | --- |
| Assessment identity | Give it Vertex AI invocation access in the Gemini project and scoped read access in the application project for the resources the assessment should inspect. |
| Local operator access | Grant the authorized operator `roles/iam.serviceAccountTokenCreator` on the assessment service account for keyless local sign-in. On a hosted installation, configure the workload to use the assessment identity through ADC. |
| Deployment impersonation | Grant the MVP's ADC identity `roles/iam.serviceAccountTokenCreator` on the dedicated deployer and on the optional API executor or approver if configured. Scope each grant to the individual account. |
| Attaching execution identities | Grant `iam.serviceAccounts.actAs` through `roles/iam.serviceAccountUser` on each account a caller must attach. For example, the deployer attaches the builder and runner, and the runner attaches the Cloud Run runtime identity. |
| Resource access | Grant each execution account the permissions for its own work, scoped to the relevant pipeline, service, bucket, repository, or application dependency where supported. |

The deployment TOML records service account email addresses. IAM grants and
ADC are configured separately. See [Google Cloud service account permissions](https://docs.cloud.google.com/iam/docs/service-account-permissions)
and [local ADC setup](https://docs.cloud.google.com/docs/authentication/set-up-adc-local-dev-environment).

#### Build the deployment file

1. From the repository root, copy the [example profile](deployment-profiles.example.toml).

   ```sh
   mkdir -p .streamlit
   cp -n deployment-profiles.example.toml .streamlit/deployments.toml
   ```

2. Edit `.streamlit/deployments.toml`. Replace the sample values with your deployment
   project's details. Get the numeric project number with
   `gcloud projects describe my-staging-project --format='value(projectNumber)'`.
   Use the same ID for the Cloud Deploy pipeline and its sole target. Enter the
   bucket name without `gs://` and the repository and image as short names.

   ```toml
   [[profiles]]
   application = "greeting-staging"
   project = "my-staging-project"
   project_number = "123456789012"
   region = "asia-south1"
   pipeline = "greeting-staging"
   cloud_run_service = "greeting-staging"
   artifact_bucket = "my-staging-project-deploy-artifacts"
   artifact_repository = "staging-repo"
   image_name = "greeting"
   deployer = "cloud-architect-deployer@my-staging-project.iam.gserviceaccount.com"
   builder = "cloud-architect-builder@my-staging-project.iam.gserviceaccount.com"
   runner = "cloud-architect-runner@my-staging-project.iam.gserviceaccount.com"
   runtime = "cloud-architect-runtime@my-staging-project.iam.gserviceaccount.com"
   ```

3. Have the project administrator create or identify the accounts and assign
   scoped permissions.

   | Field | Responsibility |
   | --- | --- |
   | `deployer` | Provisions approved infrastructure and submits releases and rollouts. |
   | `builder` | Builds the image and pushes it to Artifact Registry. The account belongs to the deployment project. |
   | `runner` | Renders and deploys the Cloud Deploy release. An existing target must use this account for both jobs. |
   | `runtime` | Runs the Cloud Run application and accesses its dependencies. |
   | `api_executor` | Optional account for approved API enablement. |
   | `approver` | Optional account for the separate Cloud Deploy rollout approval in the app. |

   Use a distinct account for each configured role in a profile. You can reuse
   each dedicated account across profiles where its IAM grants cover those
   applications. Store account email addresses in the TOML and keep the file
   server-managed and out of version control. Use Application Default
   Credentials (ADC) for authentication. IAM controls impersonation and access
   to resources.

4. Give the operator the completed TOML file and the assessment service account
   email. For a server-managed file outside the repo, set
   `CLOUDARCHITECT_DEPLOYMENT_CONFIG` to its absolute path before starting Streamlit.

Add another `[[profiles]]` block for each additional project/application pair.
See [Terraform provisioning](#provision-with-terraform) for the required
`terraform_state_bucket` and [progressive delivery](#monitor-and-verify-progressive-cloud-run-releases)
for the optional canary settings. The original single-project environment
setup remains available when no profile file is configured.

### Configure staging IAM and legacy environment settings

Use an isolated staging project for the first live rollout. Give the assessment
identity the cloud read permissions it needs and use separate execution
identities. For a dedicated assessment account, an authorized reviewer can
obtain keyless credentials with
`gcloud auth application-default login --impersonate-service-account ASSESSMENT_SERVICE_ACCOUNT_EMAIL`.

For a single-project installation without a deployment profile, set the relevant environment variables before starting Streamlit.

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
| Discover the pipeline | In **Deployment → Cloud Deploy status**, select the configured project and application profile. In single-project mode, enter the project and Cloud Deploy region, then select **Use this deployment scope**. Use **Refresh Cloud Deploy status** to repeat discovery. |
| Provision if needed | Open **Create deployment infrastructure**, enter a resource ID, and select **Check provisioning API**. Review the proposed pipeline and target, then **Create approved resources**. If creation is pending, use **Continue approved infrastructure setup**. **Download infrastructure program** saves a plan generator and does not create cloud resources. |
| Prepare the artifact | Select **Prepare a new release** if reusing a pipeline. For a new image, open **Prepare image and artifact bucket**, review the source snapshot and destinations, and approve preparation. The build path uses committed Git content with a root Dockerfile in the selected workspace. **Check image build** fills in the verified digest and bucket. You can also supply an existing digest and bucket. |
| Prepare the release | Set the Cloud Run service name, review the generated manifest, create the approved release, and select **Check whether the release is ready**. A new service starts with internal ingress. |
| Roll out | Review the automatically populated release, target, rollout ID, and Cloud Run revision, then select **Approve and submit rollout**. If the target requires approval, use **Approve rollout in Cloud Deploy** with the configured approver. |
| Verify | Select **Check rollout and revision** to verify the expected revision. With progressive delivery, review phase verification and analysis results. For a standard rollout, run an application smoke test from an authorized network. |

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

For a Cloud Run deployment profile, Terraform manages the recommended
Cloud Deploy pipeline and its target, plus the automation when progressive delivery is enabled. Cloud Build and Cloud Deploy still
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
   infrastructure**, verify the APIs, and select the target application's
   local project folder if the assessment did not already specify it.
4. Select **Generate Terraform plan**, review its changes, and explicitly
   approve **Apply approved Terraform plan**. The app applies the same saved
   plan file. If the profile or plan changes, generate and review a new plan.
   Successful apply hands the provisioned target to the existing release flow.

The app saves `main.tf.json` and `.terraform.lock.hcl` under
`infra/cloudarchitect/<project>/<region>/<pipeline>/` in the target application.
Commit both files in that application repository. From that directory, use
`terraform init` and `terraform plan` with credentials that can impersonate the
configured deployer and access the same GCS backend. The app preserves existing
files and stops if they differ from the reviewed configuration or lock file.
Vertex AI endpoint and App Engine infrastructure creation require additional
Terraform support. Submitting a compiled Vertex AI Pipeline run remains a job action.

The app blocks deletion, replacement, and changes to resources outside the
generated Terraform configuration. If an existing pipeline or target was
created outside this state's ownership, an administrator must import it into
the intended Terraform state before using this flow. Terraform applies run
on the Streamlit server using the profile's impersonated deployer. The server
keeps binary plans in a private temporary directory and does not offer them
as downloads. Cloud account creation, IAM bootstrap, and the state bucket
remain administrator setup. The tool does not execute Terraform code taken
from a user workspace or generated by the model.

## Monitor and verify progressive Cloud Run releases

Enable `[profiles.progressive_delivery]` in the application's deployment profile to
use a native Cloud Deploy canary. After rollout approval, Cloud Deploy verifies
the candidate's tagged revision with an authenticated HTTP check, evaluates the
configured Cloud Monitoring alert policies, and advances successful phases.
Its repair rule can roll back to a previously successful release if a phase fails.
The Streamlit rollout details show phase, verification, and analysis status.

1. Build and publish the verifier using
   `docker buildx build --platform linux/amd64 --push -f Dockerfile.cloud-run-verifier -t IMAGE .`.
   Set `verification_image` to its digest and `verification_path` to a health
   endpoint that returns a successful HTTP status only when the application is ready.
2. Create Monitoring alert policies for the application's health, latency, and
   traffic. Configure missing-data behavior deliberately and choose a window that
   gives the candidate meaningful traffic. Use a worker pool with access to the
   tagged endpoint if the service uses internal ingress. Grant the Cloud Deploy
   runner revision and service read access, invocation on the service, and access
   to the verifier image and the configured alert policies. Configure the separate
   automation account for phase advancement and rollback.
3. Provision the matching pipeline, target, and automation through the reviewed
   infrastructure workflow. For an existing pipeline, manage changes through its
   existing Terraform state. Establish a successful baseline release before
   validating a canary and a rollback in staging. Cloud Deploy can skip canary
   phases when there is no existing revision.

The optional event receiver records Cloud Deploy changes and observed revision
readiness independently of Streamlit. Run it as a private service:

```sh
PYTHONPATH=src uv run uvicorn cloud_architect.assessment.rollout_events:app --host 0.0.0.0 --port 8080
```

Set `CLOUDARCHITECT_DEPLOYMENT_CONFIG`, `CLOUDARCHITECT_EVENT_PROJECT`,
`CLOUDARCHITECT_EVENT_APPLICATION`, `CLOUDARCHITECT_EVENT_BUCKET`,
`CLOUDARCHITECT_EVENT_AUDIENCE`, and `CLOUDARCHITECT_EVENT_PUSH_ACCOUNT`.
Optionally set `ASSESSMENT_VERSION` (defaults to `v1`). Configure authenticated
Pub/Sub push to `/pubsub/cloud-deploy` for the Cloud Deploy resources, operations,
approvals, and advances topics. Grant the push identity invocation and the
receiver identity read access to the selected rollout and revision plus access
to read and create records in the application's prefix of the same-project
bucket. The receiver records observations. Cloud Deploy controls traffic and
approval.

### Staging acceptance

Local validation covered 75 Python tests, Terraform configuration validation
and a mock apply, and a Docker build and verifier smoke test. The existing
staging rollout was last observed waiting for approval. To establish live
proof, configure the verifier image, alert policies, and state bucket, then
complete a baseline rollout, observe a healthy canary, and test recovery from
an intentionally failing candidate in staging.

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
5. `src/cloud_architect/assessment/deployment_config.py` validates the project,
   application, and service account mapping.
6. `src/cloud_architect/assessment/provisioning_agent.py`,
   `terraform_provisioning.py`, `release_artifacts.py`, `cloud_run_release.py`,
   and `deployment_agent.py` implement approved infrastructure, builds, and rollouts.
7. `src/cloud_architect/assessment/progressive_delivery.py` builds the canary
   and rollback configuration. `cloud_run_verification.py` probes the candidate
   revision, and `rollout_events.py` receives and records Pub/Sub events.

Tune prompts in `src/cloud_architect/assessment/prompt_registry.json` or set
`CLOUDARCHITECT_PROMPT_REGISTRY` to an operator-managed copy. Bump the prompt
version when changing instructions. Assessment JSON records each active
prompt's version and content digest. Schemas and approval checks are enforced
in code.

```bash
PYTHONPATH=src uv run --extra ui pytest -q
```
