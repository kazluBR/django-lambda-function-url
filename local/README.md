# Optional local harness (Floci emulator)

This directory contains an optional integration harness that runs the
whole template against [Floci](https://floci.io), a local AWS
emulator, on your own machine. It is **not** part of the deploy path:
nothing in `infra/`, `serverless.yml`, or the GitHub workflows
depends on it, it is not a required CI job, and deleting this
directory removes it completely.

One run:

1. fast-cleans any previous disposable harness environment (see
   below), then starts Floci (`floci/floci:2.6.0`, exact version
   pinned in `compose.yaml`) published only on loopback
   (`127.0.0.1:4566`);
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
5. deploys both container functions with Serverless Framework, once
   each: no host is injected, so the regional `ALLOWED_HOSTS`
   wildcard must already accept the Function URL host, exactly like
   the first real deploy. Floci generates hosts ending in
   `.lambda-url.<region>.floci` instead of `.on.aws`, so the
   disposable copy swaps only that suffix in the settings; the
   harness asserts the host shape and the checks below prove Django
   answers on it with no redeploy;
6. runs `migrate` (plus `collectstatic` in production) and
   `createsuperuser` through direct Lambda invocation;
7. calls each Function URL: hello view, Admin login, and an image
   upload through the Admin, verified afterwards in emulated S3;
8. leaves Floci, staging, and production running for manual testing
   (keep is the default, including after a failure), starts loopback
   browser proxies (staging `http://127.0.0.1:8000/admin/`,
   production `http://127.0.0.1:8001/admin/`), prints an access
   summary for both environments, and stays up until you clean it
   up or re-run. Cleanup is fast by default: `docker compose down
   -v`, Floci sidecar containers, the harness network, and
   `local/.work` (the log stays). A plain re-run fast-cleans the
   previous environment first, `-Teardown` / `--teardown`
   fast-cleans without running, and `-NoKeep` / `--no-keep`
   fast-cleans at the end of the run. `-FullTeardown` /
   `--full-teardown` additionally runs `sls remove`, empties each
   stage bucket (uploaded media in both stages, collectstatic
   output in production) and runs `terraform destroy` before the
   fast cleanup, so a non-empty bucket cannot block the destroy
   with `BucketNotEmpty`; that destroy path
   is opt-in because it is slow and has hung inside the emulator
   (a data-source read and a subnet destroy, each around ten
   minutes), while the emulator state it destroys is disposable
   anyway. The run log stays at `local/.work/harness.log`.

Floci is configured with path-style ECR URIs
(`FLOCI_SERVICES_ECR_URI_STYLE=path`, so image references look like
`localhost:4566/<account>/<region>/<repo>`). The default hostname
style (`*.dkr.ecr.<region>.localhost`) does not resolve on Windows
Docker Desktop, which made `docker push` fail with `no such host`
before reaching the emulator. No insecure-registry configuration or
hosts-file entry is needed.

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

Keep is the default: a plain run leaves both environments up for
manual testing, and a failed run also stays up for inspection.
Useful variants:

```powershell
.\local\run.ps1               # run and keep both environments up
.\local\run.ps1 -NoKeep       # run, then fast-clean everything
.\local\run.ps1 -Teardown     # fast-clean a previous kept run
.\local\run.ps1 -FullTeardown # sls remove + terraform destroy,
                               # then fast cleanup (opt-in)
.\local\run.ps1 -AdminPassword staging
                               # print staging Admin credentials
.\local\run.ps1 -AdminPassword production
                               # print production Admin credentials
```

```bash
./local/run.sh                 # run and keep both environments up
./local/run.sh --no-keep       # run, then fast-clean everything
./local/run.sh --teardown      # fast-clean a previous kept run
./local/run.sh --full-teardown # destroy path, then fast cleanup
./local/run.sh --admin-password staging    # Admin credentials
./local/run.sh --admin-password production # Admin credentials
```

A successful run ends with `All harness checks passed for staging
and production.` followed by a manual-access summary (hello and
Admin URLs, Admin username, and the quick command that prints
that stage's password; the password itself is not printed by a
run). Re-running needs no manual
teardown: a plain run fast-cleans the previous disposable
environment first. If a stage fails, the failing command
is printed and the full log is in `local/.work/harness.log`. The
final `[floci-harness] FAILED: ...` reason is written into that log
as well as to stderr, including unexpected exceptions, so sending
`harness.log` is enough to report a failure; terminal scrollback is
not required. Function URL checks log each sub-step and HTTP status
(hello, Admin login page, Admin login POST, Admin add page, upload
POST) with cookie names only, and failure snippets scrub passwords,
cookies, CSRF tokens, resolved SSM values, and form values. The
Function URL client follows redirects like a browser (up to five
hops, cookies preserved, each hop logged with a scrubbed Location)
and refuses redirects to any host other than the emulated Function
URL host, so path or scheme normalization by Django or the emulator
does not fail the checks, while the harness still cannot be led off
the loopback emulator.

## Manual testing while a run is kept

Both environments live in the same Floci instance at
`http://127.0.0.1:4566`, as separate functions, databases, buckets,
and SSM parameters. The harness prints each environment's Function
URL at the end of the run; you can also read them back at any time.

For browser access, the harness starts a loopback reverse proxy
per stage once its Function URL host is known: staging at
`http://127.0.0.1:8000/admin/`, production at
`http://127.0.0.1:8001/admin/`. Each proxy (stdlib-only
`local/browser_proxy.py` in a pinned Python image, Compose profile
`browser`) injects the Function URL host in `Host` plus
`X-Forwarded-Proto: https`, rewrites `Origin`/`Referer` to the
emulated HTTPS origin for Django's CSRF checks, and forwards
method, body, cookies, and redirects to Floci. The proxies persist
while the run is kept and are removed by cleanup. If a proxy port
is already in use the harness warns and continues; manual access
then stays curl-only. The emulated Function URL hostname itself
may not resolve in a browser and has no local TLS termination, so
opening it directly is not the reliable path; the curl examples
below send the same headers by hand, exactly like the harness.

Production statics and media live behind the emulated CloudFront
domain (`STATIC_URL`/`MEDIA_URL`), which serves nothing locally,
so the production proxy additionally rewrites those CloudFront
URLs in HTML responses to loopback paths and serves `/static/`
and `/media/` objects straight from the emulated S3 bucket. That
keeps the production Admin styled and uploaded media visible in
the browser. It is a manual-testing convenience only: CloudFront
delivery and caching are not proven by the harness, only by a
real deploy. Staging statics come from WhiteNoise inside the
function, but staging media previews are signed S3 URLs against
the emulator endpoint host (`http://floci:4566/...`), which a
browser cannot resolve, so the staging proxy likewise rewrites
those signed media URLs in HTML to loopback paths (signed query
stripped) and serves `/media/` from the emulated bucket. The
preview then renders through the proxy; that proves the object
is in emulated S3, not that a signed URL host would resolve
outside the Compose network.

Manual image uploads through the browser work for real PNG/JPG
files, through a harness-only transport workaround: Floci corrupts
binary multipart bodies in the Function URL event, so the browser
proxy base64-encodes each file part (marked `X-Floci-Base64`) and
the disposable-copy entry point reconstructs the original bytes
before Django. The automated upload check sends a binary PNG the
same way. That simulates binary transport; it does not prove
Floci's own binary handling, and a direct binary curl to Floci
(bypassing the proxy) is still corrupted. A real Function URL
base64-preserves binary bodies; only a real deploy proves that.

Serverless Framework names each function
`<service>-<stage>-<function key>`, so this template deploys
`django-lambda-staging-app` and `django-lambda-production-app`
(service `django-lambda`, function key `app` in `serverless.yml`).
The harness derives those names from `serverless.yml` instead of
hard-coding them.

PowerShell, from the repository root:

```powershell
# Fake credentials, emulator endpoint only. Never use real ones here.
$env:AWS_ACCESS_KEY_ID = "test"
$env:AWS_SECRET_ACCESS_KEY = "test"
$env:AWS_DEFAULT_REGION = "us-east-1"
$endpoint = "http://127.0.0.1:4566"

# Function URLs for both environments
foreach ($stage in "staging", "production") {
    $url = aws --endpoint-url $endpoint lambda get-function-url-config `
        --function-name "django-lambda-$stage-app" `
        --query FunctionUrl --output text
    "$stage hello: $url"
    "$stage Admin: $($url.TrimEnd('/'))/admin/"
}

# Hello view through the emulated Function URL (staging example).
# Replace the host with the one printed for the stage you want.
$stagingUrl = aws --endpoint-url $endpoint lambda get-function-url-config `
    --function-name "django-lambda-staging-app" `
    --query FunctionUrl --output text
$stagingHost = ([uri]$stagingUrl).Host
curl.exe -i -H "Host: ${stagingHost}:4566" `
    -H "X-Forwarded-Proto: https" http://127.0.0.1:4566/
curl.exe -i -H "Host: ${stagingHost}:4566" `
    -H "X-Forwarded-Proto: https" http://127.0.0.1:4566/admin/login/

# Same with Invoke-WebRequest
Invoke-WebRequest -Uri "http://127.0.0.1:4566/" -Headers @{
    Host = "${stagingHost}:4566"
    "X-Forwarded-Proto" = "https"
}
```

Admin credentials: use the quick command, which reads emulated
SSM over the loopback endpoint with the fake credentials, prints
the username and password, and on Windows also copies the
password to the clipboard. It does not start or clean anything,
and fails clearly if no harness run is kept up:

```powershell
.\local\run.ps1 -AdminPassword staging
.\local\run.ps1 -AdminPassword production
```

```bash
./local/run.sh --admin-password staging
./local/run.sh --admin-password production
```

The password is printed to your terminal only, never written to
`harness.log`. These are emulator-only credentials generated by
Terraform for the disposable run.

Inspecting the emulator with the AWS CLI (same fake credentials
and endpoint as above):

```powershell
aws --endpoint-url $endpoint lambda list-functions `
    --query "Functions[].FunctionName" --output table
aws --endpoint-url $endpoint ssm get-parameters-by-path `
    --path /staging --query "Parameters[].Name" --output table
aws --endpoint-url $endpoint s3 ls
```

Containers and logs:

```powershell
docker ps
docker compose -f local/compose.yaml logs -f
docker ps --filter network=django-lambda-floci_default
```

When you are done, fast-clean everything, or just re-run (a plain
run fast-cleans the previous environment first):

```powershell
.\local\run.ps1 -Teardown
.\local\run.ps1
```

## Safety: it cannot talk to real AWS

- The endpoint is hard-coded to `http://127.0.0.1:4566` and Floci
  (plus the browser proxies on 8000/8001) is published on loopback
  only. The RDS proxy range (7001-7099) is deliberately not
  published on the host: only the Lambda container needs it, over
  the Compose network, and publishing the whole range fails on
  Windows, where parts of it fall in Hyper-V excluded port ranges
  and cannot be bound at all.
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
- While a run is up (including a kept run), treat `local/.work` as
  sensitive: generated Serverless artifacts and Terraform state there
  can contain the emulator secrets. Fast cleanup (and therefore
  every re-run) wipes `local/.work` except the log.

Two deliberate emulator workarounds live in the disposable copy.
If a `parameter_group_name` ever appears in the production
Terraform, the harness strips it from the copy before applying,
because Floci does not seed the default RDS parameter groups. The
template currently does not set one, and production Terraform is
never modified for the emulator.

Floci's Function URL event also strips the trailing slash from the
request path: `GET /admin/login/` reaches Django as
`PATH_INFO=/admin/login`, so the Admin catch-all redirects to the
login page with `next` pointing at itself and loops. A real AWS
Function URL preserves the slash. The harness therefore writes a
small `floci_entrypoint.py` wrapper into the disposable app copy
and points only the copied Dockerfiles' `CMD` at it; the wrapper
restores the trailing slash on HTTP event paths (file-like paths
such as static assets are left untouched) and delegates to the real
`django_lambda.entrypoint.handler`. The same wrapper reconstructs
multipart file parts that the harness client and browser proxy
base64-encoded (marked `X-Floci-Base64`) because Floci corrupts
binary multipart bodies; that simulates binary transport without
proving Floci's own handling. Management-command invocations are
unaffected, and the real Dockerfiles, `serverless.yml`, and entry
point are verified byte-identical after preparing the copy.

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
| The container entry point answers HTTP through a Function URL, runs allowlisted management commands, and Django boots with the injected environment | Public Function URL behavior: TLS, the real `*.lambda-url.*.on.aws` host, AWS-side request handling, and real path preservation (Floci strips the trailing slash from event paths, so the disposable copy restores it with a harness-only wrapper; that does not prove a real Function URL preserves paths, only that Django behaves once the path is intact) |
| Migrations run against staging SQLite on the emulated EFS mount and production PostgreSQL in a container (Floci proxies RDS on a 7001-7099 port, not 5432, so the harness advertises the Compose hostname `floci` as the RDS endpoint host, discovers the proxy port from `DescribeDBInstances`, and injects it as `DB_PORT` into the disposable copy only) | SQLite-on-EFS locking under real parallel traffic, production database performance, or real RDS endpoint/port behavior (a real RDS endpoint serves 5432; the proxy port is emulator-only) |
| Admin login works with the Terraform-generated superuser, and an image upload through the Admin lands in emulated S3 (the disposable copy pins the function environment to the reachable emulator endpoint `http://floci:4566` with fake credentials and path-style S3 addressing, because `127.0.0.1` inside a Lambda container is the container itself; production `collectstatic` uses the same copy-only path). The upload check sends a binary PNG whose file part travels base64-encoded (marked `X-Floci-Base64`) from the harness client and browser proxy, reconstructed by the disposable-copy entry point because Floci corrupts binary multipart bodies; the object listing in emulated S3 remains the decisive proof | Binary request bodies through a Function URL (the emulated one corrupts them, so binary transport is simulated by the proxy/harness marking plus wrapper reconstruction, and direct binary curl to Floci is still corrupted; a real Function URL base64-preserves binary bodies, but that is only proven by a real deploy), real IAM policy enforcement or execution-role credential behavior, CloudFront delivery and caching of static/media files (the browser proxies rewrite emulated CloudFront URLs (production) and signed emulator-endpoint media URLs (staging) and serve the bucket objects locally for manual testing; that proves the objects are in emulated S3, not that CloudFront or a signed URL host would deliver them to a browser), or S3 behavior beyond the emulator's implementation |
| The single-deploy first-boot flow works: the regional wildcard accepts the Function URL host with no host injected and no redeploy (emulator suffix `.floci` swapped in the disposable copy only) | The real `.on.aws` suffix, costs, deploy time, or behavior in a real AWS account; a real first deploy is still the deciding test |
| Fast cleanup removes the disposable emulator environment (Compose project and volumes, Floci sidecars and their volumes, harness network, `local/.work` except the log; a re-run also deletes any leftover `serverless-<service>-<stage>` ECR repositories in the emulator before deploying, because the ECR registry sidecar data can outlive cleanup and Floci create-repository is not idempotent), so re-runs start clean without manual teardown | The Serverless remove / Terraform destroy path, unless you run `-FullTeardown` / `--full-teardown`: default cleanup deliberately skips destroy because the emulator state is disposable and destroy has hung inside Floci |

Treat a green harness run as strong local evidence that the template
wiring is coherent, not as a substitute for one real deploy in a
sandbox account before relying on it.

## Troubleshooting

- **`127.0.0.1:4566 is already in use`** — a non-harness process
  holds the port (a previous harness run is fast-cleaned
  automatically on re-run). Stop the other process and re-run.
- **`docker push ... lookup ...dkr.ecr...localhost: no such host`**
  — an old harness version used Floci's default hostname-style ECR
  URIs, which Windows Docker Desktop cannot resolve. The harness
  now sets `FLOCI_SERVICES_ECR_URI_STYLE=path` in
  `local/compose.yaml`, so image references use
  `localhost:4566/<account>/<region>/<repo>`. Update and re-run (the previous
  environment is fast-cleaned first); no insecure-registry or hosts-file
  change is needed.
- **`File system Arn must be 1 to 256 characters`, or a
  `functions.app.fileSystemConfig: must be object` warning** — an
  old template version declared staging `FILE_SYSTEM_CONFIG` as a
  list and production as `[]`. Serverless Framework expects a
  single `{arn, localMountPath}` object (staging, for the EFS
  mount) and no file system config at all in production, which
  uses RDS; the function defaults the missing production param to
  `null` so `FileSystemConfigs` is omitted there. Update and re-run (the previous environment is fast-cleaned first); neither warning nor error
  should appear.
- **Admin login redirect loop (`next=/admin/login...` nesting)** —
  an old harness version let Floci's trailing-slash stripping reach
  Django, so `/admin/login/` arrived as `/admin/login` and the
  Admin catch-all redirected to itself. Update to a harness version
  that logs `Floci trailing-slash entry point wrapper installed in
  the disposable copy only`, re-run (the previous environment is fast-cleaned first). This is an emulator event quirk, not a template bug: a
  real Function URL preserves the slash.
- **Admin upload re-renders the add form with an error** — the
  failure line now extracts the Admin `errorlist`/`errornote` text
  instead of page boilerplate. `Upload a valid image. The file you
  uploaded was either not an image or a corrupted image.` on an old
  harness version means Floci corrupted the binary PNG multipart
  body on its way through the emulated Function URL event; the
  harness client and browser proxy now base64-encode file parts
  (marked `X-Floci-Base64`) and the disposable-copy entry point
  reconstructs them, so the check uploads a binary PNG again. An
  S3 connection error there means
  boto3 inside the Lambda container could not reach the emulator:
  the harness sets `FLOCI_HOSTNAME=floci` in `local/compose.yaml`
  (so Lambda containers join the Compose network) and pins
  `AWS_ENDPOINT_URL`/`AWS_ENDPOINT_URL_S3` to `http://floci:4566`
  with fake credentials and path-style addressing in the disposable
  copy only. Update and re-run (the previous environment is fast-cleaned first); the
  real `serverless.yml` never carries emulator endpoints.
- **Production `migrate` fails with `port 5432 failed: Connection
  refused`** — an old harness version let Django dial the Floci
  container on 5432, but Floci proxies each RDS instance on a port
  in the 7001-7099 range. Update to a harness version that logs
  `Emulated production RDS endpoint: floci:<port> (Floci proxy
  port, not 5432)`, re-run (the previous environment is fast-cleaned first). The
  real template keeps the 5432 default a real RDS endpoint needs;
  only the disposable copy gets the proxy `DB_PORT`.
- **`ports are not available: exposing port TCP 127.0.0.1:7070 ...
  forbidden by its access permissions`** — an old harness version
  published the whole RDS proxy range (7001-7099) on the host, and
  Windows reserves parts of that range (Hyper-V excluded ports), so
  Floci could not start. Update and re-run: the range is no longer
  published, because only the Lambda container needs it, over the
  Compose network as `floci:<proxy-port>`.
- **`BucketNotEmpty` during `-FullTeardown`** — an old harness
  version ran `terraform destroy` while uploaded media (and, in
  production, collectstatic output) still lived in the stage
  bucket, and S3 refuses to delete a non-empty bucket. Update and
  retry `-FullTeardown`: the harness now empties each stage bucket
  in the emulator before destroying that stage. The real template
  deliberately has no `force_destroy`, so a real destroy still
  refuses to silently delete real objects.
- **Teardown hangs for ~10 minutes** (for example
  `aws_subnet... Still destroying`) — that is the full destroy path
  hanging inside the emulator. Interrupt it (Ctrl+C; the state is
  disposable) and re-run: default cleanup is now fast (Compose
  down, sidecars, `local/.work`) and a plain re-run fast-cleans
  first. `-FullTeardown` / `--full-teardown` remains available
  when you deliberately want to prove `sls remove` and
  `terraform destroy`.
- **Manual Admin image upload says `Upload a valid image...` for
  every real PNG/JPG** — an old harness version let Floci corrupt
  binary multipart bodies from the browser. Update and re-run:
  the browser proxy now base64-encodes file parts and the
  disposable-copy entry point reconstructs them, so PNG/JPG
  uploads through `127.0.0.1:8000`/`8001` work. Direct binary
  curl to Floci, bypassing the proxy, is still corrupted; binary
  transport is simulated, not proven, and only a real deploy
  proves a real Function URL preserving binary bodies.
- **Production Admin loads unstyled, or static/media URLs point
  at `*.cloudfront.net` and fail** — an old harness version let
  production `STATIC_URL`/`MEDIA_URL` reach the browser as the
  emulated CloudFront domain, which serves nothing locally.
  Update and re-run: the production browser proxy now rewrites
  those URLs to `127.0.0.1:8001` paths and serves `/static/` and
  `/media/` from the emulated S3 bucket. `collectstatic` having
  passed means the objects are in the bucket; CloudFront delivery
  itself is still only proven by a real deploy.
- **Staging media preview broken, image `src` pointing at
  `http://floci:4566/...` with a signed query** — an old harness
  version let staging's signed S3 media URLs reach the browser;
  `floci` only resolves on the Compose network. Update and
  re-run: the staging browser proxy now rewrites those URLs to
  `127.0.0.1:8000/media/...` paths and serves them from the
  emulated bucket, so previews render. Uploads were already
  landing in S3; only the preview URL was unreachable.
- **`The repository with name 'serverless-...-staging' already
  exists in the registry`** on a plain re-run — an old harness
  version left the ECR registry sidecar volume behind during fast
  cleanup, so the previous run's repository was still there when
  Serverless tried to create it again, and Floci does not treat
  that as a no-op. Update and re-run: fast cleanup now removes
  Floci sidecar volumes, and every run deletes leftover
  `serverless-<service>-<stage>` ECR repositories in the emulator
  before deploying. Immediate workaround on an old version: remove
  the registry sidecar and its volume by hand
  (`docker rm -fv floci-aws-ecr-registry`), or delete the
  repository through the AWS CLI against `http://127.0.0.1:4566`
  with the fake credentials, then re-run.
- **Browser proxy port already in use (8000/8001)** — the harness
  warns and continues without that stage's browser proxy; free the
  port and re-run, or use the curl examples above.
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
- **A stage fails mid-run** — read the `[floci-harness] FAILED:`
  line and the preceding sub-step/HTTP-status lines in
  `local/.work/harness.log`; the same failure is also printed to
  stderr. The run
  stays up by default, so inspect Floci state
  (`docker compose -f local/compose.yaml logs`, `docker ps`) and
  the access summary before cleaning up with
  `-Teardown` / `--teardown` (fast) or simply re-running.
- **`The security token included in the request is invalid` during
  deploy or remove, or an `unrecognized property 'endpoint'`
  warning** — an old harness version relied on the unsupported
  `provider.endpoint` setting, so Serverless clients bypassed the
  emulator. Update to a harness version that logs `Installing
  serverless-localstack 1.4.0 in the disposable copy only` and
  `Serverless redirect preflight ok for staging (Floci loopback)`
  before deploying, re-run (the previous environment is fast-cleaned first). The
  fake credentials are rejected by real AWS, so this error does not
  mean anything was changed there.
- **Emulator quirks** — Floci is pinned to `2.6.0` because Lambda,
  RDS, ECR, and Function URL behavior is version-sensitive. If a
  failure looks like an emulator limitation rather than a template
  bug, record what was not proven instead of changing the template
  architecture for the emulator.
