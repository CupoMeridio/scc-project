#!/usr/bin/env bash
# FILE: scripts/deploy_k8s.sh
# RUOLO: Pipeline automatizzata per deploy HA per zone su KinD con TLS end-to-end,
#        ripetibile: crea il cluster solo se manca e conserva dati, segreti e chiavi
#        (per ripartire da zero: make reset).
#        Una zona per namespace (dmz, identity, app, data, training, monitoring) con Pod
#        Security restricted, quote e NetworkPolicy; EdDSA locale + provisioning 2-step (V1),
#        CNPG managed.roles (V8), manifest ML firmato Ed25519 (V4), backup asimmetrico X25519
#        (V6) e vendor patch (V7).

set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-scc-cluster}"
IMAGE_TAG="${IMAGE_TAG:-1.0.0}"
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY_BIN="${PROJECT_ROOT}/venv/bin/python3"
if [ ! -x "$PY_BIN" ]; then
  PY_BIN="$(command -v python3)"
fi

# Namespace delle zone. La chiave privata della CA interna sta in kube-system, dove non gira
# nessun pod del progetto.
NS_DMZ=dmz
NS_ID=identity
NS_APP=app
NS_DATA=data
NS_TRAIN=training
NS_MON=monitoring
NS_CA=kube-system
PROJECT_NAMESPACES="$NS_DMZ $NS_ID $NS_APP $NS_DATA $NS_TRAIN $NS_MON"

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
# Il primo argomento è sempre il namespace.
secret_exists() { kubectl get secret -n "$1" "$2" >/dev/null 2>&1; }
secret_field() {
  kubectl get secret -n "$1" "$2" -o "jsonpath={.data.$3}" 2>/dev/null | base64 -d 2>/dev/null || true
}
cm_field() { kubectl get configmap -n "$1" "$2" -o "jsonpath={.data.$3}" 2>/dev/null || true; }
# Crea il Secret solo se manca: ensure_secret NAMESPACE NOME TIPO [argomenti di kubectl create secret]
ensure_secret() {
  local ns="$1" name="$2" type="$3"; shift 3
  if secret_exists "$ns" "$name"; then return 0; fi
  kubectl create secret "$type" "$name" -n "$ns" "$@" >/dev/null
  echo "[+] Secret '${ns}/${name}' creato."
}
# ConfigMap con dati pubblici (certificati, chiavi pubbliche): riscritta a ogni deploy.
apply_configmap() {
  local ns="$1" name="$2"; shift 2
  kubectl create configmap "$name" -n "$ns" "$@" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
}
# Vero se il certificato TLS del Secret esiste e non scade nei prossimi 30 giorni.
cert_valid() {
  kubectl get secret -n "$1" "$2" -o 'jsonpath={.data.tls\.crt}' 2>/dev/null | base64 -d 2>/dev/null \
    | openssl x509 -noout -checkend 2592000 >/dev/null 2>&1
}
replace_tls_secret() {
  kubectl delete secret -n "$1" "$2" --ignore-not-found >/dev/null 2>&1 || true
  kubectl create secret tls "$2" -n "$1" --cert="$3" --key="$4" >/dev/null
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
  # Le versioni precedenti installavano tutto nel namespace default. Spostare il database in
  # un altro namespace significa crearne uno nuovo: il deploy non cancella dati da solo.
  if kubectl get cluster.postgresql.cnpg.io diabetes-pg -n default >/dev/null 2>&1; then
    echo "[-] Trovata un'installazione precedente nel namespace default (database compreso)." >&2
    echo "    Le zone ora hanno ciascuna il proprio namespace: ricrea il cluster con 'make reset'." >&2
    exit 1
  fi
else
  echo "[+] Creazione cluster KinD (1 Master + 2 Workers, Secret cifrati in etcd, audit log)..."
  CLUSTER_NAME="$CLUSTER_NAME" bash scripts/create_cluster.sh
fi
# Evita che i nodi KinD ripartano automaticamente all'avvio del PC di sviluppo (restart policy no).
docker update --restart=no $(kind get nodes --name "$CLUSTER_NAME") >/dev/null

echo "[+] Step 2: Namespace delle zone (Pod Security restricted, quote, nessun token montato)..."
# Server-side apply: il ServiceAccount default viene creato dal controller insieme al
# namespace, quindi va aggiornato (token non montato), non creato.
kubectl apply --server-side --force-conflicts -f k8s/namespaces.yaml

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

# Certificato edge TLS per localhost: creato alla prima installazione, rinnovato 30 giorni prima
# della scadenza. Sta nella dmz con il VirtualServer; il solo certificato pubblico va all'SLA
# monitor, che si collega al gateway come un client esterno.
CERTS_RENEWED=0
if ! cert_valid "$NS_DMZ" diabetes-tls-cert; then
  TMP_KEY=$(mktemp); TMP_CRT=$(mktemp)
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
    -keyout "$TMP_KEY" -out "$TMP_CRT" \
    -subj "/CN=localhost/O=DiabetesEarlyWarning" \
    -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
    -addext "basicConstraints=CA:FALSE" \
    -addext "extendedKeyUsage=serverAuth" 2>/dev/null
  replace_tls_secret "$NS_DMZ" diabetes-tls-cert "$TMP_CRT" "$TMP_KEY"
  rm -f "$TMP_KEY" "$TMP_CRT"
  echo "[✓] Secret edge TLS 'diabetes-tls-cert' emesso."
else
  echo "[=] Certificato edge TLS valido: conservato."
fi
apply_configmap "$NS_MON" gateway-ca \
  --from-literal=tls.crt="$(secret_field "$NS_DMZ" diabetes-tls-cert 'tls\.crt')"

# CA interna: generata alla prima installazione e conservata nel Secret 'internal-ca-key',
# cosi' i certificati dei servizi possono essere rinnovati senza cambiare la CA.
TMP_TLS_DIR=$(mktemp -d)
NEW_CA=0
if secret_exists "$NS_CA" internal-ca-key; then
  kubectl get secret -n "$NS_CA" internal-ca-key -o 'jsonpath={.data.tls\.crt}' | base64 -d > "${TMP_TLS_DIR}/ca.crt"
  kubectl get secret -n "$NS_CA" internal-ca-key -o 'jsonpath={.data.tls\.key}' | base64 -d > "${TMP_TLS_DIR}/ca.key"
else
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
    -keyout "${TMP_TLS_DIR}/ca.key" -out "${TMP_TLS_DIR}/ca.crt" \
    -subj "/CN=scc-internal-ca/O=DiabetesInternal" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" 2>/dev/null
  kubectl create secret tls internal-ca-key -n "$NS_CA" \
    --cert="${TMP_TLS_DIR}/ca.crt" --key="${TMP_TLS_DIR}/ca.key" >/dev/null
  NEW_CA=1
  echo "[+] CA interna generata (valida 10 anni)."
fi

for ns in $PROJECT_NAMESPACES; do
  apply_configmap "$ns" internal-ca --from-file=ca.crt="${TMP_TLS_DIR}/ca.crt"
done

# Emette il certificato solo se manca, scade entro 30 giorni o la CA e' nuova.
# issue_internal_cert NAMESPACE SECRET SERVICE [NOMI AGGIUNTIVI]: il certificato vale per il
# nome breve (client nello stesso namespace) e per <service>.<namespace>.svc (altre zone).
issue_internal_cert() {
  local ns="$1" secret_name="$2" svc="$3" extra="${4:-}"
  if [ "$NEW_CA" = 0 ] && cert_valid "$ns" "$secret_name"; then
    return 0
  fi
  local san="DNS:${svc},DNS:${svc}.${ns}.svc,DNS:${svc}.${ns}.svc.cluster.local${extra:+,${extra}},DNS:localhost,IP:127.0.0.1"
  # SKI/AKI espliciti: Python 3.14 verifica X.509 in modo rigoroso e rifiuta i
  # certificati senza Authority Key Identifier. OpenSSL 3 li aggiunge da solo,
  # LibreSSL (default su macOS) no.
  openssl req -newkey rsa:2048 -nodes \
    -keyout "${TMP_TLS_DIR}/${secret_name}.key" -out "${TMP_TLS_DIR}/${secret_name}.csr" \
    -subj "/CN=${svc}/O=DiabetesInternal" 2>/dev/null
  openssl x509 -req -in "${TMP_TLS_DIR}/${secret_name}.csr" \
    -CA "${TMP_TLS_DIR}/ca.crt" -CAkey "${TMP_TLS_DIR}/ca.key" -CAcreateserial \
    -out "${TMP_TLS_DIR}/${secret_name}.crt" -days 365 \
    -extfile <(printf "subjectAltName=%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n" "$san") 2>/dev/null
  replace_tls_secret "$ns" "$secret_name" "${TMP_TLS_DIR}/${secret_name}.crt" "${TMP_TLS_DIR}/${secret_name}.key"
  CERTS_RENEWED=1
  echo "[+] Certificato interno '${ns}/${secret_name}' emesso."
}

issue_internal_cert "$NS_DMZ" ingest-internal-tls diabetes-ingest-service
issue_internal_cert "$NS_ID" iam-internal-tls diabetes-iam-service
issue_internal_cert "$NS_ID" redis-identity-tls redis-identity
issue_internal_cert "$NS_APP" patient-internal-tls diabetes-patient-service
issue_internal_cert "$NS_APP" doctor-internal-tls diabetes-doctor-service
issue_internal_cert "$NS_APP" manager-internal-tls diabetes-manager-service
issue_internal_cert "$NS_APP" ml-internal-tls diabetes-forecasting-service \
  "DNS:diabetes-forecasting-headless,DNS:diabetes-forecasting-headless.${NS_APP}.svc"
issue_internal_cert "$NS_APP" redis-queue-tls redis-queue
issue_internal_cert "$NS_DATA" model-repo-internal-tls diabetes-model-repo
rm -rf "$TMP_TLS_DIR"
echo "[✓] Certificati TLS interni verificati (CA + 8 servizi)."

# Password, token e chiavi: riletti dai Secret esistenti, generati solo alla prima installazione.
# Rigenerarli invaliderebbe i token dei dispositivi, le firme dei modelli pubblicati e
# l'accesso del database ai ruoli gia' creati.
pw_or_new() { local v; v=$(secret_field "$1" "$2" "$3"); echo "${v:-$(openssl rand -hex "${4:-16}")}"; }
PG_PASS=$(pw_or_new "$NS_DATA" saas-pg-auth password)
IAM_PW=$(pw_or_new "$NS_DATA" pg-role-iam password)
PATIENT_PW=$(pw_or_new "$NS_DATA" pg-role-patient password)
DOCTOR_PW=$(pw_or_new "$NS_DATA" pg-role-doctor password)
MANAGER_PW=$(pw_or_new "$NS_DATA" pg-role-manager password)
INGEST_PW=$(pw_or_new "$NS_DATA" pg-role-ingest password)
WORKER_PW=$(pw_or_new "$NS_DATA" pg-role-worker password)
TRAINER_PW=$(pw_or_new "$NS_DATA" pg-role-trainer password)
AGG_PW=$(pw_or_new "$NS_DATA" pg-role-aggregator password)
RET_PW=$(pw_or_new "$NS_DATA" pg-role-retention password)
SLA_PW=$(pw_or_new "$NS_DATA" pg-role-sla password)
# Paziente di test dell'SLA monitor: password e chiave del dispositivo simulato.
SLA_PATIENT_PW=$(pw_or_new "$NS_MON" sla-monitor-secrets SLA_PATIENT_PASSWORD 24)
SLA_DEVICE_KEY=$(pw_or_new "$NS_MON" sla-monitor-secrets SLA_DEVICE_KEY 32)
TRAIN_SALT=$(pw_or_new "$NS_DATA" migrator-secrets TRAINING_PSEUDO_SALT)

REDIS_PASS=$(pw_or_new "$NS_ID" redis-secrets REDIS_PASSWORD)
REDIS_REV_PASS=$(pw_or_new "$NS_ID" redis-secrets REDIS_REVOCATION_PASSWORD)
REDIS_RL_PASS=$(pw_or_new "$NS_ID" redis-secrets REDIS_RATELIMIT_PASSWORD)
# Coda di ingestione: istanza Redis separata, un utente per chi accoda e uno per chi consuma.
QUEUE_INGEST_PASS=$(pw_or_new "$NS_APP" redis-queue-secrets REDIS_QUEUE_INGEST_PASSWORD)
QUEUE_WORKER_PASS=$(pw_or_new "$NS_APP" redis-queue-secrets REDIS_QUEUE_WORKER_PASSWORD)
PROVISION_TOKEN=$(pw_or_new "$NS_ID" iam-secrets IAM_PROVISION_TOKEN 32)
MODEL_REPO_TOKEN=$(pw_or_new "$NS_DATA" model-repo-secrets MODEL_REPO_UPLOAD_TOKEN 32)

JWT_PRIV_PEM=$(secret_field "$NS_ID" iam-secrets JWT_PRIVATE_KEY_PEM)
JWT_PUB_PEM=$(cm_field "$NS_ID" iam-jwt-public JWT_PUBLIC_KEY_PEM)
MOD_PRIV_PEM=$(secret_field "$NS_TRAIN" training-secrets MODEL_SIGNING_PRIVATE_KEY_PEM)
MOD_PUB_PEM=$(cm_field "$NS_APP" model-signing-public MODEL_SIGNING_PUBLIC_KEY_PEM)
BK_PUB_B64=$(cm_field "$NS_DATA" pg-backup-public BACKUP_PUBLIC_KEY_B64)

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
    kubectl delete secret iam-secrets -n "$NS_ID" --ignore-not-found >/dev/null 2>&1 || true
    echo "[+] Nuova coppia Ed25519 per i token dell'IAM."
  fi
  if [ -z "$MOD_PRIV_PEM" ] || [ -z "$MOD_PUB_PEM" ]; then
    MOD_PRIV_PEM=$(printf '%s' "$NEW_MOD_PRIV_B64" | base64 -d)
    MOD_PUB_PEM=$(printf '%s' "$NEW_MOD_PUB_B64" | base64 -d)
    kubectl delete secret training-secrets -n "$NS_TRAIN" --ignore-not-found >/dev/null 2>&1 || true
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

# --- data: credenziali dei ruoli PostgreSQL (CNPG managed.roles, zero CREATEROLE) e dei job.
ensure_secret "$NS_DATA" saas-pg-auth generic --type=kubernetes.io/basic-auth \
  --from-literal=username=saas_migrator \
  --from-literal=password="$PG_PASS"

create_pg_role_secret() {
  ensure_secret "$NS_DATA" "$1" generic --type=kubernetes.io/basic-auth \
    --from-literal=username="$2" --from-literal=password="$3"
  kubectl label secret -n "$NS_DATA" "$1" cnpg.io/reload=true --overwrite >/dev/null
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

# Chiavi pubbliche: solo nei namespace dei servizi che le usano.
apply_configmap "$NS_DATA" pg-backup-public --from-literal=BACKUP_PUBLIC_KEY_B64="$BK_PUB_B64"
for ns in "$NS_ID" "$NS_APP"; do
  apply_configmap "$ns" iam-jwt-public --from-literal=JWT_PUBLIC_KEY_PEM="$JWT_PUB_PEM"
done
for ns in "$NS_APP" "$NS_DATA"; do
  apply_configmap "$ns" model-signing-public --from-literal=MODEL_SIGNING_PUBLIC_KEY_PEM="$MOD_PUB_PEM"
done

PG_SSL_PARAMS="sslmode=verify-full&sslrootcert=/etc/pg-ca/ca.crt"
# URL SQLAlchemy di un ruolo PostgreSQL: TLS verificato con la CA del cluster CNPG, che si
# trova nella zona data (nome qualificato con il namespace).
pg_url() { echo "postgresql+psycopg://$1:$2@diabetes-pg-rw.${NS_DATA}.svc:5432/diabetes_saas?${PG_SSL_PARAMS}"; }

ensure_secret "$NS_DATA" migrator-secrets generic \
  --from-literal=POSTGRES_PASSWORD="$PG_PASS" \
  --from-literal=MIGRATOR_DATABASE_URL="$(pg_url saas_migrator "$PG_PASS")" \
  --from-literal=TRAINING_PSEUDO_SALT="$TRAIN_SALT"
ensure_secret "$NS_DATA" aggregator-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_aggregator "$AGG_PW")"
ensure_secret "$NS_DATA" retention-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_retention "$RET_PW")"
# Il Model Repository riceve solo il token di pubblicazione, non la chiave di firma.
ensure_secret "$NS_DATA" model-repo-secrets generic \
  --from-literal=MODEL_REPO_UPLOAD_TOKEN="$MODEL_REPO_TOKEN"
# Il job di seed crea il paziente di test dell'SLA monitor con queste credenziali.
ensure_secret "$NS_DATA" sla-monitor-secrets generic \
  --from-literal=SLA_PATIENT_PASSWORD="$SLA_PATIENT_PW" \
  --from-literal=SLA_DEVICE_KEY="$SLA_DEVICE_KEY"

# --- identity
ensure_secret "$NS_ID" iam-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_iam "$IAM_PW")" \
  --from-literal=JWT_PRIVATE_KEY_PEM="$JWT_PRIV_PEM" \
  --from-literal=IAM_PROVISION_TOKEN="$PROVISION_TOKEN"
# Chiave AES-256 dei segreti TOTP: Secret a parte, montato solo nell'IAM. Se andasse
# persa, medici e responsabili dovrebbero riattivare il secondo fattore.
ensure_secret "$NS_ID" iam-totp-key generic \
  --from-literal=TOTP_ENCRYPTION_KEY="$(openssl rand -hex 32)"
ensure_secret "$NS_ID" redis-secrets generic \
  --from-literal=REDIS_PASSWORD="$REDIS_PASS" \
  --from-literal=REDIS_REVOCATION_PASSWORD="$REDIS_REV_PASS" \
  --from-literal=REDIS_RATELIMIT_PASSWORD="$REDIS_RL_PASS"

# --- app
# Il servizio paziente non registra pazienti: nessun token di provisioning.
ensure_secret "$NS_APP" patient-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_patient "$PATIENT_PW")"
ensure_secret "$NS_APP" doctor-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_doctor "$DOCTOR_PW")" \
  --from-literal=IAM_PROVISION_TOKEN="$PROVISION_TOKEN"
# manager-secrets NON possiede alcuna credenziale IAM (V1)
ensure_secret "$NS_APP" manager-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_manager "$MANAGER_PW")"
ensure_secret "$NS_APP" worker-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_worker "$WORKER_PW")"
ensure_secret "$NS_APP" redis-queue-secrets generic \
  --from-literal=REDIS_QUEUE_INGEST_PASSWORD="$QUEUE_INGEST_PASS" \
  --from-literal=REDIS_QUEUE_WORKER_PASSWORD="$QUEUE_WORKER_PASS"

# --- dmz
ensure_secret "$NS_DMZ" ingest-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_ingest "$INGEST_PW")"

# --- training: unico namespace con la chiave privata di firma dei modelli.
ensure_secret "$NS_TRAIN" training-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_trainer "$TRAINER_PW")" \
  --from-literal=MODEL_REPO_UPLOAD_TOKEN="$MODEL_REPO_TOKEN" \
  --from-literal=MODEL_SIGNING_PRIVATE_KEY_PEM="$MOD_PRIV_PEM"

# --- monitoring. ALERT_WEBHOOK_URL (canale di notifica degli amministratori) si aggiunge a mano.
ensure_secret "$NS_MON" sla-monitor-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_sla "$SLA_PW")" \
  --from-literal=SLA_PATIENT_PASSWORD="$SLA_PATIENT_PW" \
  --from-literal=SLA_DEVICE_KEY="$SLA_DEVICE_KEY"

# URL Redis di ogni componente: derivati dalle password, si riscrivono a ogni deploy così
# seguono la topologia (identity store nella zona identity, coda nella zona app).
set_secret_value() {
  kubectl patch secret -n "$1" "$2" --type merge -p "{\"stringData\":{\"$3\":\"$4\"}}" >/dev/null
}
redis_url() { echo "rediss://$1:$2@$3:6379/0"; }
IDENTITY_STORE="redis-identity.${NS_ID}.svc"
QUEUE="redis-queue.${NS_APP}.svc"
set_secret_value "$NS_ID" iam-secrets REDIS_URL "$(redis_url "" "$REDIS_PASS" "$IDENTITY_STORE")"
for s in patient-secrets doctor-secrets manager-secrets; do
  set_secret_value "$NS_APP" "$s" REDIS_REVOCATION_URL "$(redis_url revocation_ro "$REDIS_REV_PASS" "$IDENTITY_STORE")"
  set_secret_value "$NS_APP" "$s" REDIS_RATELIMIT_URL "$(redis_url ratelimit_rw "$REDIS_RL_PASS" "$IDENTITY_STORE")"
done
set_secret_value "$NS_DMZ" ingest-secrets REDIS_URL "$(redis_url queue_ingest "$QUEUE_INGEST_PASS" "$QUEUE")"
set_secret_value "$NS_APP" worker-secrets REDIS_URL "$(redis_url queue_worker "$QUEUE_WORKER_PASS" "$QUEUE")"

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
kubectl wait --for=condition=Ready cluster/diabetes-pg -n "$NS_DATA" --timeout=600s

# CA del cluster PostgreSQL (creata da CloudNativePG nella zona data): i client delle altre
# zone ricevono una copia del solo certificato, a ogni deploy (CNPG la rinnova da sé).
PG_CA_CRT=$(kubectl get secret -n "$NS_DATA" diabetes-pg-ca -o 'jsonpath={.data.ca\.crt}' | base64 -d)
for ns in "$NS_DMZ" "$NS_ID" "$NS_APP" "$NS_TRAIN" "$NS_MON"; do
  kubectl create secret generic diabetes-pg-ca -n "$ns" --from-literal=ca.crt="$PG_CA_CRT" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
done

kubectl annotate cluster diabetes-pg -n "$NS_DATA" "scc.cluster/roles-sync=$(date -u +%Y%m%d%H%M%S)" --overwrite >/dev/null
# Le migrazioni concedono i permessi solo ai ruoli che esistono: si attende che CloudNativePG
# abbia creato (o aggiornato) ogni ruolo con la password del suo Secret.
wait_pg_role() {
  local secret=$1 role=$2 expected current=""
  expected=$(kubectl get secret -n "$NS_DATA" "$secret" -o jsonpath='{.metadata.resourceVersion}')
  for _i in $(seq 1 60); do
    current=$(kubectl get cluster diabetes-pg -n "$NS_DATA" -o jsonpath="{.status.managedRolesStatus.passwordStatus.${role}.resourceVersion}" 2>/dev/null || true)
    [ "$current" = "$expected" ] && return 0
    sleep 1
  done
  echo "[-] Timeout sincronizzazione managed.roles CNPG per ${role} (atteso rv=${expected}, trovato=${current:-vuoto})." >&2
  exit 1
}
for pair in iam:saas_iam patient:saas_patient doctor:saas_doctor manager:saas_manager ingest:saas_ingest \
  worker:saas_worker trainer:saas_trainer aggregator:saas_aggregator retention:saas_retention sla:saas_sla; do
  wait_pg_role "pg-role-${pair%%:*}" "${pair#*:}"
done
echo "[✓] Tutti i 10 ruoli PostgreSQL riconciliati da CloudNativePG."

echo "[+] Step 6: Avvio Redis TLS, Model Repository TLS, firma baseline Ed25519 e migrazioni Alembic..."
# Redis non ha volume: un riavvio svuota coda e identity store, quindi lo si riavvia
# solo quando i certificati sono stati rinnovati (al primo avvio i pod nascono gia' aggiornati).
kubectl apply -f k8s/redis.yaml
apply_tagged k8s/model-repo.yaml
if [ "$CERTS_RENEWED" = 1 ]; then
  kubectl rollout restart deployment/diabetes-redis-queue -n "$NS_APP"
  kubectl rollout restart deployment/diabetes-redis-identity -n "$NS_ID"
fi
# Il Model Repository tiene le versioni sul PVC (strategia Recreate): il riavvio non perde
# nulla e serve a caricare l'immagine appena ricompilata, che ha lo stesso tag.
kubectl rollout restart deployment/diabetes-model-repo -n "$NS_DATA"
kubectl rollout status deployment/diabetes-redis-queue -n "$NS_APP" --timeout=120s
kubectl rollout status deployment/diabetes-redis-identity -n "$NS_ID" --timeout=120s
kubectl rollout status deployment/diabetes-model-repo -n "$NS_DATA" --timeout=120s

# Firma il manifest baseline 1.0.0 con Ed25519 e lo pubblica sul Model Repository
kubectl port-forward -n "$NS_DATA" svc/diabetes-model-repo 18002:443 >/dev/null 2>&1 &
REPO_PF_PID=$!
sleep 2
MODEL_REPO_UPLOAD_TOKEN="$MODEL_REPO_TOKEN" MODEL_SIGNING_PRIVATE_KEY_PEM="$MOD_PRIV_PEM" \
  "$PY_BIN" scripts/publish_baseline_model.py
kill "$REPO_PF_PID" >/dev/null 2>&1 || true

kubectl delete job diabetes-saas-seed -n "$NS_DATA" --ignore-not-found >/dev/null 2>&1 || true
apply_tagged k8s/seed-job.yaml
kubectl wait --for=condition=complete job/diabetes-saas-seed -n "$NS_DATA" --timeout=180s
# Le migrazioni possono aver tolto i permessi a un ruolo in ensure: absent: una nuova
# riconciliazione permette a CloudNativePG di eliminarlo subito.
kubectl annotate cluster diabetes-pg -n "$NS_DATA" "scc.cluster/roles-sync=$(date -u +%Y%m%d%H%M%S)-post-migration" --overwrite >/dev/null

echo "[+] Step 7: Deploy microservizi per zona (ML+HPA, IAM+HPA, paziente+HPA, medico, Manager, Ingest, Worker, Frontend, Trainer CronJob, Ingress)..."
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
kubectl apply -f k8s/ingress.yaml
# Un VirtualServer (o una VirtualServerRoute) che NGINX rifiuta lascia in uso la configurazione
# precedente, con gli IP di pod che il rollout seguente elimina: il deploy si ferma invece di
# lasciare il gateway senza servizi.
# Lo stato Warning con il solo avviso "No endpoints found" è atteso alla prima installazione: il
# controller calcola lo stato quando la risorsa viene applicata, prima che i pod siano pronti, e
# aggiorna gli upstream (non lo stato) quando gli endpoint compaiono.
gateway_state() { kubectl get "$1" -n "$2" "$3" -o jsonpath='{.status.state}' 2>/dev/null || true; }
gateway_only_missing_endpoints() {
  kubectl get "$1" -n "$2" "$3" -o jsonpath='{.status.message}' 2>/dev/null \
    | sed 's/^.*with warning(s): //' | tr ';' '\n' | sed 's/^ *//' | grep -v '^$' \
    | grep -qv '^No endpoints found for service ' && return 1 || return 0
}
for res in "virtualserver $NS_DMZ diabetes-gateway" "virtualserverroute $NS_ID iam-auth" \
  "virtualserverroute $NS_ID iam-health" "virtualserverroute $NS_ID iam-ready" \
  "virtualserverroute $NS_APP patient-api" "virtualserverroute $NS_APP doctor-api" \
  "virtualserverroute $NS_APP manager-api"; do
  set -- $res
  state=""
  for _i in $(seq 1 30); do
    state="$(gateway_state "$1" "$2" "$3")"
    [ "$state" = "Valid" ] || [ "$state" = "Warning" ] || [ "$state" = "Invalid" ] && break
    sleep 2
  done
  if [ "$state" = "Valid" ]; then
    continue
  elif [ "$state" = "Warning" ] && gateway_only_missing_endpoints "$1" "$2" "$3"; then
    echo "    $1 $2/$3: applicato, endpoint non ancora pronti (attesi dal rollout seguente)."
  else
    echo "[-] $1 $2/$3 stato '${state:-assente}': $(kubectl get "$1" -n "$2" "$3" -o jsonpath='{.status.message}')" >&2
    exit 1
  fi
done
echo "[✓] Gateway: VirtualServer e 6 VirtualServerRoute accettati da NGINX."

# Deployment stateless per namespace: riavviati per caricare le immagini appena ricompilate.
DEPLOYMENTS="$NS_APP:diabetes-forecasting-api $NS_ID:diabetes-iam-api $NS_APP:diabetes-patient-api \
$NS_APP:diabetes-doctor-api $NS_APP:diabetes-manager-api $NS_DMZ:diabetes-ingest-api \
$NS_APP:diabetes-ingestion-worker $NS_DMZ:diabetes-frontend $NS_MON:diabetes-sla-monitor"
for d in $DEPLOYMENTS; do
  kubectl rollout restart "deployment/${d#*:}" -n "${d%%:*}"
done
for d in $DEPLOYMENTS; do
  kubectl rollout status "deployment/${d#*:}" -n "${d%%:*}" --timeout=180s
done

echo "[✓] Deployment HA per zone con TLS end-to-end, EdDSA e HPA completato con successo!"
kubectl get nodes -o wide
kubectl get cluster diabetes-pg -n "$NS_DATA"
kubectl get hpa -A
for ns in $PROJECT_NAMESPACES; do
  kubectl get pods -n "$ns" -o wide
done
