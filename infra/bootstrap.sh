#!/usr/bin/env bash
# One-time bootstrap per environment: Terraform state bucket, GitHub
# OIDC provider and deploy role, and GitHub environment variables.
# Safe to re-run: existing resources are detected and updated in
# place. See README.md, "One-time setup per environment", and
# infra/github-oidc/README.md for what each step does and why.
set -euo pipefail

STAGE=""
REGION="us-east-1"
STATE_BUCKET=""
GITHUB_OWNER=""
GITHUB_REPO=""
PROFILE=""
ADMIN_USERNAME="site-owner"
ADMIN_EMAIL="owner@example.com"
SKIP_GITHUB_VARIABLES=0
DRY_RUN=0
ASSUME_YES=0
TEARDOWN=0
FORCE=0

usage() {
  cat <<'EOF'
Usage: infra/bootstrap.sh --stage staging|production \
  --state-bucket <globally-unique-name> \
  --github-owner <owner> --github-repo <repo> [options]

Options:
  --region <region>         AWS region (default: us-east-1)
  --profile <profile>       AWS CLI profile to use, for example an
                            SSO profile with temporary credentials
  --admin-username <name>   Django Admin username created on first
                            deploy (default: site-owner)
  --admin-email <email>     Django Admin email (default:
                            owner@example.com)
  --skip-github-variables   Do not create the GitHub environment or
                            set its variables with the GitHub CLI
  --dry-run                 Print the plan and render the policies,
                            without calling AWS or GitHub
  --yes                     Skip the confirmation prompt
  --teardown                Remove everything this script created
                            for the stage instead of creating it:
                            deploy role, OIDC provider, state
                            bucket with all versions, and the
                            GitHub environment. Run the Destroy
                            workflow first
  --force                   With --teardown, delete even if
                            Terraform state still tracks resources
  -h, --help                Show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --stage) STAGE="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --state-bucket) STATE_BUCKET="$2"; shift 2 ;;
    --github-owner) GITHUB_OWNER="$2"; shift 2 ;;
    --github-repo) GITHUB_REPO="$2"; shift 2 ;;
    --profile) PROFILE="$2"; shift 2 ;;
    --admin-username) ADMIN_USERNAME="$2"; shift 2 ;;
    --admin-email) ADMIN_EMAIL="$2"; shift 2 ;;
    --skip-github-variables) SKIP_GITHUB_VARIABLES=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --yes) ASSUME_YES=1; shift ;;
    --teardown) TEARDOWN=1; shift ;;
    --force) FORCE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

case "$STAGE" in
  staging|production) ;;
  *) echo "--stage must be staging or production" >&2; exit 2 ;;
esac
for value in STATE_BUCKET GITHUB_OWNER GITHUB_REPO; do
  if [ -z "${!value}" ]; then
    echo "Missing required value: $value (see --help)" >&2
    exit 2
  fi
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OIDC_DIR="$SCRIPT_DIR/github-oidc"
ROLE_NAME="django-lambda-deploy-$STAGE"
AWS_ARGS=(--region "$REGION")
if [ -n "$PROFILE" ]; then
  AWS_ARGS+=(--profile "$PROFILE")
fi



# Teardown mode: remove everything this script created.
if [ "$TEARDOWN" -eq 1 ]; then
  command -v aws >/dev/null || { echo "AWS CLI v2 is required" >&2; exit 1; }
  command -v gh >/dev/null || {
    echo "GitHub CLI (gh) is required (gh auth login)" >&2; exit 1; }
  ACCOUNT_ID="$(aws "${AWS_ARGS[@]}" sts get-caller-identity \
    --query Account --output text)"
  log "Teardown: account $ACCOUNT_ID | stage $STAGE | bucket $STATE_BUCKET"
  log "Deletes the deploy role, the OIDC provider, the state bucket"
  log "with all versions, and the '$STAGE' GitHub environment."
  if [ "$FORCE" -eq 0 ]; then
    MANAGED="$(aws "${AWS_ARGS[@]}" s3 cp \
      "s3://$STATE_BUCKET/$STAGE/terraform.tfstate" - 2>/dev/null \
      | grep -c '"mode": "managed"' || true)"
    if [ "${MANAGED:-0}" -gt 0 ]; then
      echo "Terraform state for '$STAGE' still tracks resources." >&2
      echo "Run the Destroy workflow first, or pass --force." >&2
      exit 1
    fi
  fi
  if [ "$ASSUME_YES" -eq 0 ]; then
    printf "Type the stage name (%s) to continue: " "$STAGE"
    read -r answer
    if [ "$answer" != "$STAGE" ]; then
      echo "Aborted, nothing deleted."
      exit 0
    fi
  fi
  if aws "${AWS_ARGS[@]}" iam get-role --role-name "$ROLE_NAME" \
      >/dev/null 2>&1; then
    log "Deleting role $ROLE_NAME"
    aws "${AWS_ARGS[@]}" iam delete-role-policy \
      --role-name "$ROLE_NAME" --policy-name "$ROLE_NAME" || true
    aws "${AWS_ARGS[@]}" iam delete-role --role-name "$ROLE_NAME"
  else
    log "Role $ROLE_NAME already gone"
  fi
  PROVIDER_ARN="arn:aws:iam::$ACCOUNT_ID:oidc-provider/token.actions.githubusercontent.com"
  if aws "${AWS_ARGS[@]}" iam get-open-id-connect-provider \
      --open-id-connect-provider-arn "$PROVIDER_ARN" >/dev/null 2>&1; then
    log "Deleting GitHub OIDC provider"
    aws "${AWS_ARGS[@]}" iam delete-open-id-connect-provider \
      --open-id-connect-provider-arn "$PROVIDER_ARN" || \
      log "Could not delete the OIDC provider; it may be shared. Left in place."
  else
    log "OIDC provider already gone"
  fi
  if aws "${AWS_ARGS[@]}" s3api head-bucket \
      --bucket "$STATE_BUCKET" >/dev/null 2>&1; then
    log "Emptying and deleting state bucket $STATE_BUCKET"
    for FIELD in Versions DeleteMarkers; do
      while :; do
        OBJECTS="$(aws "${AWS_ARGS[@]}" s3api list-object-versions \
          --bucket "$STATE_BUCKET" --max-keys 500 \
          --query "$FIELD[].{Key:Key,VersionId:VersionId}" \
          --output json)"
        case "$OBJECTS" in
          *'"Key"'*) ;;
          *) break ;;
        esac
        TMP_FILE="$(mktemp)"
        printf '{"Objects": %s, "Quiet": true}' "$OBJECTS" > "$TMP_FILE"
        aws "${AWS_ARGS[@]}" s3api delete-objects \
          --bucket "$STATE_BUCKET" --delete "file://$TMP_FILE" >/dev/null
        rm -f "$TMP_FILE"
      done
    done
    aws "${AWS_ARGS[@]}" s3api delete-bucket --bucket "$STATE_BUCKET"
  else
    log "State bucket already gone"
  fi
  log "Deleting GitHub environment '$STAGE'"
  gh api -X DELETE \
    "repos/$GITHUB_OWNER/$GITHUB_REPO/environments/$STAGE" || \
    log "GitHub environment already gone or not deletable; check by hand."
  log "Bootstrap teardown complete for stage '$STAGE'."
  exit 0
fi

# A dry run calls neither AWS nor GitHub, so it must work on a
# machine without the CLIs installed; it only renders the policies.
if [ "$DRY_RUN" -eq 0 ]; then
  command -v aws >/dev/null || {
    echo "AWS CLI v2 is required (https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)" >&2
    exit 1
  }
  if [ "$SKIP_GITHUB_VARIABLES" -eq 0 ]; then
    command -v gh >/dev/null || {
      echo "GitHub CLI (gh) is required (https://cli.github.com, then gh auth login), or pass --skip-github-variables" >&2
      exit 1
    }
  fi
fi


log() { echo "[bootstrap] $*"; }

render_policies() {
  local account_id="$1"
  local name
  for name in trust-policy permission-policy; do
    sed -e "s/<ACCOUNT_ID>/$account_id/g" \
        -e "s/<REGION>/$REGION/g" \
        -e "s/<STAGE>/$STAGE/g" \
        -e "s/<STATE_BUCKET>/$STATE_BUCKET/g" \
        -e "s/<GITHUB_OWNER>/$GITHUB_OWNER/g" \
        -e "s/<GITHUB_REPO>/$GITHUB_REPO/g" \
        "$OIDC_DIR/$name.json" > "$OIDC_DIR/$name.rendered.json"
    if grep -q "<[A-Z_]*>" "$OIDC_DIR/$name.rendered.json"; then
      echo "Placeholder left in $name.rendered.json" >&2
      exit 1
    fi
  done
  log "Rendered policies in infra/github-oidc/*.rendered.json (gitignored)"
}

if [ "$DRY_RUN" -eq 1 ]; then
  log "Dry run: no AWS or GitHub calls will be made"
  log "Stage: $STAGE | Region: $REGION | State bucket: $STATE_BUCKET"
  log "GitHub: $GITHUB_OWNER/$GITHUB_REPO | Role: $ROLE_NAME"
  render_policies "000000000000"
  log "Would create or verify: state bucket + protections, OIDC provider,"
  log "role $ROLE_NAME with trust and permission policies"
  if [ "$SKIP_GITHUB_VARIABLES" -eq 0 ]; then
    log "Would set GitHub environment '$STAGE' variables:"
    log "  AWS_ROLE_ARN, AWS_REGION=$REGION, TF_STATE_BUCKET=$STATE_BUCKET,"
    log "  DJANGO_SUPERUSER_USERNAME=$ADMIN_USERNAME, DJANGO_SUPERUSER_EMAIL=$ADMIN_EMAIL"
  fi
  exit 0
fi

log "Checking AWS identity"
if ! aws "${AWS_ARGS[@]}" sts get-caller-identity; then
  echo "Could not read the AWS identity. If you use temporary SSO" >&2
  echo "credentials, refresh them first, for example:" >&2
  if [ -n "$PROFILE" ]; then
    echo "  aws sso login --profile $PROFILE" >&2
  else
    echo "  aws sso login --profile <your-sso-profile>" >&2
    echo "then re-run with --profile <your-sso-profile>." >&2
  fi
  exit 1
fi
ACCOUNT_ID="$(aws "${AWS_ARGS[@]}" sts get-caller-identity \
  --query Account --output text)"

if [ "$ASSUME_YES" -eq 0 ]; then
  echo
  echo "About to bootstrap stage '$STAGE' in AWS account $ACCOUNT_ID"
  echo "  Region:       $REGION"
  echo "  State bucket: $STATE_BUCKET"
  echo "  Role:         $ROLE_NAME"
  echo "  GitHub:       $GITHUB_OWNER/$GITHUB_REPO (environment: $STAGE)"
  printf "Continue? [y/N] "
  read -r answer
  case "$answer" in
    y|Y|yes|YES) ;;
    *) echo "Aborted, nothing created."; exit 0 ;;
  esac
fi

# 1. Terraform state bucket
log "Creating state bucket $STATE_BUCKET (or verifying it is yours)"
CREATE_ARGS=(s3api create-bucket --bucket "$STATE_BUCKET")
if [ "$REGION" != "us-east-1" ]; then
  CREATE_ARGS+=(--create-bucket-configuration "LocationConstraint=$REGION")
fi
if ! create_output="$(aws "${AWS_ARGS[@]}" "${CREATE_ARGS[@]}" 2>&1)"; then
  case "$create_output" in
    *BucketAlreadyOwnedByYou*)
      log "Bucket already owned by this account, continuing" ;;
    *BucketAlreadyExists*)
      echo "Bucket name $STATE_BUCKET belongs to another account." >&2
      echo "Pick a different --state-bucket name and re-run." >&2
      exit 1 ;;
    *)
      echo "$create_output" >&2
      exit 1 ;;
  esac
fi

ENCRYPTION_FILE="$(mktemp)"
trap 'rm -f "$ENCRYPTION_FILE"' EXIT
cat > "$ENCRYPTION_FILE" <<'EOF'
{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}
EOF

log "Applying state bucket protections"
aws "${AWS_ARGS[@]}" s3api put-bucket-versioning \
  --bucket "$STATE_BUCKET" --versioning-configuration Status=Enabled
aws "${AWS_ARGS[@]}" s3api put-bucket-encryption \
  --bucket "$STATE_BUCKET" \
  --server-side-encryption-configuration "file://$ENCRYPTION_FILE"
aws "${AWS_ARGS[@]}" s3api put-public-access-block \
  --bucket "$STATE_BUCKET" \
  --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

log "Verifying state bucket protections"
aws "${AWS_ARGS[@]}" s3api get-bucket-versioning --bucket "$STATE_BUCKET"
aws "${AWS_ARGS[@]}" s3api get-bucket-encryption --bucket "$STATE_BUCKET"
aws "${AWS_ARGS[@]}" s3api get-public-access-block --bucket "$STATE_BUCKET"
aws "${AWS_ARGS[@]}" s3api put-bucket-tagging --bucket "$STATE_BUCKET" \
  --tagging "TagSet=[{Key=Project,Value=django-lambda-function-url},{Key=Environment,Value=$STAGE},{Key=ManagedBy,Value=bootstrap}]"

# 2. GitHub OIDC provider and deploy role
render_policies "$ACCOUNT_ID"

PROVIDER_ARN="arn:aws:iam::$ACCOUNT_ID:oidc-provider/token.actions.githubusercontent.com"
EXISTING_PROVIDERS="$(aws "${AWS_ARGS[@]}" iam list-open-id-connect-providers \
  --query 'OpenIDConnectProviderList[].Arn' --output text)"
case "$EXISTING_PROVIDERS" in
  *"$PROVIDER_ARN"*)
    log "GitHub OIDC provider already exists" ;;
  *)
    log "Creating GitHub OIDC provider"
    aws "${AWS_ARGS[@]}" iam create-open-id-connect-provider \
      --url https://token.actions.githubusercontent.com \
      --client-id-list sts.amazonaws.com ;;
esac

if aws "${AWS_ARGS[@]}" iam get-role --role-name "$ROLE_NAME" \
    >/dev/null 2>&1; then
  log "Role $ROLE_NAME already exists, updating its trust policy"
else
  log "Creating role $ROLE_NAME"
  aws "${AWS_ARGS[@]}" iam create-role --role-name "$ROLE_NAME" \
    --assume-role-policy-document \
    "file://$OIDC_DIR/trust-policy.rendered.json" >/dev/null
fi
aws "${AWS_ARGS[@]}" iam update-assume-role-policy \
  --role-name "$ROLE_NAME" \
  --policy-document "file://$OIDC_DIR/trust-policy.rendered.json"

aws "${AWS_ARGS[@]}" iam tag-open-id-connect-provider \
  --open-id-connect-provider-arn "$PROVIDER_ARN" \
  --tags Key=Project,Value=django-lambda-function-url \
  Key=Environment,Value="$STAGE" Key=ManagedBy,Value=bootstrap
aws "${AWS_ARGS[@]}" iam tag-role --role-name "$ROLE_NAME" \
  --tags Key=Project,Value=django-lambda-function-url \
  Key=Environment,Value="$STAGE" Key=ManagedBy,Value=bootstrap

log "Attaching permission policy to $ROLE_NAME"
aws "${AWS_ARGS[@]}" iam put-role-policy --role-name "$ROLE_NAME" \
  --policy-name "$ROLE_NAME" \
  --policy-document "file://$OIDC_DIR/permission-policy.rendered.json"

ROLE_ARN="$(aws "${AWS_ARGS[@]}" iam get-role --role-name "$ROLE_NAME" \
  --query Role.Arn --output text)"
log "Role ARN: $ROLE_ARN"
aws "${AWS_ARGS[@]}" iam list-role-policies --role-name "$ROLE_NAME"

# 3. GitHub environment variables
if [ "$SKIP_GITHUB_VARIABLES" -eq 0 ]; then
  log "Creating GitHub environment '$STAGE' and setting variables"
  gh api -X PUT "repos/$GITHUB_OWNER/$GITHUB_REPO/environments/$STAGE" \
    >/dev/null
  gh variable set AWS_ROLE_ARN --env "$STAGE" \
    --repo "$GITHUB_OWNER/$GITHUB_REPO" --body "$ROLE_ARN"
  gh variable set AWS_REGION --env "$STAGE" \
    --repo "$GITHUB_OWNER/$GITHUB_REPO" --body "$REGION"
  gh variable set TF_STATE_BUCKET --env "$STAGE" \
    --repo "$GITHUB_OWNER/$GITHUB_REPO" --body "$STATE_BUCKET"
  gh variable set DJANGO_SUPERUSER_USERNAME --env "$STAGE" \
    --repo "$GITHUB_OWNER/$GITHUB_REPO" --body "$ADMIN_USERNAME"
  gh variable set DJANGO_SUPERUSER_EMAIL --env "$STAGE" \
    --repo "$GITHUB_OWNER/$GITHUB_REPO" --body "$ADMIN_EMAIL"
  gh variable list --env "$STAGE" --repo "$GITHUB_OWNER/$GITHUB_REPO"
else
  log "Skipped GitHub variables. Set these in the '$STAGE' environment:"
  log "  AWS_ROLE_ARN=$ROLE_ARN"
  log "  AWS_REGION=$REGION"
  log "  TF_STATE_BUCKET=$STATE_BUCKET"
  log "  DJANGO_SUPERUSER_USERNAME=$ADMIN_USERNAME"
  log "  DJANGO_SUPERUSER_EMAIL=$ADMIN_EMAIL"
fi

log "Bootstrap complete for stage '$STAGE'."
log "Next: run the Deploy workflow manually from the Actions tab,"
log "from the matching branch. The first deploy already"
log "serves traffic on its Function URL."
