# Terminal PipelineJob log entries are exported independently of the DAG: a
# failure before train/evaluate still produces an event and can get an email.
# Keep the existing Monitoring terminal-state policy until all three states
# have been verified end-to-end; duplicate emails are expected in the interim.
resource "google_pubsub_topic" "pipeline_reports" {
  name       = "pipeline-terminal-reports"
  depends_on = [google_project_service.main["pubsub.googleapis.com"]]
}

resource "google_logging_project_sink" "pipeline_reports" {
  name                   = "pipeline-terminal-reports"
  destination            = "pubsub.googleapis.com/${google_pubsub_topic.pipeline_reports.id}"
  unique_writer_identity = true
  filter                 = <<-EOT
    logName="projects/${var.project_id}/logs/aiplatform.googleapis.com%2Fpipeline_job_events"
    resource.type="aiplatform.googleapis.com/PipelineJob"
    resource.labels.resource_container="projects/${data.google_project.function_project.number}"
    resource.labels.location="${var.region}"
    jsonPayload.pipelineName="will-it-rain-train"
    (jsonPayload.state="PIPELINE_STATE_SUCCEEDED"
     OR jsonPayload.state="PIPELINE_STATE_FAILED"
     OR jsonPayload.state="PIPELINE_STATE_CANCELLED")
  EOT

  depends_on = [google_project_service.main["logging.googleapis.com"]]
}

# A project sink gets its own writer identity; the sink cannot publish until
# this grant exists. It is scoped to this topic, not the whole project.
resource "google_pubsub_topic_iam_member" "pipeline_reports_sink_publisher" {
  topic  = google_pubsub_topic.pipeline_reports.name
  role   = "roles/pubsub.publisher"
  member = google_logging_project_sink.pipeline_reports.writer_identity
}

# The reporter can GET Vertex PipelineJobs and read only objects in the run
# artefacts bucket. It cannot change model aliases or write run artefacts.
resource "google_service_account" "pipeline_reporter" {
  account_id   = "pipeline-reporter"
  display_name = "Pipeline terminal-state reporter"
  description  = "Reads completed PipelineJobs and their JSON summaries; emails the result."
}

resource "google_project_iam_member" "pipeline_reporter_vertex_viewer" {
  project = var.project_id
  role    = "roles/aiplatform.viewer"
  member  = "serviceAccount:${google_service_account.pipeline_reporter.email}"
}

resource "google_storage_bucket_iam_member" "pipeline_reporter_artifacts_viewer" {
  bucket = google_storage_bucket.model_artefacts.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.pipeline_reporter.email}"
}

resource "google_secret_manager_secret_iam_member" "pipeline_reporter_resend_key" {
  secret_id = google_secret_manager_secret.pipeline_report_resend_api_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.pipeline_reporter.email}"
}

resource "google_project_iam_member" "pipeline_reporter_eventarc_receiver" {
  project = var.project_id
  role    = "roles/eventarc.eventReceiver"
  member  = "serviceAccount:${google_service_account.pipeline_reporter.email}"
}

resource "google_cloud_run_v2_service_iam_member" "pipeline_reporter_invoker" {
  name     = google_cloudfunctions2_function.pipeline_reporter.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.pipeline_reporter.email}"
}

# CI stages this zip before apply. Tracking its generation (not only its
# fixed object name) causes Terraform to deploy new function code on changes.
data "google_storage_bucket_object" "pipeline_reporter_source" {
  bucket = google_storage_bucket.model_artefacts.name
  name   = "functions/pipeline_reporter.zip"
}

resource "google_cloudfunctions2_function" "pipeline_reporter" {
  name        = "pipeline-reporter"
  location    = var.region
  description = "Emails a report for every terminal will-it-rain PipelineJob."

  build_config {
    # The archive has pyproject.toml at its root. Like the refresher, the
    # python314 buildpack resolves its dependencies without a workspace lock.
    runtime           = "python314"
    entry_point       = "report_pipeline"
    docker_repository = google_artifact_registry_repository.function_images.id
    service_account   = "projects/${var.project_id}/serviceAccounts/${data.google_project.function_project.number}-compute@developer.gserviceaccount.com"
    source {
      storage_source {
        bucket     = data.google_storage_bucket_object.pipeline_reporter_source.bucket
        object     = data.google_storage_bucket_object.pipeline_reporter_source.name
        generation = data.google_storage_bucket_object.pipeline_reporter_source.generation
      }
    }
  }

  service_config {
    max_instance_count    = 2
    available_memory      = "512M"
    timeout_seconds       = 120
    service_account_email = google_service_account.pipeline_reporter.email
    environment_variables = {
      PROJECT            = var.project_id
      PROJECT_NUMBER     = data.google_project.function_project.number
      REGION             = var.region
      REPORT_SENDER      = var.report_sender
      NOTIFICATION_EMAIL = var.notification_email
    }
    # Pin a numeric version so a rotation is an explicit rollout. Never put
    # key material in Terraform; an operator creates versions out of band.
    secret_environment_variables {
      key        = "RESEND_API_KEY"
      project_id = var.project_id
      secret     = google_secret_manager_secret.pipeline_report_resend_api_key.secret_id
      version    = var.report_resend_secret_version
    }
  }

  event_trigger {
    trigger_region        = var.region
    event_type            = "google.cloud.pubsub.topic.v1.messagePublished"
    pubsub_topic          = google_pubsub_topic.pipeline_reports.id
    service_account_email = google_service_account.pipeline_reporter.email
    retry_policy          = "RETRY_POLICY_RETRY"
  }

  depends_on = [
    google_project_service.main,
    google_artifact_registry_repository_iam_member.refresher_build_image_writer,
    google_project_iam_member.pipeline_reporter_vertex_viewer,
    google_storage_bucket_iam_member.pipeline_reporter_artifacts_viewer,
    google_secret_manager_secret_iam_member.pipeline_reporter_resend_key,
    google_project_iam_member.pipeline_reporter_eventarc_receiver,
  ]
}

# Reporter exceptions (including Resend rejections and invalid events) must
# remain visible even while the generic terminal-state alerts are retained.
# The incident opens on a failed request (including invocation 403s) and
# groups repeated failures; inspect request and sanitized function error logs.
resource "google_monitoring_alert_policy" "pipeline_reporter_errors" {
  display_name = "will-it-rain pipeline report delivery failures"
  combiner     = "OR"

  conditions {
    display_name = "Pipeline reporter request failed"
    condition_matched_log {
      filter = <<-EOT
        resource.type="cloud_run_revision"
        resource.labels.service_name="pipeline-reporter"
        httpRequest.status>=400
      EOT
    }
  }

  notification_channels = [google_monitoring_notification_channel.pipeline_email.id]
  alert_strategy {
    auto_close = "3600s"
    notification_rate_limit {
      period = "300s"
    }
  }
  depends_on = [google_project_service.main]
}
