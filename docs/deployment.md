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

## Storage retention

`infra/main/buckets.tf` deletes live `pipeline-runs/` objects after 90 days
and archived generations under `pipeline-runs/`, `pipelines/` and `functions/`
after 30 days noncurrent. Bucket versioning means that deleting a live run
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
