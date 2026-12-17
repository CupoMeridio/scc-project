# ==============================================================================
# FILE: scripts/simulate_cgm_ingest.ps1
# PURPOSE: Windows counterpart of the 'make simulate-cgm-ingest' target.
#        Reads the device key from the Kubernetes Secret 'device-keys'
#        (created by the seed Job, N1) and sends the samples through the gateway,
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

# 1. Read the device key from the 'device-keys' Secret (one entry per patient).
$keyB64 = kubectl get secret device-keys -n data -o "jsonpath={.data.patient_$Patient}" 2>$null
if ([string]::IsNullOrWhiteSpace($keyB64)) {
    Write-Host "[-] Key of patient $Patient missing from the device-keys Secret." -ForegroundColor Red
    Write-Host "    Run 'make seed-demo' (or the seed Job) first and check with: kubectl get secret device-keys -n data" -ForegroundColor Yellow
    exit 1
}
$deviceKey = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($keyB64))

# 2. Send the samples through the gateway (self-signed demo certificate: --insecure).
& $Python (Join-Path $ProjectRoot "scripts/simulate_cgm_patient.py") `
    --ingest --endpoint "https://localhost" --insecure `
    --patient $Patient --steps $Steps --delay $Delay --device-key $deviceKey
exit $LASTEXITCODE
