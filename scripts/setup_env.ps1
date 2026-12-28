<#
.SYNOPSIS
    Creates the project's Python virtual environments on Windows (PowerShell).

.DESCRIPTION
    Two profiles, both CPU-only (the model is already trained and included in the repo):
      cpu-minimal : runtime FastAPI, ONNX Runtime, deploy e test (zero PyTorch, ~100MB)
      cpu-train   : all of cpu-minimal + CPU PyTorch to retrain offline (default)
#>

[CmdletBinding()]
param (
    [Parameter(Position = 0)]
    [ValidateSet("cpu-minimal", "cpu-train")]
    [string]$SelectedProfile = "cpu-train"
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$VenvsDir = Join-Path $ProjectRoot ".venvs"
$VenvLink = Join-Path $ProjectRoot "venv"
$PythonVersion = & py -3.14 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
if ($LASTEXITCODE -ne 0 -or $PythonVersion -ne "3.14") {
    throw "Python 3.14 is required. Install it with venv support and retry."
}

# Each profile has a separate environment; the stable "venv" path is
# redirected to the selected profile at the end of the script.
if (-not (Test-Path $VenvsDir)) {
    New-Item -ItemType Directory -Path $VenvsDir | Out-Null
}

$TargetVenv = Join-Path $VenvsDir $SelectedProfile
$TargetPython = Join-Path $TargetVenv "Scripts\python.exe"
$TargetPip = Join-Path $TargetVenv "Scripts\pip.exe"

Write-Host "`n[*] Selected profile:   [ $SelectedProfile ]" -ForegroundColor Green
Write-Host "[*] Environment folder: $TargetVenv" -ForegroundColor Gray

if (Test-Path $TargetVenv) {
    $ExistingVersion = "unknown"
    if (Test-Path $TargetPython) {
        $ExistingVersion = & $TargetPython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
    }
    if ($ExistingVersion -ne "3.14") {
        Write-Host "[*] Recreating the profile '$SelectedProfile' (Python $ExistingVersion, 3.14 required)..." -ForegroundColor Yellow
        Remove-Item -Recurse -Force $TargetVenv
    }
}

if (-not (Test-Path $TargetPython)) {
    # Creates and fills the environment only if it does not exist yet. Existing
    # environments are reused without upgrading the packages automatically.
    Write-Host "[+] Creating a new virtual environment in $TargetVenv..." -ForegroundColor Cyan
    & py -3.14 -m venv $TargetVenv

    Write-Host "[+] Upgrading pip..." -ForegroundColor Cyan
    & $TargetPip install --upgrade pip setuptools wheel

    Write-Host "[+] Installing the base dependencies..." -ForegroundColor Cyan
    # The Linux locks require uvloop, which does not support Windows: same versions, Windows lock.
    & $TargetPip install --require-hashes -r (Join-Path $ProjectRoot "requirements-windows.lock")
    if ($LASTEXITCODE -ne 0) { throw "Installing the base dependencies failed: delete $TargetVenv and retry." }

    switch ($SelectedProfile) {
        "cpu-minimal" {
            Write-Host "[+] Profile 'cpu-minimal': API runtime and tests without PyTorch." -ForegroundColor Cyan
        }
        "cpu-train" {
            Write-Host "[+] Installing CPU PyTorch..." -ForegroundColor Cyan
            & $TargetPip install "torch==2.15.0" --index-url https://download.pytorch.org/whl/cpu
            if ($LASTEXITCODE -ne 0) { throw "Installing PyTorch failed: delete $TargetVenv and retry." }
            & $TargetPip install --require-hashes -r (Join-Path $ProjectRoot "requirements-train.lock")
            if ($LASTEXITCODE -ne 0) { throw "Installing the training dependencies failed: delete $TargetVenv and retry." }
        }
    }
} else {
    Write-Host "[✓] The environment '$SelectedProfile' already exists on disk." -ForegroundColor Green
}

# -----------------------------------------------------------------------------
# CREATION OF THE UNIFIED 'venv' DIRECTORY JUNCTION
# -----------------------------------------------------------------------------
# WHAT AN NTFS JUNCTION IS:
# A Directory Junction is a native feature of the NTFS filesystem (reparse point)
# that creates a transparent pointer from 'venv' to the real profile folder in '.venvs/<profile>'.
# Unlike conventional Windows symlinks, Junctions do not require elevated administrative
# privileges (Developer Mode or Run as Administrator), which keeps the script portable.
if (Test-Path $VenvLink) {
    cmd /c rmdir "$VenvLink" 2>$null
    if (Test-Path $VenvLink) { Remove-Item -Recurse -Force $VenvLink }
}

New-Item -ItemType Junction -Path $VenvLink -Target $TargetVenv | Out-Null
Write-Host "[✓] 'venv' link updated to: .venvs\$SelectedProfile" -ForegroundColor Green
Write-Host "`nTo activate the environment in the current PowerShell session, run:"
Write-Host "    .\venv\Scripts\Activate.ps1" -ForegroundColor Yellow
