<#
.SYNOPSIS
    Crea gli ambienti virtuali Python del progetto su Windows (PowerShell).

.DESCRIPTION
    Due profili, entrambi solo CPU (il modello è già addestrato e incluso nel repo):
      cpu-minimal : runtime FastAPI, ONNX Runtime, deploy e test (zero PyTorch, ~100MB)
      cpu-train   : tutto di cpu-minimal + PyTorch CPU per riaddestrare offline (default)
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

# Ogni profilo ha un ambiente separato; il percorso stabile "venv" viene
# reindirizzato al profilo selezionato al termine dello script.
if (-not (Test-Path $VenvsDir)) {
    New-Item -ItemType Directory -Path $VenvsDir | Out-Null
}

$TargetVenv = Join-Path $VenvsDir $SelectedProfile
$TargetPython = Join-Path $TargetVenv "Scripts\python.exe"
$TargetPip = Join-Path $TargetVenv "Scripts\pip.exe"

Write-Host "`n[*] Profilo selezionato: [ $SelectedProfile ]" -ForegroundColor Green
Write-Host "[*] Cartella ambiente  : $TargetVenv" -ForegroundColor Gray

if (Test-Path $TargetVenv) {
    $ExistingVersion = "unknown"
    if (Test-Path $TargetPython) {
        $ExistingVersion = & $TargetPython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
    }
    if ($ExistingVersion -ne "3.14") {
        Write-Host "[*] Ricreo il profilo '$SelectedProfile' (Python $ExistingVersion, richiesto 3.14)..." -ForegroundColor Yellow
        Remove-Item -Recurse -Force $TargetVenv
    }
}

if (-not (Test-Path $TargetPython)) {
    # Crea e popola l'ambiente solo se non esiste già. Gli ambienti presenti
    # vengono riutilizzati senza aggiornare automaticamente i pacchetti.
    Write-Host "[+] Creazione nuovo virtual environment in $TargetVenv..." -ForegroundColor Cyan
    & py -3.14 -m venv $TargetVenv

    Write-Host "[+] Aggiornamento pip..." -ForegroundColor Cyan
    & $TargetPip install --upgrade pip setuptools wheel

    Write-Host "[+] Installazione dipendenze base..." -ForegroundColor Cyan
    & $TargetPip install --require-hashes `
        -r (Join-Path $ProjectRoot "requirements.lock") `
        -r (Join-Path $ProjectRoot "requirements-saas.lock") `
        -r (Join-Path $ProjectRoot "requirements-test.lock")

    switch ($SelectedProfile) {
        "cpu-minimal" {
            Write-Host "[+] Profilo 'cpu-minimal': runtime API e test senza PyTorch." -ForegroundColor Cyan
        }
        "cpu-train" {
            Write-Host "[+] Installazione PyTorch CPU..." -ForegroundColor Cyan
            & $TargetPip install "torch==2.15.0" --index-url https://download.pytorch.org/whl/cpu
            & $TargetPip install --require-hashes -r (Join-Path $ProjectRoot "requirements-train.lock")
        }
    }
} else {
    Write-Host "[✓] L'ambiente '$SelectedProfile' esiste gia su disco." -ForegroundColor Green
}

# -----------------------------------------------------------------------------
# CREAZIONE DEL DIRECTORY JUNCTION UNIFICATO 'venv'
# -----------------------------------------------------------------------------
# COS'È UN JUNCTION NTFS:
# Un Directory Junction è una funzionalità nativa del filesystem NTFS (reparse point)
# che crea un puntatore trasparente da 'venv' verso la cartella reale del profilo in '.venvs/<profilo>'.
# A differenza dei symlink convenzionali di Windows, i Junction non richiedono privilegi
# amministrativi elevati (Developer Mode o Run as Administrator), garantendo massima portabilità.
if (Test-Path $VenvLink) {
    cmd /c rmdir "$VenvLink" 2>$null
    if (Test-Path $VenvLink) { Remove-Item -Recurse -Force $VenvLink }
}

New-Item -ItemType Junction -Path $VenvLink -Target $TargetVenv | Out-Null
Write-Host "[✓] Collegamento 'venv' aggiornato verso: .venvs\$SelectedProfile" -ForegroundColor Green
Write-Host "`nPer attivare l'ambiente nella sessione PowerShell corrente, eseguire:"
Write-Host "    .\venv\Scripts\Activate.ps1" -ForegroundColor Yellow
