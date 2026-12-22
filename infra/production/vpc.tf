# Production network: private subnets only, with no NAT gateway and no
# internet gateway. The Lambda function only needs to reach the RDS
# database (PostgreSQL) and S3 (through the free gateway endpoint
# below), so production pays no fixed network cost and the database is
# never reachable from the internet. The public Function URL does not
# need the subnet to have internet access: invocation traffic reaches
# Lambda through the Lambda service, not through the VPC. If your
# application needs to call external APIs, a NAT gateway or interface
# endpoints are a conscious cost decision to add later, not a default.
data "aws_availability_zones" "available" {
  state = "available"
}

resource "aws_vpc" "production" {
  cidr_block           = "10.2.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name = "${local.service_name}-vpc-${local.stage}"
  }
}

# One private subnet per availability zone (two zones). RDS requires a
# subnet group spanning at least two zones, even for a single-AZ
# instance like this template's.
resource "aws_subnet" "private" {
  count = 2

  vpc_id            = aws_vpc.production.id
  cidr_block        = cidrsubnet(aws_vpc.production.cidr_block, 8, count.index + 1)
  availability_zone = data.aws_availability_zones.available.names[count.index]

  tags = {
    Name = "${local.service_name}-private-${local.stage}-${count.index + 1}"
  }
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.production.id

  tags = {
    Name = "${local.service_name}-private-${local.stage}"
  }
}

resource "aws_route_table_association" "private" {
  count = length(aws_subnet.private)

  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private.id
}

# Free gateway endpoint so the function can reach S3 (static and media
# files) from private subnets without a NAT gateway.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.production.id
  service_name      = "com.amazonaws.${local.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.private.id]

  tags = {
    Name = "${local.service_name}-s3-endpoint-${local.stage}"
  }
}

data "aws_ec2_managed_prefix_list" "s3" {
  name = "com.amazonaws.${local.region}.s3"
}

resource "aws_db_subnet_group" "database" {
  name       = "${local.service_name}-db-${local.stage}"
  subnet_ids = aws_subnet.private[*].id

  tags = {
    Name = "${local.service_name}-db-${local.stage}"
  }
}

# Lambda security group: outbound only, to the database over
# PostgreSQL and to S3 over HTTPS through the gateway endpoint.
# Nothing inbound: the Function URL is served by the Lambda service,
# not by the VPC.
# Every rule is a separate aws_security_group_rule resource: mixing
# inline rules on the group with separate rule resources makes
# Terraform remove the separate rules on the next apply, which
# silently broke the staging EFS mount in the first real deploy.
resource "aws_security_group" "lambda" {
  name        = "${local.service_name}-lambda-${local.stage}"
  description = "Production Lambda: outbound to RDS (PostgreSQL) and S3 (HTTPS) only"
  vpc_id      = aws_vpc.production.id

  tags = {
    Name = "${local.service_name}-lambda-${local.stage}"
  }
}

resource "aws_security_group_rule" "lambda_to_s3" {
  type              = "egress"
  description       = "HTTPS to S3 through the gateway endpoint"
  from_port         = 443
  to_port           = 443
  protocol          = "tcp"
  security_group_id = aws_security_group.lambda.id
  prefix_list_ids   = [data.aws_ec2_managed_prefix_list.s3.id]
}

resource "aws_security_group_rule" "lambda_dns_udp" {
  type              = "egress"
  description       = "DNS to the VPC resolver"
  from_port         = 53
  to_port           = 53
  protocol          = "udp"
  security_group_id = aws_security_group.lambda.id
  cidr_blocks       = [aws_vpc.production.cidr_block]
}

resource "aws_security_group_rule" "lambda_dns_tcp" {
  type              = "egress"
  description       = "DNS to the VPC resolver"
  from_port         = 53
  to_port           = 53
  protocol          = "tcp"
  security_group_id = aws_security_group.lambda.id
  cidr_blocks       = [aws_vpc.production.cidr_block]
}

# Database security group: PostgreSQL only from the Lambda security
# group. No CIDR blocks at all, so nothing outside this VPC can even
# attempt a connection, and the instance is not publicly accessible.
resource "aws_security_group" "database" {
  name        = "${local.service_name}-db-${local.stage}"
  description = "Production RDS: PostgreSQL from the Lambda security group only"
  vpc_id      = aws_vpc.production.id

  tags = {
    Name = "${local.service_name}-db-${local.stage}"
  }
}

# Separate rule resources: the Lambda and database security groups
# reference each other, which would be a dependency cycle as inline
# rules.
resource "aws_security_group_rule" "lambda_to_database" {
  type                     = "egress"
  description              = "PostgreSQL to the RDS instance"
  from_port                = 5432
  to_port                  = 5432
  protocol                 = "tcp"
  security_group_id        = aws_security_group.lambda.id
  source_security_group_id = aws_security_group.database.id
}

resource "aws_security_group_rule" "database_from_lambda" {
  type                     = "ingress"
  description              = "PostgreSQL from the Lambda function only"
  from_port                = 5432
  to_port                  = 5432
  protocol                 = "tcp"
  security_group_id        = aws_security_group.database.id
  source_security_group_id = aws_security_group.lambda.id
}
