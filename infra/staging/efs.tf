# Staging database storage: SQLite on EFS. The file system only
# charges for the data stored (a few MB for a staging database), so
# staging stays at cents per month with no database server to pay for.
resource "aws_efs_file_system" "db" {
  encrypted = true

  tags = {
    Name = "${local.service_name}-db-${local.stage}"
  }
}

# EFS security group: NFS only from the Lambda security group.
# Nothing else can reach the database file system.
resource "aws_security_group" "efs" {
  name        = "${local.service_name}-efs-${local.stage}"
  description = "Staging EFS: NFS from the Lambda security group only"
  vpc_id      = aws_vpc.staging.id

  tags = {
    Name = "${local.service_name}-efs-${local.stage}"
  }
}

# One mount target per subnet/AZ the Lambda function runs in.
resource "aws_efs_mount_target" "db" {
  count = length(aws_subnet.private)

  file_system_id  = aws_efs_file_system.db.id
  subnet_id       = aws_subnet.private[count.index].id
  security_groups = [aws_security_group.efs.id]
}

# Access point with a dedicated POSIX user and its own root directory.
# The Lambda function mounts this at /mnt/db (see serverless.yml), so
# the database file lives at /mnt/db/db.sqlite3.
resource "aws_efs_access_point" "db" {
  file_system_id = aws_efs_file_system.db.id

  posix_user {
    uid = 1000
    gid = 1000
  }

  root_directory {
    path = "/db"

    creation_info {
      owner_uid   = 1000
      owner_gid   = 1000
      permissions = "755"
    }
  }

  tags = {
    Name = "${local.service_name}-db-${local.stage}"
  }
}

resource "aws_security_group_rule" "efs_from_lambda" {
  type                     = "ingress"
  description              = "NFS from the staging Lambda function"
  from_port                = 2049
  to_port                  = 2049
  protocol                 = "tcp"
  security_group_id        = aws_security_group.efs.id
  source_security_group_id = aws_security_group.lambda.id
}
