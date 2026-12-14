# ==============================================================================
# FILE: scripts/deploy_k8s.ps1
# RUOLO: Pipeline PowerShell allineata a scripts/deploy_k8s.sh (deploy HA per zone).
#        Ripetibile: conserva dati e segreti; -Reset riparte da zero (con conferma).
#        Una zona per namespace (dmz, identity, app, data, training, monitoring).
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

# Namespace delle zone. La chiave privata della CA interna sta in kube-system, dove non gira
# nessun pod del progetto.
$NsDmz = "dmz"; $NsId = "identity"; $NsApp = "app"; $NsData = "data"; $NsTrain = "training"; $NsMon = "monitoring"
$NsCa = "kube-system"
$ProjectNamespaces = @($NsDmz, $NsId, $NsApp, $NsData, $NsTrain, $NsMon)

function Test-Secret {
    param([string]$Ns, [string]$Name)
    Invoke-Quiet { kubectl get secret $Name -n $Ns -o name } | Out-Null
    return ($LASTEXITCODE -eq 0)
}

# Legge un campo di un Secret esistente ("" se assente): i segreti non vengono mai rigenerati.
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

# Crea il Secret solo se manca.
function Ensure-Secret {
    param([string]$Ns, [string]$Name, [string]$Type, [string[]]$CreateArgs)
    if (Test-Secret $Ns $Name) { return }
    kubectl create secret $Type $Name -n $Ns @CreateArgs | Out-Null
    Write-Host "[+] Secret '$Ns/$Name' creato."
}

# ConfigMap con dati pubblici (certificati, chiavi pubbliche): riscritta a ogni deploy.
function Set-ConfigMap {
    param([string]$Ns, [string]$Name, [string[]]$CreateArgs)
    kubectl create configmap $Name -n $Ns @CreateArgs --dry-run=client -o yaml | kubectl apply -f - | Out-Null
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
    # Le versioni precedenti installavano tutto nel namespace default. Spostare il database in
    # un altro namespace significa crearne uno nuovo: il deploy non cancella dati da solo.
    Invoke-Quiet { kubectl get cluster.postgresql.cnpg.io diabetes-pg -n default -o name } | Out-Null
    if ($LASTEXITCODE -eq 0) {
        throw "Trovata un'installazione precedente nel namespace default (database compreso). Le zone ora hanno ciascuna il proprio namespace: ricrea il cluster con -Reset."
    }
} else {
    Write-Host "[+] Creazione cluster KinD (1 Master + 2 Workers, Secret cifrati in etcd, audit log)..." -ForegroundColor Yellow
    # Chiave di cifratura dei Secret (generata alla prima creazione, fuori dal repository) e
    # policy dell'audit log, montate sul nodo di controllo (come scripts/create_cluster.sh).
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
        Write-Host "[+] Chiave di cifratura dei Secret generata in $encFile."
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

Write-Host "[+] Step 2: Namespace delle zone (Pod Security restricted, quote, nessun token montato)..." -ForegroundColor Yellow
# Server-side apply: il ServiceAccount default nasce con il namespace e va aggiornato, non creato.
kubectl apply --server-side --force-conflicts -f k8s/namespaces.yaml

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

# Certificato edge TLS: creato alla prima installazione, rinnovato 30 giorni prima della
# scadenza. Sta nella dmz con il VirtualServer; il solo certificato pubblico va all'SLA monitor.
$certsRenewed = $false
if (-not (Test-CertValid $NsDmz "diabetes-tls-cert")) {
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
        Set-TlsSecret $NsDmz "diabetes-tls-cert" $tempCrt $tempKey
    } finally {
        Remove-Item -Path $tempKey, $tempCrt -Force -ErrorAction SilentlyContinue
    }
} else {
    Write-Host "[=] Certificato edge TLS valido: conservato."
}
Set-ConfigMap $NsMon "gateway-ca" @("--from-literal=tls.crt=$(Get-SecretField $NsDmz 'diabetes-tls-cert' 'tls\.crt')")

# CA interna: generata alla prima installazione e conservata nel Secret 'internal-ca-key',
# cosi' i certificati dei servizi possono essere rinnovati senza cambiare la CA.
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
        Write-Host "[+] CA interna generata (valida 10 anni)."
    }
    foreach ($ns in $ProjectNamespaces) {
        Set-ConfigMap $ns "internal-ca" @("--from-file=ca.crt=$caCrt")
    }

    # Emette il certificato solo se manca, scade entro 30 giorni o la CA e' nuova. Vale per il
    # nome breve (client nello stesso namespace) e per <service>.<namespace>.svc (altre zone).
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
        Write-Host "[+] Certificato interno '$Ns/$SecretName' emesso."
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

# Password, token e chiavi: riletti dai Secret esistenti, generati solo alla prima installazione.
$pgPass         = Get-OrNew (Get-SecretField $NsData "saas-pg-auth" "password")
$iamPw          = Get-OrNew (Get-SecretField $NsData "pg-role-iam" "password")
$patientPw      = Get-OrNew (Get-SecretField $NsData "pg-role-patient" "password")
$doctorPw       = Get-OrNew (Get-SecretField $NsData "pg-role-doctor" "password")
$managerPw      = Get-OrNew (Get-SecretField $NsData "pg-role-manager" "password")
$ingestPw       = Get-OrNew (Get-SecretField $NsData "pg-role-ingest" "password")
$workerPw       = Get-OrNew (Get-SecretField $NsData "pg-role-worker" "password")
$trainerPw      = Get-OrNew (Get-SecretField $NsData "pg-role-trainer" "password")
$aggregatorPw   = Get-OrNew (Get-SecretField $NsData "pg-role-aggregator" "password")
$retentionPw    = Get-OrNew (Get-SecretField $NsData "pg-role-retention" "password")
$slaPw          = Get-OrNew (Get-SecretField $NsData "pg-role-sla" "password")
# Paziente di test dell'SLA monitor: password e chiave del dispositivo simulato.
$slaPatientPw   = Get-OrNew (Get-SecretField $NsMon "sla-monitor-secrets" "SLA_PATIENT_PASSWORD") 24
$slaDeviceKey   = Get-OrNew (Get-SecretField $NsMon "sla-monitor-secrets" "SLA_DEVICE_KEY") 32
$trainSalt      = Get-OrNew (Get-SecretField $NsData "migrator-secrets" "TRAINING_PSEUDO_SALT")
$redisPass      = Get-OrNew (Get-SecretField $NsId "redis-secrets" "REDIS_PASSWORD")
$redisRevPass   = Get-OrNew (Get-SecretField $NsId "redis-secrets" "REDIS_REVOCATION_PASSWORD")
$redisRlPass    = Get-OrNew (Get-SecretField $NsId "redis-secrets" "REDIS_RATELIMIT_PASSWORD")
# Coda di ingestione: istanza Redis separata, un utente per chi accoda e uno per chi consuma.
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
    $keysJson = & $pyExe -c "import json; from cryptography.hazmat.primitives import serialization; from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey; from saas_app.backup_crypto import generate_backup_keypair; ed=lambda: (lambda k: (k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode(), k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()))(Ed25519PrivateKey.generate()); jp,ju=ed(); mp,mu=ed(); bp,bu=generate_backup_keypair(); print(json.dumps({'jp':jp,'ju':ju,'mp':mp,'mu':mu,'bp':bp,'bu':bu}))" | ConvertFrom-Json
    if (-not $jwtPriv -or -not $jwtPub) {
        $jwtPriv = $keysJson.jp; $jwtPub = $keysJson.ju
        kubectl delete secret iam-secrets -n $NsId --ignore-not-found | Out-Null
        Write-Host "[+] Nuova coppia Ed25519 per i token dell'IAM."
    }
    if (-not $modPriv -or -not $modPub) {
        $modPriv = $keysJson.mp; $modPub = $keysJson.mu
        kubectl delete secret training-secrets -n $NsTrain --ignore-not-found | Out-Null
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

# --- data: credenziali dei ruoli PostgreSQL (CNPG managed.roles, zero CREATEROLE) e dei job.
Ensure-Secret $NsData "saas-pg-auth" "generic" @("--type=kubernetes.io/basic-auth", "--from-literal=username=saas_migrator", "--from-literal=password=$pgPass")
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
    Ensure-Secret $NsData $pair[0] "generic" @("--type=kubernetes.io/basic-auth", "--from-literal=username=$($pair[1])", "--from-literal=password=$($pair[2])")
    kubectl label secret $pair[0] -n $NsData cnpg.io/reload=true --overwrite | Out-Null
}

# Chiavi pubbliche: solo nei namespace dei servizi che le usano.
Set-ConfigMap $NsData "pg-backup-public" @("--from-literal=BACKUP_PUBLIC_KEY_B64=$bkPub")
foreach ($ns in @($NsId, $NsApp)) { Set-ConfigMap $ns "iam-jwt-public" @("--from-literal=JWT_PUBLIC_KEY_PEM=$jwtPub") }
foreach ($ns in @($NsApp, $NsData)) { Set-ConfigMap $ns "model-signing-public" @("--from-literal=MODEL_SIGNING_PUBLIC_KEY_PEM=$modPub") }

$pgSsl = "sslmode=verify-full&sslrootcert=/etc/pg-ca/ca.crt"
# URL SQLAlchemy di un ruolo PostgreSQL: TLS verificato con la CA del cluster CNPG, che si
# trova nella zona data (nome qualificato con il namespace).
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
# Il Model Repository riceve solo il token di pubblicazione, non la chiave di firma.
Ensure-Secret $NsData "model-repo-secrets" "generic" @("--from-literal=MODEL_REPO_UPLOAD_TOKEN=$modelRepoToken")
# Il job di seed crea il paziente di test dell'SLA monitor con queste credenziali.
Ensure-Secret $NsData "sla-monitor-secrets" "generic" @(
    "--from-literal=SLA_PATIENT_PASSWORD=$slaPatientPw",
    "--from-literal=SLA_DEVICE_KEY=$slaDeviceKey")

# --- identity
Ensure-Secret $NsId "iam-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_iam $iamPw)",
    "--from-literal=JWT_PRIVATE_KEY_PEM=$jwtPriv",
    "--from-literal=IAM_PROVISION_TOKEN=$provisionToken")
# Chiave AES-256 dei segreti TOTP: Secret a parte, montato solo nell'IAM.
Ensure-Secret $NsId "iam-totp-key" "generic" @("--from-literal=TOTP_ENCRYPTION_KEY=$(New-RandomHex -Bytes 32)")
Ensure-Secret $NsId "redis-secrets" "generic" @("--from-literal=REDIS_PASSWORD=$redisPass", "--from-literal=REDIS_REVOCATION_PASSWORD=$redisRevPass", "--from-literal=REDIS_RATELIMIT_PASSWORD=$redisRlPass")

# --- app
# Il servizio paziente non registra pazienti: nessun token di provisioning.
Ensure-Secret $NsApp "patient-secrets" "generic" @("--from-literal=DATABASE_URL=$(Get-PgUrl saas_patient $patientPw)")
Ensure-Secret $NsApp "doctor-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_doctor $doctorPw)",
    "--from-literal=IAM_PROVISION_TOKEN=$provisionToken")
Ensure-Secret $NsApp "manager-secrets" "generic" @("--from-literal=DATABASE_URL=$(Get-PgUrl saas_manager $managerPw)")
Ensure-Secret $NsApp "worker-secrets" "generic" @("--from-literal=DATABASE_URL=$(Get-PgUrl saas_worker $workerPw)")
Ensure-Secret $NsApp "redis-queue-secrets" "generic" @(
    "--from-literal=REDIS_QUEUE_INGEST_PASSWORD=$queueIngestPass",
    "--from-literal=REDIS_QUEUE_WORKER_PASSWORD=$queueWorkerPass")

# --- dmz
Ensure-Secret $NsDmz "ingest-secrets" "generic" @("--from-literal=DATABASE_URL=$(Get-PgUrl saas_ingest $ingestPw)")

# --- training: unico namespace con la chiave privata di firma dei modelli.
Ensure-Secret $NsTrain "training-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_trainer $trainerPw)",
    "--from-literal=MODEL_REPO_UPLOAD_TOKEN=$modelRepoToken",
    "--from-literal=MODEL_SIGNING_PRIVATE_KEY_PEM=$modPriv")

# --- monitoring. ALERT_WEBHOOK_URL (canale di notifica degli amministratori) si aggiunge a mano.
Ensure-Secret $NsMon "sla-monitor-secrets" "generic" @(
    "--from-literal=DATABASE_URL=$(Get-PgUrl saas_sla $slaPw)",
    "--from-literal=SLA_PATIENT_PASSWORD=$slaPatientPw",
    "--from-literal=SLA_DEVICE_KEY=$slaDeviceKey")

# URL Redis di ogni componente: derivati dalle password, si riscrivono a ogni deploy così
# seguono la topologia (identity store nella zona identity, coda nella zona app). La patch
# passa da un file per non dipendere dalle regole di quoting degli argomenti nativi.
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
Write-Host "[ok] Segreti presenti (esistenti conservati, mancanti generati)." -ForegroundColor Green

Write-Host "[+] Step 5: CloudNativePG Operator, PostgreSQL HA, NetworkPolicy..." -ForegroundColor Yellow
# CloudNativePG 1.30.2: ultima release stabile (la 1.31 e' ancora in RC). Supporta PostgreSQL
# 15-18 e Kubernetes 1.34-1.36, che e' la ragione del pin del nodo kind a 1.34.11.
kubectl apply --server-side --force-conflicts -f k8s/vendor/cnpg-1.30.2.yaml
kubectl rollout status deployment/cnpg-controller-manager -n cnpg-system --timeout=180s
kubectl apply -f k8s/networkpolicy.yaml
kubectl apply -f k8s/postgres-ha.yaml
Apply-TaggedManifest k8s/pg-backup-cronjob.yaml
kubectl wait --for=condition=Ready cluster/diabetes-pg -n $NsData --timeout=600s

# CA del cluster PostgreSQL (creata da CloudNativePG nella zona data): i client delle altre
# zone ricevono una copia del solo certificato, a ogni deploy (CNPG la rinnova da sé).
$pgCaCrt = Get-SecretField $NsData "diabetes-pg-ca" 'ca\.crt'
foreach ($ns in @($NsDmz, $NsId, $NsApp, $NsTrain, $NsMon)) {
    kubectl create secret generic diabetes-pg-ca -n $ns "--from-literal=ca.crt=$pgCaCrt" --dry-run=client -o yaml | kubectl apply -f - | Out-Null
}

kubectl annotate cluster diabetes-pg -n $NsData ("scc.cluster/roles-sync=" + (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss")) --overwrite | Out-Null
# Le migrazioni concedono i permessi solo ai ruoli che esistono: si attende che CloudNativePG
# abbia creato (o aggiornato) ogni ruolo con la password del suo Secret.
foreach ($role in @("iam", "patient", "doctor", "manager", "ingest", "worker", "trainer", "aggregator", "retention", "sla")) {
    $expectedRv = kubectl get secret "pg-role-$role" -n $NsData -o jsonpath='{.metadata.resourceVersion}'
    $currentRv = ""
    for ($i = 0; $i -lt 60; $i++) {
        $currentRv = kubectl get cluster diabetes-pg -n $NsData -o jsonpath="{.status.managedRolesStatus.passwordStatus.saas_$role.resourceVersion}" 2>$null
        if ($currentRv -eq $expectedRv) { break }
        Start-Sleep -Seconds 1
    }
    if ($currentRv -ne $expectedRv) {
        throw "Timeout sincronizzazione managed.roles CNPG per saas_$role (atteso rv=$expectedRv, trovato=$currentRv)."
    }
}

Write-Host "[+] Step 6: Redis, Model Repository, firma baseline Ed25519, Alembic (10 ruoli + viste)..." -ForegroundColor Yellow
# Redis non ha volume: un riavvio svuota coda e identity store, quindi lo si riavvia
# solo quando i certificati sono stati rinnovati.
kubectl apply -f k8s/redis.yaml
Apply-TaggedManifest k8s/model-repo.yaml
if ($certsRenewed) {
    kubectl rollout restart deployment/diabetes-redis-queue -n $NsApp
    kubectl rollout restart deployment/diabetes-redis-identity -n $NsId
}
# Il Model Repository tiene le versioni sul PVC (strategia Recreate): il riavvio non perde
# nulla e serve a caricare l'immagine appena ricompilata, che ha lo stesso tag.
kubectl rollout restart deployment/diabetes-model-repo -n $NsData
kubectl rollout status deployment/diabetes-redis-queue -n $NsApp --timeout=120s
kubectl rollout status deployment/diabetes-redis-identity -n $NsId --timeout=120s
kubectl rollout status deployment/diabetes-model-repo -n $NsData --timeout=120s

# Firma il manifest baseline 1.0.0 con Ed25519 e lo pubblica sul Model Repository.
# Token e chiave passano per variabili d'ambiente, rimosse subito dopo.
$pfLog = [System.IO.Path]::GetTempFileName()
$pfErr = [System.IO.Path]::GetTempFileName()
$repoPf = Start-Process kubectl -ArgumentList "port-forward", "-n", $NsData, "svc/diabetes-model-repo", "18002:443" -NoNewWindow -PassThru -RedirectStandardOutput $pfLog -RedirectStandardError $pfErr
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

kubectl delete job diabetes-saas-seed -n $NsData --ignore-not-found | Out-Null
Apply-TaggedManifest k8s/seed-job.yaml
kubectl wait --for=condition=complete job/diabetes-saas-seed -n $NsData --timeout=180s
# Le migrazioni possono aver tolto i permessi a un ruolo in ensure: absent: una nuova
# riconciliazione permette a CloudNativePG di eliminarlo subito.
kubectl annotate cluster diabetes-pg -n $NsData ("scc.cluster/roles-sync=" + (Get-Date).ToUniversalTime().ToString("yyyyMMddHHmmss") + "-post-migration") --overwrite | Out-Null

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
kubectl apply -f k8s/ingress.yaml
# Un VirtualServer (o una VirtualServerRoute) che NGINX rifiuta lascia in uso la configurazione
# precedente, con gli IP di pod che il rollout seguente elimina: il deploy si ferma invece di
# lasciare il gateway senza servizi.
foreach ($res in @(
    @("virtualserver", $NsDmz, "diabetes-gateway"),
    @("virtualserverroute", $NsId, "iam-auth"),
    @("virtualserverroute", $NsId, "iam-health"),
    @("virtualserverroute", $NsId, "iam-ready"),
    @("virtualserverroute", $NsApp, "patient-api"),
    @("virtualserverroute", $NsApp, "doctor-api"),
    @("virtualserverroute", $NsApp, "manager-api")
)) {
    # Warning con il solo avviso "No endpoints found" e' atteso alla prima installazione: lo stato
    # viene calcolato prima che i pod siano pronti e non viene ricalcolato quando compaiono.
    $state = ""
    for ($i = 0; $i -lt 30; $i++) {
        $state = kubectl get $res[0] $res[2] -n $res[1] -o jsonpath='{.status.state}' 2>$null
        if ($state -in @("Valid", "Warning", "Invalid")) { break }
        Start-Sleep -Seconds 2
    }
    $message = kubectl get $res[0] $res[2] -n $res[1] -o jsonpath='{.status.message}' 2>$null
    $warnings = @((($message -replace '^.*with warning\(s\): ', '') -split ';') |
        ForEach-Object { $_.Trim() } | Where-Object { $_ -ne "" })
    $onlyMissingEndpoints = @($warnings | Where-Object { $_ -notlike "No endpoints found for service *" }).Count -eq 0
    if ($state -eq "Valid") { continue }
    if ($state -eq "Warning" -and $onlyMissingEndpoints) {
        Write-Host "    $($res[0]) $($res[1])/$($res[2]): applicato, endpoint non ancora pronti (attesi dal rollout seguente)."
        continue
    }
    throw "$($res[0]) $($res[1])/$($res[2]) stato '$state': $message"
}
Write-Host "[OK] Gateway: VirtualServer e 6 VirtualServerRoute accettati da NGINX." -ForegroundColor Green

# Deployment stateless per namespace: riavviati per caricare le immagini appena ricompilate.
$deployments = @(
    @($NsApp, "diabetes-forecasting-api"), @($NsId, "diabetes-iam-api"), @($NsApp, "diabetes-patient-api"),
    @($NsApp, "diabetes-doctor-api"), @($NsApp, "diabetes-manager-api"), @($NsDmz, "diabetes-ingest-api"),
    @($NsApp, "diabetes-ingestion-worker"), @($NsDmz, "diabetes-frontend"), @($NsMon, "diabetes-sla-monitor")
)
foreach ($d in $deployments) { kubectl rollout restart "deployment/$($d[1])" -n $d[0] }
foreach ($d in $deployments) { kubectl rollout status "deployment/$($d[1])" -n $d[0] --timeout=180s }

Write-Host "`n[ok] Deployment HA per zone completato! Portale HTTPS: https://localhost" -ForegroundColor Green
kubectl get hpa -A
foreach ($ns in $ProjectNamespaces) { kubectl get pods -n $ns -o wide }
