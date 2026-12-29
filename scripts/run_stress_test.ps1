# ==============================================================================
# FILE: scripts/run_stress_test.ps1
# PURPOSE: Windows automation of the stress test and SLA certification.
#        In 'internal' mode (default) it runs the pre-flight through a port-forward
#        and launches `wrk` in-cluster (pod with the label app=diabetes-saas-api) against
#        svc/diabetes-forecasting-service to balance over all 3 ML replicas.
#        Saves the raw output in evidence/audit_reports/wrk_<date>.txt.
#        In 'fullpath' mode it runs scripts/run_fullpath_stress.py, the same program as on Linux:
#        1,000 test patients logged in, one cookie after the other, per-user limits active and the
#        device simulator at 10,000 transmissions/min in parallel. wrk runs from the williamyeh/wrk
#        image with the host network: in Docker Desktop enable Settings > Resources > Network >
#        "Enable host networking". Example: .\scripts\run_stress_test.ps1 -TargetHost fullpath -Duration 60s
# ==============================================================================

param(
    [string]$TargetHost = "internal",
    [string]$Duration = "30s",
    [int]$Threads = 4,
    [int]$Connections = 100
)

$ErrorActionPreference = "Stop"
$ProjectRootPath = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

if ($TargetHost -eq "fullpath") {
    $Python = if (Test-Path (Join-Path $ProjectRootPath "venv/Scripts/python.exe")) {
        Join-Path $ProjectRootPath "venv/Scripts/python.exe"
    } elseif (Test-Path (Join-Path $ProjectRootPath "venv/bin/python3")) {
        Join-Path $ProjectRootPath "venv/bin/python3"
    } else {
        "python"
    }
    # 200 connections unless given: enough to keep 88 requests/s while each one waits.
    $FullConnections = if ($PSBoundParameters.ContainsKey("Connections")) { $Connections } else { 200 }
    $FullDuration = if ($PSBoundParameters.ContainsKey("Duration")) { $Duration.TrimEnd("s") } else { "60" }
    & $Python (Join-Path $PSScriptRoot "run_fullpath_stress.py") `
        --duration $FullDuration --threads $Threads --connections $FullConnections @args
    exit $LASTEXITCODE
}
$ProjectRoot = $ProjectRootPath.Replace('\', '/')
$LuaScript = Join-Path $PSScriptRoot "test_predict.lua"
$ReportDir = Join-Path $ProjectRootPath "evidence/audit_reports"
New-Item -ItemType Directory -Force -Path $ReportDir | Out-Null
$ReportTs = (Get-Date).ToUniversalTime().ToString("yyyyMMdd-HHmmssZ")
$ReportFile = Join-Path $ReportDir "wrk_$ReportTs.txt"

$portForward = $null
$inCluster = ($TargetHost -eq "internal")
$cmName = "wrk-lua-bench"
$podName = "wrk-bench"
$wrkUrl = if ($inCluster) { "https://diabetes-forecasting-service/predict" } else { "$TargetHost/predict" }
$preflightUrl = if ($inCluster) { "https://127.0.0.1:18000/predict" } else { "$TargetHost/predict" }

try {
    if ($inCluster) {
        Write-Host "[+] Pre-flight through a temporary port-forward on svc/diabetes-forecasting-service (18000 -> 443 TLS)..." -ForegroundColor Yellow
        $portForward = Start-Process -FilePath "kubectl" `
            -ArgumentList "port-forward", "-n", "app", "svc/diabetes-forecasting-service", "18000:443" `
            -PassThru -NoNewWindow
        Start-Sleep -Seconds 2
    }

    Write-Host "==========================================================" -ForegroundColor Cyan
    Write-Host " STARTING THE SLA CERTIFICATION STRESS TEST WITH WRK " -ForegroundColor Cyan
    Write-Host " Target Endpoint:    $wrkUrl" -ForegroundColor Yellow
    Write-Host " Active connections: $Connections concurrent" -ForegroundColor Yellow
    Write-Host " Threads used:       $Threads" -ForegroundColor Yellow
    Write-Host " Duration:           $Duration" -ForegroundColor Yellow
    Write-Host " SLA objective:      >= 83.33 RPS, p99 <= 1000 ms, Errors <= 0.50%" -ForegroundColor Yellow
    Write-Host "==========================================================" -ForegroundColor Cyan

    Write-Host "[+] Running the pre-flight check on $preflightUrl..." -ForegroundColor Yellow
    $preflightPayload = '{"patient_id":"PREFLIGHT_WIN","glucose_history":[4.2,4.0,3.8,3.6,3.5,3.7,3.9,4.3,5.0,5.5,6.1,6.7,7.3],"exogenous_inputs":[3.6,0.0,3.8,0.0,3.9,0.0,4.1,0.0,4.2,0.0,4.3,0.0,4.5,0.0]}'
    try {
        # The service certificate is signed by the internal CA, unknown to Windows (PowerShell 7 option).
        $preflight = Invoke-WebRequest -SkipCertificateCheck -Uri $preflightUrl -Method POST -ContentType "application/json" -Body $preflightPayload -MaximumRedirection 0 -UseBasicParsing -ErrorAction Stop
        if ($preflight.StatusCode -ne 200) {
            Write-Host "[-] Pre-flight failed: status code $($preflight.StatusCode) instead of 200 OK!" -ForegroundColor Red
            exit 1
        }
    } catch {
        $statusCode = 0
        if ($_.Exception.Response) { $statusCode = [int]$_.Exception.Response.StatusCode }
        if ($statusCode -eq 308 -or $statusCode -eq 404) {
            Write-Host "[-] PRE-FLIGHT ERROR (HTTP $statusCode): /predict is not exposed on the Ingress." -ForegroundColor Red
            Write-Host "    Use the default internal target: .\scripts\run_stress_test.ps1 -TargetHost internal" -ForegroundColor Yellow
            exit 1
        } else {
            Write-Host "[-] PRE-FLIGHT ERROR ($statusCode): $($_.Exception.Message)" -ForegroundColor Red
            exit 1
        }
    } finally {
        if ($portForward -and -not $portForward.HasExited) {
            Stop-Process -Id $portForward.Id -Force
            $portForward = $null
        }
    }
    Write-Host "[✓] Pre-flight passed: the endpoint answers 200 OK." -ForegroundColor Green

    $header = @(
        "=== wrk Stress Test Report ===",
        "Date (UTC): $((Get-Date).ToUniversalTime().ToString('o'))",
        "Command: wrk -t$Threads -c$Connections -d$Duration -s test_predict.lua --latency $wrkUrl",
        "--- ML Deployment & Pods ---"
    )
    $header += (kubectl get deployment diabetes-forecasting-api -n app -o wide 2>&1)
    $header += (kubectl get pods -n app -l app=diabetes-forecasting-api -o wide 2>&1)
    $header += "--- Raw wrk Output ---"
    $header | Set-Content -Path $ReportFile -Encoding UTF8

    Write-Host "`n[+] Running the wrk benchmark..." -ForegroundColor Yellow
    if ($inCluster) {
        kubectl create configmap $cmName -n app "--from-file=test_predict.lua=$LuaScript" --dry-run=client -o yaml | kubectl apply -f - | Out-Null
        kubectl delete pod $podName -n app --ignore-not-found | Out-Null
        # Pod compliant with the restricted level of the app zone and with explicit resources: the
        # namespace defaults would be too low for wrk.
        $sec = "`"securityContext`":{`"allowPrivilegeEscalation`":false,`"capabilities`":{`"drop`":[`"ALL`"]}}"
        $res = "`"resources`":{`"requests`":{`"cpu`":`"500m`",`"memory`":`"64Mi`"},`"limits`":{`"cpu`":`"2`",`"memory`":`"256Mi`"}}"
        $overrides = "{`"spec`":{`"automountServiceAccountToken`":false,`"securityContext`":{`"runAsNonRoot`":true,`"runAsUser`":65534,`"seccompProfile`":{`"type`":`"RuntimeDefault`"}},`"containers`":[{`"name`":`"$podName`",`"image`":`"williamyeh/wrk`",`"args`":[`"-t$Threads`",`"-c$Connections`",`"-d$Duration`",`"-s`",`"/scripts/test_predict.lua`",`"--latency`",`"$wrkUrl`"],$sec,$res,`"volumeMounts`":[{`"name`":`"lua`",`"mountPath`":`"/scripts`"}]}],`"volumes`":[{`"name`":`"lua`",`"configMap`":{`"name`":`"$cmName`"}}]}}"
        $wrkOutput = kubectl run $podName -n app --rm -i --restart=Never --image=williamyeh/wrk --labels="app=diabetes-patient-api" "--overrides=$overrides"
    } else {
        $wrkOutput = docker run --rm `
            -v "${ProjectRoot}/scripts:/scripts" `
            --add-host=host.docker.internal:host-gateway `
            williamyeh/wrk `
            -t$Threads -c$Connections -d$Duration -s /scripts/test_predict.lua --latency $wrkUrl
    }

    $wrkOutput | ForEach-Object { Write-Host $_ }
    $wrkOutput | Add-Content -Path $ReportFile -Encoding UTF8
    Write-Host "[✓] Raw wrk output saved in $ReportFile" -ForegroundColor Green

    $fullText = $wrkOutput -join "`n"
    $rps = 0.0
    if ($fullText -match "Requests/sec:\s+([0-9.]+)") { $rps = [double]$Matches[1] }

    $p99Ms = 0.0
    if ($fullText -match "(?m)^\s*99%\s+([0-9.]+)(ms|s|us)") {
        $val = [double]$Matches[1]
        $unit = $Matches[2]
        if ($unit -eq "ms") { $p99Ms = $val }
        elseif ($unit -eq "s") { $p99Ms = $val * 1000.0 }
        elseif ($unit -eq "us") { $p99Ms = $val / 1000.0 }
    }

    $non2xx = 0
    if ($fullText -match "Non-2xx or 3xx responses:\s+([0-9]+)") { $non2xx = [int]$Matches[1] }

    $totalReq = 1
    if ($fullText -match "([0-9]+)\s+requests in") { $totalReq = [int]$Matches[1] }

    # Socket errors (connect, read, write, wrk's 2 s timeout) count as errors;
    # timed-out requests are not among the completed ones and are added to the total.
    $sock = @(0, 0, 0, 0)
    if ($fullText -match "Socket errors: connect ([0-9]+), read ([0-9]+), write ([0-9]+), timeout ([0-9]+)") {
        $sock = @([int]$Matches[1], [int]$Matches[2], [int]$Matches[3], [int]$Matches[4])
    }
    $errors = $non2xx + ($sock | Measure-Object -Sum).Sum
    $totalReq = $totalReq + $sock[0] + $sock[3]
    $errorPct = ($errors / $totalReq) * 100.0

    Write-Host "`n==========================================================" -ForegroundColor Cyan
    Write-Host " SERVICE LEVEL AGREEMENT (SLA) VALIDATION REPORT " -ForegroundColor Cyan
    Write-Host "==========================================================" -ForegroundColor Cyan

    $slaPassed = $true
    Write-Host -NoNewline "  1. Throughput:       $rps RPS (Objective: >= 83.33 RPS) ... "
    if ($rps -ge 83.33) { Write-Host "[PASS]" -ForegroundColor Green } else { Write-Host "[FAIL]" -ForegroundColor Red; $slaPassed = $false }

    Write-Host -NoNewline "  2. p99 latency:      $p99Ms ms (Objective: <= 1000.0 ms) ... "
    if ($p99Ms -le 1000.0 -and $p99Ms -gt 0) { Write-Host "[PASS]" -ForegroundColor Green } else { Write-Host "[FAIL]" -ForegroundColor Red; $slaPassed = $false }

    Write-Host -NoNewline "  3. Error rate:       $($errorPct.ToString('F2'))% (Objective: <= 0.50%) ... "
    if ($errorPct -le 0.50) { Write-Host "[PASS]" -ForegroundColor Green } else { Write-Host "[FAIL]" -ForegroundColor Red; $slaPassed = $false }

    Write-Host "==========================================================" -ForegroundColor Cyan
    if ($slaPassed) {
        Write-Host "[✓] SLA PIENAMENTE RISPETTATO!" -ForegroundColor Green
        exit 0
    } else {
        Write-Host "[✗] ONE OR MORE SLA CONSTRAINTS NOT MET!" -ForegroundColor Red
        exit 1
    }
} finally {
    if ($portForward -and -not $portForward.HasExited) {
        Stop-Process -Id $portForward.Id -Force
    }
    if ($inCluster) {
        kubectl delete pod $podName -n app --ignore-not-found | Out-Null
        kubectl delete configmap $cmName -n app --ignore-not-found | Out-Null
    }
}
