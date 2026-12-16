<#
.SYNOPSIS
  Runs the optional Floci local integration harness (one command).

.EXAMPLE
  .\local\run.ps1
  Full run: Floci up, Terraform apply for staging and production,
  Serverless deploy of both container functions, Function URL checks
  (hello view, Admin login, image upload to emulated S3). Both
  environments stay running afterwards for manual testing (keep is
  the default, including after a failure).

.EXAMPLE
  .\local\run.ps1 -NoKeep
  Same run, but fast-cleans everything at the end.

.EXAMPLE
  .\local\run.ps1 -Teardown
  Fast-cleans a previous kept run (Compose down, Floci sidecars,
  local/.work). Not required before re-running: a plain run
  fast-cleans the previous environment first.

.EXAMPLE
  .\local\run.ps1 -FullTeardown
  Serverless remove and Terraform destroy, then fast cleanup.
  Proves the destroy path; slower, and the emulator destroy has
  hung before, so it is opt-in.

.EXAMPLE
  .\local\run.ps1 -AdminPassword staging
  Prints the staging Admin username/password from emulated SSM
  (and copies the password to the clipboard). Emulator only;
  does not start or clean anything. Use production for the other
  stage.
#>
param(
    [switch]$Keep,
    [switch]$NoKeep,
    [switch]$Teardown,
    [switch]$FullTeardown,
    [ValidateSet("staging", "production")]
    [string]$AdminPassword
)

$ErrorActionPreference = "Stop"
$harness = Join-Path $PSScriptRoot "harness.py"
$logFile = Join-Path $PSScriptRoot ".work\harness.log"

function Write-HarnessFailure([string]$Message) {
    # Wrapper failures happen before harness.py can log anything, so
    # record them in the same log users send when reporting a run.
    $workDir = Split-Path $logFile -Parent
    New-Item -ItemType Directory -Force -Path $workDir | Out-Null
    Add-Content -Path $logFile -Value "[floci-harness] FAILED: $Message"
    Write-Error $Message
}

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { $python = Get-Command py -ErrorAction SilentlyContinue }
if (-not $python) {
    Write-HarnessFailure "Python 3.11+ not found on PATH. Install it and re-run."
    exit 1
}
if ($Keep -and $NoKeep) {
    Write-HarnessFailure "Use either -Keep (the default) or -NoKeep, not both."
    exit 1
}
if ($Teardown -and $FullTeardown) {
    Write-HarnessFailure "Use either -Teardown or -FullTeardown, not both."
    exit 1
}
if (($Teardown -or $FullTeardown) -and ($Keep -or $NoKeep)) {
    Write-HarnessFailure "-Keep/-NoKeep do not combine with teardown."
    exit 1
}
if ($AdminPassword -and ($Keep -or $NoKeep -or $Teardown -or $FullTeardown)) {
    Write-HarnessFailure "-AdminPassword does not combine with other modes."
    exit 1
}

$arguments = @($harness)
if ($Keep) { $arguments += "--keep" }
if ($NoKeep) { $arguments += "--no-keep" }
if ($Teardown) { $arguments += "--teardown" }
if ($FullTeardown) { $arguments += "--full-teardown" }
if ($AdminPassword) { $arguments += @("--admin-password", $AdminPassword) }

& $python.Source @arguments
exit $LASTEXITCODE
