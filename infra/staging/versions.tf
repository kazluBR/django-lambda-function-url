# Tool and provider versions are pinned exactly so a fresh clone installs
# the same Terraform providers this template was tested with. Bump them
# deliberately (Dependabot proposes the updates), never by accident.
terraform {
  required_version = ">= 1.5.0, < 2.0.0"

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
