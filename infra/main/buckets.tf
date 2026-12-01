resource "google_storage_bucket" "model_artefacts" {
  name     = "${var.project_id}-model-artefacts"
  location = var.region

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }

  # KFP intermediate outputs are rooted by run. The fetch tasks are uncached,
  # so downstream tasks do not reuse a previous run's artefacts. Registered
  # model bundles live under models/, outside this rule, and must remain while
  # any Model Registry version might serve as @production.
  lifecycle_rule {
    condition {
      age            = 90
      matches_prefix = ["pipeline-runs/"]
      with_state     = "LIVE"
    }
    action {
      type = "Delete"
    }
  }

  # Versioning archives deleted run outputs and overwrites of the fixed-name
  # pipeline spec / function source. Expire those noncurrent generations too,
  # without touching any generation under models/.
  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
      matches_prefix             = ["pipeline-runs/", "pipelines/", "functions/"]
      with_state                 = "ARCHIVED"
    }
    action {
      type = "Delete"
    }
  }
}
