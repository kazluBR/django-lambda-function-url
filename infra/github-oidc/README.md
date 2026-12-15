# GitHub OIDC role for the deploy pipeline

The deploy workflow (`.github/workflows/pipeline.yml`) authenticates to
AWS with GitHub OIDC: GitHub mints a short-lived token, AWS exchanges it
for temporary credentials of one IAM role per environment. There is no
long-lived AWS access key in GitHub secrets, and none should ever be
added.

Create one role per environment, in that environment's AWS account,
**outside** the pipeline and outside the environment Terraform: the
role must exist before the pipeline can run Terraform, so the Terraform
it runs cannot create it. Replace every placeholder below
(`<ACCOUNT_ID>`, `<REGION>`, `<STAGE>`, `<STATE_BUCKET>`,
`<GITHUB_OWNER>`, `<GITHUB_REPO>`) with your own values.

## Trust policy

The role trusts only workflow runs of this repository in the matching
GitHub environment. Create the GitHub OIDC identity provider in the
account first if it does not exist yet (provider URL
`https://token.actions.githubusercontent.com`, audience
`sts.amazonaws.com`), then use a trust policy like:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
          "token.actions.githubusercontent.com:sub": "repo:<GITHUB_OWNER>/<GITHUB_REPO>:environment:<STAGE>"
        }
      }
    }
  ]
}
```

## Permission policy (default: provisioning + deploy)

Terraform apply is a mandatory step of the pipeline, so the default
role can provision the environment infrastructure, read and write the
remote state, and deploy the function. Permissions are grouped by why
they exist and scoped to this template's resource names wherever the
AWS API supports resource-level permissions; a few create/describe
APIs only accept `*`, which is called out per statement. Review the
policy with IAM Access Analyzer policy checks before first use, and
expect to iterate once against CloudTrail if your account differs.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "TerraformStateBucket",
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::<STATE_BUCKET>"
    },
    {
      "Sid": "TerraformStateAndLockFile",
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": [
        "arn:aws:s3:::<STATE_BUCKET>/<STAGE>/terraform.tfstate",
        "arn:aws:s3:::<STATE_BUCKET>/<STAGE>/terraform.tfstate.tflock"
      ]
    },
    {
      "Sid": "ProvisionNetwork",
      "Effect": "Allow",
      "Action": [
        "ec2:CreateVpc", "ec2:DeleteVpc", "ec2:ModifyVpcAttribute",
        "ec2:CreateSubnet", "ec2:DeleteSubnet",
        "ec2:CreateRouteTable", "ec2:DeleteRouteTable",
        "ec2:AssociateRouteTable", "ec2:DisassociateRouteTable",
        "ec2:CreateSecurityGroup", "ec2:DeleteSecurityGroup",
        "ec2:AuthorizeSecurityGroupIngress", "ec2:AuthorizeSecurityGroupEgress",
        "ec2:RevokeSecurityGroupIngress", "ec2:RevokeSecurityGroupEgress",
        "ec2:CreateVpcEndpoint", "ec2:DeleteVpcEndpoints", "ec2:ModifyVpcEndpoint",
        "ec2:CreateTags", "ec2:DeleteTags"
      ],
      "Resource": "*"
    },
    {
      "Sid": "DescribeNetwork",
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeVpcs", "ec2:DescribeSubnets", "ec2:DescribeRouteTables",
        "ec2:DescribeSecurityGroups", "ec2:DescribeSecurityGroupRules",
        "ec2:DescribeVpcEndpoints", "ec2:DescribeAvailabilityZones",
        "ec2:DescribeManagedPrefixLists", "ec2:GetManagedPrefixListEntries",
        "ec2:DescribeNetworkInterfaces", "ec2:DescribeVpcAttribute"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ProvisionEfsStaging",
      "Effect": "Allow",
      "Action": [
        "elasticfilesystem:CreateFileSystem", "elasticfilesystem:DeleteFileSystem",
        "elasticfilesystem:DescribeFileSystems", "elasticfilesystem:DescribeFileSystemPolicy",
        "elasticfilesystem:CreateMountTarget", "elasticfilesystem:DeleteMountTarget",
        "elasticfilesystem:DescribeMountTargets",
        "elasticfilesystem:CreateAccessPoint", "elasticfilesystem:DeleteAccessPoint",
        "elasticfilesystem:DescribeAccessPoints",
        "elasticfilesystem:TagResource", "elasticfilesystem:UntagResource",
        "elasticfilesystem:ListTagsForResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ProvisionAppBucket",
      "Effect": "Allow",
      "Action": [
        "s3:CreateBucket", "s3:DeleteBucket", "s3:ListBucket",
        "s3:GetBucketPolicy", "s3:PutBucketPolicy", "s3:DeleteBucketPolicy",
        "s3:GetBucketPublicAccessBlock", "s3:PutBucketPublicAccessBlock",
        "s3:GetBucketOwnershipControls", "s3:PutBucketOwnershipControls",
        "s3:GetBucketTagging", "s3:PutBucketTagging",
        "s3:GetBucketVersioning", "s3:GetBucketAcl", "s3:GetBucketLocation",
        "s3:GetEncryptionConfiguration"
      ],
      "Resource": [
        "arn:aws:s3:::django-lambda-bucket-*",
        "arn:aws:s3:::django-lambda-bucket-*/*"
      ]
    },
    {
      "Sid": "ProvisionLambdaRole",
      "Effect": "Allow",
      "Action": [
        "iam:CreateRole", "iam:DeleteRole", "iam:GetRole",
        "iam:AttachRolePolicy", "iam:DetachRolePolicy",
        "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:GetRolePolicy",
        "iam:ListAttachedRolePolicies", "iam:ListRolePolicies",
        "iam:TagRole", "iam:UntagRole", "iam:ListRoleTags"
      ],
      "Resource": "arn:aws:iam::<ACCOUNT_ID>:role/django-lambda-lambda-<STAGE>"
    },
    {
      "Sid": "ProvisionParameters",
      "Effect": "Allow",
      "Action": [
        "ssm:PutParameter", "ssm:GetParameter", "ssm:GetParameters",
        "ssm:DeleteParameter", "ssm:ListTagsForResource",
        "ssm:AddTagsToResource", "ssm:RemoveTagsFromResource"
      ],
      "Resource": "arn:aws:ssm:<REGION>:<ACCOUNT_ID>:parameter/<STAGE>/*"
    },
    {
      "Sid": "ProvisionDatabaseProduction",
      "Effect": "Allow",
      "Action": [
        "rds:CreateDBInstance", "rds:DeleteDBInstance", "rds:ModifyDBInstance",
        "rds:DescribeDBInstances",
        "rds:CreateDBSubnetGroup", "rds:DeleteDBSubnetGroup",
        "rds:DescribeDBSubnetGroups",
        "rds:AddTagsToResource", "rds:RemoveTagsFromResource",
        "rds:ListTagsForResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ProvisionCloudFrontProduction",
      "Effect": "Allow",
      "Action": [
        "cloudfront:CreateDistribution", "cloudfront:UpdateDistribution",
        "cloudfront:DeleteDistribution", "cloudfront:GetDistribution",
        "cloudfront:CreateOriginAccessControl",
        "cloudfront:UpdateOriginAccessControl",
        "cloudfront:DeleteOriginAccessControl",
        "cloudfront:GetOriginAccessControl",
        "cloudfront:TagResource", "cloudfront:UntagResource",
        "cloudfront:ListTagsForResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "DeployServerlessStack",
      "Effect": "Allow",
      "Action": [
        "cloudformation:CreateStack", "cloudformation:UpdateStack",
        "cloudformation:DeleteStack", "cloudformation:DescribeStacks",
        "cloudformation:DescribeStackEvents", "cloudformation:DescribeStackResource",
        "cloudformation:DescribeStackResources", "cloudformation:GetTemplate",
        "cloudformation:ValidateTemplate"
      ],
      "Resource": "arn:aws:cloudformation:<REGION>:<ACCOUNT_ID>:stack/django-lambda-<STAGE>/*"
    },
    {
      "Sid": "DeployFunction",
      "Effect": "Allow",
      "Action": [
        "lambda:CreateFunction", "lambda:DeleteFunction",
        "lambda:GetFunction", "lambda:GetFunctionConfiguration",
        "lambda:UpdateFunctionCode", "lambda:UpdateFunctionConfiguration",
        "lambda:PublishVersion", "lambda:ListVersionsByFunction",
        "lambda:CreateFunctionUrlConfig", "lambda:UpdateFunctionUrlConfig",
        "lambda:DeleteFunctionUrlConfig", "lambda:GetFunctionUrlConfig",
        "lambda:AddPermission", "lambda:RemovePermission", "lambda:GetPolicy",
        "lambda:TagResource", "lambda:UntagResource", "lambda:ListTags"
      ],
      "Resource": "arn:aws:lambda:<REGION>:<ACCOUNT_ID>:function:django-lambda-<STAGE>-*"
    },
    {
      "Sid": "InvokeMigrations",
      "Effect": "Allow",
      "Action": ["lambda:InvokeFunction"],
      "Resource": "arn:aws:lambda:<REGION>:<ACCOUNT_ID>:function:django-lambda-<STAGE>-app"
    },
    {
      "Sid": "PassLambdaExecutionRole",
      "Effect": "Allow",
      "Action": ["iam:PassRole"],
      "Resource": "arn:aws:iam::<ACCOUNT_ID>:role/django-lambda-lambda-<STAGE>",
      "Condition": {
        "StringEquals": { "iam:PassedToService": "lambda.amazonaws.com" }
      }
    },
    {
      "Sid": "DeployImageToEcr",
      "Effect": "Allow",
      "Action": [
        "ecr:CreateRepository", "ecr:DescribeRepositories",
        "ecr:BatchCheckLayerAvailability", "ecr:InitiateLayerUpload",
        "ecr:UploadLayerPart", "ecr:CompleteLayerUpload",
        "ecr:PutImage", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
        "ecr:ListImages", "ecr:BatchDeleteImage", "ecr:TagResource"
      ],
      "Resource": "arn:aws:ecr:<REGION>:<ACCOUNT_ID>:repository/django-lambda*"
    },
    {
      "Sid": "EcrAuthToken",
      "Effect": "Allow",
      "Action": ["ecr:GetAuthorizationToken"],
      "Resource": "*"
    },
    {
      "Sid": "ServerlessDeploymentBucket",
      "Effect": "Allow",
      "Action": [
        "s3:CreateBucket", "s3:DeleteBucket", "s3:ListBucket",
        "s3:GetObject", "s3:PutObject", "s3:DeleteObject",
        "s3:GetBucketLocation", "s3:GetBucketPolicy", "s3:PutBucketPolicy",
        "s3:GetBucketPublicAccessBlock", "s3:PutBucketPublicAccessBlock",
        "s3:GetEncryptionConfiguration", "s3:PutEncryptionConfiguration"
      ],
      "Resource": [
        "arn:aws:s3:::django-lambda-<STAGE>-serverlessdeploymentbucket-*",
        "arn:aws:s3:::django-lambda-<STAGE>-serverlessdeploymentbucket-*/*"
      ]
    },
    {
      "Sid": "DeployLogsAlarmsAndTopics",
      "Effect": "Allow",
        "Action": [
        "logs:CreateLogGroup", "logs:DeleteLogGroup",
        "logs:PutRetentionPolicy", "logs:DescribeLogGroups",
        "logs:TagResource", "logs:UntagResource", "logs:ListTagsForResource",
        "cloudwatch:PutMetricAlarm", "cloudwatch:DeleteAlarms",
        "cloudwatch:DescribeAlarms",
        "sns:CreateTopic", "sns:DeleteTopic", "sns:GetTopicAttributes",
        "sns:SetTopicAttributes", "sns:Subscribe", "sns:Unsubscribe",
        "sns:ListSubscriptionsByTopic", "sns:TagResource"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ReadDeployParameters",
      "Effect": "Allow",
      "Action": ["ssm:GetParameter", "ssm:GetParameters"],
      "Resource": "arn:aws:ssm:<REGION>:<ACCOUNT_ID>:parameter/<STAGE>/*"
    },
    {
      "Sid": "CallerIdentity",
      "Effect": "Allow",
      "Action": ["sts:GetCallerIdentity"],
      "Resource": "*"
    }
  ]
}
```

## Reduced variant: deploy only

If you run Terraform manually from your own machine and adapt the
pipeline to deploy only the function, the role needs just the deploy
statements: `DeployServerlessStack`, `DeployFunction`,
`InvokeMigrations`, `PassLambdaExecutionRole`, `DeployImageToEcr`,
`EcrAuthToken`, `ServerlessDeploymentBucket`,
`DeployLogsAlarmsAndTopics`, `ReadDeployParameters` and
`CallerIdentity`. Drop the state and provisioning statements.

That is a variant, not the default: the workflow as shipped runs
`terraform apply` unconditionally, so with the reduced role it fails
at the Terraform step by design. Do not add a skip switch to work
around that; either use the default role with the pipeline, or keep
Terraform manual and adapt the workflow consciously.
