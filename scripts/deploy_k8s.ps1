# ==============================================================================
# FILE: scripts/deploy_k8s.ps1
# PURPOSE: PowerShell pipeline aligned with scripts/deploy_k8s.sh (per-zone HA deploy).
#        Repeatable: keeps data and secrets; -Reset starts from scratch (with confirmation).
#        One zone per namespace (dmz, identity, app, data, training, monitoring).
# ==============================================================================
param(
    [string]$ImageTag = "1.0.0",
    # -Reset: deletes the cluster and all its data before the deploy (clean state).
    [switch]$Reset,
    # -Force: skips the -Reset confirmation (for scripts).
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$ClusterName = "scc-cluster"
$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $ProjectRoot
$pyExe = if (Test-Path "venv/Scripts/python.exe") { "venv/Scripts/python.exe" } elseif (Test-Path "venv/bin/python3") { "venv/bin/python3" } else { "python" }

function Apply-TaggedManifest {
    param([string]$Path)
    (Get-Content -Raw $Path) -replace ":1\.0\.0", ":$ImageTag" | kubectl apply -f -
}

function New-RandomHex {
    param([int]$Bytes = 16)
    $buf = New-Object byte[] $Bytes
    [System.Security.Cryptography.RandomNumberGenerator]::Fill($buf)
    return ($buf | ForEach-Object { $_.ToString("x2") }) -join ""
}

# Runs a native command that may fail (e.g. missing resource) without stopping the script.
function Invoke-Quiet {
    param([scriptblock]$Block)
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { & $Block 2>$null } finally { $ErrorActionPreference = $old }
}

# Zone namespaces. The private key of the internal CA lives in kube-system, where no
# project pod runs.
$NsDmz = "dmz"; $NsId = "identity"; $NsApp = "app"; $NsData = "data"; $NsTrain = "training"; $NsMon = "monitoring"
$NsCa = "kube-system"
$ProjectNamespaces = @($NsDmz, $NsId, $NsApp, $NsData, $NsTrain, $NsMon)

function Test-Secret {
    param([string]$Ns, [string]$Name)
    Invoke-Quiet { kubectl get secret $Name -n $Ns -o name } | Out-Null
    return ($LASTEXITCODE -eq 0)
}

# Reads a field of an existing Secret ("" if missing): secrets are never regenerated.
function Get-SecretField {
    param([string]$Ns, [string]$Name, [string]$Key)
    $b64 = Invoke-Quiet { kubectl get secret $Name -n $Ns -o "jsonpath={.data.$Key}" }
    if ($LASTEXITCODE -ne 0 -or -not $b64) { return "" }
    return [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String((($b64 -join "")).Trim()))
}

function Get-ConfigMapField {
    param([string]$Ns, [string]$Name, [string]$Key)
    $val = Invoke-Quiet { kubectl get configmap $Name -n $Ns -o "jsonpath={.data.$Key}" }
    if ($LASTEXITCODE -ne 0 -or -not $val) { return "" }
    return ($val -join "`n")
}

function Get-OrNew {
    param([string]$Value, [int]$Bytes = 16)
    if ($Value) { return $Value }
    return (New-RandomHex -Bytes $Bytes)
}

# Creates the Secret only if missing.
function Ensure-Secret {
    param([string]$Ns, [string]$Name, [string]$Type, [string[]]$CreateArgs)
    if (Test-Secret $Ns $Name) { return }
    kubectl create secret $Type $Name -n $Ns @CreateArgs | Out-Null
    Write-Host "[+] Secret '$Ns/$Name' created."
}

# ConfigMap with public data (certificates, public keys): rewritten at every deploy.
function Set-ConfigMap {
    param([string]$Ns, [string]$Name, [string[]]$CreateArgs)
    kubectl create configmap $Name -n $Ns @CreateArgs --dry-run=client -o yaml | kubectl apply -f - | Out-Null
}

function Test-VendorHash {
    param([string]$Manifest)
    $expected = (Get-Content -Raw "$Manifest.sha256").Trim().Split()[0].ToLower()
    $actual = (Get-FileHash -Algorithm SHA256 $Manifest).Hash.ToLower()
    if ($actual -ne $expected) {
        Write-Error "Invalid checksum for $Manifest ($actual != $expected)."
        exit 1
    }
}

Write-Host "Starting the deployment of the Secure Cloud Computing infrastructure (tag: $ImageTag)..." -ForegroundColor Cyan

foreach ($cmd in @("docker", "kubectl", "kind")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        Write-Error "Command '$cmd' not found in the PATH. Install the prerequisites listed in the README (prerequisites section)."
    }
}

$existingClusters = kind get clusters 2>$null
if ($Reset -and ($existingClusters -contains $ClusterName)) {
    if (-not $Force) {
        Write-Warning "The cluster '$ClusterName' will be deleted together with database, volumes, Secrets and keys."
        $answer = Read-Host "Type 'reset' to confirm"
        if ($answer -ne "reset") { Write-Host "Cancelled."; exit 1 }
    }
    kind delete cluster --name $ClusterName
    $existingClusters = @()
}

Write-Host "[+] Step 1: Building the 4 non-root multi-stage Docker images (tag $ImageTag)..." -ForegroundColor Yellow
docker build -t "diabetes-api:$ImageTag" -f docker/Dockerfile .
docker build -t "diabetes-saas-api:$ImageTag" -f docker/Dockerfile.saas .
docker build -t "diabetes-frontend:$ImageTag" -f docker/Dockerfile.frontend .
docker build -t "diabetes-trainer:$ImageTag" -f docker/Dockerfile.trainer .

if ($existingClusters -contains $ClusterName) {
    Write-Host "[=] KinD cluster '$ClusterName' exists: data and secrets are kept (to start from scratch: -Reset)." -ForegroundColor Yellow
    $kindNodes = kind get nodes --name $ClusterName
    docker start $kindNodes | Out-Null
    for ($i = 0; $i -lt 60; $i++) {
        Invoke-Quiet { kubectl get --raw=/readyz } | Out-Null
        if ($LASTEXITCODE -eq 0) { break }
        Start-Sleep -Seconds 2
    }
    kubectl wait --for=condition=Ready nodes --all --timeout=180s
    # An installation in the default namespace cannot be moved into the zone namespaces: moving the
    # database to another namespace means creating a new one, and the deploy never deletes data on its own.
    Invoke-Quiet { kubectl get cluster.postgresql.cnpg.io diabetes-pg -n default -o name } | Out-Null
    if ($LASTEXITCODE -eq 0) {
        throw "Found an installation in the default namespace (database included). Each zone has its own namespace: recreate the cluster with -Reset."
    }
} else {
    Write-Host "[+] Creating the KinD cluster (1 master + 2 workers, Secrets encrypted in etcd, audit log)..." -ForegroundColor Yellow
    # Secret encryption key (generated at the first creation, outside the repository) and
    # audit log policy, mounted on the control-plane node (as in scripts/create_cluster.sh).
    $cpDir = Join-Path $env:USERPROFILE ".config/scc-cluster/control-plane"
    New-Item -ItemType Directory -Force -Path $cpDir | Out-Null
    $encFile = Join-Path $cpDir "encryption-config.yaml"
    if (-not (Test-Path $encFile)) {
        $encKey = New-Object byte[] 32
        [System.Security.Cryptography.RandomNumberGenerator]::Fill($encKey)
        @(
            "apiVersion: apiserver.config.k8s.io/v1",
            "kind: EncryptionConfiguration",
            "resources:",
            "  - resources:",
            "      - secrets",
            "    providers:",
            "      - secretbox:",
            "          keys:",
            "            - name: key1",
            "              secret: $([Convert]::ToBase64String($encKey))",
            "      - identity: {}"
        ) | Set-Content -Path $encFile -Encoding ASCII
        Write-Host "[+] Secret encryption key generated in $encFile."
    }
    Copy-Item k8s/control-plane/audit-policy.yaml (Join-Path $cpDir "audit-policy.yaml") -Force
    $kindConfig = New-TemporaryFile
    try {
        (Get-Content -Raw k8s/kind-config.yaml) -replace "__SCC_CONTROL_PLANE_DIR__", ($cpDir -replace "\\", "/") | Set-Content -Path $kindConfig -Encoding UTF8
        kind create cluster --name $ClusterName --config $kindConfig.FullName
    } finally {
        Remove-Item $kindConfig -Force -ErrorAction SilentlyContinue
    }
}
$kindNodes = kind get nodes --name $ClusterName
if ($kindNodes) {
    docker update --restart=no $kindNodes | Out-Null
}

Write-Host "[+] Step 2: Zone namespaces (Pod Security restricted, quotas, no mounted token)..." -ForegroundColor Yellow
# Server-side apply: the default ServiceAccount is born with the namespace and must be updated, not created.
kubectl apply --server-side --force-conflicts -f k8s/namespaces.yaml

Write-Host "[+] Step 3: Loading the images into the KinD nodes..." -ForegroundColor Yellow
kind load docker-image "diabetes-api:$ImageTag" --name $ClusterName
kind load docker-image "diabetes-saas-api:$ImageTag" --name $ClusterName
kind load docker-image "diabetes-frontend:$ImageTag" --name $ClusterName
kind load docker-image "diabetes-trainer:$ImageTag" --name $ClusterName

Write-Host "[+] Step 4: Verifying the checksums of the third-party manifests saved in k8s/vendor..." -ForegroundColor Yellow
Test-VendorHash "k8s/vendor/nginx-ingress-f5-v5.8.1.yaml"
Test-VendorHash "k8s/vendor/metrics-server-v0.7.2.yaml"
Test-VendorHash "k8s/vendor/cnpg-1.30.2.yaml"
kubectl apply -f k8s/vendor/nginx-ingress-f5-v5.8.1.yaml
# 600s: pulling the controller image on KinD often takes more than 3 minutes.
kubectl wait --namespace nginx-ingress --for=condition=ready pod --selector=app.kubernetes.io/name=nginx-ingress --timeout=600s

# Hardening check: -enable-snippets=false in the Deployment, server-tokens in the ConfigMap.
$deployArgs = kubectl get deployment nginx-ingress-controller -n nginx-ingress -o jsonpath='{.spec.template.spec.containers[0].args}' 2>$null
if ($deployArgs -notmatch "-enable-snippets=false") {
    Write-Error "-enable-snippets=false not found in the F5 Deployment args."
    exit 1
}
$serverTokens = kubectl get cm nginx-ingress -n nginx-ingress -o jsonpath='{.data.server-tokens}' 2>$null
if ($serverTokens -ne "false") {
    Write-Error "server-tokens=false expected, found '$serverTokens'. Deploy stopped."
    exit 1
}
Write-Host "[ok] F5 hardening verified: -enable-snippets=false, server-tokens=false." -ForegroundColor Green

# metrics-server for autoscaling (HPA): manifest saved in the repository, already with --kubelet-insecure-tls.
kubectl apply -f k8s/vendor/metrics-server-v0.7.2.yaml

$opensslCmd = $null
$foundOpenSsl = Get-Command openssl -ErrorAction SilentlyContinue
if ($foundOpenSsl) { $opensslCmd = $foundOpenSsl.Source }
else {
    foreach ($cand in @("C:\Program Files\Git\usr\bin\openssl.exe", "C:\Program Files\OpenSSL-Win64\bin\openssl.exe")) {
        if (Test-Path $cand) { $opensslCmd = $cand; break }
    }
}
if (-not $opensslCmd) {
    Write-Error "OpenSSL not found. Install Git for Windows or run: winget install ShiningLight.OpenSSL."
    exit 1
}

# True if the TLS certificate of the Secret exists and does not expire in the next 30 days.
function Test-CertValid {
    param([string]$Ns, [string]$SecretName)
    $b64 = Invoke-Quiet { kubectl get secret $SecretName -n $Ns -o 'jsonpath={.data.tls\.crt}' }
    if ($LASTEXITCODE -ne 0 -or -not $b64) { return $false }
    $tmp = [System.IO.Path]::GetTempFileName()
    try {
        [System.IO.File]::WriteAllBytes($tmp, [Convert]::FromBase64String(($b64 -join "").Trim()))
        Invoke-Quiet { & $opensslCmd x509 -noout -checkend 2592000 -in $tmp } | Out-Null
        return ($LASTEXITCODE -eq 0)
    } finally {
        Remove-Item -Path $tmp -Force -ErrorAction SilentlyContinue
    }
}

function Set-TlsSecret {
    param([string]$Ns, [string]$SecretName, [string]$Crt, [string]$Key)
    kubectl delete secret $SecretName -n $Ns --ignore-not-found | Out-Null
    kubectl create secret tls $SecretName -n $Ns --cert=$Crt --key=$Key | Out-Null
}

# Edge TLS certificate: created at the first installation, renewed 30 days before it
# expires. It lives in the dmz with the VirtualServer; only the public certificate goes to the SLA monitor.
$certsRenewed = $false
if (-not (Test-CertValid $NsDmz "diabetes-tls-cert")) {
    Write-Host "[+] Issuing the edge TLS certificate..." -ForegroundColor Yellow
    $tempKey = [System.IO.Path]::GetTempFileName()
    $tempCrt = [System.IO.Path]::GetTempFileName()
    try {
        & $opensslCmd req -x509 -newkey rsa:2048 -nodes -days 365 `
            -keyout $tempKey -out $tempCrt `
            -subj "/CN=localhost/O=DiabetesEarlyWarning" `
            -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" `
            -addext "basicConstraints=CA:FALSE" `
            -addext "extendedKeyUsage=serverAuth" 2>$null
        Set-TlsSecret $NsDmz "diabetes-tls-cert" $tempCrt $tempKey
    } finally {
        Remove-Item -Path $tempKey, $tempCrt -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Host "[=] Edge TLS certificate valid: kept."
}
Set-ConfigMap $NsMon "gateway-ca" @("--from-literal=tls.crt=$(Get-SecretField $NsDmz 'diabetes-tls-cert' 'tls\.crt')")

# Internal CA: generated at the first installation and kept in the 'internal-ca-key' Secret,
# so the service certificates can be renewed without changing the CA.
$tmpTlsDir = Join-Path ([System.IO.Path]::GetTempPath()) ("scc-tls-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $tmpTlsDir | Out-Null
try {
    $caKey = Join-Path $tmpTlsDir "ca.key"
    $caCrt = Join-Path $tmpTlsDir "ca.crt"
    $newCa = $false
    if (Test-Secret $NsCa "internal-ca-key") {
        $crtB64 = (kubectl get secret internal-ca-key -n $NsCa -o 'jsonpath={.data.tls\.crt}') -join ""
        $keyB64 = (kubectl get secret internal-ca-key -n $NsCa -o 'jsonpath={.data.tls\.key}') -join ""
        [System.IO.File]::WriteAllBytes($caCrt, [Convert]::FromBase64String($crtB64.Trim()))
        [System.IO.File]::WriteAllBytes($caKey, [Convert]::FromBase64String($keyB64.Trim()))
    } else {
        & $opensslCmd req -x509 -newkey rsa:2048 -nodes -days 3650 `
            -keyout $caKey -out $caCrt `
            -subj "/CN=scc-internal-ca/O=DiabetesInternal" `
            -addext "basicConstraints=critical,CA:TRUE" `
            -addext "keyUsage=critical,keyCertSign,cRLSign" `
            -addext "subjectKeyIdentifier=hash" 2>$null
        kubectl create secret tls internal-ca-key -n $NsCa --cert=$caCrt --key=$caKey | Out-Null
        $newCa = $true
        Write-Host "[+] Internal CA generated (valid 10 years)."
    }
    foreach ($ns in $ProjectNamespaces) {
        Set-ConfigMap $ns "internal-ca" @("--from-file=ca.crt=$caCrt")
    }

    # Issues the certificate only if it is missing, expires within 30 days or the CA is new. It is valid for the
    # short name (clients in the same namespace) and for <service>.<namespace>.svc (other zones).
    function Issue-InternalCert {
        param([string]$Ns, [string]$SecretName, [string]$Svc, [string]$Extra = "")
        if ((-not $newCa) -and (Test-CertValid $Ns $SecretName)) { return }
        $san = "DNS:$Svc,DNS:$Svc.$Ns.svc,DNS:$Svc.$Ns.svc.cluster.local"
        if ($Extra) { $san += ",$Extra" }
        $san += ",DNS:localhost,IP:127.0.0.1"
        $srvKey = Join-Path $tmpTlsDir "$SecretName.key"
        $srvCsr = Join-Path $tmpTlsDir "$SecretName.csr"
        $srvCrt = Join-Path $tmpTlsDir "$SecretName.crt"
        $extFile = Join-Path $tmpTlsDir "$SecretName.ext"
        "subjectAltName=$san`nextendedKeyUsage=serverAuth`nbasicConstraints=CA:FALSE`nsubjectKeyIdentifier=hash`nauthorityKeyIdentifier=keyid:always" | Set-Content -Path $extFile -Encoding ASCII
        & $opensslCmd req -newkey rsa:2048 -nodes -keyout $srvKey -out $srvCsr -subj "/CN=$Svc/O=DiabetesInternal" 2>$null
        & $opensslCmd x509 -req -in $srvCsr -CA $caCrt -CAkey $caKey -CAcreateserial -out $srvCrt -days 365 -extfile $extFile 2>$null
        Set-TlsSecret $Ns $SecretName $srvCrt $srvKey
        $script:certsRenewed = $true
        Write-Host "[+] Internal certificate '$Ns/$SecretName' issued."
    }
    Issue-InternalCert $NsDmz "ingest-internal-tls" "diabetes-ingest-service"
    Issue-InternalCert $NsId "iam-internal-tls" "diabetes-iam-service"
    Issue-InternalCert $NsId "redis-identity-tls" "redis-identity"
    Issue-InternalCert $NsApp "patient-internal-tls" "diabetes-patient-service"
    Issue-InternalCert $NsApp "doctor-internal-tls" "diabetes-doctor-service"
    Issue-InternalCert $NsApp "manager-internal-tls" "diabetes-manager-service"
    Issue-InternalCert $NsApp "ml-internal-tls" "diabetes-forecasting-service" "DNS:diabetes-forecasting-headless,DNS:diabetes-forecasting-headless.$NsApp.svc"
    Issue-InternalCert $NsApp "redis-queue-tls" "redis-queue"
    Issue-InternalCert $NsData "model-repo-internal-tls" "diabetes-model-repo"
} finally {
    Remove-Item -Path $tmpTlsDir -Recurse -Force -ErrorAction SilentlyContinue
}

# Passwords, tokens and keys: read back from the existing Secrets, generated only at the first installation.
$pgPass         = Get-OrNew (Get-SecretField $NsData "saas-pg-auth" "password")
$iamPw          = Get-OrNew (Get-SecretField $NsData "pg-role-iam" "password")
$patientPw      = Get-OrNew (Get-SecretField $NsData "pg-role-patient" "password")
$doctorPw       = Get-OrNew (Get-SecretField $NsData "pg-role-doctor" "password")
$managerPw      = Get-OrNew (Get-SecretField $NsData "pg-role-manager" "password")
$workerPw       = Get-OrNew (Get-SecretField $NsData "pg-role-worker" "password")
$trainerPw      = Get-OrNew (Get-SecretField $NsData "pg-role-trainer" "password")
$aggregatorPw   = Get-OrNew (Get-SecretField $NsData "pg-role-aggregator" "password")
$retentionPw    = Get-OrNew (Get-SecretField $NsData "pg-role-retention" "password")
$slaPw          = Get-OrNew (Get-SecretField $NsData "pg-role-sla" "password")
# SLA monitor test patient: password (the token of its device is issued by the IAM, below).
$slaPatientPw   = Get-OrNew (Get-SecretField $NsMon "sla-monitor-secrets" "SLA_PATIENT_PASSWORD") 24
$trainSalt      = Get-OrNew (Get-SecretField $NsData "migrator-secrets" "TRAINING_PSEUDO_SALT")
$redisPass      = Get-OrNew (Get-SecretField $NsId "redis-secrets" "REDIS_PASSWORD")
$redisRevPass   = Get-OrNew (Get-SecretField $NsId "redis-secrets" "REDIS_REVOCATION_PASSWORD")
$redisRlPass    = Get-OrNew (Get-SecretField $NsId "redis-secrets" "REDIS_RATELIMIT_PASSWORD")
# Ingestion queue: separate Redis instance, one user for the producer and one for the consumer.
$queueIngestPass = Get-OrNew (Get-SecretField $NsApp "redis-queue-secrets" "REDIS_QUEUE_INGEST_PASSWORD")
$queueWorkerPass = Get-OrNew (Get-SecretField $NsApp "redis-queue-secrets" "REDIS_QUEUE_WORKER_PASSWORD")
$provisionToken = Get-OrNew (Get-SecretField $NsId "iam-secrets" "IAM_PROVISION_TOKEN") 32
$modelRepoToken = Get-OrNew (Get-SecretField $NsData "model-repo-secrets" "MODEL_REPO_UPLOAD_TOKEN") 32

$jwtPriv = Get-SecretField $NsId "iam-secrets" "JWT_PRIVATE_KEY_PEM"
$jwtPub  = Get-ConfigMapField $NsId "iam-jwt-public" "JWT_PUBLIC_KEY_PEM"
$modPriv = Get-SecretField $NsTrain "training-secrets" "MODEL_SIGNING_PRIVATE_KEY_PEM"
$modPub  = Get-ConfigMapField $NsApp "model-signing-public" "MODEL_SIGNING_PUBLIC_KEY_PEM"
$bkPub   = Get-ConfigMapField $NsData "pg-backup-public" "BACKUP_PUBLIC_KEY_B64"

if (-not $jwtPriv -or -not $jwtPub -or -not $modPriv -or -not $modPub -or -not $bkPub) {
    $keysJson = & $pyExe -m common.keygen --json | ConvertFrom-Json
    if (-not $jwtPriv -or -not $jwtPub) {
        $jwtPriv = $keysJson.jwt_private_pem; $jwtPub = $keysJson.jwt_public_pem
        kubectl delete secret iam-secrets -n $NsId --ignore-not-found | Out-Null
        Write-Host "[+] New Ed25519 pair for the IAM tokens."
    }
    if (-not $modPriv -or -not $modPub) {
        $modPriv = $keysJson.model_private_pem; $modPub = $keysJson.model_public_pem
        kubectl delete secret training-secrets -n $NsTrain --ignore-not-found | Out-Null
        Write-Host "[+] New Ed25519 pair for model signing."
    }
    if (-not $bkPub) {
        $bkPub = $keysJson.backup_public_b64
        # The backup private key stays outside the cluster; an existing one is never
        # overwritten because it is needed to decrypt the backups already taken.
        $bkDir = Join-Path $env:USERPROFILE ".config/scc-cluster"
        New-Item -ItemType Directory -Force -Path $bkDir | Out-Null
        $bkFile = Join-Path $bkDir "backup_private.b64"
        if (Test-Path $bkFile) {
            Move-Item $bkFile (Join-Path $bkDir ("backup_private." + (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss") + ".b64"))
        }
        $keysJson.backup_private_b64 | Set-Content -Path $bkFile -Encoding ASCII
        Write-Host "[+] New X25519 pair for the backups (private key in $bkFile)."
    }
}

# --- data: credentials of the PostgreSQL roles (CNPG managed.roles, zero CREATEROLE) and of the jobs.
Ensure-Secret $NsData "saas-pg-auth" "generic" @("--type=kubernetes.io/basic-auth", "--from-literal=username=saas_migrator", "--from-literal=password=$pgPass")
foreach ($pair in @(
    @("pg-role-iam", "saas_iam", $iamPw),
    @("pg-role-patient", "saas_patient", $patientPw),
    @("pg-role-doctor", "saas_doctor", $doctorPw),
    @("pg-role-manager", "saas_manager", $managerPw),
    @("pg-role-worker", "saas_worker", $workerPw),
    @("pg-role-trainer", "saas_trainer", $trainerPw),
    @("pg-role-aggregator", "saas_aggregator", $aggregatorPw),
    @("pg-role-retention", "saas_retention", $retentionPw),
    @("pg-role-sla", "saas_sla", $slaPw)
)) {
    Ensure-Secret $NsData $pair[0] "generic" @("--type=kubernetes.io/basic-auth", "--from-literal=username=$($pair[1])", "--from-literal=password=$($pair[2])")
    kubectl label secret $pair[0] -n $NsData cnpg.io/reload=true --overwrite | Out-Null
}

# Public keys: only in the namespaces of the services that use them.
Set-ConfigMap $NsData "pg-backup-public" @("--from-literal=BACKUP_PUBLIC_KEY_B64=$bkPub")
# The ingestion endpoint (dmz) verifies the device tokens with it.
foreach ($ns in @($NsId, $NsApp, $NsDmz)) { Set-ConfigMap $ns "iam-jwt-public" @("--from-literal=JWT_PUBLIC_KEY_PEM=$jwtPub") }
foreach ($ns in @($NsApp, $NsData)) { Set-ConfigMap $ns "model-signing-public" @("--from-literal=MODEL_SIGNING_PUBLIC_KEY_PEM=$modPub") }

$pgSsl = "sslmode=verify-full&sslrootcert=/etc/pg-ca/ca.crt"
# SQLAlchemy URL of a PostgreSQL role: TLS verified with the CA of the CNPG cluster, which
# lives in the data zone (name qualified with the namespace).
function Get-PgUrl {
    param([string]$Role, [string]$Password)
    return "postgresql+psycopg://${Role}:${Password}@diabetes-pg-rw.${NsData}.svc:5432/diabetes_saas?${pgSsl}"
}
Ensure-Secret $NsData "migrator-secrets" "generic" @(
    "--from-literal=POSTGRES_PASSWORD=$pgPass",
    "--from-literal=MIGRATOR_DATABASE_URL=$(Get-PgUrl saas_migrator $pgPass)",
    "--from-literal=TRAINING_PSEUDO_SALT=$trainSalt")
Ensure-Secret $NsData "aggregator-secrets" "generic" @("--from-literal=DATABASE_URL=$(Get-PgUrl saas_aggregator $aggregatorPw)")
Ensure-Secret $NsData "retention-secrets" "generic" @("--from-literal=DATABASE_URL=$(Get-PgUrl saas_retention $retentionPw)")
# The Model Repository receives only the publishing token, not the signing key.
Ensure-Secret $NsData "model-repo-secrets" "generic" @("--from-literal=MODEL_REPO_UPLOAD_TOKEN=$modelRepoToken")
# The seed job creates the SLA monitor test patient with these credentials.
Ensure-Secret $NsData "sla-monitor-secrets" "generic" @("--from-literal=SLA_PATIENT_PASSWORD=$slaPatientPw")

# --- identity
Ensure-Secret $NsId "iam-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_iam $iamPw)",
    "--from-literal=JWT_PRIVATE_KEY_PEM=$jwtPriv",
    "--from-literal=IAM_PROVISION_TOKEN=$provisionToken")
# AES-256 key of the TOTP secrets: a separate Secret, mounted only in the IAM.
Ensure-Secret $NsId "iam-totp-key" "generic" @("--from-literal=TOTP_ENCRYPTION_KEY=$(New-RandomHex -Bytes 32)")
Ensure-Secret $NsId "redis-secrets" "generic" @("--from-literal=REDIS_PASSWORD=$redisPass", "--from-literal=REDIS_REVOCATION_PASSWORD=$redisRevPass", "--from-literal=REDIS_RATELIMIT_PASSWORD=$redisRlPass")

# --- app
# The patient service does not register patients: no provisioning token.
Ensure-Secret $NsApp "patient-secrets" "generic" @("--from-literal=DATABASE_URL=$(Get-PgUrl saas_patient $patientPw)")
Ensure-Secret $NsApp "doctor-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_doctor $doctorPw)",
    "--from-literal=IAM_PROVISION_TOKEN=$provisionToken")
Ensure-Secret $NsApp "manager-secrets" "generic" @("--from-literal=DATABASE_URL=$(Get-PgUrl saas_manager $managerPw)")
Ensure-Secret $NsApp "worker-secrets" "generic" @("--from-literal=DATABASE_URL=$(Get-PgUrl saas_worker $workerPw)")
Ensure-Secret $NsApp "redis-queue-secrets" "generic" @(
    "--from-literal=REDIS_QUEUE_INGEST_PASSWORD=$queueIngestPass",
    "--from-literal=REDIS_QUEUE_WORKER_PASSWORD=$queueWorkerPass")

# --- dmz: the ingestion endpoint holds only the queue URL (set below), no database credential.
kubectl delete secret pg-role-ingest -n $NsData --ignore-not-found 2>$null | Out-Null
kubectl create secret generic ingest-secrets -n $NsDmz "--from-literal=REDIS_URL=" --dry-run=client -o yaml | kubectl apply -f - | Out-Null

# --- training: the only namespace with the model signing private key.
Ensure-Secret $NsTrain "training-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_trainer $trainerPw)",
    "--from-literal=MODEL_REPO_UPLOAD_TOKEN=$modelRepoToken",
    "--from-literal=MODEL_SIGNING_PRIVATE_KEY_PEM=$modPriv")

# --- monitoring. ALERT_WEBHOOK_URL (administrators' notification channel) is added by hand.
Ensure-Secret $NsMon "sla-monitor-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_sla $slaPw)",
    "--from-literal=SLA_PATIENT_PASSWORD=$slaPatientPw")

# Redis URL of each component: derived from the passwords, rewritten at every deploy so
# they follow the topology (identity store in the identity zone, queue in the app zone). The patch
# goes through a file so it does not depend on the quoting rules of native arguments.
function Set-SecretValue {
    param([string]$Ns, [string]$Secret, [string]$Key, [string]$Value)
    $patchFile = New-TemporaryFile
    try {
        @{ stringData = @{ $Key = $Value } } | ConvertTo-Json -Compress | Set-Content -Path $patchFile -Encoding ascii
        kubectl patch secret $Secret -n $Ns --type merge --patch-file $patchFile.FullName | Out-Null
    } finally {
        Remove-Item -Path $patchFile -Force -ErrorAction SilentlyContinue
    }
}
function Get-RedisUrl {
    param([string]$User, [string]$Password, [string]$Service)
    return "rediss://${User}:${Password}@${Service}:6379/0"
}
$identityStore = "redis-identity.$NsId.svc"
$queueHost = "redis-queue.$NsApp.svc"
Set-SecretValue $NsId "iam-secrets" "REDIS_URL" (Get-RedisUrl "" $redisPass $identityStore)
foreach ($s in @("patient-secrets", "doctor-secrets", "manager-secrets")) {
    Set-SecretValue $NsApp $s "REDIS_REVOCATION_URL" (Get-RedisUrl "revocation_ro" $redisRevPass $identityStore)
    Set-SecretValue $NsApp $s "REDIS_RATELIMIT_URL" (Get-RedisUrl "ratelimit_rw" $redisRlPass $identityStore)
}
Set-SecretValue $NsDmz "ingest-secrets" "REDIS_URL" (Get-RedisUrl "queue_ingest" $queueIngestPass $queueHost)
Set-SecretValue $NsApp "worker-secrets" "REDIS_URL" (Get-RedisUrl "queue_worker" $queueWorkerPass $queueHost)
Write-Host "[ok] Secrets present (existing ones kept, missing ones generated)." -ForegroundColor Green

Write-Host "[+] Step 5: CloudNativePG Operator, PostgreSQL HA, NetworkPolicy..." -ForegroundColor Yellow
# CloudNativePG 1.30.2: latest stable release (1.31 is still an RC). It supports PostgreSQL
# 15-18 and Kubernetes 1.34-1.36, which is why the kind node is pinned to 1.34.11.
kubectl apply --server-side --force-conflicts -f k8s/vendor/cnpg-1.30.2.yaml
kubectl rollout status deployment/cnpg-controller-manager -n cnpg-system --timeout=180s
kubectl apply -f k8s/networkpolicy.yaml
kubectl apply -f k8s/postgres-ha.yaml
Apply-TaggedManifest k8s/pg-backup-cronjob.yaml
kubectl wait --for=condition=Ready cluster/diabetes-pg -n $NsData --timeout=600s

# CA of the PostgreSQL cluster (created by CloudNativePG in the data zone): the clients of the other
# zones receive a copy of the certificate only, at every deploy (CNPG renews it by itself).
# No workload of the DMZ reaches PostgreSQL, so the DMZ receives no copy.
kubectl delete secret diabetes-pg-ca -n $NsDmz --ignore-not-found 2>$null | Out-Null
$pgCaCrt = Get-SecretField $NsData "diabetes-pg-ca" 'ca\.crt'
foreach ($ns in @($NsId, $NsApp, $NsTrain, $NsMon)) {
    kubectl create secret generic diabetes-pg-ca -n $ns "--from-literal=ca.crt=$pgCaCrt" --dry-run=client -o yaml | kubectl apply -f - | Out-Null
}

kubectl annotate cluster diabetes-pg -n $NsData ("scc.cluster/roles-sync=" + (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss")) --overwrite | Out-Null
# The migrations grant permissions only to the roles that exist: the deploy waits until CloudNativePG
# has created (or updated) each role with the password of its Secret.
foreach ($role in @("iam", "patient", "doctor", "manager", "worker", "trainer", "aggregator", "retention", "sla")) {
    $expectedRv = kubectl get secret "pg-role-$role" -n $NsData -o jsonpath='{.metadata.resourceVersion}'
    $currentRv = ""
    for ($i = 0; $i -lt 60; $i++) {
        $currentRv = kubectl get cluster diabetes-pg -n $NsData -o jsonpath="{.status.managedRolesStatus.passwordStatus.saas_$role.resourceVersion}" 2>$null
        if ($currentRv -eq $expectedRv) { break }
        Start-Sleep -Seconds 1
    }
    if ($currentRv -ne $expectedRv) {
        throw "Timeout syncing CNPG managed.roles for saas_$role (expected rv=$expectedRv, found=$currentRv)."
    }
}

Write-Host "[+] Step 6: Redis, Model Repository, Ed25519 baseline signature, Alembic (9 roles + views)..." -ForegroundColor Yellow
# Redis has no volume: a restart empties the queue and the identity store, so it is restarted
# only when the certificates have been renewed.
kubectl apply -f k8s/redis.yaml
Apply-TaggedManifest k8s/model-repo.yaml
if ($certsRenewed) {
    kubectl rollout restart deployment/diabetes-redis-queue -n $NsApp
    kubectl rollout restart deployment/diabetes-redis-identity -n $NsId
}
# The Model Repository keeps the versions on the PVC (Recreate strategy): the restart loses
# nothing and loads the freshly built image, which has the same tag.
kubectl rollout restart deployment/diabetes-model-repo -n $NsData
kubectl rollout status deployment/diabetes-redis-queue -n $NsApp --timeout=120s
kubectl rollout status deployment/diabetes-redis-identity -n $NsId --timeout=120s
kubectl rollout status deployment/diabetes-model-repo -n $NsData --timeout=120s

# Signs the baseline 1.0.0 manifest with Ed25519 and publishes it to the Model Repository.
# Token and key go through environment variables, removed right afterwards.
$pfLog = [System.IO.Path]::GetTempFileName()
$pfErr = [System.IO.Path]::GetTempFileName()
$repoPf = Start-Process kubectl -ArgumentList "port-forward", "-n", $NsData, "svc/diabetes-model-repo", "18002:443" -NoNewWindow -PassThru -RedirectStandardOutput $pfLog -RedirectStandardError $pfErr
try {
    Start-Sleep -Seconds 2
    $env:MODEL_REPO_UPLOAD_TOKEN = $modelRepoToken
    $env:MODEL_SIGNING_PRIVATE_KEY_PEM = $modPriv
    & $pyExe scripts/publish_baseline_model.py
    if ($LASTEXITCODE -ne 0) { throw "Publishing the baseline model failed." }
} finally {
    Remove-Item Env:MODEL_REPO_UPLOAD_TOKEN, Env:MODEL_SIGNING_PRIVATE_KEY_PEM -ErrorAction SilentlyContinue
    Stop-Process -Id $repoPf.Id -Force -ErrorAction SilentlyContinue
    Remove-Item $pfLog, $pfErr -ErrorAction SilentlyContinue
}

kubectl delete job diabetes-saas-seed -n $NsData --ignore-not-found | Out-Null
Apply-TaggedManifest k8s/seed-job.yaml
kubectl wait --for=condition=complete job/diabetes-saas-seed -n $NsData --timeout=180s
# The migrations may have revoked the permissions of a role marked ensure: absent: a new
# reconciliation lets CloudNativePG drop it straight away.
kubectl annotate cluster diabetes-pg -n $NsData ("scc.cluster/roles-sync=" + (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss") + "-post-migration") --overwrite | Out-Null

Write-Host "[+] Step 7: Deploying the per-zone microservices..." -ForegroundColor Yellow
Apply-TaggedManifest k8s/deployment.yaml
kubectl apply -f k8s/service.yaml
kubectl apply -f k8s/ml-headless-service.yaml
kubectl apply -f k8s/pdb.yaml
kubectl apply -f k8s/hpa.yaml
Apply-TaggedManifest k8s/iam-deployment.yaml
Apply-TaggedManifest k8s/patient-deployment.yaml
Apply-TaggedManifest k8s/doctor-deployment.yaml
Apply-TaggedManifest k8s/manager-deployment.yaml
Apply-TaggedManifest k8s/ingest-deployment.yaml
Apply-TaggedManifest k8s/ingestion-worker-deployment.yaml
kubectl apply -f k8s/worker-pdb.yaml
Apply-TaggedManifest k8s/frontend-deployment.yaml
kubectl apply -f k8s/frontend-service.yaml
kubectl apply -f k8s/frontend-pdb.yaml
Apply-TaggedManifest k8s/training-cronjob.yaml
Apply-TaggedManifest k8s/aggregation-cronjob.yaml
Apply-TaggedManifest k8s/retention-cronjob.yaml
Apply-TaggedManifest k8s/sla-monitor.yaml
kubectl apply -f k8s/ingress.yaml
# A VirtualServer (or VirtualServerRoute) that NGINX rejects leaves the earlier configuration
# in use, with pod IPs that the following rollout removes: the deploy stops instead of
# leaving the gateway without services.
foreach ($res in @(
    @("virtualserver", $NsDmz, "diabetes-gateway"),
    @("virtualserverroute", $NsId, "iam-auth"),
    @("virtualserverroute", $NsId, "iam-health"),
    @("virtualserverroute", $NsId, "iam-ready"),
    @("virtualserverroute", $NsApp, "patient-api"),
    @("virtualserverroute", $NsApp, "doctor-api"),
    @("virtualserverroute", $NsApp, "manager-api")
)) {
    # A Warning whose only message is "No endpoints found" is expected at the first installation: the state
    # is computed before the pods are ready and is not recomputed when they appear.
    $state = ""
    for ($i = 0; $i -lt 30; $i++) {
        $state = kubectl get $res[0] $res[2] -n $res[1] -o jsonpath='{.status.state}' 2>$null
        $message = kubectl get $res[0] $res[2] -n $res[1] -o jsonpath='{.status.message}' 2>$null
        $warnings = @((($message -replace '^.*with warning\(s\): ', '') -split ';') |
            ForEach-Object { $_.Trim() } | Where-Object { $_ -ne "" })
        $onlyMissingEndpoints = @($warnings | Where-Object { $_ -notlike "No endpoints found for service *" }).Count -eq 0
        if ($state -in @("Valid", "Invalid")) { break }
        # A Warning about routes not yet processed by the controller is transient: keep waiting.
        if ($state -eq "Warning" -and $onlyMissingEndpoints) { break }
        Start-Sleep -Seconds 2
    }
    if ($state -eq "Valid") { continue }
    if ($state -eq "Warning" -and $onlyMissingEndpoints) {
        Write-Host "    $($res[0]) $($res[1])/$($res[2]): applied, endpoints not ready yet (expected after the following rollout)."
        continue
    }
    throw "$($res[0]) $($res[1])/$($res[2]) state '$state': $message"
}
Write-Host "[OK] Gateway: VirtualServer and 6 VirtualServerRoutes accepted by NGINX." -ForegroundColor Green

# Stateless Deployments per namespace: restarted to load the freshly built images.
$deployments = @(
    @($NsApp, "diabetes-forecasting-api"), @($NsId, "diabetes-iam-api"), @($NsApp, "diabetes-patient-api"),
    @($NsApp, "diabetes-doctor-api"), @($NsApp, "diabetes-manager-api"), @($NsDmz, "diabetes-ingest-api"),
    @($NsApp, "diabetes-ingestion-worker"), @($NsDmz, "diabetes-frontend"), @($NsMon, "diabetes-sla-monitor")
)
foreach ($d in $deployments) { kubectl rollout restart "deployment/$($d[1])" -n $d[0] }
foreach ($d in $deployments) { kubectl rollout status "deployment/$($d[1])" -n $d[0] --timeout=180s }

# Token of the SLA monitor's simulated device: issued by the IAM (the only holder of the signing
# key) at every deploy, stored in a Secret mounted by the monitor, which renews it in memory.
$slaTokenLine = kubectl exec -n $NsId deploy/diabetes-iam-api -- python -m saas_app.device_cli token --patient SLA-MONITOR |
    Where-Object { $_ -like "DEVICE_TOKEN SLA-MONITOR *" } | Select-Object -First 1
if (-not $slaTokenLine) { throw "The IAM did not issue the device token of the SLA monitor." }
$slaToken = $slaTokenLine.Substring("DEVICE_TOKEN SLA-MONITOR ".Length).Trim()
kubectl create secret generic sla-device-token -n $NsMon "--from-literal=token=$slaToken" --dry-run=client -o yaml | kubectl apply -f - | Out-Null
kubectl rollout restart deployment/diabetes-sla-monitor -n $NsMon
kubectl rollout status deployment/diabetes-sla-monitor -n $NsMon --timeout=120s
Write-Host "[OK] Device token of the SLA monitor issued by the IAM." -ForegroundColor Green

Write-Host "`n[ok] Per-zone HA deployment completed! HTTPS portal: https://localhost" -ForegroundColor Green
kubectl get hpa -A
foreach ($ns in $ProjectNamespaces) { kubectl get pods -n $ns -o wide }
