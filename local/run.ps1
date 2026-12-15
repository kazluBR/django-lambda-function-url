<#
.SYNOPSIS
  Runs the optional Floci local integration harness (one command).

.EXAMPLE
  .\local\run.ps1
  Full run: Floci up, Terraform apply for staging and production,
  Serverless deploy of both container functions, Function URL checks
  (hello view, Admin login, image upload to emulated S3), teardown.

.EXAMPLE
  .\local\run.ps1 -Keep
  Same run, but leaves Floci running afterwards for inspection.

.EXAMPLE
  .\local\run.ps1 -Teardown
  Tears down a previous -Keep run.
#>
param(
    [switch]$Keep,
    [switch]$Teardown
)

$ErrorActionPreference = "Stop"
$harness = Join-Path $PSScriptRoot "harness.py"

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) { $python = Get-Command py -ErrorAction SilentlyContinue }
if (-not $python) {
    Write-Error "Python 3.11+ not found on PATH. Install it and re-run."
    exit 1
}

$arguments = @($harness)
if ($Keep) { $arguments += "--keep" }
if ($Teardown) { $arguments += "--teardown" }

& $python.Source @arguments
exit $LASTEXITCODE
