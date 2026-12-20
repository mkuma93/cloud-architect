# CloudArchitect AI

## Run the local assessment app

For the assessment MVP, each reviewer runs the app locally, signs in with
`gcloud auth application-default login`, and enters their own Vertex AI-enabled
Google Cloud project in the app. Leave `GOOGLE_CLOUD_PROJECT` unset for this mode.
For a managed installation, setting `GOOGLE_CLOUD_PROJECT` in the server
environment makes the Gemini project read-only in the UI. A shared server uses
its own configured credentials.

For a dedicated review identity, ask the project administrator to create a
tenant-specific assessment service account. Grant it only the read permissions
needed in the application project and Gemini invocation access in the model
project. Grant approved reviewers Service Account Token Creator on that account
so they can configure keyless impersonation:

```bash
gcloud auth application-default login --impersonate-service-account ASSESSMENT_SERVICE_ACCOUNT_EMAIL
```

In Streamlit, open **Google Cloud access preflight** to confirm the active
identity and see which project-scoped checks it can run. Keep deployment
permissions and credentials separate from the assessment identity.

After approving a Cloud Run architecture, reviewers can prepare a deployment
plan from an existing Cloud Deploy release. For in-app submission, configure
`ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT` and `ASSESSMENT_DEPLOYER_PROJECT_NUMBER`.
The app requires separate confirmation of the specific rollout and target.

### Optional API enablement

To allow approved API changes in one sandbox project, configure
`ASSESSMENT_EXECUTOR_PROJECT_NUMBER` and `ASSESSMENT_EXECUTOR_SERVICE_ACCOUNT`
on the local app server. The executor requires `serviceusage.services.get`
and `serviceusage.services.enable` in that project. The calling operator
identity needs permission to impersonate the executor. The app checks for
verified disabled APIs, displays the exact change, and requires explicit approval
before submitting it. Set up a separate executor in each tenant project.

Set `VERTEX_MODEL` to override the default model selection. Set `BRAVE_SEARCH_API_KEY` to
retrieve Google Cloud documentation. `GOOGLE_CLOUD_LOCATION` defaults to `global`.

From the repository root:

```bash
uv sync --extra ui
PYTHONPATH=src uv run --extra ui streamlit run streamlit_app.py --server.address 127.0.0.1
```

Enter a local workspace folder and an architecture goal. Use **Plan a first
deployment** for a greenfield assessment, with or without a folder.
Selected workspace excerpts are sent to the configured
Vertex AI model. The report stays in the browser session unless you download it.
Deployment, rollout event handling, and GCS record storage are available through
the assessment CLI.

The **Architecture diagrams** panel renders the selected view with Archify.
Install Node.js and Archify on the Streamlit server. The app detects
`~/.codex/skills/archify/bin/archify.mjs` by default. To use an installation at
another location, set `CLOUD_ARCHITECT_ARCHIFY_CLI` to the absolute path of
`archify.mjs`. When Archify is unavailable, the panel renders the evidence
diagram with Graphviz.

## Provision deployment infrastructure

After approving a Cloud Run architecture, the deployment panel checks the
selected project and region for existing Cloud Deploy pipelines and releases.
It offers pipeline and target creation when discovery confirms no active pipeline.
If a pipeline exists, the panel offers its ready releases or the option to
prepare a new release. **Refresh Cloud Deploy status** repeats the read-only check.

The provisioning panel can prepare a Cloud Deploy delivery pipeline and Cloud Run target, a Vertex AI
prediction endpoint, a managed Kubeflow pipeline run, or an App Engine application. The provisioning panel checks
required platform APIs and offers the existing API approval flow when a required
API is disabled. Review the generated infrastructure program and exact resource
definitions before approving creation. App Engine application creation sets the
project's App Engine region permanently.

The Streamlit server needs a running Docker daemon and a trusted local Python
image. The default is `python:3.12-alpine`. Set `ASSESSMENT_SANDBOX_IMAGE` to
use a different locally available image, preferably pinned by digest. The
generated program runs in a container with no network, host mounts, or Google
Cloud credentials. The deployment adapter compares its output to the approved
plan and submits only the matching resource definitions.

Set `ASSESSMENT_DEPLOYER_SERVICE_ACCOUNT` and
`ASSESSMENT_DEPLOYER_PROJECT_NUMBER` for the permitted project. The assessment
identity must be allowed to impersonate that service account. Give the executor
the resource read and create permissions for the platforms you intend to use.
After a Cloud Deploy pipeline and target are ready, open **Prepare image and
artifact bucket** to review a committed Git snapshot with a root Dockerfile.
The approved operation checks the bucket and Docker repository, creates missing
resources, and submits a regional Cloud Build if the reviewed image tag is
absent. **Check image build** carries the resulting immutable digest and bucket
into the release form. Existing images and buckets can also be supplied directly.
Configure `ASSESSMENT_CLOUD_BUILD_SERVICE_ACCOUNT` with a dedicated build identity
in the deployment project. Enable Cloud Build, Artifact Registry, and Cloud
Storage. The deployer needs permission to act as the build identity and submit
builds. The build identity needs source object read, image push, and log write
access. A new service starts with internal ingress and uses the configured
`ASSESSMENT_CLOUD_RUN_RUNTIME_SERVICE_ACCOUNT`.
Review the generated Cloud Run manifest before approving release creation.
The executor needs bucket metadata and bundle read/create access and Cloud
Deploy release creation access. The Cloud Deploy render identity needs read
access to the uploaded bundle.

Once rendering succeeds, the app supplies the release, target, and expected
revision for rollout review. Targets requiring Cloud Deploy approval can use a
separate `ASSESSMENT_DEPLOY_APPROVER_SERVICE_ACCOUNT` with approval permission.
The deployment panel checks the rollout state and expected Cloud Run revision.
The release flow can prepare Cloud Run build artifacts as described above.
Vertex AI endpoint provisioning and App Engine application creation are
available in the provisioning panel. Deploying a model to a Vertex AI endpoint
and deploying an App Engine application version are outside that panel's current scope.

For managed Kubeflow runs, upload a compiled KFP v2 JSON or YAML specification
or use **Build from container stages** to compile a DAG from container images,
commands, and dependencies. The compiler runs offline. Build its local image
from the repository root:

```bash
docker build -t cloudarchitect-kfp-compiler:2.15.2 - < Dockerfile.kfp-compiler
```

Set `ASSESSMENT_KFP_COMPILER_IMAGE` if you use a different local compiler image.
The app offers both compiled formats for download and can pass the result
directly to the pipeline-run review. Provide runtime parameters and a Cloud
Storage output root before submitting a run. Configure
`ASSESSMENT_PIPELINE_RUN_SERVICE_ACCOUNT` and `ASSESSMENT_PIPELINE_OUTPUT_ROOT`
on the server. The configured execution account must be separate from the
deployment executor. The tool reviews the inline compiled specification and
submits one pipeline job after approval. Schedule creation and pipeline completion
monitoring are separate from submission.

## Update model prompts

Edit `src/cloud_architect/assessment/prompt_registry.json` or set
`CLOUDARCHITECT_PROMPT_REGISTRY` to an operator-managed copy. Each entry has
editable `instructions` and a `version`. Bump the version when you change the
instructions, keep the registry in version control, and restart the app.
Assessment JSON includes the active version and content digest for every prompt.

The registry covers orchestration planning and recommendations, the workspace
expert and citation retry, rollout diagnostics, conversation, and revisions.
Response schemas, citation validation, deployment approval, and tool scopes
remain in code. Deployment submission and monitoring checks do not call a model.
