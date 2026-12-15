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
  Same run, but tears everything down at the end.

.EXAMPLE
  .\local\run.ps1 -Teardown
  Tears down a previous kept run. Required before re-running.
#>
param(
    [switch]$Keep,
    [switch]$NoKeep,
    [switch]$Teardown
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

$arguments = @($harness)
if ($Keep) { $arguments += "--keep" }
if ($NoKeep) { $arguments += "--no-keep" }
if ($Teardown) { $arguments += "--teardown" }

& $python.Source @arguments
exit $LASTEXITCODE
