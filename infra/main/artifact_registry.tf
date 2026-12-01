resource "google_artifact_registry_repository" "images" {
  repository_id = "will-it-rain-images"
  location      = var.region
  format        = "DOCKER"
  description   = "Container images for will-it-rain pipeline components and backend."

  depends_on = [google_project_service.main]
}

# Cloud Run functions default to an auto-created gcf-artifacts repository.
# Use a dedicated Terraform-managed repository so we can own its cleanup
# policy independently of the backend and pipeline images.
resource "google_artifact_registry_repository" "function_images" {
  repository_id = "will-it-rain-functions"
  location      = var.region
  format        = "DOCKER"
  description   = "Build images for the model-refresher Cloud Function."

  depends_on = [google_project_service.main]
}
