# ==============================================================================
# FILE: scripts/deploy_k8s.ps1
# RUOLO: Pipeline PowerShell allineata a scripts/deploy_k8s.sh (deploy HA per zone).
#        Ripetibile: conserva dati e segreti; -Reset riparte da zero (con conferma).
# ==============================================================================
param(
    [string]$ImageTag = "1.0.0",
    # -Reset: elimina il cluster e tutti i suoi dati prima del deploy (stato vergine).
    [switch]$Reset,
    # -Force: salta la conferma di -Reset (per gli script).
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

# Esegue un comando nativo che puo' fallire (es. risorsa assente) senza interrompere lo script.
function Invoke-Quiet {
    param([scriptblock]$Block)
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { & $Block 2>$null } finally { $ErrorActionPreference = $old }
}

function Test-Secret {
    param([string]$Name)
    Invoke-Quiet { kubectl get secret $Name -o name } | Out-Null
    return ($LASTEXITCODE -eq 0)
}

# Legge un campo di un Secret esistente ("" se assente): i segreti non vengono mai rigenerati.
function Get-SecretField {
    param([string]$Name, [string]$Key)
    $b64 = Invoke-Quiet { kubectl get secret $Name -o "jsonpath={.data.$Key}" }
    if ($LASTEXITCODE -ne 0 -or -not $b64) { return "" }
    return [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String((($b64 -join "")).Trim()))
}

function Get-ConfigMapField {
    param([string]$Name, [string]$Key)
    $val = Invoke-Quiet { kubectl get configmap $Name -o "jsonpath={.data.$Key}" }
    if ($LASTEXITCODE -ne 0 -or -not $val) { return "" }
    return ($val -join "`n")
}

function Get-OrNew {
    param([string]$Value, [int]$Bytes = 16)
    if ($Value) { return $Value }
    return (New-RandomHex -Bytes $Bytes)
}

# Crea il Secret solo se manca.
function Ensure-Secret {
    param([string]$Name, [string]$Type, [string[]]$CreateArgs)
    if (Test-Secret $Name) { return }
    kubectl create secret $Type $Name @CreateArgs | Out-Null
    Write-Host "[+] Secret '$Name' creato."
}

function Test-VendorHash {
    param([string]$Manifest)
    $expected = (Get-Content -Raw "$Manifest.sha256").Trim().Split()[0].ToLower()
    $actual = (Get-FileHash -Algorithm SHA256 $Manifest).Hash.ToLower()
    if ($actual -ne $expected) {
        Write-Error "Checksum non valido per $Manifest ($actual != $expected)."
        exit 1
    }
}

Write-Host "Avvio deployment dell'infrastruttura Secure Cloud Computing (tag: $ImageTag)..." -ForegroundColor Cyan

foreach ($cmd in @("docker", "kubectl", "kind")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        Write-Error "Comando '$cmd' non trovato nel PATH. Installare i prerequisiti elencati nel README (sezione prerequisiti)."
    }
}

$existingClusters = kind get clusters 2>$null
if ($Reset -and ($existingClusters -contains $ClusterName)) {
    if (-not $Force) {
        Write-Warning "Il cluster '$ClusterName' verra' eliminato con database, volumi, Secret e chiavi."
        $answer = Read-Host "Digita 'reset' per confermare"
        if ($answer -ne "reset") { Write-Host "Annullato."; exit 1 }
    }
    kind delete cluster --name $ClusterName
    $existingClusters = @()
}

Write-Host "[+] Step 1: Compilazione delle 4 immagini Docker multi-stage non-root (tag $ImageTag)..." -ForegroundColor Yellow
docker build -t "diabetes-api:$ImageTag" -f docker/Dockerfile .
docker build -t "diabetes-saas-api:$ImageTag" -f docker/Dockerfile.saas .
docker build -t "diabetes-frontend:$ImageTag" -f docker/Dockerfile.frontend .
docker build -t "diabetes-trainer:$ImageTag" -f docker/Dockerfile.trainer .

if ($existingClusters -contains $ClusterName) {
    Write-Host "[=] Cluster KinD '$ClusterName' esistente: dati e segreti vengono conservati (per ripartire da zero: -Reset)." -ForegroundColor Yellow
    $kindNodes = kind get nodes --name $ClusterName
    docker start $kindNodes | Out-Null
    for ($i = 0; $i -lt 60; $i++) {
        Invoke-Quiet { kubectl get --raw=/readyz } | Out-Null
        if ($LASTEXITCODE -eq 0) { break }
        Start-Sleep -Seconds 2
    }
    kubectl wait --for=condition=Ready nodes --all --timeout=180s
} else {
    Write-Host "[+] Creazione cluster KinD (1 Master + 2 Workers)..." -ForegroundColor Yellow
    kind create cluster --name $ClusterName --config k8s/kind-config.yaml
}
$kindNodes = kind get nodes --name $ClusterName
if ($kindNodes) {
    docker update --restart=no $kindNodes | Out-Null
}

Write-Host "[+] Step 3: Caricamento immagini nei nodi KinD..." -ForegroundColor Yellow
kind load docker-image "diabetes-api:$ImageTag" --name $ClusterName
kind load docker-image "diabetes-saas-api:$ImageTag" --name $ClusterName
kind load docker-image "diabetes-frontend:$ImageTag" --name $ClusterName
kind load docker-image "diabetes-trainer:$ImageTag" --name $ClusterName

Write-Host "[+] Step 4: Verifica checksum dei manifest di terze parti salvati in k8s/vendor..." -ForegroundColor Yellow
Test-VendorHash "k8s/vendor/nginx-ingress-f5-v5.8.1.yaml"
Test-VendorHash "k8s/vendor/metrics-server-v0.7.2.yaml"
Test-VendorHash "k8s/vendor/cnpg-1.30.2.yaml"
kubectl apply -f k8s/vendor/nginx-ingress-f5-v5.8.1.yaml
# 600s: il pull dell'immagine del controller su KinD supera spesso i 3 minuti.
kubectl wait --namespace nginx-ingress --for=condition=ready pod --selector=app.kubernetes.io/name=nginx-ingress --timeout=600s

# Verifica hardening: -enable-snippets=false nel Deployment, server-tokens nella ConfigMap.
$deployArgs = kubectl get deployment nginx-ingress-controller -n nginx-ingress -o jsonpath='{.spec.template.spec.containers[0].args}' 2>$null
if ($deployArgs -notmatch "-enable-snippets=false") {
    Write-Error "-enable-snippets=false non trovato negli arg del Deployment F5."
    exit 1
}
$serverTokens = kubectl get cm nginx-ingress -n nginx-ingress -o jsonpath='{.data.server-tokens}' 2>$null
if ($serverTokens -ne "false") {
    Write-Error "server-tokens=false atteso, trovato '$serverTokens'. Deploy interrotto."
    exit 1
}
Write-Host "[ok] Hardening F5 verificato: -enable-snippets=false, server-tokens=false." -ForegroundColor Green

# metrics-server per l'autoscaling (HPA): manifest salvato nel repository, gia' con --kubelet-insecure-tls.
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
    Write-Error "OpenSSL non trovato. Installare Git for Windows o winget install ShiningLight.OpenSSL."
    exit 1
}

# Vero se il certificato TLS del Secret esiste e non scade nei prossimi 30 giorni.
function Test-CertValid {
    param([string]$SecretName)
    $b64 = Invoke-Quiet { kubectl get secret $SecretName -o 'jsonpath={.data.tls\.crt}' }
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
    param([string]$SecretName, [string]$Crt, [string]$Key)
    kubectl delete secret $SecretName --ignore-not-found | Out-Null
    kubectl create secret tls $SecretName --cert=$Crt --key=$Key | Out-Null
}

# Certificato edge TLS: creato alla prima installazione, rinnovato 30 giorni prima della scadenza.
$certsRenewed = $false
if (-not (Test-CertValid "diabetes-tls-cert")) {
    Write-Host "[+] Emissione certificato edge TLS..." -ForegroundColor Yellow
    $tempKey = [System.IO.Path]::GetTempFileName()
    $tempCrt = [System.IO.Path]::GetTempFileName()
    try {
        & $opensslCmd req -x509 -newkey rsa:2048 -nodes -days 365 `
            -keyout $tempKey -out $tempCrt `
            -subj "/CN=localhost/O=DiabetesEarlyWarning" `
            -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" `
            -addext "basicConstraints=CA:FALSE" `
            -addext "extendedKeyUsage=serverAuth" 2>$null
        Set-TlsSecret "diabetes-tls-cert" $tempCrt $tempKey
    } finally {
        Remove-Item -Path $tempKey, $tempCrt -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Host "[=] Certificato edge TLS valido: conservato."
}

# CA interna: generata alla prima installazione e conservata nel Secret 'internal-ca-key',
# cosi' i certificati dei servizi possono essere rinnovati senza cambiare la CA.
$tmpTlsDir = Join-Path ([System.IO.Path]::GetTempPath()) ("scc-tls-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $tmpTlsDir | Out-Null
try {
    $caKey = Join-Path $tmpTlsDir "ca.key"
    $caCrt = Join-Path $tmpTlsDir "ca.crt"
    $newCa = $false
    if (Test-Secret "internal-ca-key") {
        $crtB64 = (kubectl get secret internal-ca-key -o 'jsonpath={.data.tls\.crt}') -join ""
        $keyB64 = (kubectl get secret internal-ca-key -o 'jsonpath={.data.tls\.key}') -join ""
        [System.IO.File]::WriteAllBytes($caCrt, [Convert]::FromBase64String($crtB64.Trim()))
        [System.IO.File]::WriteAllBytes($caKey, [Convert]::FromBase64String($keyB64.Trim()))
    } else {
        & $opensslCmd req -x509 -newkey rsa:2048 -nodes -days 3650 `
            -keyout $caKey -out $caCrt `
            -subj "/CN=scc-internal-ca/O=DiabetesInternal" `
            -addext "basicConstraints=critical,CA:TRUE" `
            -addext "keyUsage=critical,keyCertSign,cRLSign" `
            -addext "subjectKeyIdentifier=hash" 2>$null
        kubectl create secret tls internal-ca-key --cert=$caCrt --key=$caKey | Out-Null
        $newCa = $true
        Write-Host "[+] CA interna generata (valida 10 anni)."
    }
    kubectl create configmap internal-ca "--from-file=ca.crt=$caCrt" --dry-run=client -o yaml | kubectl apply -f - | Out-Null

    # Emette il certificato solo se manca, scade entro 30 giorni o la CA e' nuova.
    function Issue-InternalCert {
        param([string]$SecretName, [string]$Cn, [string]$San)
        if ((-not $newCa) -and (Test-CertValid $SecretName)) { return }
        $srvKey = Join-Path $tmpTlsDir "$SecretName.key"
        $srvCsr = Join-Path $tmpTlsDir "$SecretName.csr"
        $srvCrt = Join-Path $tmpTlsDir "$SecretName.crt"
        $extFile = Join-Path $tmpTlsDir "$SecretName.ext"
        "subjectAltName=$San`nextendedKeyUsage=serverAuth`nbasicConstraints=CA:FALSE`nsubjectKeyIdentifier=hash`nauthorityKeyIdentifier=keyid:always" | Set-Content -Path $extFile -Encoding ASCII
        & $opensslCmd req -newkey rsa:2048 -nodes -keyout $srvKey -out $srvCsr -subj "/CN=$Cn/O=DiabetesInternal" 2>$null
        & $opensslCmd x509 -req -in $srvCsr -CA $caCrt -CAkey $caKey -CAcreateserial -out $srvCrt -days 365 -extfile $extFile 2>$null
        Set-TlsSecret $SecretName $srvCrt $srvKey
        $script:certsRenewed = $true
        Write-Host "[+] Certificato interno '$SecretName' emesso."
    }
    Issue-InternalCert "iam-internal-tls" "diabetes-iam-service" "DNS:diabetes-iam-service,DNS:diabetes-iam-service.default.svc,DNS:localhost,IP:127.0.0.1"
    Issue-InternalCert "patient-internal-tls" "diabetes-patient-service" "DNS:diabetes-patient-service,DNS:diabetes-patient-service.default.svc,DNS:localhost,IP:127.0.0.1"
    Issue-InternalCert "doctor-internal-tls" "diabetes-doctor-service" "DNS:diabetes-doctor-service,DNS:diabetes-doctor-service.default.svc,DNS:localhost,IP:127.0.0.1"
    Issue-InternalCert "manager-internal-tls" "diabetes-manager-service" "DNS:diabetes-manager-service,DNS:diabetes-manager-service.default.svc,DNS:localhost,IP:127.0.0.1"
    Issue-InternalCert "ingest-internal-tls" "diabetes-ingest-service" "DNS:diabetes-ingest-service,DNS:diabetes-ingest-service.default.svc,DNS:localhost,IP:127.0.0.1"
    Issue-InternalCert "ml-internal-tls" "diabetes-forecasting-service" "DNS:diabetes-forecasting-service,DNS:diabetes-forecasting-service.default.svc,DNS:diabetes-forecasting-headless,DNS:diabetes-forecasting-headless.default.svc,DNS:localhost,IP:127.0.0.1"
    Issue-InternalCert "model-repo-internal-tls" "diabetes-model-repo" "DNS:diabetes-model-repo,DNS:diabetes-model-repo.default.svc,DNS:localhost,IP:127.0.0.1"
    Issue-InternalCert "redis-queue-tls" "redis-queue" "DNS:redis-queue,DNS:redis-queue.default.svc,DNS:localhost,IP:127.0.0.1"
    Issue-InternalCert "redis-identity-tls" "redis-identity" "DNS:redis-identity,DNS:redis-identity.default.svc,DNS:localhost,IP:127.0.0.1"
} finally {
    Remove-Item -Path $tmpTlsDir -Recurse -Force -ErrorAction SilentlyContinue
}

# Password, token e chiavi: riletti dai Secret esistenti, generati solo alla prima installazione.
$pgPass         = Get-OrNew (Get-SecretField "saas-pg-auth" "password")
$iamPw          = Get-OrNew (Get-SecretField "pg-role-iam" "password")
$patientPw      = Get-OrNew (Get-SecretField "pg-role-patient" "password")
$doctorPw       = Get-OrNew (Get-SecretField "pg-role-doctor" "password")
$managerPw      = Get-OrNew (Get-SecretField "pg-role-manager" "password")
$ingestPw       = Get-OrNew (Get-SecretField "pg-role-ingest" "password")
$workerPw       = Get-OrNew (Get-SecretField "pg-role-worker" "password")
$trainerPw      = Get-OrNew (Get-SecretField "pg-role-trainer" "password")
$aggregatorPw   = Get-OrNew (Get-SecretField "pg-role-aggregator" "password")
$retentionPw    = Get-OrNew (Get-SecretField "pg-role-retention" "password")
$slaPw          = Get-OrNew (Get-SecretField "pg-role-sla" "password")
# Paziente di test dell'SLA monitor: password e chiave del dispositivo simulato.
$slaPatientPw   = Get-OrNew (Get-SecretField "sla-monitor-secrets" "SLA_PATIENT_PASSWORD") 24
$slaDeviceKey   = Get-OrNew (Get-SecretField "sla-monitor-secrets" "SLA_DEVICE_KEY") 32
$trainSalt      = Get-OrNew (Get-SecretField "migrator-secrets" "TRAINING_PSEUDO_SALT")
$redisPass      = Get-OrNew (Get-SecretField "redis-secrets" "REDIS_PASSWORD")
$redisRevPass   = Get-OrNew (Get-SecretField "redis-secrets" "REDIS_REVOCATION_PASSWORD")
$redisRlPass    = Get-OrNew (Get-SecretField "redis-secrets" "REDIS_RATELIMIT_PASSWORD")
# Coda di ingestione: istanza Redis separata, un utente per chi accoda e uno per chi consuma.
$queueIngestPass = Get-OrNew (Get-SecretField "redis-queue-secrets" "REDIS_QUEUE_INGEST_PASSWORD")
$queueWorkerPass = Get-OrNew (Get-SecretField "redis-queue-secrets" "REDIS_QUEUE_WORKER_PASSWORD")
$provisionToken = Get-OrNew (Get-SecretField "iam-secrets" "IAM_PROVISION_TOKEN") 32
$modelRepoToken = Get-OrNew (Get-SecretField "training-secrets" "MODEL_REPO_UPLOAD_TOKEN") 32

$jwtPriv = Get-SecretField "iam-secrets" "JWT_PRIVATE_KEY_PEM"
$jwtPub  = Get-ConfigMapField "iam-jwt-public" "JWT_PUBLIC_KEY_PEM"
$modPriv = Get-SecretField "training-secrets" "MODEL_SIGNING_PRIVATE_KEY_PEM"
$modPub  = Get-ConfigMapField "model-signing-public" "MODEL_SIGNING_PUBLIC_KEY_PEM"
$bkPub   = Get-ConfigMapField "pg-backup-public" "BACKUP_PUBLIC_KEY_B64"

if (-not $jwtPriv -or -not $jwtPub -or -not $modPriv -or -not $modPub -or -not $bkPub) {
    $keysJson = & $pyExe -c "import json; from cryptography.hazmat.primitives import serialization; from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey; from saas_app.backup_crypto import generate_backup_keypair; ed=lambda: (lambda k: (k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(), k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()))(Ed25519PrivateKey.generate()); jp,ju=ed(); mp,mu=ed(); bp,bu=generate_backup_keypair(); print(json.dumps({'jp':jp,'ju':ju,'mp':mp,'mu':mu,'bp':bp,'bu':bu}))" | ConvertFrom-Json
    if (-not $jwtPriv -or -not $jwtPub) {
        $jwtPriv = $keysJson.jp; $jwtPub = $keysJson.ju
        kubectl delete secret iam-secrets --ignore-not-found | Out-Null
        Write-Host "[+] Nuova coppia Ed25519 per i token dell'IAM."
    }
    if (-not $modPriv -or -not $modPub) {
        $modPriv = $keysJson.mp; $modPub = $keysJson.mu
        kubectl delete secret training-secrets --ignore-not-found | Out-Null
        Write-Host "[+] Nuova coppia Ed25519 per la firma dei modelli."
    }
    if (-not $bkPub) {
        $bkPub = $keysJson.bu
        # La chiave privata dei backup resta fuori dal cluster; una precedente non viene
        # sovrascritta perche' serve a decifrare i backup gia' fatti.
        $bkDir = Join-Path $env:USERPROFILE ".config/scc-cluster"
        New-Item -ItemType Directory -Force -Path $bkDir | Out-Null
        $bkFile = Join-Path $bkDir "backup_private.b64"
        if (Test-Path $bkFile) {
            Move-Item $bkFile (Join-Path $bkDir ("backup_private." + (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss") + ".b64"))
        }
        $keysJson.bp | Set-Content -Path $bkFile -Encoding ASCII
        Write-Host "[+] Nuova coppia X25519 per i backup (privata in $bkFile)."
    }
}

Ensure-Secret "saas-pg-auth" "generic" @("--type=kubernetes.io/basic-auth", "--from-literal=username=saas_migrator", "--from-literal=password=$pgPass")

foreach ($pair in @(
    @("pg-role-iam", "saas_iam", $iamPw),
    @("pg-role-patient", "saas_patient", $patientPw),
    @("pg-role-doctor", "saas_doctor", $doctorPw),
    @("pg-role-manager", "saas_manager", $managerPw),
    @("pg-role-ingest", "saas_ingest", $ingestPw),
    @("pg-role-worker", "saas_worker", $workerPw),
    @("pg-role-trainer", "saas_trainer", $trainerPw),
    @("pg-role-aggregator", "saas_aggregator", $aggregatorPw),
    @("pg-role-retention", "saas_retention", $retentionPw),
    @("pg-role-sla", "saas_sla", $slaPw)
)) {
    Ensure-Secret $pair[0] "generic" @("--type=kubernetes.io/basic-auth", "--from-literal=username=$($pair[1])", "--from-literal=password=$($pair[2])")
    kubectl label secret $pair[0] cnpg.io/reload=true --overwrite | Out-Null
}

kubectl create configmap pg-backup-public "--from-literal=BACKUP_PUBLIC_KEY_B64=$bkPub" --dry-run=client -o yaml | kubectl apply -f - | Out-Null
kubectl create configmap iam-jwt-public "--from-literal=JWT_PUBLIC_KEY_PEM=$jwtPub" --dry-run=client -o yaml | kubectl apply -f - | Out-Null
kubectl create configmap model-signing-public "--from-literal=MODEL_SIGNING_PUBLIC_KEY_PEM=$modPub" --dry-run=client -o yaml | kubectl apply -f - | Out-Null

$pgSsl = "sslmode=verify-full&sslrootcert=/etc/pg-ca/ca.crt"
# URL SQLAlchemy di un ruolo PostgreSQL: TLS verificato con la CA del cluster CNPG.
function Get-PgUrl {
    param([string]$Role, [string]$Password)
    return "postgresql+psycopg://${Role}:${Password}@diabetes-pg-rw:5432/diabetes_saas?${pgSsl}"
}
Ensure-Secret "redis-secrets" "generic" @("--from-literal=REDIS_PASSWORD=$redisPass", "--from-literal=REDIS_REVOCATION_PASSWORD=$redisRevPass", "--from-literal=REDIS_RATELIMIT_PASSWORD=$redisRlPass")
Ensure-Secret "migrator-secrets" "generic" @(
    "--from-literal=POSTGRES_PASSWORD=$pgPass",
    "--from-literal=MIGRATOR_DATABASE_URL=$(Get-PgUrl saas_migrator $pgPass)",
    "--from-literal=TRAINING_PSEUDO_SALT=$trainSalt")
Ensure-Secret "iam-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_iam $iamPw)",
    "--from-literal=JWT_PRIVATE_KEY_PEM=$jwtPriv",
    "--from-literal=IAM_PROVISION_TOKEN=$provisionToken")
# Chiave AES-256 dei segreti TOTP: Secret a parte, montato solo nell'IAM.
Ensure-Secret "iam-totp-key" "generic" @("--from-literal=TOTP_ENCRYPTION_KEY=$(New-RandomHex -Bytes 32)")
# Il servizio paziente non registra pazienti: nessun token di provisioning.
Ensure-Secret "patient-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_patient $patientPw)")
Ensure-Secret "doctor-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_doctor $doctorPw)",
    "--from-literal=IAM_PROVISION_TOKEN=$provisionToken")
Ensure-Secret "manager-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_manager $managerPw)")
Ensure-Secret "ingest-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_ingest $ingestPw)")
Ensure-Secret "worker-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_worker $workerPw)")
Ensure-Secret "redis-queue-secrets" "generic" @(
    "--from-literal=REDIS_QUEUE_INGEST_PASSWORD=$queueIngestPass",
    "--from-literal=REDIS_QUEUE_WORKER_PASSWORD=$queueWorkerPass")

# URL Redis di ogni componente: derivati dalle password, si riscrivono a ogni deploy così
# seguono la topologia (coda e identity store in istanze separate). La patch passa da un
# file per non dipendere dalle regole di quoting degli argomenti nativi di PowerShell.
function Set-SecretValue {
    param([string]$Secret, [string]$Key, [string]$Value)
    $patchFile = New-TemporaryFile
    try {
        @{ stringData = @{ $Key = $Value } } | ConvertTo-Json -Compress | Set-Content -Path $patchFile -Encoding ascii
        kubectl patch secret $Secret --type merge --patch-file $patchFile.FullName | Out-Null
    } finally {
        Remove-Item -Path $patchFile -Force -ErrorAction SilentlyContinue
    }
}
function Get-RedisUrl {
    param([string]$User, [string]$Password, [string]$Service)
    return "rediss://${User}:${Password}@${Service}:6379/0"
}
Set-SecretValue "iam-secrets" "REDIS_URL" (Get-RedisUrl "" $redisPass "redis-identity")
foreach ($s in @("patient-secrets", "doctor-secrets", "manager-secrets")) {
    Set-SecretValue $s "REDIS_REVOCATION_URL" (Get-RedisUrl "revocation_ro" $redisRevPass "redis-identity")
    Set-SecretValue $s "REDIS_RATELIMIT_URL" (Get-RedisUrl "ratelimit_rw" $redisRlPass "redis-identity")
}
Set-SecretValue "ingest-secrets" "REDIS_URL" (Get-RedisUrl "queue_ingest" $queueIngestPass "redis-queue")
Set-SecretValue "worker-secrets" "REDIS_URL" (Get-RedisUrl "queue_worker" $queueWorkerPass "redis-queue")
Ensure-Secret "aggregator-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_aggregator $aggregatorPw)")
Ensure-Secret "retention-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_retention $retentionPw)")
# ALERT_WEBHOOK_URL (canale di notifica degli amministratori) si aggiunge a mano se serve.
Ensure-Secret "sla-monitor-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_sla $slaPw)",
    "--from-literal=SLA_PATIENT_PASSWORD=$slaPatientPw",
    "--from-literal=SLA_DEVICE_KEY=$slaDeviceKey")
Ensure-Secret "training-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_trainer $trainerPw)",
    "--from-literal=MODEL_REPO_UPLOAD_TOKEN=$modelRepoToken",
    "--from-literal=MODEL_SIGNING_PRIVATE_KEY_PEM=$modPriv")
Write-Host "[ok] Segreti presenti (esistenti conservati, mancanti generati)." -ForegroundColor Green

Write-Host "[+] Step 5: CloudNativePG Operator, PostgreSQL HA, NetworkPolicy..." -ForegroundColor Yellow
# CloudNativePG 1.30.2: ultima release stabile (la 1.31 e' ancora in RC). Supporta PostgreSQL
# 15-18 e Kubernetes 1.34-1.36, che e' la ragione del pin del nodo kind a 1.34.11.
kubectl apply --server-side --force-conflicts -f k8s/vendor/cnpg-1.30.2.yaml
kubectl rollout status deployment/cnpg-controller-manager -n cnpg-system --timeout=180s
kubectl apply -f k8s/networkpolicy.yaml
kubectl apply -f k8s/postgres-ha.yaml
Apply-TaggedManifest k8s/pg-backup-cronjob.yaml
kubectl wait --for=condition=Ready cluster/diabetes-pg --timeout=600s
kubectl annotate cluster diabetes-pg ("scc.cluster/roles-sync=" + (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss")) --overwrite | Out-Null
# Le migrazioni concedono i permessi solo ai ruoli che esistono: si attende che CloudNativePG
# abbia creato (o aggiornato) ogni ruolo con la password del suo Secret.
foreach ($pair in @(@("pg-role-patient", "saas_patient"), @("pg-role-doctor", "saas_doctor"), @("pg-role-sla", "saas_sla"))) {
    $expectedRv = kubectl get secret $pair[0] -o jsonpath='{.metadata.resourceVersion}'
    $currentRv = ""
    for ($i = 0; $i -lt 60; $i++) {
        $currentRv = kubectl get cluster diabetes-pg -o jsonpath="{.status.managedRolesStatus.passwordStatus.$($pair[1]).resourceVersion}" 2>$null
        if ($currentRv -eq $expectedRv) { break }
        Start-Sleep -Seconds 1
    }
    if ($currentRv -ne $expectedRv) {
        throw "Timeout sincronizzazione managed.roles CNPG per $($pair[1]) (atteso rv=$expectedRv, trovato=$currentRv)."
    }
}

Write-Host "[+] Step 6: Redis, Model Repository, firma baseline Ed25519, Alembic (10 ruoli + viste)..." -ForegroundColor Yellow
# Redis non ha volume: un riavvio svuota coda e identity store, quindi lo si riavvia
# solo quando i certificati sono stati rinnovati.
kubectl apply -f k8s/redis.yaml
# Istanza unica delle versioni precedenti (coda e identity store insieme, con volume).
kubectl delete deployment/diabetes-redis service/redis-service pvc/redis-data secret/redis-internal-tls networkpolicy/redis-policy --ignore-not-found | Out-Null
Apply-TaggedManifest k8s/model-repo.yaml
if ($certsRenewed) {
    kubectl rollout restart deployment/diabetes-redis-queue deployment/diabetes-redis-identity
}
# Il Model Repository tiene le versioni sul PVC (strategia Recreate): il riavvio non perde
# nulla e serve a caricare l'immagine appena ricompilata, che ha lo stesso tag.
kubectl rollout restart deployment/diabetes-model-repo
kubectl rollout status deployment/diabetes-redis-queue --timeout=120s
kubectl rollout status deployment/diabetes-redis-identity --timeout=120s
kubectl rollout status deployment/diabetes-model-repo --timeout=120s

# Firma il manifest baseline 1.0.0 con Ed25519 e lo pubblica sul Model Repository.
# Token e chiave passano per variabili d'ambiente, rimosse subito dopo.
$pfLog = [System.IO.Path]::GetTempFileName()
$pfErr = [System.IO.Path]::GetTempFileName()
$repoPf = Start-Process kubectl -ArgumentList "port-forward", "svc/diabetes-model-repo", "18002:443" -NoNewWindow -PassThru -RedirectStandardOutput $pfLog -RedirectStandardError $pfErr
try {
    Start-Sleep -Seconds 2
    $env:MODEL_REPO_UPLOAD_TOKEN = $modelRepoToken
    $env:MODEL_SIGNING_PRIVATE_KEY_PEM = $modPriv
    & $pyExe scripts/publish_baseline_model.py
    if ($LASTEXITCODE -ne 0) { throw "Pubblicazione del modello baseline fallita." }
} finally {
    Remove-Item Env:MODEL_REPO_UPLOAD_TOKEN, Env:MODEL_SIGNING_PRIVATE_KEY_PEM -ErrorAction SilentlyContinue
    Stop-Process -Id $repoPf.Id -Force -ErrorAction SilentlyContinue
    Remove-Item $pfLog, $pfErr -ErrorAction SilentlyContinue
}

kubectl delete job diabetes-saas-seed --ignore-not-found | Out-Null
Apply-TaggedManifest k8s/seed-job.yaml
kubectl wait --for=condition=complete job/diabetes-saas-seed --timeout=180s
# Le migrazioni possono aver tolto i permessi a un ruolo in ensure: absent: una nuova
# riconciliazione permette a CloudNativePG di eliminarlo subito.
kubectl annotate cluster diabetes-pg ("scc.cluster/roles-sync=" + (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss") + "-post-migration") --overwrite | Out-Null

Write-Host "[+] Step 7: Deploy microservizi per zona..." -ForegroundColor Yellow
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
# Permesso di rollout del trainer delle versioni precedenti: il job ora pubblica soltanto.
kubectl delete role,rolebinding diabetes-trainer-ml-rollout --ignore-not-found | Out-Null
kubectl apply -f k8s/ingress.yaml
# A VirtualServer that NGINX rejects keeps the previous configuration, with the IPs of
# pods that the rollout below removes: the deploy fails instead of leaving the gateway down.
$vsState = ""
for ($i = 0; $i -lt 30; $i++) {
    $vsState = kubectl get virtualserver diabetes-gateway -o jsonpath='{.status.state}' 2>$null
    if ($vsState -eq "Valid") { break }
    Start-Sleep -Seconds 2
}
if ($vsState -ne "Valid") {
    throw "VirtualServer diabetes-gateway non valido: $(kubectl get virtualserver diabetes-gateway -o jsonpath='{.status.message}')"
}

foreach ($dep in @("diabetes-forecasting-api", "diabetes-iam-api", "diabetes-patient-api", "diabetes-doctor-api", "diabetes-manager-api", "diabetes-ingest-api", "diabetes-ingestion-worker", "diabetes-frontend", "diabetes-sla-monitor")) {
    kubectl rollout restart "deployment/$dep"
}
foreach ($dep in @("diabetes-forecasting-api", "diabetes-iam-api", "diabetes-patient-api", "diabetes-doctor-api", "diabetes-manager-api", "diabetes-ingest-api", "diabetes-ingestion-worker", "diabetes-frontend", "diabetes-sla-monitor")) {
    kubectl rollout status "deployment/$dep" --timeout=180s
}
# Servizio unico paziente+medico delle versioni precedenti: il gateway ora usa i due servizi
# separati e il ruolo saas_clinical viene eliminato da CloudNativePG (ensure: absent).
kubectl delete deployment/diabetes-clinical-api service/diabetes-clinical-service pdb/diabetes-clinical-pdb `
    hpa/diabetes-clinical-hpa networkpolicy/clinical-api-policy `
    secret/clinical-secrets secret/clinical-internal-tls secret/pg-role-clinical --ignore-not-found | Out-Null

Write-Host "`n[ok] Deployment HA per zone completato! Portale HTTPS: https://localhost" -ForegroundColor Green
kubectl get hpa
kubectl get pods -o wide
