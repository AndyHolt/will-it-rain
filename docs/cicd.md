# CI/CD

Workflows under `.github/workflows/`:

| Workflow             | Triggers                    | What it does |
|----------------------|-----------------------------|--------------|
| `prek.yml`           | PR + push to main           | prek hook set (ruff, ty, biome, gitleaks, …) |
| `pytest.yml`         | PR + push to main           | `uv run pytest` across the workspace |
| `go.yml`             | PR + push to main touching `backend/**`, `Makefile`, or `go.yml` | `make go-test` |
| `terraform-plan.yml` | PR touching `infra/main/**` or `config.env` | `terraform plan`, no apply |
| `deploy.yml`         | push to main or manual run on main | path-filtered deploy on push; full deploy on manual run |

## `prek.yml`

The required `prek` job runs all CI hooks on every PR and push to `main`.
Toolchain setup runs concurrently on one runner. `j178/prek-action` installs prek
and restores its hook environment cache. As soon as prek and Go are ready, CI
prepares the Gitleaks hook, reusing the cached binary or building it alongside
dependency setup. The hooks start only after all setup finishes.

The frontend pnpm version is pinned in `frontend/package.json` for both CI and
deployment. In this job, pnpm bootstraps with the runner's npm while the selected
Node.js version is being set up. Frontend dependency installation waits for both,
uses the cached pnpm store when available, and installs from `frontend/pnpm-lock.yaml`.

## Go toolchain

[`prek.yml`](../.github/workflows/prek.yml) and [`go.yml`](../.github/workflows/go.yml)
use a Go version range such as `~1.26.0` to reuse the runner's preinstalled Go
when it is in the same minor series and meets the minimum patch version. When
changing the `go` directive in [`backend/go.mod`](../backend/go.mod), update
`go-version` in both workflows in the same PR. The workflows cache Go modules
and build outputs by `backend/go.sum`.

## `deploy.yml`

To deploy all components from the latest `main`, for example after cancelling
several deploy runs, use **Actions → deploy → Run workflow** and select `main`,
or run:

```sh
gh workflow run deploy.yml --ref main
```

The manual run bypasses path filtering. It applies `infra/main`, not
`infra/bootstrap`, and does not trigger a training run. Pushes to `main` still
use path filtering. Both modes use the same deploy jobs and concurrency group.

1. `changes` — selects all components for a manual run, or uses
   dorny/paths-filter on a push to set the `pipeline` / `backend` / `frontend` /
   `infra` / `model_refresher` / `pipeline_reporter` outputs.
2. `build-pipeline-image`, `build-backend-image` —
   `docker buildx … --push :latest`.
3. `compile-and-upload-pipeline` — `make compile-pipeline` + `make upload-pipeline`.
   The two function source jobs zip and upload `model_refresher/` and
   `pipeline_reporter/` to fixed GCS paths when their inputs change.
4. `terraform-apply` — runs when pipeline, infra, model_refresher **or**
   pipeline_reporter changed. Waits on the uploads because `scheduler.tf`
   reads the GCS YAML and both functions read their zip generations at plan
   time; a reporter source-only change rolls the function.
   Backend and frontend code changes don't alter TF state, so they don't
   trigger apply.
5. `backend-deploy` — `gcloud run services update` against the
   `backend:latest` tag `build-backend-image` just pushed. It gates on
   `backend`.
6. `frontend-deploy` — `make frontend-site-check` + `make frontend-build` +
   `npx firebase-tools deploy --only hosting --project …`.

The deploy jobs call `gcloud` directly rather than `make backend-deploy`: that
recipe depends on the image sentinel under `build/`, which doesn't exist on a
fresh runner, so make would rebuild the image the build job just pushed.

`backend`'s filter is narrower than `pipeline`'s — no
`will_it_rain_shared/**`, no `pyproject.toml`, no `uv.lock`. `backend/` is a
self-contained Go module and none of those are inputs to its image. Tests for
it run in `go.yml`, not here; `deploy.yml` only builds and rolls it.

`config.env` is in **every** path filter. It names the project everything
deploys to, so a change to it invalidates every artefact — images would land in
a different registry, buckets and the Cloud Run services move. Without it, a
change of project would merge as a no-op.

## Auth

WIF impersonating the `terraform@…` SA. That SA's project roles live in
`infra/bootstrap/main.tf`, not `infra/main/`, to avoid the chicken-and-egg of
granting them through the config they're needed to apply.

Bootstrap also grants the SA `roles/billing.viewer` on the project's billing
account — `google_billing_budget` needs it to refresh, and it's a
billing-account-level permission rather than a project one. So whoever applies
bootstrap needs billing-account admin rights. Bootstrap is applied manually, as
the human user, infrequently.

## Config

Which project, region and Hosting site CI targets comes from `config.env` at
the repo root, not from workflow `env:` blocks. Jobs that need it run
`./.github/actions/load-config` after checkout; that composite action appends
the assignments to `$GITHUB_ENV` and additionally emits `TF_VAR_project_id`,
`TF_VAR_region` and `TF_VAR_hosting_site_id`, because Terraform spells those
names differently. The Makefile does the same mapping for local runs.

Two details worth knowing before editing that action:

- It filters `config.env` to assignment lines rather than `cat`-ing it.
  `$GITHUB_ENV` rejects any line without an `=`, so the comments would break
  the whole file.
- Jobs that only shell out to `make` don't need the action — `make` `include`s
  `config.env` itself. Only jobs using `${{ env.PROJECT_ID }}`-style
  expressions, or running `terraform`, load it.

Neither module defaults `project_id` or `region`, so a job that forgets the
action fails with "No value for required variable" rather than applying
somewhere unintended.

`WIF_PROVIDER` and `WIF_SERVICE_ACCOUNT` stay literal in `deploy.yml`: the
provider path embeds the project *number*, which `config.env` doesn't carry.

## Required GitHub secrets

Set on the repo: `WEATHER_LATITUDE`, `WEATHER_LONGITUDE`, `COSMOS_UK_SITE_CODE`,
`NOTIFICATION_EMAIL`, and `REPORT_SENDER` (a verified Resend sender address).
Passed to TF as `TF_VAR_*` env vars; mirrors the gitignored
`infra/main/terraform.tfvars` used locally. The sender address is not itself
sensitive, but follows the same CI configuration convention. Optionally set the
GitHub Actions **variable** `REPORT_RESEND_SECRET_VERSION` to an enabled numeric
Secret Manager version (default `1`) during key rotation; neither it nor the
sender secret contains API key material.
The first version must already exist before the reporter function is applied.

The project and region are deliberately *not* secrets — they aren't sensitive,
and they need to be reviewable in a diff. They live in `config.env`.
