# Tool and provider versions are pinned exactly so a fresh clone installs
# the same Terraform providers this template was tested with. Bump them
# deliberately (Dependabot proposes the updates), never by accident.
# Terraform >= 1.11 is required for the native S3 state lock
# (use_lockfile, generally available in 1.11); see backend.tf.
terraform {
  required_version = ">= 1.11.0, < 2.0.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "6.75.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "3.9.1"
    }
  }
}
