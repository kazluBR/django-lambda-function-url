# Staging network: private subnets only, with no NAT gateway and no
# internet gateway. The Lambda function only needs to reach EFS (NFS)
# and S3 (through the free gateway endpoint below), so staging pays
# no fixed network cost. The public Function URL does not need the
# subnet to have internet access: invocation traffic reaches Lambda
# through the Lambda service, not through the VPC.
data "aws_availability_zones" "available" {
  state = "available"
}

resource "aws_vpc" "staging" {
  cidr_block           = "10.1.0.0/16"
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name = "${local.service_name}-vpc-${local.stage}"
  }
}

# One private subnet per availability zone (two zones), so EFS gets a
# mount target in every zone the Lambda function can run in.
resource "aws_subnet" "private" {
  count = 2

  vpc_id            = aws_vpc.staging.id
  cidr_block        = cidrsubnet(aws_vpc.staging.cidr_block, 8, count.index + 1)
  availability_zone = data.aws_availability_zones.available.names[count.index]

  tags = {
    Name = "${local.service_name}-private-${local.stage}-${count.index + 1}"
  }
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.staging.id

  tags = {
    Name = "${local.service_name}-private-${local.stage}"
  }
}

resource "aws_route_table_association" "private" {
  count = length(aws_subnet.private)

  subnet_id      = aws_subnet.private[count.index].id
  route_table_id = aws_route_table.private.id
}

# Free gateway endpoint so the function can reach S3 (media uploads)
# from private subnets without a NAT gateway.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.staging.id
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

# Lambda security group: outbound only, to EFS over NFS and to S3
# over HTTPS through the gateway endpoint. Nothing inbound: the
# Function URL is served by the Lambda service, not by the VPC.
# Every rule is a separate aws_security_group_rule resource: mixing
# inline rules on the group with separate rule resources makes
# Terraform remove the separate rules on the next apply, which
# silently broke the EFS mount in the first real deploy.
resource "aws_security_group" "lambda" {
  name        = "${local.service_name}-lambda-${local.stage}"
  description = "Staging Lambda: outbound to EFS (NFS) and S3 (HTTPS) only"
  vpc_id      = aws_vpc.staging.id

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
  cidr_blocks       = [aws_vpc.staging.cidr_block]
}

resource "aws_security_group_rule" "lambda_dns_tcp" {
  type              = "egress"
  description       = "DNS to the VPC resolver"
  from_port         = 53
  to_port           = 53
  protocol          = "tcp"
  security_group_id = aws_security_group.lambda.id
  cidr_blocks       = [aws_vpc.staging.cidr_block]
}

resource "aws_security_group_rule" "lambda_to_efs" {
  type                     = "egress"
  description              = "NFS to the EFS mount targets"
  from_port                = 2049
  to_port                  = 2049
  protocol                 = "tcp"
  security_group_id        = aws_security_group.lambda.id
  source_security_group_id = aws_security_group.efs.id
}
