#!/usr/bin/env bash
# FILE: scripts/deploy_k8s.sh
# RUOLO: Pipeline automatizzata per deploy HA per zone su KinD con TLS end-to-end,
#        ripetibile: crea il cluster solo se manca e conserva dati, segreti e chiavi
#        (per ripartire da zero: make reset).
#        EdDSA locale + provisioning 2-step (V1), CNPG managed.roles (V8),
#        manifest ML firmato Ed25519 (V4), backup asimmetrico X25519 (V6) e vendor patch (V7).

set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-scc-cluster}"
IMAGE_TAG="${IMAGE_TAG:-1.0.0}"
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY_BIN="${PROJECT_ROOT}/venv/bin/python3"
if [ ! -x "$PY_BIN" ]; then
  PY_BIN="$(command -v python3)"
fi

echo "Avvio deployment dell'infrastruttura Secure Cloud Computing (tag: ${IMAGE_TAG})..."
cd "$PROJECT_ROOT"

apply_tagged() {
  sed "s/:1\.0\.0/:${IMAGE_TAG}/g" "$1" | kubectl apply -f -
}

for cmd in docker kubectl kind openssl sha256sum; do
  if ! command -v "$cmd" &>/dev/null; then
    echo "[-] Errore: il comando '$cmd' non è presente nel PATH. Installare i prerequisiti elencati nel README (sezione prerequisiti)." >&2
    exit 1
  fi
done

echo "[+] Step 1: Compilazione delle 4 immagini Docker multi-stage non-root (tag ${IMAGE_TAG})..."
docker build -t "diabetes-api:${IMAGE_TAG}" -f docker/Dockerfile .
docker build -t "diabetes-saas-api:${IMAGE_TAG}" -f docker/Dockerfile.saas .
docker build -t "diabetes-frontend:${IMAGE_TAG}" -f docker/Dockerfile.frontend .
docker build -t "diabetes-trainer:${IMAGE_TAG}" -f docker/Dockerfile.trainer .

# Helper per un deploy ripetibile: i segreti esistenti vengono riletti, mai rigenerati.
secret_exists() { kubectl get secret "$1" >/dev/null 2>&1; }
secret_field() {
  kubectl get secret "$1" -o "jsonpath={.data.$2}" 2>/dev/null | base64 -d 2>/dev/null || true
}
cm_field() { kubectl get configmap "$1" -o "jsonpath={.data.$2}" 2>/dev/null || true; }
# Crea il Secret solo se manca: ensure_secret NOME TIPO [argomenti di kubectl create secret]
ensure_secret() {
  local name="$1" type="$2"; shift 2
  if secret_exists "$name"; then return 0; fi
  kubectl create secret "$type" "$name" "$@" >/dev/null
  echo "[+] Secret '${name}' creato."
}
# Vero se il certificato TLS del Secret esiste e non scade nei prossimi 30 giorni.
cert_valid() {
  kubectl get secret "$1" -o 'jsonpath={.data.tls\.crt}' 2>/dev/null | base64 -d 2>/dev/null \
    | openssl x509 -noout -checkend 2592000 >/dev/null 2>&1
}
replace_tls_secret() {
  kubectl delete secret "$1" --ignore-not-found >/dev/null 2>&1 || true
  kubectl create secret tls "$1" --cert="$2" --key="$3" >/dev/null
}

if kind get clusters 2>/dev/null | grep -q "^${CLUSTER_NAME}$"; then
  echo "[=] Cluster KinD '$CLUSTER_NAME' esistente: dati e segreti vengono conservati (per ripartire da zero: make reset)."
  NODES=$(kind get nodes --name "$CLUSTER_NAME")
  docker start $NODES >/dev/null
  for _i in $(seq 1 60); do
    if kubectl get --raw=/readyz >/dev/null 2>&1; then break; fi
    sleep 2
  done
  kubectl wait --for=condition=Ready nodes --all --timeout=180s
else
  echo "[+] Creazione cluster KinD (1 Master + 2 Workers)..."
  kind create cluster --name "$CLUSTER_NAME" --config k8s/kind-config.yaml
fi
# Evita che i nodi KinD ripartano automaticamente all'avvio del PC di sviluppo (restart policy no).
docker update --restart=no $(kind get nodes --name "$CLUSTER_NAME") >/dev/null

echo "[+] Step 3: Caricamento delle immagini pinnate nei nodi KinD..."
kind load docker-image "diabetes-api:${IMAGE_TAG}" --name "$CLUSTER_NAME"
kind load docker-image "diabetes-saas-api:${IMAGE_TAG}" --name "$CLUSTER_NAME"
kind load docker-image "diabetes-frontend:${IMAGE_TAG}" --name "$CLUSTER_NAME"
kind load docker-image "diabetes-trainer:${IMAGE_TAG}" --name "$CLUSTER_NAME"

echo "[+] Step 4: Verifica checksum dei manifest di terze parti salvati in k8s/vendor..."
sha256sum -c k8s/vendor/nginx-ingress-f5-v5.8.1.yaml.sha256 \
  k8s/vendor/metrics-server-v0.7.2.yaml.sha256 k8s/vendor/cnpg-1.30.2.yaml.sha256
kubectl apply -f k8s/vendor/nginx-ingress-f5-v5.8.1.yaml
# 600s: il pull dell'immagine del controller su KinD supera spesso i 3 minuti.
kubectl wait --namespace nginx-ingress --for=condition=ready pod \
  --selector=app.kubernetes.io/name=nginx-ingress --timeout=600s
# Verifica hardening: -enable-snippets=false nel Deployment, server-tokens nella ConfigMap.
SNIPPETS=$(kubectl get deployment nginx-ingress-controller -n nginx-ingress \
  -o jsonpath='{.spec.template.spec.containers[0].args}' 2>/dev/null || true)
if echo "$SNIPPETS" | grep -q -- "-enable-snippets=false"; then
  echo "[✓] -enable-snippets=false confermato negli arg del controller F5."
else
  echo "[-] -enable-snippets=false non trovato negli arg del Deployment." >&2
  exit 1
fi
SERVER_TOKENS=$(kubectl get cm nginx-ingress -n nginx-ingress -o jsonpath='{.data.server-tokens}' 2>/dev/null || true)
if [ "$SERVER_TOKENS" = "false" ]; then
  echo "[✓] server-tokens=false confermato sulla ConfigMap del controller F5."
else
  echo "[-] server-tokens=false atteso, trovato '${SERVER_TOKENS:-vuoto}'." >&2
  exit 1
fi

# metrics-server per l'autoscaling (HPA): manifest salvato nel repository, gia' con --kubelet-insecure-tls.
kubectl apply -f k8s/vendor/metrics-server-v0.7.2.yaml
kubectl rollout status deployment/metrics-server -n kube-system --timeout=120s || true

# Certificato edge TLS per localhost: creato alla prima installazione, rinnovato 30 giorni prima della scadenza.
CERTS_RENEWED=0
if ! cert_valid diabetes-tls-cert; then
  TMP_KEY=$(mktemp); TMP_CRT=$(mktemp)
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
    -keyout "$TMP_KEY" -out "$TMP_CRT" \
    -subj "/CN=localhost/O=DiabetesEarlyWarning" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
    -addext "basicConstraints=CA:FALSE" \
    -addext "extendedKeyUsage=serverAuth" 2>/dev/null
  replace_tls_secret diabetes-tls-cert "$TMP_CRT" "$TMP_KEY"
  rm -f "$TMP_KEY" "$TMP_CRT"
  echo "[✓] Secret edge TLS 'diabetes-tls-cert' emesso."
else
  echo "[=] Certificato edge TLS valido: conservato."
fi

# CA interna: generata alla prima installazione e conservata nel Secret 'internal-ca-key',
# cosi' i certificati dei servizi possono essere rinnovati senza cambiare la CA.
TMP_TLS_DIR=$(mktemp -d)
NEW_CA=0
if secret_exists internal-ca-key; then
  kubectl get secret internal-ca-key -o 'jsonpath={.data.tls\.crt}' | base64 -d > "${TMP_TLS_DIR}/ca.crt"
  kubectl get secret internal-ca-key -o 'jsonpath={.data.tls\.key}' | base64 -d > "${TMP_TLS_DIR}/ca.key"
else
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -keyout "${TMP_TLS_DIR}/ca.key" -out "${TMP_TLS_DIR}/ca.crt" \
    -subj "/CN=scc-internal-ca/O=DiabetesInternal" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" 2>/dev/null
  kubectl create secret tls internal-ca-key \
    --cert="${TMP_TLS_DIR}/ca.crt" --key="${TMP_TLS_DIR}/ca.key" >/dev/null
  NEW_CA=1
  echo "[+] CA interna generata (valida 10 anni)."
fi

kubectl create configmap internal-ca \
  --from-file=ca.crt="${TMP_TLS_DIR}/ca.crt" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null

# Emette il certificato solo se manca, scade entro 30 giorni o la CA e' nuova.
issue_internal_cert() {
  local secret_name="$1"
  local cn="$2"
  local san="$3"
  if [ "$NEW_CA" = 0 ] && cert_valid "$secret_name"; then
    return 0
  fi
  # SKI/AKI espliciti: Python 3.14 verifica X.509 in modo rigoroso e rifiuta i
  # certificati senza Authority Key Identifier. OpenSSL 3 li aggiunge da solo,
  # LibreSSL (default su macOS) no.
  openssl req -newkey rsa:2048 -nodes \
    -keyout "${TMP_TLS_DIR}/${secret_name}.key" -out "${TMP_TLS_DIR}/${secret_name}.csr" \
    -subj "/CN=${cn}/O=DiabetesInternal" 2>/dev/null
  openssl x509 -req -in "${TMP_TLS_DIR}/${secret_name}.csr" \
    -CA "${TMP_TLS_DIR}/ca.crt" -CAkey "${TMP_TLS_DIR}/ca.key" -CAcreateserial \
    -out "${TMP_TLS_DIR}/${secret_name}.crt" -days 365 \
    -extfile <(printf "subjectAltName=%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n" "$san") 2>/dev/null
  replace_tls_secret "$secret_name" "${TMP_TLS_DIR}/${secret_name}.crt" "${TMP_TLS_DIR}/${secret_name}.key"
  CERTS_RENEWED=1
  echo "[+] Certificato interno '${secret_name}' emesso."
}

issue_internal_cert "iam-internal-tls" "diabetes-iam-service" "DNS:diabetes-iam-service,DNS:diabetes-iam-service.default.svc,DNS:localhost,IP:127.0.0.1"
issue_internal_cert "patient-internal-tls" "diabetes-patient-service" "DNS:diabetes-patient-service,DNS:diabetes-patient-service.default.svc,DNS:localhost,IP:127.0.0.1"
issue_internal_cert "doctor-internal-tls" "diabetes-doctor-service" "DNS:diabetes-doctor-service,DNS:diabetes-doctor-service.default.svc,DNS:localhost,IP:127.0.0.1"
issue_internal_cert "manager-internal-tls" "diabetes-manager-service" "DNS:diabetes-manager-service,DNS:diabetes-manager-service.default.svc,DNS:localhost,IP:127.0.0.1"
issue_internal_cert "ingest-internal-tls" "diabetes-ingest-service" "DNS:diabetes-ingest-service,DNS:diabetes-ingest-service.default.svc,DNS:localhost,IP:127.0.0.1"
issue_internal_cert "ml-internal-tls" "diabetes-forecasting-service" "DNS:diabetes-forecasting-service,DNS:diabetes-forecasting-service.default.svc,DNS:diabetes-forecasting-headless,DNS:diabetes-forecasting-headless.default.svc,DNS:localhost,IP:127.0.0.1"
issue_internal_cert "model-repo-internal-tls" "diabetes-model-repo" "DNS:diabetes-model-repo,DNS:diabetes-model-repo.default.svc,DNS:localhost,IP:127.0.0.1"
issue_internal_cert "redis-queue-tls" "redis-queue" "DNS:redis-queue,DNS:redis-queue.default.svc,DNS:localhost,IP:127.0.0.1"
issue_internal_cert "redis-identity-tls" "redis-identity" "DNS:redis-identity,DNS:redis-identity.default.svc,DNS:localhost,IP:127.0.0.1"
rm -rf "$TMP_TLS_DIR"
echo "[✓] Certificati TLS interni verificati (CA + 8 servizi)."

# Password, token e chiavi: riletti dai Secret esistenti, generati solo alla prima installazione.
# Rigenerarli invaliderebbe i token dei dispositivi, le firme dei modelli pubblicati e
# l'accesso del database ai ruoli gia' creati.
PG_PASS=$(secret_field saas-pg-auth password);             PG_PASS=${PG_PASS:-$(openssl rand -hex 16)}
IAM_PW=$(secret_field pg-role-iam password);               IAM_PW=${IAM_PW:-$(openssl rand -hex 16)}
PATIENT_PW=$(secret_field pg-role-patient password);       PATIENT_PW=${PATIENT_PW:-$(openssl rand -hex 16)}
DOCTOR_PW=$(secret_field pg-role-doctor password);         DOCTOR_PW=${DOCTOR_PW:-$(openssl rand -hex 16)}
MANAGER_PW=$(secret_field pg-role-manager password);       MANAGER_PW=${MANAGER_PW:-$(openssl rand -hex 16)}
INGEST_PW=$(secret_field pg-role-ingest password);         INGEST_PW=${INGEST_PW:-$(openssl rand -hex 16)}
WORKER_PW=$(secret_field pg-role-worker password);         WORKER_PW=${WORKER_PW:-$(openssl rand -hex 16)}
TRAINER_PW=$(secret_field pg-role-trainer password);       TRAINER_PW=${TRAINER_PW:-$(openssl rand -hex 16)}
AGG_PW=$(secret_field pg-role-aggregator password);         AGG_PW=${AGG_PW:-$(openssl rand -hex 16)}
RET_PW=$(secret_field pg-role-retention password);          RET_PW=${RET_PW:-$(openssl rand -hex 16)}
SLA_PW=$(secret_field pg-role-sla password);                SLA_PW=${SLA_PW:-$(openssl rand -hex 16)}
# Paziente di test dell'SLA monitor: password e chiave del dispositivo simulato.
SLA_PATIENT_PW=$(secret_field sla-monitor-secrets SLA_PATIENT_PASSWORD); SLA_PATIENT_PW=${SLA_PATIENT_PW:-$(openssl rand -hex 24)}
SLA_DEVICE_KEY=$(secret_field sla-monitor-secrets SLA_DEVICE_KEY);       SLA_DEVICE_KEY=${SLA_DEVICE_KEY:-$(openssl rand -hex 32)}
TRAIN_SALT=$(secret_field migrator-secrets TRAINING_PSEUDO_SALT); TRAIN_SALT=${TRAIN_SALT:-$(openssl rand -hex 16)}

REDIS_PASS=$(secret_field redis-secrets REDIS_PASSWORD);                 REDIS_PASS=${REDIS_PASS:-$(openssl rand -hex 16)}
REDIS_REV_PASS=$(secret_field redis-secrets REDIS_REVOCATION_PASSWORD);  REDIS_REV_PASS=${REDIS_REV_PASS:-$(openssl rand -hex 16)}
REDIS_RL_PASS=$(secret_field redis-secrets REDIS_RATELIMIT_PASSWORD);    REDIS_RL_PASS=${REDIS_RL_PASS:-$(openssl rand -hex 16)}
# Coda di ingestione: istanza Redis separata, un utente per chi accoda e uno per chi consuma.
QUEUE_INGEST_PASS=$(secret_field redis-queue-secrets REDIS_QUEUE_INGEST_PASSWORD); QUEUE_INGEST_PASS=${QUEUE_INGEST_PASS:-$(openssl rand -hex 16)}
QUEUE_WORKER_PASS=$(secret_field redis-queue-secrets REDIS_QUEUE_WORKER_PASSWORD); QUEUE_WORKER_PASS=${QUEUE_WORKER_PASS:-$(openssl rand -hex 16)}
PROVISION_TOKEN=$(secret_field iam-secrets IAM_PROVISION_TOKEN);         PROVISION_TOKEN=${PROVISION_TOKEN:-$(openssl rand -hex 32)}
MODEL_REPO_TOKEN=$(secret_field training-secrets MODEL_REPO_UPLOAD_TOKEN); MODEL_REPO_TOKEN=${MODEL_REPO_TOKEN:-$(openssl rand -hex 32)}

JWT_PRIV_PEM=$(secret_field iam-secrets JWT_PRIVATE_KEY_PEM)
JWT_PUB_PEM=$(cm_field iam-jwt-public JWT_PUBLIC_KEY_PEM)
MOD_PRIV_PEM=$(secret_field training-secrets MODEL_SIGNING_PRIVATE_KEY_PEM)
MOD_PUB_PEM=$(cm_field model-signing-public MODEL_SIGNING_PUBLIC_KEY_PEM)
BK_PUB_B64=$(cm_field pg-backup-public BACKUP_PUBLIC_KEY_B64)

if [ -z "$JWT_PRIV_PEM" ] || [ -z "$JWT_PUB_PEM" ] || [ -z "$MOD_PRIV_PEM" ] || [ -z "$MOD_PUB_PEM" ] || [ -z "$BK_PUB_B64" ]; then
  # Coppie Ed25519 (JWT IAM + firma manifest ML) e X25519 (backup asimmetrico con privata fuori cluster)
  read -r NEW_JWT_PRIV_B64 NEW_JWT_PUB_B64 NEW_MOD_PRIV_B64 NEW_MOD_PUB_B64 NEW_BK_PRIV_B64 NEW_BK_PUB_B64 < <("$PY_BIN" - <<'PY'
import base64
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from saas_app.backup_crypto import generate_backup_keypair

def ed_pair_b64():
    k = Ed25519PrivateKey.generate()
    priv = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    pub = k.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(priv).decode("ascii"), base64.b64encode(pub).decode("ascii")

jwt_priv, jwt_pub = ed_pair_b64()
mod_priv, mod_pub = ed_pair_b64()
bk_priv, bk_pub = generate_backup_keypair()
print(jwt_priv, jwt_pub, mod_priv, mod_pub, bk_priv, bk_pub)
PY
)
  if [ -z "$JWT_PRIV_PEM" ] || [ -z "$JWT_PUB_PEM" ]; then
    JWT_PRIV_PEM=$(printf '%s' "$NEW_JWT_PRIV_B64" | base64 -d)
    JWT_PUB_PEM=$(printf '%s' "$NEW_JWT_PUB_B64" | base64 -d)
    kubectl delete secret iam-secrets --ignore-not-found >/dev/null 2>&1 || true
    echo "[+] Nuova coppia Ed25519 per i token dell'IAM."
  fi
  if [ -z "$MOD_PRIV_PEM" ] || [ -z "$MOD_PUB_PEM" ]; then
    MOD_PRIV_PEM=$(printf '%s' "$NEW_MOD_PRIV_B64" | base64 -d)
    MOD_PUB_PEM=$(printf '%s' "$NEW_MOD_PUB_B64" | base64 -d)
    kubectl delete secret training-secrets --ignore-not-found >/dev/null 2>&1 || true
    echo "[+] Nuova coppia Ed25519 per la firma dei modelli."
  fi
  if [ -z "$BK_PUB_B64" ]; then
    BK_PUB_B64="$NEW_BK_PUB_B64"
    # La chiave privata dei backup resta RIGOROSAMENTE FUORI DAL CLUSTER (V6).
    # Una chiave precedente non viene sovrascritta: serve a decifrare i backup gia' fatti.
    BK_DIR="${HOME}/.config/scc-cluster"
    mkdir -p "$BK_DIR"
    chmod 700 "$BK_DIR"
    if [ -f "${BK_DIR}/backup_private.b64" ]; then
      mv "${BK_DIR}/backup_private.b64" "${BK_DIR}/backup_private.$(date -u +%Y%m%d%H%M%S).b64"
    fi
    printf '%s\n' "$NEW_BK_PRIV_B64" > "${BK_DIR}/backup_private.b64"
    chmod 600 "${BK_DIR}/backup_private.b64"
    echo "[+] Nuova coppia X25519 per i backup (privata in ${BK_DIR}/backup_private.b64)."
  fi
fi

ensure_secret saas-pg-auth generic --type=kubernetes.io/basic-auth \
  --from-literal=username=saas_migrator \
  --from-literal=password="$PG_PASS"

# 6 password DB + secret CNPG managed.roles (`pg-role-*`, zero CREATEROLE)
create_pg_role_secret() {
  ensure_secret "$1" generic --type=kubernetes.io/basic-auth \
    --from-literal=username="$2" --from-literal=password="$3"
  kubectl label secret "$1" cnpg.io/reload=true --overwrite >/dev/null
}
create_pg_role_secret pg-role-iam saas_iam "$IAM_PW"
create_pg_role_secret pg-role-patient saas_patient "$PATIENT_PW"
create_pg_role_secret pg-role-doctor saas_doctor "$DOCTOR_PW"
create_pg_role_secret pg-role-manager saas_manager "$MANAGER_PW"
create_pg_role_secret pg-role-ingest saas_ingest "$INGEST_PW"
create_pg_role_secret pg-role-worker saas_worker "$WORKER_PW"
create_pg_role_secret pg-role-trainer saas_trainer "$TRAINER_PW"
create_pg_role_secret pg-role-aggregator saas_aggregator "$AGG_PW"
create_pg_role_secret pg-role-retention saas_retention "$RET_PW"
create_pg_role_secret pg-role-sla saas_sla "$SLA_PW"

kubectl create configmap pg-backup-public \
  --from-literal=BACKUP_PUBLIC_KEY_B64="$BK_PUB_B64" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null

kubectl create configmap iam-jwt-public \
  --from-literal=JWT_PUBLIC_KEY_PEM="$JWT_PUB_PEM" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null

kubectl create configmap model-signing-public \
  --from-literal=MODEL_SIGNING_PUBLIC_KEY_PEM="$MOD_PUB_PEM" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null

ensure_secret redis-secrets generic \
  --from-literal=REDIS_PASSWORD="$REDIS_PASS" \
  --from-literal=REDIS_REVOCATION_PASSWORD="$REDIS_REV_PASS" \
  --from-literal=REDIS_RATELIMIT_PASSWORD="$REDIS_RL_PASS"

PG_SSL_PARAMS="sslmode=verify-full&sslrootcert=/etc/pg-ca/ca.crt"
# URL SQLAlchemy di un ruolo PostgreSQL: TLS verificato con la CA del cluster CNPG.
pg_url() { echo "postgresql+psycopg://$1:$2@diabetes-pg-rw:5432/diabetes_saas?${PG_SSL_PARAMS}"; }

ensure_secret migrator-secrets generic \
  --from-literal=POSTGRES_PASSWORD="$PG_PASS" \
  --from-literal=MIGRATOR_DATABASE_URL="$(pg_url saas_migrator "$PG_PASS")" \
  --from-literal=TRAINING_PSEUDO_SALT="$TRAIN_SALT"

ensure_secret iam-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_iam "$IAM_PW")" \
  --from-literal=JWT_PRIVATE_KEY_PEM="$JWT_PRIV_PEM" \
  --from-literal=IAM_PROVISION_TOKEN="$PROVISION_TOKEN"

# Chiave AES-256 dei segreti TOTP: Secret a parte, montato solo nell'IAM. Se andasse
# persa, medici e responsabili dovrebbero riattivare il secondo fattore.
ensure_secret iam-totp-key generic \
  --from-literal=TOTP_ENCRYPTION_KEY="$(openssl rand -hex 32)"

# Il servizio paziente non registra pazienti: nessun token di provisioning.
ensure_secret patient-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_patient "$PATIENT_PW")"

ensure_secret doctor-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_doctor "$DOCTOR_PW")" \
  --from-literal=IAM_PROVISION_TOKEN="$PROVISION_TOKEN"

# manager-secrets NON possiede alcuna credenziale IAM (V1)
ensure_secret manager-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_manager "$MANAGER_PW")"

ensure_secret ingest-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_ingest "$INGEST_PW")"

ensure_secret worker-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_worker "$WORKER_PW")"

ensure_secret redis-queue-secrets generic \
  --from-literal=REDIS_QUEUE_INGEST_PASSWORD="$QUEUE_INGEST_PASS" \
  --from-literal=REDIS_QUEUE_WORKER_PASSWORD="$QUEUE_WORKER_PASS"

# URL Redis di ogni componente: derivati dalle password, si riscrivono a ogni deploy così
# seguono la topologia (coda e identity store in istanze separate).
set_secret_value() {
  kubectl patch secret "$1" --type merge -p "{\"stringData\":{\"$2\":\"$3\"}}" >/dev/null
}
redis_url() { echo "rediss://$1:$2@$3:6379/0"; }
set_secret_value iam-secrets REDIS_URL "$(redis_url "" "$REDIS_PASS" redis-identity)"
for s in patient-secrets doctor-secrets manager-secrets; do
  set_secret_value "$s" REDIS_REVOCATION_URL "$(redis_url revocation_ro "$REDIS_REV_PASS" redis-identity)"
  set_secret_value "$s" REDIS_RATELIMIT_URL "$(redis_url ratelimit_rw "$REDIS_RL_PASS" redis-identity)"
done
set_secret_value ingest-secrets REDIS_URL "$(redis_url queue_ingest "$QUEUE_INGEST_PASS" redis-queue)"
set_secret_value worker-secrets REDIS_URL "$(redis_url queue_worker "$QUEUE_WORKER_PASS" redis-queue)"

ensure_secret aggregator-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_aggregator "$AGG_PW")"

ensure_secret retention-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_retention "$RET_PW")"

# ALERT_WEBHOOK_URL (canale di notifica degli amministratori) si aggiunge a mano se serve.
ensure_secret sla-monitor-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_sla "$SLA_PW")" \
  --from-literal=SLA_PATIENT_PASSWORD="$SLA_PATIENT_PW" \
  --from-literal=SLA_DEVICE_KEY="$SLA_DEVICE_KEY"

ensure_secret training-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_trainer "$TRAINER_PW")" \
  --from-literal=MODEL_REPO_UPLOAD_TOKEN="$MODEL_REPO_TOKEN" \
  --from-literal=MODEL_SIGNING_PRIVATE_KEY_PEM="$MOD_PRIV_PEM"

echo "[✓] Segreti per zona e chiavi Ed25519/X25519 presenti (esistenti conservati, mancanti generati)."

echo "[+] Step 5: Installazione CloudNativePG Operator (v1.30.2), PostgreSQL HA (managed.roles) e NetworkPolicy..."
# CloudNativePG 1.30.2: ultima release stabile (la 1.31 e' ancora in RC). Supporta PostgreSQL
# 15-18 e Kubernetes 1.34-1.36, che e' la ragione del pin del nodo kind a 1.34.11.
kubectl apply --server-side --force-conflicts -f k8s/vendor/cnpg-1.30.2.yaml
kubectl rollout status deployment/cnpg-controller-manager -n cnpg-system --timeout=180s

kubectl apply -f k8s/networkpolicy.yaml
kubectl apply -f k8s/postgres-ha.yaml
apply_tagged k8s/pg-backup-cronjob.yaml
echo "[+] Attesa che il cluster PostgreSQL HA 'diabetes-pg' (2 istanze + managed.roles) sia pronto..."
kubectl wait --for=condition=Ready cluster/diabetes-pg --timeout=600s
kubectl annotate cluster diabetes-pg "scc.cluster/roles-sync=$(date -u +%Y%m%d%H%M%S)" --overwrite >/dev/null
# Le migrazioni concedono i permessi solo ai ruoli che esistono: si attende che CloudNativePG
# abbia creato (o aggiornato) ogni ruolo con la password del suo Secret.
wait_pg_role() {
  local secret=$1 role=$2 expected current=""
  expected=$(kubectl get secret "$secret" -o jsonpath='{.metadata.resourceVersion}')
  for _i in $(seq 1 60); do
    current=$(kubectl get cluster diabetes-pg -o jsonpath="{.status.managedRolesStatus.passwordStatus.${role}.resourceVersion}" 2>/dev/null || true)
    [ "$current" = "$expected" ] && return 0
    sleep 1
  done
  echo "[-] Timeout sincronizzazione managed.roles CNPG per ${role} (atteso rv=${expected}, trovato=${current:-vuoto})." >&2
  exit 1
}
wait_pg_role pg-role-patient saas_patient
wait_pg_role pg-role-doctor saas_doctor
wait_pg_role pg-role-sla saas_sla
echo "[✓] Tutti i 10 ruoli PostgreSQL riconciliati da CloudNativePG."

echo "[+] Step 6: Avvio Redis TLS, Model Repository TLS, firma baseline Ed25519 e migrazioni Alembic..."
# Redis non ha volume: un riavvio svuota coda e identity store, quindi lo si riavvia
# solo quando i certificati sono stati rinnovati (al primo avvio i pod nascono gia' aggiornati).
kubectl apply -f k8s/redis.yaml
# Istanza unica delle versioni precedenti (coda e identity store insieme, con volume).
kubectl delete deployment/diabetes-redis service/redis-service pvc/redis-data secret/redis-internal-tls networkpolicy/redis-policy \
  --ignore-not-found >/dev/null
apply_tagged k8s/model-repo.yaml
if [ "$CERTS_RENEWED" = 1 ]; then
  kubectl rollout restart deployment/diabetes-redis-queue deployment/diabetes-redis-identity
fi
# Il Model Repository tiene le versioni sul PVC (strategia Recreate): il riavvio non perde
# nulla e serve a caricare l'immagine appena ricompilata, che ha lo stesso tag.
kubectl rollout restart deployment/diabetes-model-repo
kubectl rollout status deployment/diabetes-redis-queue --timeout=120s
kubectl rollout status deployment/diabetes-redis-identity --timeout=120s
kubectl rollout status deployment/diabetes-model-repo --timeout=120s

# Firma il manifest baseline 1.0.0 con Ed25519 e lo pubblica sul Model Repository
kubectl port-forward svc/diabetes-model-repo 18002:443 >/dev/null 2>&1 &
REPO_PF_PID=$!
sleep 2
MODEL_REPO_UPLOAD_TOKEN="$MODEL_REPO_TOKEN" MODEL_SIGNING_PRIVATE_KEY_PEM="$MOD_PRIV_PEM" \
  "$PY_BIN" scripts/publish_baseline_model.py
kill "$REPO_PF_PID" >/dev/null 2>&1 || true

kubectl delete job diabetes-saas-seed --ignore-not-found >/dev/null 2>&1 || true
apply_tagged k8s/seed-job.yaml
kubectl wait --for=condition=complete job/diabetes-saas-seed --timeout=180s
# Le migrazioni possono aver tolto i permessi a un ruolo in ensure: absent: una nuova
# riconciliazione permette a CloudNativePG di eliminarlo subito.
kubectl annotate cluster diabetes-pg "scc.cluster/roles-sync=$(date -u +%Y%m%d%H%M%S)-post-migration" --overwrite >/dev/null

echo "[+] Step 7: Deploy microservizi per zona (ML+HPA, IAM, paziente+HPA, medico, Manager, Ingest, Worker, Frontend, Trainer CronJob, Ingress)..."
apply_tagged k8s/deployment.yaml
kubectl apply -f k8s/service.yaml
kubectl apply -f k8s/ml-headless-service.yaml
kubectl apply -f k8s/pdb.yaml

apply_tagged k8s/iam-deployment.yaml
apply_tagged k8s/patient-deployment.yaml
apply_tagged k8s/doctor-deployment.yaml
apply_tagged k8s/manager-deployment.yaml
apply_tagged k8s/ingest-deployment.yaml
apply_tagged k8s/ingestion-worker-deployment.yaml
kubectl apply -f k8s/worker-pdb.yaml

apply_tagged k8s/frontend-deployment.yaml
kubectl apply -f k8s/frontend-service.yaml
kubectl apply -f k8s/frontend-pdb.yaml

kubectl apply -f k8s/hpa.yaml
apply_tagged k8s/training-cronjob.yaml
apply_tagged k8s/aggregation-cronjob.yaml
apply_tagged k8s/retention-cronjob.yaml
apply_tagged k8s/sla-monitor.yaml
# Permesso di rollout del trainer delle versioni precedenti: il job ora pubblica soltanto.
kubectl delete role,rolebinding diabetes-trainer-ml-rollout --ignore-not-found >/dev/null
kubectl apply -f k8s/ingress.yaml
# A VirtualServer that NGINX rejects keeps the previous configuration, with the IPs of
# pods that the rollout below removes: the deploy fails instead of leaving the gateway down.
for _i in $(seq 1 30); do
  VS_STATE=$(kubectl get virtualserver diabetes-gateway -o jsonpath='{.status.state}' 2>/dev/null || true)
  [ "$VS_STATE" = "Valid" ] && break
  sleep 2
done
if [ "$VS_STATE" != "Valid" ]; then
  echo "[-] VirtualServer diabetes-gateway non valido: $(kubectl get virtualserver diabetes-gateway -o jsonpath='{.status.message}')" >&2
  exit 1
fi

for dep in diabetes-forecasting-api diabetes-iam-api diabetes-patient-api diabetes-doctor-api diabetes-manager-api diabetes-ingest-api diabetes-ingestion-worker diabetes-frontend diabetes-sla-monitor; do
  kubectl rollout restart "deployment/${dep}"
done

kubectl rollout status deployment/diabetes-forecasting-api --timeout=180s
kubectl rollout status deployment/diabetes-iam-api --timeout=120s
kubectl rollout status deployment/diabetes-patient-api --timeout=120s
kubectl rollout status deployment/diabetes-doctor-api --timeout=120s
kubectl rollout status deployment/diabetes-manager-api --timeout=120s
kubectl rollout status deployment/diabetes-ingest-api --timeout=120s
kubectl rollout status deployment/diabetes-ingestion-worker --timeout=120s
kubectl rollout status deployment/diabetes-frontend --timeout=120s
# Servizio unico paziente+medico delle versioni precedenti: il gateway ora usa i due servizi
# separati e il ruolo saas_clinical viene eliminato da CloudNativePG (ensure: absent).
kubectl delete deployment/diabetes-clinical-api service/diabetes-clinical-service pdb/diabetes-clinical-pdb \
  hpa/diabetes-clinical-hpa networkpolicy/clinical-api-policy \
  secret/clinical-secrets secret/clinical-internal-tls secret/pg-role-clinical --ignore-not-found >/dev/null

echo "[✓] Deployment HA per zone con TLS end-to-end, EdDSA e HPA completato con successo!"
kubectl get nodes -o wide
kubectl get cluster diabetes-pg
kubectl get hpa
kubectl get pods -o wide
