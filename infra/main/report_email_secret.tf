# The reporter's Resend credential is supplied by an operator after this
# container is created. Terraform must never manage a secret version: its
# payload would be retained in state and could appear in plan/apply logs.
resource "google_secret_manager_secret" "pipeline_report_resend_api_key" {
  secret_id = "pipeline-report-resend-api-key"

  replication {
    auto {}
  }

  # Prevent accidental destruction of the key versions added out of band.
  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.main["secretmanager.googleapis.com"]]
}
