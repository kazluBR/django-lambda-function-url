resource "aws_ssm_parameter" "bucket_db_name" {
  name  = "/production/bucket/storage"
  type  = "String"
  value = aws_s3_bucket.storage_files.bucket
}

resource "aws_ssm_parameter" "cloudfront_url" {
  name  = "/production/cloudfront/url"
  type  = "String"
  value = aws_cloudfront_distribution.storage_files_distribution.domain_name
}

resource "aws_ssm_parameter" "db_endpoint" {
  name  = "/production/database/endpoint"
  type  = "String"
  value = aws_db_instance.database.address
}

resource "aws_ssm_parameter" "db_name" {
  name  = "/production/database/name"
  type  = "String"
  value = local.db_name
}

resource "aws_ssm_parameter" "db_user" {
  name  = "/production/database/user"
  type  = "String"
  value = local.db_user
}

resource "aws_ssm_parameter" "db_password" {
  name  = "/production/database/password"
  type  = "SecureString"
  value = random_string.db_password.result
}

resource "aws_ssm_parameter" "private_subnets" {
  name  = "/production/vpc/private-subnets"
  type  = "StringList"
  value = join(",", aws_subnet.private[*].id)
}

resource "aws_ssm_parameter" "lambda_security_group_id" {
  name  = "/production/vpc/lambda-security-group-id"
  type  = "String"
  value = aws_security_group.lambda.id
}

resource "random_string" "django_secret_key" {
  length  = 50
  special = false
  upper   = true
  lower   = true
  numeric = true
}

resource "aws_ssm_parameter" "django_secret_key" {
  name  = "/production/django/secret-key"
  type  = "SecureString"
  value = random_string.django_secret_key.result
}

resource "random_string" "django_superuser_password" {
  length  = 20
  special = false
  upper   = true
  lower   = true
  numeric = true
}

resource "aws_ssm_parameter" "django_superuser_password" {
  name  = "/production/django/superuser-password"
  type  = "SecureString"
  value = random_string.django_superuser_password.result
}

resource "aws_ssm_parameter" "lambda_role_arn" {
  name  = "/production/lambda/role-arn"
  type  = "String"
  value = aws_iam_role.lambda.arn
}

resource "aws_ssm_parameter" "django_superuser_username" {
  name  = "/production/django/superuser-username"
  type  = "String"
  value = var.django_superuser_username
}

resource "aws_ssm_parameter" "django_superuser_email" {
  name  = "/production/django/superuser-email"
  type  = "String"
  value = var.django_superuser_email
}
