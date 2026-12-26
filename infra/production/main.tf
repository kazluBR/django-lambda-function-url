locals {
  region       = "us-east-1"
  service_name = "django-lambda"
  stage        = "production"
  bucket_name  = "django-lambda-bucket-storage"
  db_name      = "app"
  db_user      = "django_app"
}

provider "aws" {
  region = local.region

  default_tags {
    tags = {
      Project     = "django-lambda-function-url"
      Environment = local.stage
      ManagedBy   = "terraform"
    }
  }
}

resource "random_string" "suffix" {
  length  = 8
  special = false
  upper   = false
}

resource "aws_s3_bucket" "storage_files" {
  bucket = "${local.bucket_name}-${local.stage}-${random_string.suffix.result}"
}

# Only CloudFront may read the bucket, through Origin Access Control
# (OAC, the current replacement for the legacy Origin Access
# Identity). The bucket itself stays private.
resource "aws_s3_bucket_policy" "storage_files_policy" {
  bucket = aws_s3_bucket.storage_files.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "cloudfront.amazonaws.com" }
        Action    = "s3:GetObject"
        Resource  = "arn:aws:s3:::${aws_s3_bucket.storage_files.id}/*"
        Condition = {
          StringEquals = {
            "AWS:SourceArn" = aws_cloudfront_distribution.storage_files_distribution.arn
          }
        }
      }
    ]
  })
}

resource "aws_cloudfront_distribution" "storage_files_distribution" {
  origin {
    domain_name = aws_s3_bucket.storage_files.bucket_regional_domain_name
    origin_id   = "S3-${aws_s3_bucket.storage_files.id}"

    origin_access_control_id = aws_cloudfront_origin_access_control.storage_files.id
  }

  enabled             = true
  is_ipv6_enabled     = true
  comment             = "CloudFront Distribution for S3 storage"
  default_root_object = ""

  default_cache_behavior {
    target_origin_id = "S3-${aws_s3_bucket.storage_files.id}"

    viewer_protocol_policy = "redirect-to-https"
    allowed_methods        = ["GET", "HEAD"]
    cached_methods         = ["GET", "HEAD"]

    forwarded_values {
      query_string = false
      cookies {
        forward = "none"
      }
    }
  }

  restrictions {
    geo_restriction {
      restriction_type = "none"
    }
  }

  viewer_certificate {
    cloudfront_default_certificate = true
  }
}

resource "aws_cloudfront_origin_access_control" "storage_files" {
  name                              = "${local.service_name}-storage-${local.stage}"
  description                       = "OAC for accessing S3 storage files"
  origin_access_control_origin_type = "s3"
  signing_behavior                  = "always"
  signing_protocol                  = "sigv4"
}


resource "random_string" "db_password" {
  length  = 20
  special = false
}

# Private PostgreSQL: not publicly accessible, in private subnets,
# reachable only from the Lambda security group (see vpc.tf). The
# password is generated here and published to SSM (parameters.tf);
# it is never copied by hand. No parameter_group_name is set, so RDS
# uses the default group for the engine version.
resource "aws_db_instance" "database" {
  identifier             = "django-lambda-database"
  allocated_storage      = 20
  storage_type           = "gp3"
  storage_encrypted      = true
  engine                 = "postgres"
  engine_version         = "17"
  instance_class         = "db.t4g.micro"
  db_name                = local.db_name
  username               = local.db_user
  password               = random_string.db_password.result
  multi_az               = false
  publicly_accessible    = false
  skip_final_snapshot    = true
  db_subnet_group_name   = aws_db_subnet_group.database.name
  vpc_security_group_ids = [aws_security_group.database.id]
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
      "arn:aws:s3:::${aws_s3_bucket.storage_files.id}",
      "arn:aws:s3:::${aws_s3_bucket.storage_files.id}/*",
    ]
  }
}

resource "aws_iam_role_policy" "lambda_s3" {
  name   = "${local.service_name}-s3-${local.stage}"
  role   = aws_iam_role.lambda.id
  policy = data.aws_iam_policy_document.lambda_s3.json
}
