# Optional local harness (Floci emulator)

This directory contains an optional integration harness that runs the
whole template against [Floci](https://floci.io), a local AWS
emulator, on your own machine. It is **not** part of the deploy path:
nothing in `infra/`, `serverless.yml`, or the GitHub workflows
depends on it, it is not a required CI job, and deleting this
directory removes it completely.

One run:

1. starts Floci (`floci/floci:2.6.0`, exact version pinned in
   `compose.yaml`) published only on `127.0.0.1:4566`;
2. applies the staging and production Terraform environments against
   the emulator, from disposable copies under `local/.work` with
   local state and endpoint overrides;
3. pre-resolves every `${ssm:...}` parameter itself through the AWS
   CLI pinned to the loopback endpoint, rewrites only the disposable
   copy to `${env:FLOCI_SSM_...}` placeholders (StringList parameters
   such as `subnetIds` become YAML lists of placeholders), and passes
   the values only in the Serverless child process environment;
4. installs `serverless-localstack@1.4.0` with `npm install
   --no-save` only inside the disposable copy, enables it first in
   the copy's plugin list for staging and production with
   `autostart: false`, and verifies with a captured `sls print`
   preflight that it reconfigured every Serverless AWS client to
   `127.0.0.1:4566` before any deploy, package, or remove command;
5. deploys both container functions with Serverless Framework,
   including the two-step `ALLOWED_HOSTS` redeploy with the
   discovered Function URL host;
6. runs `migrate` (plus `collectstatic` in production) and
   `createsuperuser` through direct Lambda invocation;
7. calls each Function URL: hello view, Admin login, and an image
   upload through the Admin, verified afterwards in emulated S3;
8. tears everything down (`sls remove`, `terraform destroy`,
   `docker compose down -v`). The run log stays at
   `local/.work/harness.log`.

## Prerequisites

- Docker with a working daemon (Docker Desktop on Windows). Floci
  runs Lambda and RDS as real Docker containers through the host
  Docker socket, so this harness needs a machine where Docker
  actually executes containers. The first run pulls images and
  builds both function images, so it needs network access and takes
  a while.
- Terraform `>= 1.11.0, < 2.0.0`
- Node.js 22 LTS and npm
- Python 3.11+
- AWS CLI v2

The harness checks these versions first and stops with a clear
message if something is missing.

## Run it

Windows (PowerShell, from the repository root):

```powershell
.\local\run.ps1
```

macOS / Linux:

```bash
./local/run.sh
```

Useful variants:

```powershell
.\local\run.ps1 -Keep      # leave Floci running for inspection
.\local\run.ps1 -Teardown  # tear down a previous -Keep run
```

```bash
./local/run.sh --keep
./local/run.sh --teardown
```

A successful run ends with `All harness checks passed for staging
and production.` followed by the teardown lines. If a stage fails,
the harness still tears down (unless `-Keep`/`--keep` was given) and
prints the failing command; the full log is in
`local/.work/harness.log`.

## Safety: it cannot talk to real AWS

- The endpoint is hard-coded to `http://127.0.0.1:4566` and Floci is
  published on loopback only.
- Credentials are the fake pair `test`/`test` everywhere: Compose,
  Terraform provider override, Serverless, and the AWS CLI calls.
- Before any call, the harness aborts if an inherited
  `AWS_ENDPOINT_URL*` variable points anywhere else, and every child
  process runs with a sanitized environment: host AWS profiles,
  session tokens, and config files are removed or pointed at
  nonexistent paths, so real credentials cannot leak in.
- After Floci starts, the harness verifies the emulated account id
  is `000000000000` before applying anything.
- Terraform runs from disposable copies with local state; the real
  S3 backend in `infra/*/backend.tf` is deleted from the copy and
  never touched. The real `serverless.yml`, `package.json`, and
  `package-lock.json` are never edited either; the redirect plugin,
  its configuration, and the `${env:FLOCI_SSM_...}` placeholders
  exist only in the copy, and the harness verifies the package files
  are byte-identical after the `--no-save` plugin install.
- Serverless Framework v3 has no supported `provider.endpoint`
  setting and its AWS clients ignore `AWS_ENDPOINT_URL`. Earlier
  harness versions proved both halves the hard way: first the
  `${ssm:...}` resolver, then the deploy/remove clients, sent the
  fake `test`/`test` credentials to real AWS, which rejected them
  (`The security token included in the request is invalid`) and
  changed nothing, but broke the loopback-only promise. The harness
  now removes every `${ssm:...}` reference from the copy, installs
  `serverless-localstack@1.4.0` only in the copy with
  `autostart: false` (redirect only: no LocalStack container and no
  auth token), refuses to run `sls` unless that exact plugin and
  loopback configuration are present, and runs a captured
  `sls print` preflight before every Serverless command to prove
  the endpoints were reconfigured. Parameter values travel only in
  the Serverless child environment; the metadata saved under
  `local/.work` contains names, types and StringList counts, never
  values, and captured SSM/`sls print` output is not written to
  `harness.log`.
- While a run is up (including `-Keep`), treat `local/.work` as
  sensitive: generated Serverless artifacts and Terraform state there
  can contain the emulator secrets. A successful teardown removes
  those artifacts and state files; the log stays.

One deliberate emulator workaround lives in the disposable copy: if
a `parameter_group_name` ever appears in the production Terraform,
the harness strips it from the copy before applying, because Floci
does not seed the default RDS parameter groups. The template
currently does not set one, and production Terraform is never
modified for the emulator.

Docker socket warning: mounting `/var/run/docker.sock` gives the
Floci container control over your Docker daemon. That is how Lambda
and RDS containers are launched. Only run this harness on a machine
you trust, with code you trust, exactly like any other local
emulator setup.

## What this proves / what this does not prove

| Proves (against the emulator) | Does not prove |
| --- | --- |
| Both Terraform environments apply end to end, including VPC, security groups, EFS access point, RDS PostgreSQL 17, S3, IAM roles, SSM parameters, and CloudFront resources as API objects | Real AWS networking behavior: VPC routing, security group enforcement, EFS over NFS, or RDS managed behavior, backups, and failover |
| Terraform-created SSM parameters exist with the expected names and types, the harness reads them from emulated SSM, and Serverless, redirected to the emulator by the harness-only plugin in the disposable copy, builds and pushes both container images to emulated ECR and deploys both functions with Function URLs using those values | Serverless Framework's own `${ssm:...}` variable resolver: the harness deliberately bypasses it in the emulator because v3 does not redirect it to a custom endpoint, so that resolver is only proven by a real deploy. Also not proven: real ECR/Lambda image pull behavior, cold starts, or Lambda service limits and quotas |
| The container entry point answers HTTP through a Function URL, runs allowlisted management commands, and Django boots with the injected environment | Public Function URL behavior: TLS, the real `*.lambda-url.*.on.aws` host, and AWS-side request handling |
| Migrations run against staging SQLite on the emulated EFS mount and production PostgreSQL in a container | SQLite-on-EFS locking under real parallel traffic, or production database performance |
| Admin login works with the Terraform-generated superuser, and an image upload through the Admin lands in emulated S3 through the execution role | Real IAM policy enforcement, CloudFront delivery and caching of static/media files, or S3 behavior beyond the emulator's implementation |
| The two-step `ALLOWED_HOSTS` first-deploy flow works as documented | Costs, deploy time, or behavior in a real AWS account; a real first deploy is still the deciding test |

Treat a green harness run as strong local evidence that the template
wiring is coherent, not as a substitute for one real deploy in a
sandbox account before relying on it.

## Troubleshooting

- **`127.0.0.1:4566 is already in use`** — another emulator or a
  previous `-Keep` run is up. Run `.\local\run.ps1 -Teardown` (or
  `./local/run.sh --teardown`), or stop the other process.
- **`Docker daemon is not reachable`** — start Docker Desktop and
  wait until it reports running, then re-run.
- **Terraform or Node version errors** — the harness enforces
  Terraform `>= 1.11.0, < 2.0.0` and Node 22 LTS, matching the
  template. Check `terraform version` and `node --version`; on
  Windows, an old Chocolatey Terraform can shadow a newer install
  on `PATH`.
- **First run is slow** — expected: image pulls, both Docker builds
  (including the test suite inside the build), Terraform provider
  downloads, and the production RDS container start.
- **A stage fails mid-run** — read the failing command in the
  console output and the tail of `local/.work/harness.log`. Re-run
  with `-Keep`/`--keep` to inspect Floci state
  (`docker compose -f local/compose.yaml logs`) before tearing
  down.
- **`The security token included in the request is invalid` during
  deploy or remove, or an `unrecognized property 'endpoint'`
  warning** — an old harness version relied on the unsupported
  `provider.endpoint` setting, so Serverless clients bypassed the
  emulator. Update to a harness version that logs `Installing
  serverless-localstack 1.4.0 in the disposable copy only` and
  `Serverless redirect preflight ok for staging (Floci loopback)`
  before deploying, tear down any previous run, and re-run. The
  fake credentials are rejected by real AWS, so this error does not
  mean anything was changed there.
- **Emulator quirks** — Floci is pinned to `2.6.0` because Lambda,
  RDS, ECR, and Function URL behavior is version-sensitive. If a
  failure looks like an emulator limitation rather than a template
  bug, record what was not proven instead of changing the template
  architecture for the emulator.
