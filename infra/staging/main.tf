locals {
  region       = "us-east-1"
  service_name = "django-lambda"
  stage        = "staging"
  bucket_name  = "django-lambda-bucket-storage"
}

provider "aws" {
  region = local.region

  default_tags {
    tags = {
      service = local.service_name
      STAGE   = local.stage
    }
  }
}

resource "random_string" "suffix" {
  length  = 8
  special = false
  upper   = false
}

# Media storage. The database is the SQLite file on EFS;
# this bucket only holds uploaded files, like production.
resource "aws_s3_bucket" "storage_files" {
  bucket = "${local.bucket_name}-${local.stage}-${random_string.suffix.result}"
}

resource "aws_s3_bucket_public_access_block" "storage_files_access" {
  bucket                  = aws_s3_bucket.storage_files.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "storage_files_access_ownership" {
  bucket = aws_s3_bucket.storage_files.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

# Lambda execution role: the function reaches S3 through this role, scoped
# to this environment's bucket. There is no IAM user and no long-lived
# access key anywhere in the template.
resource "aws_iam_role" "lambda" {
  name = "${local.service_name}-lambda-${local.stage}"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "lambda_basic_execution" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy_attachment" "lambda_vpc_access" {
  role       = aws_iam_role.lambda.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole"
}

data "aws_iam_policy_document" "lambda_s3" {
  statement {
    actions = [
      "s3:PutObject",
      "s3:GetObject",
      "s3:DeleteObject",
      "s3:ListBucket",
    ]
    resources = [
      "arn:aws:s3:::${aws_s3_bucket.storage_files.bucket}",
      "arn:aws:s3:::${aws_s3_bucket.storage_files.bucket}/*",
    ]
  }
}

resource "aws_iam_role_policy" "lambda_s3" {
  name   = "${local.service_name}-s3-${local.stage}"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda_s3.json
}

# Lambda mounts the EFS access point for the SQLite database. The
# execution role needs ClientMount/ClientWrite on the access point;
# without them the function fails to start with
# EFSMountConnectivityException even when the network is correct.
data "aws_iam_policy_document" "lambda_efs" {
  statement {
    actions = [
      "elasticfilesystem:ClientMount",
      "elasticfilesystem:ClientWrite",
    ]
    resources = [aws_efs_file_system.db.arn]

    condition {
      test     = "StringEquals"
      variable = "elasticfilesystem:AccessPointArn"
      values   = [aws_efs_access_point.db.arn]
    }
  }
}

resource "aws_iam_role_policy" "lambda_efs" {
  name   = "${local.service_name}-efs-${local.stage}"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda_efs.json
}

moved {
  from = aws_s3_bucket.sqlite_db
  to   = aws_s3_bucket.storage_files
}

moved {
  from = aws_s3_bucket_public_access_block.sqlite_db_access
  to   = aws_s3_bucket_public_access_block.storage_files_access
}

moved {
  from = aws_s3_bucket_ownership_controls.sqlite_db_access_ownership
  to   = aws_s3_bucket_ownership_controls.storage_files_access_ownership
}
