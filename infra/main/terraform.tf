terraform {
  required_version = ">= 1.6.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
    # Firebase resources (project enrolment, Hosting site) are only available
    # in the beta provider.
    google-beta = {
      source  = "hashicorp/google-beta"
      version = "~> 8.12"
    }
  }

  # Remote state in the bucket created by infra/bootstrap.
  # Backend blocks cannot reference variables, so the bucket name is hardcoded.
  backend "gcs" {
    bucket = "will-it-rain-496308-tfstate"
    prefix = "main"
  }
}
