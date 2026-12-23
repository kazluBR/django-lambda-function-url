resource "aws_ssm_parameter" "bucket_db_name" {
  name  = "/staging/bucket/storage"
  type  = "String"
  value = aws_s3_bucket.storage_files.bucket
}

resource "random_string" "django_secret_key" {
  length  = 50
  special = false
  upper   = true
  lower   = true
  numeric = true
}

resource "aws_ssm_parameter" "django_secret_key" {
  name  = "/staging/django/secret-key"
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
  name  = "/staging/django/superuser-password"
  type  = "SecureString"
  value = random_string.django_superuser_password.result
}

resource "aws_ssm_parameter" "lambda_role_arn" {
  name  = "/staging/lambda/role-arn"
  type  = "String"
  value = aws_iam_role.lambda.arn
}

# Network and EFS values the Serverless deploy reads from SSM, the same
# way it already reads the Lambda role ARN and the secrets.
resource "aws_ssm_parameter" "lambda_security_group_id" {
  name  = "/staging/vpc/lambda-security-group-id"
  type  = "String"
  value = aws_security_group.lambda.id
}

resource "aws_ssm_parameter" "private_subnets" {
  name  = "/staging/vpc/private-subnets"
  type  = "StringList"
  value = join(",", aws_subnet.private[*].id)
}

resource "aws_ssm_parameter" "efs_access_point_arn" {
  name  = "/staging/efs/access-point-arn"
  type  = "String"
  value = aws_efs_access_point.db.arn
}

resource "aws_ssm_parameter" "django_superuser_username" {
  name  = "/staging/django/superuser-username"
  type  = "String"
  value = var.django_superuser_username
}

resource "aws_ssm_parameter" "django_superuser_email" {
  name  = "/staging/django/superuser-email"
  type  = "String"
  value = var.django_superuser_email
}
