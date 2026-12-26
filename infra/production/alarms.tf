# Production RDS alarms. The Lambda alarms live in alerts.yml
# (Serverless plugin); the database is Terraform's, so its alarms
# are too. Notifications go to the superuser email, the same
# address the Lambda alerts use. Confirm the SNS subscription
# email after the first deploy, or the alarms notify nobody.

resource "aws_sns_topic" "rds_alerts" {
  name = "django-lambda-production-rds-alerts"
}

resource "aws_sns_topic_subscription" "rds_alerts_email" {
  topic_arn = aws_sns_topic.rds_alerts.arn
  protocol  = "email"
  endpoint  = var.django_superuser_email
}

resource "aws_cloudwatch_metric_alarm" "rds_free_storage" {
  alarm_name          = "django-lambda-production-rds-free-storage"
  alarm_description   = "RDS free storage below 2 GB of the 20 GB allocated"
  namespace           = "AWS/RDS"
  metric_name         = "FreeStorageSpace"
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 1
  threshold           = 2000000000
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    DBInstanceIdentifier = aws_db_instance.database.identifier
  }

  alarm_actions = [aws_sns_topic.rds_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "rds_cpu" {
  alarm_name          = "django-lambda-production-rds-cpu"
  alarm_description   = "RDS CPU above 80% sustained for 15 minutes"
  namespace           = "AWS/RDS"
  metric_name         = "CPUUtilization"
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 3
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    DBInstanceIdentifier = aws_db_instance.database.identifier
  }

  alarm_actions = [aws_sns_topic.rds_alerts.arn]
}

resource "aws_cloudwatch_metric_alarm" "rds_connections" {
  alarm_name          = "django-lambda-production-rds-connections"
  alarm_description   = "RDS connections above 80, near the db.t4g.micro limit"
  namespace           = "AWS/RDS"
  metric_name         = "DatabaseConnections"
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 1
  threshold           = 80
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"

  dimensions = {
    DBInstanceIdentifier = aws_db_instance.database.identifier
  }

  alarm_actions = [aws_sns_topic.rds_alerts.arn]
}
