terraform {
  required_version = ">= 1.6.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

variable "project_id" {
  description = "GCP Project ID"
  type        = string
}

variable "billing_account_id" {
  description = "GCP Billing Account ID for the $10/month budget alert"
  type        = string
}

variable "region" {
  description = "GCP region"
  type        = string
  default     = "us-central1"
}

variable "service_name" {
  description = "Service and resource prefix"
  type        = string
  default     = "sports-gm-multi-agent"
}

variable "image_uri" {
  description = "Container image URI in Artifact Registry"
  type        = string
  default     = ""
}

resource "google_artifact_registry_repository" "app" {
  location      = var.region
  repository_id = var.service_name
  description   = "Docker repository for Multi-Agent Sports GM & Trade Simulator"
  format        = "DOCKER"
}

resource "google_service_account" "runtime_sa" {
  account_id   = "${var.service_name}-sa"
  display_name = "Sports GM Multi-Agent Cloud Run Runtime SA"
}

resource "google_project_iam_member" "runtime_roles" {
  for_each = toset([
    "roles/aiplatform.user",
    "roles/datastore.user",
    "roles/cloudtrace.agent",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.runtime_sa.email}"
}

resource "google_firestore_database" "cache_db" {
  name        = "(default)"
  location_id = var.region
  type        = "FIRESTORE_NATIVE"
}

resource "google_firestore_field" "cache_ttl" {
  database   = google_firestore_database.cache_db.name
  collection = "nba_gm_cache"
  field      = "expires_at"

  ttl_config {}
}

resource "google_cloud_run_v2_service" "app" {
  name                = var.service_name
  location            = var.region
  deletion_protection = false

  template {
    service_account = google_service_account.runtime_sa.email

    scaling {
      min_instance_count = 0
      max_instance_count = 3
    }

    containers {
      image = var.image_uri != "" ? var.image_uri : "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app.repository_id}/${var.service_name}:latest"

      ports {
        container_port = 8080
      }

      env {
        name  = "MODEL_PROVIDER"
        value = "gcp_vertex"
      }

      env {
        name  = "STORE_PROVIDER"
        value = "firestore"
      }

      env {
        name  = "GCP_PROJECT_ID"
        value = var.project_id
      }

      env {
        name  = "GCP_REGION"
        value = var.region
      }

      env {
        name  = "FIRESTORE_COLLECTION"
        value = "nba_gm_cache"
      }
    }
  }

  depends_on = [
    google_project_iam_member.runtime_roles,
    google_firestore_database.cache_db,
  ]
}

resource "google_billing_budget" "monthly_cap" {
  billing_account = var.billing_account_id
  display_name    = "${var.service_name}-monthly-budget"

  budget_filter {
    projects = ["projects/${var.project_id}"]
  }

  amount {
    specified_amount {
      currency_code = "USD"
      units         = "10"
    }
  }

  threshold_rules {
    threshold_percent = 0.5
  }

  threshold_rules {
    threshold_percent = 0.9
  }

  threshold_rules {
    threshold_percent = 1.0
  }
}

output "cloud_run_url" {
  description = "Cloud Run service URL"
  value       = google_cloud_run_v2_service.app.uri
}

output "artifact_registry_repo" {
  description = "Artifact Registry repository ID"
  value       = google_artifact_registry_repository.app.id
}

output "service_account_email" {
  description = "Least-privilege runtime Service Account email"
  value       = google_service_account.runtime_sa.email
}
