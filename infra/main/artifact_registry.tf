resource "google_artifact_registry_repository" "images" {
  repository_id = "will-it-rain-images"
  location      = var.region
  format        = "DOCKER"
  description   = "Container images for will-it-rain pipeline components and backend."

  # Keep rules win over DELETE.
  cleanup_policy_dry_run = false

  cleanup_policies {
    id     = "delete-old"
    action = "DELETE"
    condition {
      tag_state  = "ANY"
      older_than = "2592000s" # 30 days
    }
  }

  # :latest is the live backend/pipeline build; other explicit tags may be
  # intentionally pinned. Never delete a tagged image due to age alone.
  cleanup_policies {
    id     = "keep-tagged"
    action = "KEEP"
    condition {
      tag_state = "TAGGED"
    }
  }

  # Buildx also pushes untagged platform/attestation manifests. A count per
  # package (not per build) retains recent versions even when an older :latest
  # loses its tag; age alone could make it immediately eligible for deletion.
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 10
    }
  }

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

  cleanup_policy_dry_run = false

  cleanup_policies {
    id     = "delete-old"
    action = "DELETE"
    condition {
      tag_state  = "ANY"
      older_than = "2592000s" # 30 days
    }
  }

  # Function build tags need not behave like :latest. Protect the most recent
  # versions of each package, irrespective of whether they carry a tag; avoid
  # an unbounded keep-all-tags policy if each build gets a distinct tag.
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 10
    }
  }

  depends_on = [google_project_service.main]
}
