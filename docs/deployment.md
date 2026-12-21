# Deployment

Procedures for shipping each component. The gotchas that bite are summarised
in `AGENTS.md`; this file is the step-by-step.

Every command below reads the target project and region from `config.env`.
Terraform goes through `make tf-plan` / `make tf-apply` rather than
`terraform -chdir=…`: the modules have no defaults for `project_id`, `region`
or `hosting_site_id`, and the recipes are what export them.

## Pipeline trigger

Cloud Scheduler fires `will-it-rain-weekly-training` every Sunday 02:00 UTC,
POSTing to Vertex's `pipelineJobs.create` REST endpoint. The pipeline spec is
inlined into the request body by `infra/main/scheduler.tf`, which reads the
compiled YAML from `gs://…-model-artefacts/pipelines/will-it-rain.yaml` at
plan time.

Dev flow for off-cycle runs:

```
make trigger-pipeline-from-local       # build image + spec from working tree, submit via local SDK
make trigger-pipeline-via-scheduler    # fire the scheduled path against the spec staged in GCS
```

`trigger-pipeline-from-local` is for iterating on pipeline code;
`trigger-pipeline-via-scheduler` runs the spec currently staged in GCS, which
only moves forward when CI (or `make upload-pipeline` + `terraform apply`)
publishes it.

**Never switch the scheduler to `templateUri`** — Vertex's `templateUri` code
path mis-parses KFP 2.x YAML. Keep the inline `pipelineSpec` body.

## Full-window model rollout

The pipeline trains a v2 full-window challenger while retaining a v1
`@production` champion until the ordinary promotion decision passes. Both
models are evaluated on identical complete COSMOS-labelled test anchors from
one raw historical-forecast artifact, but each rebuilds its own versioned
features. A genuine missing alias is the only first-run promotion case; a
broken champion artifact or unknown schema aborts the run. The persistence
baseline still gates registration, and promotion still requires challenger F1
strictly greater than champion F1 + 0.01. **Do not clear `@production` to
switch schemas.** A losing challenger leaves the v1 alias unchanged.

At anchor T=10:00 UTC and outcome [10:00,14:00), v2 keeps the anchor,
`__lag1h`–`__lag3h` and calendar features. Instantaneous forecasts have
`__lead1h`–`__lead3h` (stamps 11:00–13:00); Open-Meteo rainfall totals are
**end-stamped**, so `__lead1h`–`__lead4h` cover (10:00,14:00] in four hourly
intervals. In particular, the total stamped 14:00 covers 13:00–14:00, and
the unsuffixed total stamped 10:00 is *past* context. Missing forecast hours
or values remain NaN; they are not borrowed from an adjacent hour. The
`ecmwf_ifs__showers` column remains excluded as sparse. Column order is
base variables in fetch order, each lag (1–3) in base order, leads (1–3) in
base order, lead 4 totals only, then `hour_of_day` and `month`. The ordered
`feature_cols` and `schema_version` in both the joblib bundle and
`serving.json` must match. Absent version on an older artifact means v1; the
backend continues to load it for rollbacks and v1 champion comparisons.

The run resolves a single exclusive UTC-midnight cutoff for all components.
The forecast fetch includes the cutoff-stamped end-hour total, but no anchor
later than cutoff−4h qualifies. Each COSMOS label requires all eight exact
half-hour readings for the next four hours; delayed or null readings exclude
only affected anchors. Train/validation/test use chronological fixed
60/20/20 boundaries, purging windows that cross a later fold. This is not
identical to the [historical experiment](full-window-forecast-experiment.md):
its reported F1 gains use stitched historical forecasts and do **not** prove
a gain from one live forecast or measure this exact production data path.
Review live lead coverage/missingness for both models before promotion;
consider a monitored/canary observation period if that skew is substantial.

For a release, with separate deployment approval:

1. Record the current `@production` version, backend image digest/revision
   and `/api/health` model version, and retain a known-good backend image and
   registered v1 bundle. Build and deploy the compatible backend first with
   `make backend-image` and `make backend-deploy`; verify that it still serves
   the v1 alias and `/api/predict` returns a valid four-hour answer.
2. Publish the pipeline image and YAML with `make deploy-pipeline`. It stages
   the spec in GCS; the scheduler's **inline** `pipelineSpec` is captured by
   Terraform at plan/apply time, so review `make tf-plan` and apply only with
   separate authorization before trusting the weekly schedule. Alternatively
   run an explicitly authorized one-off with
   `make trigger-pipeline-from-local`, or wait until the scheduled spec and
   image have both been updated and verified. No image push alone rolls the
   Cloud Run backend.
3. Inspect the run's F1 metrics and evaluation HTML artifact (metric comparison,
   confusion matrices and ROC curves), shared test anchor count, schema metadata,
   baseline/epsilon gate, alias decision and refresher event. Confirm the
   latest **ready** Cloud Run revision and `/api/health` model version agree
   with the alias; check `/api/predict` and missing-lead/absent-column logs.
   Historical F1 is not a live accuracy estimate: monitor observed outcomes,
   errors and lead coverage after release.

If registration or promotion fails, leave the old alias in place and diagnose
before retrying. If a v2 alias succeeds but the new backend revision fails,
restore the known-good backend revision/image **and** move `@production` back
to the retained v1 version using a reviewed, authorized alias update. Rolling
back Go code alone cannot serve a v2 alias. Verify ready revision, health,
prediction and version after rollback. Keep the v1 artifacts (the `models/`
GCS prefix has no lifecycle deletion) so this remains possible. Later v2→v2
weekly runs follow the same comparison policy.

## Backend

Cloud Run never auto-rolls on a new image push: each revision is pinned to a
digest at deploy time. The image must exist before TF can create the service,
and after that every code change needs an explicit redeploy.

First-time bootstrap (order matters):

```
make backend-image                     # builds + pushes :latest to AR
make tf-apply                          # creates the Cloud Run service
```

Subsequent code changes:

```
make backend-image                     # rebuild + push :latest
make backend-deploy                    # gcloud run services update → new revision
```

`terraform apply` owns service shape (env vars, scaling, SA, IAM); the
`:latest` tag stays put in TF state, so `apply` and `backend-deploy` don't
fight. `gcloud run services update` does flap `client`/`client_version` on the
resource — cosmetic drift only; ignore it on `terraform plan`.

Model promotion rolls the service automatically — see `model_refresher/main.py`,
whose module docstring explains why a forced revision beats a hot reload.

### Verify the model refresher

Check that the function is active and builds into `will-it-rain-functions`:

```sh
set -a; . ./config.env; set +a
gcloud functions describe model-refresher --v2 \
  --project="$PROJECT_ID" --region="$REGION" \
  --format='yaml(state,buildConfig.dockerRepository)'
```

To smoke-test Eventarc delivery and the rollout **without changing the Vertex
`@production` alias**, record the current backend revision and `/api/health`
model version, then publish a synthetic event. This creates a real backend
revision, so run it during a quiet period; don't trigger the training pipeline.

```sh
gcloud run services describe backend --project="$PROJECT_ID" --region="$REGION" \
  --format='value(status.latestReadyRevisionName)'
BACKEND_URL=$(gcloud run services describe backend \
  --project="$PROJECT_ID" --region="$REGION" --format='value(status.url)')
curl -fsS "$BACKEND_URL/api/health"
gcloud pubsub topics publish model-promoted --project="$PROJECT_ID" \
  --message='{"version_id":"model-refresher-smoke-test"}'
```

Check for a successful Eventarc request to the function, then confirm that
`MODEL_REFRESH_AT` advanced, the **ready** revision changed, and health still
reports the same model version (health may be 200 even with no model, so check
the response body):

```sh
gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="model-refresher" AND httpRequest.status=200' \
  --project="$PROJECT_ID" --limit=5 \
  --format='table(timestamp,httpRequest.status,httpRequest.requestUrl)'
gcloud run services describe backend --project="$PROJECT_ID" --region="$REGION" \
  --format='yaml(status.latestReadyRevisionName,spec.template.spec.containers[0].env)'
curl -fsS "$BACKEND_URL/api/health"
```

The function's `logger.info` messages aren't emitted at its current logging
level; the request log, refresh timestamp, and ready revision are the success
signals.

This tests the function, event delivery, and backend rollout, but not the
pipeline publisher or a genuine alias change.

## Pipeline terminal-state email reports

`infra/main/report_email_secret.tf` provisions the Secret Manager container
`pipeline-report-resend-api-key` but never a version. Terraform state contains
only secret metadata and the numeric version reference, **not** the API key.
The Terraform SA needs `roles/secretmanager.admin` for the container and its
IAM, and `roles/logging.configWriter` to create the terminal-state log sink.
Both project roles are granted by `infra/bootstrap/main.tf`; restrict
impersonation of this privileged SA. Apply bootstrap **manually as an
authorized human before main apply** (and obtain separate authorization for
both applies):

```sh
make tf-plan TF_MODULE=infra/bootstrap   # GCP-backed; review before apply
make tf-apply TF_MODULE=infra/bootstrap  # manual, separately authorized
make tf-plan                             # review container creation
make tf-apply                            # separately authorized
```

**Before merging the reporter function deployment**, confirm the container
exists and the first version is enabled. A designated operator with permission
to add versions supplies the first Resend API key. Use Secret Manager's console
(Add new version) or, in an interactive Bash shell with tracing disabled,
enter it without terminal echo and stream it to `gcloud` via stdin (not an
argument, file, tfvars, CI secret or Terraform resource):

```bash
set +x
set -a; . ./config.env; set +a
read -rs -p 'Resend API key: ' RESEND_API_KEY; printf '\n'
printf '%s' "$RESEND_API_KEY" | gcloud secrets versions add \
  pipeline-report-resend-api-key --project="$PROJECT_ID" --data-file=-
unset RESEND_API_KEY
gcloud secrets versions list pipeline-report-resend-api-key \
  --project="$PROJECT_ID" --format='table(name,state,createTime)'
```

Verify version `1` is **ENABLED** without reading its payload; the default
`report_resend_secret_version` is pinned to `"1"`, not `latest`. If the first
usable version has a different number, set the variable to that enabled version
before apply. Limit human access to the few operators who add/rotate versions;
the runtime SA receives `secretAccessor` only on this secret. Confirm that the
Resend sending domain and `report_sender` address are verified and that
`notification_email` can receive mail from it (including when it is a Google
Group). Set `report_sender` in local gitignored `infra/main/terraform.tfvars`,
and GitHub Actions secret `REPORT_SENDER` for CI (an address, **not** the API
key), alongside the other Terraform configuration secrets. CI receives no
Resend API key value; an absent sender fails validation.

With an approved deployment, stage the source *before* the main apply:

```sh
make pipeline-reporter-source           # local zip only
make upload-pipeline-reporter-source    # GCS write; requires approval
make tf-plan                            # GCP-backed; review IAM, sink and function
make tf-apply                           # separately authorized
```

CI performs upload before apply on reporter source, Makefile or config changes,
and Terraform tracks the object generation. The sink exports only terminal
`will-it-rain-train` PipelineJob events to `pipeline-terminal-reports`; its
unique writer identity can publish only to that topic. Eventarc invokes the
gen-2 `pipeline-reporter` function. The runtime SA can read Vertex jobs, read
the run-artifacts bucket, receive/invoke events, and access only the reporter
secret. The function checks the project, region and job name, and reads JSON
summaries only from the same run on success; failed and cancelled jobs need no
artifacts. Vertex can return the numeric project number in job and model
resource names even when the request uses the project ID. The reporter accepts
both forms for the configured project and uses the project ID in the job name
that determines the Resend idempotency key. It renders text and HTML with a run
link, not the Vertex HTML artifact. The
Monitoring terminal-state policy remains enabled: **expect two messages per
terminal run** until each replacement path has been verified. No delivery
ledger is created.

### Verify delivery and respond to failures

On an approved live success, inspect a recent terminal log entry and confirm
that the sink filter matches its `logName`, `pipelineName`, state and resource
labels. Vertex PipelineJob logs identify the project with numeric
`resource.labels.resource_container` (`projects/<project number>`), not
`resource.labels.project_id`; the sink and reporter both check this value.
Confirm the sink's `writerIdentity` has topic publisher access, the
Pub/Sub subscription created by Eventarc receives the entry, and a successful
Cloud Run request appears for `pipeline-reporter`. Use the real run ID to
compare the email's UTC timestamps, metrics and baseline/promotion decision to
that run's Vertex task JSON. Exercise baseline-gated, registered-but-not-
promoted and promoted successes as they naturally occur or through approved
controlled runs; never infer promotion from a task's presence. A publication
from the refresher's `model-promoted` topic does **not** test this sink.

Arrange separately approved controlled failed and cancelled PipelineJobs; do
not cancel the weekly production run just to test email. Verify each terminal
log entry is routed through the sink and produces a status mail with available
error context, timing and run link even without summaries. The read-only
preflight established success and failure log shapes, **not** cancellation or
sink delivery. If cancellation cannot be exercised, leave its old alert in
place. Only after all three states are verified, retire the generic terminal-
state incident policy in a follow-up; preserve the reporter failure alert.

For diagnosis (after loading `config.env`), inspect sink, Eventarc and function
request logs, and Resend's delivery records for the job ID in the subject:

```sh
set -a; . ./config.env; set +a
gcloud logging sinks describe pipeline-terminal-reports --project="$PROJECT_ID"
gcloud pubsub topics get-iam-policy pipeline-terminal-reports --project="$PROJECT_ID"
gcloud functions describe pipeline-reporter --v2 --project="$PROJECT_ID" --region="$REGION"
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="pipeline-reporter"' \
  --project="$PROJECT_ID" --limit=30 --format='table(timestamp,severity,httpRequest.status,textPayload)'
```

The separate `pipeline_reporter_errors` Monitoring policy alerts on failed
function requests (HTTP 4xx/5xx, including invoker 403s); the generic terminal-state alert also remains
active during verification. Do not print API keys, full incoming payloads or
email contents in logs. Eventarc retries failed invocations, and the function
retries concurrent Resend idempotency conflicts with bounded backoff; inspect
repeated failed requests, invalid events, missing artifacts, 403s and Resend delivery
failures rather than treating an accepted request as mailbox delivery. A
changed recipient/template for an in-flight retry can yield a non-retryable
Resend `409 invalid_idempotent_request`; fix the cause, do not mint a new
idempotency key automatically. Same-job sends use a stable key and identical
payload for the immutable run. Resend dedupes identical requests for only
**24 hours after first acceptance**: a later replay or post-send crash can
cause a duplicate. No durable sent marker or strict retry-age cutoff exists;
check the job ID in Resend delivery records before manual replay. If log sink
delivery is unsuitable, retain the old failure/cancellation policy while
revisiting the trigger.

For key rotation, add a version via the secure path above, verify it is enabled,
then set `report_resend_secret_version` to its **numeric** version (in local
`terraform.tfvars` or GitHub Actions variable `REPORT_RESEND_SECRET_VERSION`)
and apply to roll the function.
Warm instances do not automatically refresh injected environment variables.
Send an approved smoke test and confirm delivery before disabling the old
version. Changing the key or template during a pending retry may change the
Resend request outcome; inspect delivery records. Deleting the secret requires
an intentional Terraform change because `prevent_destroy` guards it.

## Storage retention

The train task writes a versioned `training_report` JSON artifact with split
counts, best iteration, calibrated threshold and optional validation log loss.
The evaluate task writes a versioned `evaluation_summary` JSON artifact
alongside the HTML UI report and joblib evaluation. Its `test_window` holds
UTC start/end anchors and the common test row count; `registration_eligible`
uses the same persistence-F1 gate as the DAG. The `challenger`, nullable
`champion`, and `baselines.persistence` / `baselines.precipitation_threshold`
fields hold scalar metrics, per-model row counts and 2×2 confusion matrices
(actual dry/rain rows, predicted dry/rain columns). Undefined probability
metrics are JSON `null`, and persistence can score fewer rows than the full
test window. When registration runs, the promote task writes a versioned
`promotion_summary` JSON artifact with the registered model reference, the
actual alias-move boolean, challenger/champion F1, promotion epsilon and alias.
A baseline-gated run has no promotion summary. `promoted` means the alias moved,
not that the backend is ready. These artifacts contain no row-level forecast
or location data; they do not change the serving bundle or the HTML report.

`infra/main/buckets.tf` deletes live `pipeline-runs/` objects (including all
three JSON summaries and the HTML evaluation report) after 90 days and archived
generations under `pipeline-runs/`, `pipelines/` and `functions/` after 30 days
noncurrent. Bucket versioning means that deleting a live run
output initially archives it; the noncurrent rule reclaims that copy later.
No lifecycle rule matches `models/`: registered bundles remain available for
an older `@production` version, regardless of when it was trained. These GCS
rules take effect on apply, including for objects already past the age limit.

`infra/main/artifact_registry.tf` defines per-repository cleanup policies:
images older than 30 days can be deleted unless protected by a KEEP rule. The
backend/pipeline repository keeps tagged versions and at least 10 recent
versions per package; the function repository keeps at least 10 recent
versions per package, without keeping every tag forever. These are **versions,
not deployments**: a build can create multiple manifests. The default
`gcf-artifacts` repository is not covered; inspect it separately before
removing its older function builds.

Both repositories have `cleanup_policy_dry_run = false`: deletion is active
on apply, including for existing images eligible under the rules. Artifact
Registry runs cleanup asynchronously, typically within a day. The GCS rules
also take effect on apply.

## Frontend

Same split as the backend: TF owns the shape (Firebase project enrolment,
Hosting site, `/api/**` rewrite to the Cloud Run backend in
`frontend/firebase.json`); the Firebase CLI ships content.

First-time bootstrap:

```
make tf-apply                          # enrols project with Firebase, creates site
firebase login                         # one-off, on the dev machine
make frontend-deploy                   # builds dist/ and runs `firebase deploy --only hosting`
```

Subsequent code changes: `make frontend-deploy` does both steps.

The Hosting site id comes from `HOSTING_SITE_ID` in `config.env`, and is
deliberately independent of the project id so the public URL doesn't move when
the project does. `frontend/firebase.json` has to repeat it — the Firebase CLI
takes the site from that file only — and `frontend-deploy` refuses to run if
the two disagree, because the CLI's own behaviour on a mismatch is to publish
to the project's default site without complaining.

The Hosting rewrite in `firebase.json` targets the Cloud Run service by **name**
(`backend` in `europe-west2`), not URL — so same-origin `/api/*` requests need
no CORS configuration. The backend is currently public (`allUsers` invoker); the
TODO in `cloud_run.tf` covers locking it down behind Firebase Hosting.
