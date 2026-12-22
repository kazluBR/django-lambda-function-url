# GitHub OIDC role for the deploy pipeline

The deploy workflow (`.github/workflows/deploy.yml`) authenticates to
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

## Create it with the AWS CLI

No console clicking is needed. The easy path is the bootstrap
script in `infra/` (`infra/bootstrap.ps1` on Windows,
`infra/bootstrap.sh` on macOS/Linux), which runs this
whole sequence plus the state bucket and the GitHub environment
variables; see "One-time setup per environment" in the main README.
The manual sequence below is what the script does for the OIDC
provider and role, for reading or running by hand. Run it once per
environment, from the repository root, with credentials for that
environment's account (AWS SSO or a named profile; never the root
user). The commands are safe to re-run: creating what already
exists either reports it or updates it in place. With temporary SSO
credentials, refresh them with `aws sso login --profile <profile>`
first and export the profile so every `aws` command below uses it
(`export AWS_PROFILE=<profile>` on macOS/Linux,
`$env:AWS_PROFILE = "<profile>"` in PowerShell); the bootstrap
script takes the same profile as `-Profile` / `--profile`.

1. Set the values for this environment and confirm the account:

   ```bash
   # macOS/Linux
   STAGE=staging            # or production
   REGION=us-east-1
   STATE_BUCKET=<your-unique-state-bucket>
   GITHUB_OWNER=<your-github-owner>
   GITHUB_REPO=<your-repo>
   aws sts get-caller-identity
   ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
   ```

   ```powershell
   # Windows PowerShell
   $STAGE = "staging"       # or production
   $REGION = "us-east-1"
   $STATE_BUCKET = "<your-unique-state-bucket>"
   $GITHUB_OWNER = "<your-github-owner>"
   $GITHUB_REPO = "<your-repo>"
   aws sts get-caller-identity
   $ACCOUNT_ID = aws sts get-caller-identity --query Account --output text
   ```

2. Create the GitHub OIDC identity provider if the account does not
   have one yet (one per account, shared by every role that trusts
   GitHub). If the create call answers `EntityAlreadyExists`, the
   provider is already there and you can continue. The thumbprint
   is GitHub's published root CA fingerprint: AWS verifies GitHub
   against its trusted root CAs and ignores the thumbprint for this
   provider, but older AWS CLI versions require the argument, so
   pass it explicitly:

   ```bash
   aws iam list-open-id-connect-providers
   aws iam create-open-id-connect-provider --url https://token.actions.githubusercontent.com --client-id-list sts.amazonaws.com --thumbprint-list 6938fd4d98bab03faadb97b34396831e3780aea1
   ```

3. Render the policy templates with your values. The rendered files
   are gitignored; the templates keep the placeholders:

   ```bash
   # macOS/Linux
   for f in trust-policy permission-policy; do
     sed -e "s/<ACCOUNT_ID>/$ACCOUNT_ID/g" -e "s/<REGION>/$REGION/g" \
         -e "s/<STAGE>/$STAGE/g" -e "s/<STATE_BUCKET>/$STATE_BUCKET/g" \
         -e "s/<GITHUB_OWNER>/$GITHUB_OWNER/g" -e "s/<GITHUB_REPO>/$GITHUB_REPO/g" \
         "infra/github-oidc/$f.json" > "infra/github-oidc/$f.rendered.json"
   done
   grep -r "<[A-Z_]*>" infra/github-oidc/*.rendered.json && echo "placeholders left!" || echo "all placeholders replaced"
   ```

   ```powershell
   # Windows PowerShell
   foreach ($f in "trust-policy", "permission-policy") {
     (Get-Content "infra/github-oidc/$f.json" -Raw).
       Replace("<ACCOUNT_ID>", $ACCOUNT_ID).Replace("<REGION>", $REGION).
       Replace("<STAGE>", $STAGE).Replace("<STATE_BUCKET>", $STATE_BUCKET).
       Replace("<GITHUB_OWNER>", $GITHUB_OWNER).Replace("<GITHUB_REPO>", $GITHUB_REPO) |
       Set-Content "infra/github-oidc/$f.rendered.json"
   }
   Select-String -Path infra/github-oidc/*.rendered.json -Pattern "<[A-Z_]+>"
   ```

   The last command must print nothing. If it prints a line, a
   placeholder survived: fix the variable and render again before
   continuing.

4. Create the role, or update its trust policy if it already exists:

   ```bash
   ROLE_NAME="django-lambda-deploy-$STAGE"
   aws iam get-role --role-name "$ROLE_NAME" 2>/dev/null || aws iam create-role --role-name "$ROLE_NAME" --assume-role-policy-document file://infra/github-oidc/trust-policy.rendered.json
   aws iam update-assume-role-policy --role-name "$ROLE_NAME" --policy-document file://infra/github-oidc/trust-policy.rendered.json
   ```

   In PowerShell, set `$ROLE_NAME = "django-lambda-deploy-$STAGE"`
   first; the `aws` commands are the same, with `2>$null` instead of
   `2>/dev/null`.

5. Attach the permission policy as an inline policy. Inline keeps
   the policy's lifecycle tied to the role and makes re-running this
   step an update instead of a new managed-policy version. The
   rendered policy is about 9 KB, inside the 10,240-character inline
   policy limit:

   ```bash
   aws iam put-role-policy --role-name "$ROLE_NAME" --policy-name "django-lambda-deploy-$STAGE" --policy-document file://infra/github-oidc/permission-policy.rendered.json
   ```

6. Read back what was created and keep the role ARN for the GitHub
   environment variable `AWS_ROLE_ARN`:

   ```bash
   aws iam get-role --role-name "$ROLE_NAME" --query Role.Arn --output text
   aws iam list-role-policies --role-name "$ROLE_NAME"
   ```


## Trust policy

The role trusts only workflow runs of this repository in the matching
GitHub environment. The trust policy template is
[`trust-policy.json`](trust-policy.json): the federated principal is
the account's GitHub OIDC identity provider, and the conditions pin
both the audience (`sts.amazonaws.com`) and the subject
(`repo:<GITHUB_OWNER>/<GITHUB_REPO>:environment:<STAGE>`), so no other
repository, branch or environment can assume the role.

## Permission policy (default: provisioning + deploy)

Terraform apply is a mandatory step of the pipeline, so the default
role can provision the environment infrastructure, read and write the
remote state, and deploy the function. Permissions are grouped by why
they exist and scoped to this template's resource names wherever the
AWS API supports resource-level permissions; a few create/describe
APIs only accept `*`, which is called out per statement. Review the
policy with IAM Access Analyzer policy checks before first use, and
expect to iterate once against CloudTrail if your account differs.
The policy template is [`permission-policy.json`](permission-policy.json),
with one statement per concern (`TerraformStateBucket`,
`ProvisionNetwork`, `DeployFunction`, and so on).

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
