resource "aws_ssm_parameter" "bucket_db_name" {
  name  = "/staging/bucket/db"
  type  = "String"
  value = aws_s3_bucket.sqlite_db.bucket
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
