<#
.SYNOPSIS
One-time bootstrap per environment: Terraform state bucket, GitHub
OIDC provider and deploy role, and GitHub environment variables.

.DESCRIPTION
Safe to re-run: existing resources are detected and updated in
place. See README.md, "One-time setup per environment", and
infra/github-oidc/README.md for what each step does and why.

.EXAMPLE
.\infra\bootstrap.ps1 -Stage staging -StateBucket my-unique-state-bucket `
  -GitHubOwner my-owner -GitHubRepo my-repo -Profile my-sso-profile

.EXAMPLE
.\infra\bootstrap.ps1 -Stage staging -StateBucket my-unique-state-bucket `
  -GitHubOwner my-owner -GitHubRepo my-repo -DryRun
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("staging", "production")]
    [string]$Stage,

    [Parameter(Mandatory = $true)]
    [string]$StateBucket,

    [Parameter(Mandatory = $true)]
    [string]$GitHubOwner,

    [Parameter(Mandatory = $true)]
    [string]$GitHubRepo,

    [string]$Region = "us-east-1",
    [string]$AdminUsername = "site-owner",
    [string]$AdminEmail = "owner@example.com",
    [string]$Profile,
    [switch]$SkipGitHubVariables,
    [switch]$DryRun,
    [switch]$Yes,
    [switch]$Teardown,
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$OidcDir = Join-Path $PSScriptRoot "github-oidc"
$RoleName = "django-lambda-deploy-$Stage"

function Write-Log([string]$Message) {
    Write-Host "[bootstrap] $Message"
}

# A dry run calls neither AWS nor GitHub, so it must work on a
# machine without the CLIs installed; it only renders the policies.
if (-not $DryRun) {
    if (-not (Get-Command aws -ErrorAction SilentlyContinue)) {
        throw "AWS CLI v2 is required (https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)"
    }
    if (-not $SkipGitHubVariables -and
        -not (Get-Command gh -ErrorAction SilentlyContinue)) {
        throw "GitHub CLI (gh) is required (winget install GitHub.cli, then gh auth login), or pass -SkipGitHubVariables"
    }
}

$AwsArgs = @("--region", $Region)
if ($Profile) {
    $AwsArgs += @("--profile", $Profile)
}

function Invoke-Aws {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments)
    $output = & aws @AwsArgs @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "aws $($Arguments -join ' ') failed with exit code $LASTEXITCODE"
    }
    return $output
}

# Teardown mode: remove everything this script created. Run the
# Destroy workflow first; refuses while Terraform state still
# tracks resources, unless -Force.
if ($Teardown) {
    if (-not (Get-Command aws -ErrorAction SilentlyContinue)) {
        throw "AWS CLI v2 is required"
    }
    if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
        throw "GitHub CLI (gh) is required (gh auth login)"
    }
    $AccountId = (& aws @AwsArgs sts get-caller-identity `
        --query Account --output text).Trim()
    if ($LASTEXITCODE -ne 0) { throw "Could not read the AWS identity" }
    Write-Log "Teardown: account $AccountId | stage $Stage | bucket $StateBucket"
    Write-Log "Deletes the deploy role, the OIDC provider, the state"
    Write-Log "bucket with all versions, and the '$Stage' GitHub environment."
    if (-not $Force) {
        try {
            $state = & aws @AwsArgs s3 cp `
                "s3://$StateBucket/$Stage/terraform.tfstate" - 2>$null |
                Out-String
        } catch {
            # No state file yet is fine; only managed resources block.
            $state = ""
        }
        if ($state -match '"mode": "managed"') {
            throw "Terraform state for '$Stage' still tracks resources. Run the Destroy workflow first, or pass -Force."
        }
    }
    if (-not $Yes) {
        $answer = Read-Host "Type the stage name ($Stage) to continue"
        if ($answer -ne $Stage) {
            Write-Host "Aborted, nothing deleted."
            exit 0
        }
    }
    try {
        & aws @AwsArgs iam get-role --role-name $RoleName 2>$null | Out-Null
    } catch {
        # Missing role is the expected path on a re-run.
    }
    if ($LASTEXITCODE -eq 0) {
        Write-Log "Deleting role $RoleName"
        & aws @AwsArgs iam delete-role-policy --role-name $RoleName `
            --policy-name $RoleName 2>$null | Out-Null
        & aws @AwsArgs iam delete-role --role-name $RoleName | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "iam delete-role failed" }
    } else {
        Write-Log "Role $RoleName already gone"
    }
    $providerArn = "arn:aws:iam::${AccountId}:oidc-provider/token.actions.githubusercontent.com"
    try {
        & aws @AwsArgs iam get-open-id-connect-provider `
            --open-id-connect-provider-arn $providerArn 2>$null | Out-Null
    } catch {
        # Missing provider is the expected path on a re-run.
    }
    if ($LASTEXITCODE -eq 0) {
        Write-Log "Deleting GitHub OIDC provider"
        & aws @AwsArgs iam delete-open-id-connect-provider `
            --open-id-connect-provider-arn $providerArn 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) {
            Write-Log "Could not delete the OIDC provider; it may be shared. Left in place."
        }
    } else {
        Write-Log "OIDC provider already gone"
    }
    try {
        & aws @AwsArgs s3api head-bucket --bucket $StateBucket 2>$null | Out-Null
    } catch {
        # Missing bucket is the expected path on a re-run.
    }
    if ($LASTEXITCODE -eq 0) {
        Write-Log "Emptying and deleting state bucket $StateBucket"
        foreach ($field in @("Versions", "DeleteMarkers")) {
            while ($true) {
                $objects = & aws @AwsArgs s3api list-object-versions `
                    --bucket $StateBucket --max-keys 500 `
                    --query "$field[].{Key:Key,VersionId:VersionId}" `
                    --output json | Out-String
                if ($objects -notmatch '"Key"') { break }
                $tmpFile = Join-Path ([IO.Path]::GetTempPath()) `
                    "teardown-objects-$Stage.json"
                Set-Content $tmpFile "{`"Objects`": $objects, `"Quiet`": true}"
                & aws @AwsArgs s3api delete-objects --bucket $StateBucket `
                    --delete "file://$tmpFile" | Out-Null
                Remove-Item $tmpFile -ErrorAction SilentlyContinue
                if ($LASTEXITCODE -ne 0) { throw "s3api delete-objects failed" }
            }
        }
        & aws @AwsArgs s3api delete-bucket --bucket $StateBucket | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "s3api delete-bucket failed" }
    } else {
        Write-Log "State bucket already gone"
    }
    Write-Log "Deleting GitHub environment '$Stage'"
    & gh api -X DELETE "repos/$GitHubOwner/$GitHubRepo/environments/$Stage"
    if ($LASTEXITCODE -ne 0) {
        Write-Log "GitHub environment already gone or not deletable; check by hand."
    }
    Write-Log "Bootstrap teardown complete for stage '$Stage'."
    exit 0
}


function Render-Policies([string]$AccountId) {
    foreach ($name in "trust-policy", "permission-policy") {
        $rendered = (Get-Content (Join-Path $OidcDir "$name.json") -Raw).
            Replace("<ACCOUNT_ID>", $AccountId).
            Replace("<REGION>", $Region).
            Replace("<STAGE>", $Stage).
            Replace("<STATE_BUCKET>", $StateBucket).
            Replace("<GITHUB_OWNER>", $GitHubOwner).
            Replace("<GITHUB_REPO>", $GitHubRepo)
        if ($rendered -match "<[A-Z_]+>") {
            throw "Placeholder left in $name.rendered.json"
        }
        Set-Content (Join-Path $OidcDir "$name.rendered.json") $rendered
    }
    Write-Log "Rendered policies in infra/github-oidc/*.rendered.json (gitignored)"
}

if ($DryRun) {
    Write-Log "Dry run: no AWS or GitHub calls will be made"
    Write-Log "Stage: $Stage | Region: $Region | State bucket: $StateBucket"
    Write-Log "GitHub: $GitHubOwner/$GitHubRepo | Role: $RoleName"
    Render-Policies "000000000000"
    Write-Log "Would create or verify: state bucket + protections, OIDC provider,"
    Write-Log "role $RoleName with trust and permission policies"
    if (-not $SkipGitHubVariables) {
        Write-Log "Would set GitHub environment '$Stage' variables:"
        Write-Log "  AWS_ROLE_ARN, AWS_REGION=$Region, TF_STATE_BUCKET=$StateBucket,"
        Write-Log "  DJANGO_SUPERUSER_USERNAME=$AdminUsername, DJANGO_SUPERUSER_EMAIL=$AdminEmail"
    }
    exit 0
}

Write-Log "Checking AWS identity"
try {
    Invoke-Aws sts get-caller-identity | Write-Host
} catch {
    $hint = if ($Profile) {
        "aws sso login --profile $Profile"
    } else {
        "aws sso login --profile <your-sso-profile>, then re-run with -Profile <your-sso-profile>"
    }
    throw "Could not read the AWS identity. If you use temporary SSO credentials, refresh them first: $hint"
}
$AccountId = (Invoke-Aws sts get-caller-identity `
    --query Account --output text).Trim()

if (-not $Yes) {
    Write-Host ""
    Write-Host "About to bootstrap stage '$Stage' in AWS account $AccountId"
    Write-Host "  Region:       $Region"
    Write-Host "  State bucket: $StateBucket"
    Write-Host "  Role:         $RoleName"
    Write-Host "  GitHub:       $GitHubOwner/$GitHubRepo (environment: $Stage)"
    $answer = Read-Host "Continue? [y/N]"
    if ($answer -notin @("y", "Y", "yes", "YES")) {
        Write-Host "Aborted, nothing created."
        exit 0
    }
}

# 1. Terraform state bucket
Write-Log "Creating state bucket $StateBucket (or verifying it is yours)"
$createArgs = @("s3api", "create-bucket", "--bucket", $StateBucket)
if ($Region -ne "us-east-1") {
    $createArgs += @("--create-bucket-configuration",
                     "LocationConstraint=$Region")
}
try {
    $createOutput = & aws @AwsArgs @createArgs 2>&1 | Out-String
} catch {
    # Windows PowerShell 5.1 turns native stderr into an error record
    # when ErrorActionPreference is Stop; the text is what matters.
    $createOutput = $_.Exception.Message
}
if ($LASTEXITCODE -ne 0) {
    if ($createOutput -match "BucketAlreadyOwnedByYou") {
        Write-Log "Bucket already owned by this account, continuing"
    } elseif ($createOutput -match "BucketAlreadyExists") {
        throw "Bucket name $StateBucket belongs to another account. Pick a different -StateBucket name and re-run."
    } else {
        throw "aws s3api create-bucket failed: $createOutput"
    }
}

$encryptionFile = Join-Path ([IO.Path]::GetTempPath()) `
    "bootstrap-encryption-$Stage.json"
'{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}' |
    Set-Content $encryptionFile

try {
    Write-Log "Applying state bucket protections"
    Invoke-Aws s3api put-bucket-versioning --bucket $StateBucket `
        --versioning-configuration Status=Enabled | Out-Null
    Invoke-Aws s3api put-bucket-encryption --bucket $StateBucket `
        --server-side-encryption-configuration "file://$encryptionFile" |
        Out-Null
    Invoke-Aws s3api put-public-access-block --bucket $StateBucket `
        --public-access-block-configuration `
        "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true" |
        Out-Null

    Write-Log "Verifying state bucket protections"
    Invoke-Aws s3api get-bucket-versioning --bucket $StateBucket | Write-Host
    Invoke-Aws s3api get-bucket-encryption --bucket $StateBucket | Write-Host
    Invoke-Aws s3api get-public-access-block --bucket $StateBucket | Write-Host
    Invoke-Aws s3api put-bucket-tagging --bucket $StateBucket `
        --tagging "TagSet=[{Key=Project,Value=django-lambda-function-url},{Key=Environment,Value=$Stage},{Key=ManagedBy,Value=bootstrap}]" |
        Out-Null
} finally {
    Remove-Item $encryptionFile -ErrorAction SilentlyContinue
}

# 2. GitHub OIDC provider and deploy role
Render-Policies $AccountId

$providerArn = "arn:aws:iam::${AccountId}:oidc-provider/token.actions.githubusercontent.com"
$existingProviders = Invoke-Aws iam list-open-id-connect-providers `
    --query "OpenIDConnectProviderList[].Arn" --output text
if ($existingProviders -match [regex]::Escape($providerArn)) {
    Write-Log "GitHub OIDC provider already exists"
} else {
    Write-Log "Creating GitHub OIDC provider"
    Invoke-Aws iam create-open-id-connect-provider `
        --url https://token.actions.githubusercontent.com `
        --client-id-list sts.amazonaws.com | Write-Host
}

try {
    try {
        & aws @AwsArgs iam get-role --role-name $RoleName 2>$null | Out-Null
    } catch {
        # Missing role is the expected path on a re-run.
    }
} catch {
    # Same Windows PowerShell 5.1 stderr behavior as above; a missing
    # role is the expected path here, checked through LASTEXITCODE.
}
if ($LASTEXITCODE -eq 0) {
    Write-Log "Role $RoleName already exists, updating its trust policy"
} else {
    Write-Log "Creating role $RoleName"
    Invoke-Aws iam create-role --role-name $RoleName `
        --assume-role-policy-document `
        "file://$OidcDir/trust-policy.rendered.json" | Out-Null
}
Invoke-Aws iam update-assume-role-policy --role-name $RoleName `
    --policy-document "file://$OidcDir/trust-policy.rendered.json" |
    Out-Null

Invoke-Aws iam tag-open-id-connect-provider `
    --open-id-connect-provider-arn $providerArn `
    --tags "Key=Project,Value=django-lambda-function-url" `
    "Key=Environment,Value=$Stage" "Key=ManagedBy,Value=bootstrap" |
    Out-Null
Invoke-Aws iam tag-role --role-name $RoleName `
    --tags "Key=Project,Value=django-lambda-function-url" `
    "Key=Environment,Value=$Stage" "Key=ManagedBy,Value=bootstrap" |
    Out-Null

Write-Log "Attaching permission policy to $RoleName"
Invoke-Aws iam put-role-policy --role-name $RoleName `
    --policy-name $RoleName `
    --policy-document "file://$OidcDir/permission-policy.rendered.json" |
    Out-Null

$RoleArn = (Invoke-Aws iam get-role --role-name $RoleName `
    --query Role.Arn --output text).Trim()
Write-Log "Role ARN: $RoleArn"
Invoke-Aws iam list-role-policies --role-name $RoleName | Write-Host

# 3. GitHub environment variables
if (-not $SkipGitHubVariables) {
    Write-Log "Creating GitHub environment '$Stage' and setting variables"
    & gh api -X PUT "repos/$GitHubOwner/$GitHubRepo/environments/$Stage" |
        Out-Null
    if ($LASTEXITCODE -ne 0) { throw "gh api create environment failed" }
    & gh variable set AWS_ROLE_ARN --env $Stage `
        --repo "$GitHubOwner/$GitHubRepo" --body $RoleArn
    if ($LASTEXITCODE -ne 0) { throw "gh variable set AWS_ROLE_ARN failed" }
    & gh variable set AWS_REGION --env $Stage `
        --repo "$GitHubOwner/$GitHubRepo" --body $Region
    if ($LASTEXITCODE -ne 0) { throw "gh variable set AWS_REGION failed" }
    & gh variable set TF_STATE_BUCKET --env $Stage `
        --repo "$GitHubOwner/$GitHubRepo" --body $StateBucket
    if ($LASTEXITCODE -ne 0) { throw "gh variable set TF_STATE_BUCKET failed" }
    & gh variable set DJANGO_SUPERUSER_USERNAME --env $Stage `
        --repo "$GitHubOwner/$GitHubRepo" --body $AdminUsername
    if ($LASTEXITCODE -ne 0) { throw "gh variable set DJANGO_SUPERUSER_USERNAME failed" }
    & gh variable set DJANGO_SUPERUSER_EMAIL --env $Stage `
        --repo "$GitHubOwner/$GitHubRepo" --body $AdminEmail
    if ($LASTEXITCODE -ne 0) { throw "gh variable set DJANGO_SUPERUSER_EMAIL failed" }
    & gh variable list --env $Stage --repo "$GitHubOwner/$GitHubRepo"
} else {
    Write-Log "Skipped GitHub variables. Set these in the '$Stage' environment:"
    Write-Log "  AWS_ROLE_ARN=$RoleArn"
    Write-Log "  AWS_REGION=$Region"
    Write-Log "  TF_STATE_BUCKET=$StateBucket"
    Write-Log "  DJANGO_SUPERUSER_USERNAME=$AdminUsername"
    Write-Log "  DJANGO_SUPERUSER_EMAIL=$AdminEmail"
}

Write-Log "Bootstrap complete for stage '$Stage'."
Write-Log "Next: run the Deploy workflow manually from the Actions tab,"
Write-Log "from the matching branch. The first deploy already"
Write-Log "serves traffic on its Function URL."
