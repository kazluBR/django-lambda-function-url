# Production alarms. One SNS topic for everything: Terraform
# creates it with the email subscription, the RDS alarms below
# use it directly, and the Serverless alerts plugin points the
# Lambda alarms at the same topic through the SSM parameter.
# Confirm the SNS subscription email after the first deploy,
# or the alarms notify nobody.

resource "aws_sns_topic" "alerts" {
  name = "django-lambda-production-alerts-alarm"
}

# The Serverless alerts plugin reads this ARN and points the
# Lambda alarms at the same topic, instead of creating a
# second one with its own subscription.
resource "aws_ssm_parameter" "alerts_topic_arn" {
  name  = "/production/alerts/topic-arn"
  type  = "String"
  value = aws_sns_topic.alerts.arn
}

resource "aws_sns_topic_subscription" "alerts_email" {
  topic_arn = aws_sns_topic.alerts.arn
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

  alarm_actions = [aws_sns_topic.alerts.arn]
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

  alarm_actions = [aws_sns_topic.alerts.arn]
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

  alarm_actions = [aws_sns_topic.alerts.arn]
}
