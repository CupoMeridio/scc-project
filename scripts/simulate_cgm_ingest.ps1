# ==============================================================================
# FILE: scripts/simulate_cgm_ingest.ps1
# PURPOSE: Windows counterpart of the 'make simulate-cgm-ingest' target.
#        Gets a token for the patient's CGM device from the IAM (inside one of its pods,
#        the only holder of the signing key) and sends the samples through the gateway,
#        like a real device (https://localhost/api/cgm/ingest).
# ==============================================================================

param(
    [string]$Patient = "591",
    [int]$Steps = 10,
    [double]$Delay = 0.3
)

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Python = if (Test-Path (Join-Path $ProjectRoot "venv/bin/python3")) {
    Join-Path $ProjectRoot "venv/bin/python3"
} elseif (Test-Path (Join-Path $ProjectRoot "venv/Scripts/python.exe")) {
    Join-Path $ProjectRoot "venv/Scripts/python.exe"
} else {
    "python"
}

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " CGM INGESTION TOWARDS THE CLUSTER (patient $Patient) " -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

# 1. Token of the patient's device, issued by the IAM.
$tokenLine = kubectl exec -n identity deploy/diabetes-iam-api -- python -m saas_app.device_cli token --patient $Patient 2>$null |
    Where-Object { $_ -like "DEVICE_TOKEN $Patient *" } | Select-Object -First 1
if (-not $tokenLine) {
    Write-Host "[-] The IAM did not issue a token for the device of patient $Patient." -ForegroundColor Red
    Write-Host "    Check that the patient exists (make seed-demo) and that the IAM is running." -ForegroundColor Yellow
    exit 1
}
$deviceToken = $tokenLine.Substring("DEVICE_TOKEN $Patient ".Length).Trim()

# 2. Send the samples through the gateway (self-signed demo certificate: --insecure).
& $Python (Join-Path $ProjectRoot "scripts/simulate_cgm_patient.py") `
    --ingest --endpoint "https://localhost" --insecure `
    --patient $Patient --steps $Steps --delay $Delay --device-token $deviceToken
exit $LASTEXITCODE
