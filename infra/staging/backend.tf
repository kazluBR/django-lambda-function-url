# Partial S3 backend for remote Terraform state, completed at init time.
#
# The deploy workflow supplies bucket, key, region, encrypt and
# use_lockfile through -backend-config (see
# .github/workflows/deploy.yml), so no real bucket name lives in the
# repository. The state bucket is created once, manually, outside the
# workflow: it must exist before the backend that stores state in it.
# See "One-time setup per environment" in README.md for the AWS
# CLI bootstrap commands (versioning, default encryption, full
# public access block).
#
# Remote state is mandatory in the pipeline: without it every run
# starts from empty state and tries to recreate everything. The lock
# is the native S3 lock file (a .tflock object next to the state,
# written conditionally), which requires Terraform >= 1.11.
#
# For the manual path with local state instead, initialize with
# `terraform init -backend=false` and keep the local state file safe;
# losing it orphans the resources Terraform created.
terraform {
  backend "s3" {}
}
