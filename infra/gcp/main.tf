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
  project               = var.project_id
  region                = var.region
  user_project_override = true
  billing_project       = var.project_id
}

data "google_project" "current" {
  project_id = var.project_id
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
  description = "Container image URI in Artifact Registry (leave empty for initial infra bootstrap)"
  type        = string
  default     = ""
}

variable "alert_email" {
  description = "Optional email address for $10/month budget alerts"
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
  count               = var.image_uri != "" ? 1 : 0
  name                = var.service_name
  location            = var.region
  deletion_protection = false

  template {
    service_account                  = google_service_account.runtime_sa.email
    max_instance_request_concurrency = 4

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = var.image_uri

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

resource "google_monitoring_notification_channel" "budget_email" {
  count        = var.alert_email != "" ? 1 : 0
  display_name = "${var.service_name} Budget Email"
  type         = "email"

  labels = {
    email_address = var.alert_email
  }
}

resource "google_billing_budget" "monthly_cap" {
  billing_account = var.billing_account_id
  display_name    = "${var.service_name}-monthly-budget"

  budget_filter {
    projects = ["projects/${data.google_project.current.number}"]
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

  dynamic "all_updates_rule" {
    for_each = var.alert_email != "" ? [1] : []
    content {
      monitoring_notification_channels = [google_monitoring_notification_channel.budget_email[0].id]
      disable_default_iam_recipients   = false
    }
  }
}

output "cloud_run_url" {
  description = "Cloud Run service URL (populated after image_uri is provided)"
  value       = var.image_uri != "" ? google_cloud_run_v2_service.app[0].uri : ""
}

output "artifact_registry_repo" {
  description = "Artifact Registry repository ID"
  value       = google_artifact_registry_repository.app.id
}

output "service_account_email" {
  description = "Least-privilege runtime Service Account email"
  value       = google_service_account.runtime_sa.email
}
