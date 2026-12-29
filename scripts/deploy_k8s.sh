#!/usr/bin/env bash
# FILE: scripts/deploy_k8s.sh
# PURPOSE: Automated pipeline for the per-zone HA deploy on KinD with end-to-end TLS,
#        repeatable: it creates the cluster only if missing and keeps data, secrets and keys
#        (to start from scratch: make reset).
#        One zone per namespace (dmz, identity, app, data, training, monitoring) with Pod
#        Security restricted, quotas and NetworkPolicy; local EdDSA + 2-step provisioning (V1),
#        CNPG managed.roles (V8), Ed25519-signed ML manifest (V4), asymmetric X25519 backup
#        (V6) and vendor patch (V7).

set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-scc-cluster}"
IMAGE_TAG="${IMAGE_TAG:-1.0.0}"
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY_BIN="${PROJECT_ROOT}/venv/bin/python3"
if [ ! -x "$PY_BIN" ]; then
  PY_BIN="$(command -v python3)"
fi

# Zone namespaces. The private key of the internal CA lives in kube-system, where no
# project pod runs.
NS_DMZ=dmz
NS_ID=identity
NS_APP=app
NS_DATA=data
NS_TRAIN=training
NS_MON=monitoring
NS_CA=kube-system
PROJECT_NAMESPACES="$NS_DMZ $NS_ID $NS_APP $NS_DATA $NS_TRAIN $NS_MON"

echo "Starting the deployment of the Secure Cloud Computing infrastructure (tag: ${IMAGE_TAG})..."
cd "$PROJECT_ROOT"

apply_tagged() {
  sed "s/:1\.0\.0/:${IMAGE_TAG}/g" "$1" | kubectl apply -f -
}

for cmd in docker kubectl kind openssl sha256sum; do
  if ! command -v "$cmd" &>/dev/null; then
    echo "[-] Error: the command '$cmd' is not in the PATH. Install the prerequisites listed in the README (prerequisites section)." >&2
    exit 1
  fi
done

echo "[+] Step 1: Building the 4 non-root multi-stage Docker images (tag ${IMAGE_TAG})..."
docker build -t "diabetes-api:${IMAGE_TAG}" -f docker/Dockerfile .
docker build -t "diabetes-saas-api:${IMAGE_TAG}" -f docker/Dockerfile.saas .
docker build -t "diabetes-frontend:${IMAGE_TAG}" -f docker/Dockerfile.frontend .
docker build -t "diabetes-trainer:${IMAGE_TAG}" -f docker/Dockerfile.trainer .

# Helpers for a repeatable deploy: existing secrets are read back, never regenerated.
# The first argument is always the namespace.
secret_exists() { kubectl get secret -n "$1" "$2" >/dev/null 2>&1; }
secret_field() {
  kubectl get secret -n "$1" "$2" -o "jsonpath={.data.$3}" 2>/dev/null | base64 -d 2>/dev/null || true
}
cm_field() { kubectl get configmap -n "$1" "$2" -o "jsonpath={.data.$3}" 2>/dev/null || true; }
# Creates the Secret only if missing: ensure_secret NAMESPACE NAME TYPE [kubectl create secret arguments]
ensure_secret() {
  local ns="$1" name="$2" type="$3"; shift 3
  if secret_exists "$ns" "$name"; then return 0; fi
  kubectl create secret "$type" "$name" -n "$ns" "$@" >/dev/null
  echo "[+] Secret '${ns}/${name}' created."
}
# New token for the simulated device of the SLA monitor, issued inside an IAM pod.
refresh_sla_device_token() {
  local token
  token=$(kubectl exec -n "$NS_ID" deploy/diabetes-iam-api -- python -m saas_app.device_cli token --patient SLA-MONITOR \
    | sed -n 's/^DEVICE_TOKEN SLA-MONITOR //p')
  if [ -z "$token" ]; then
    echo "[-] The IAM did not issue the device token of the SLA monitor." >&2
    exit 1
  fi
  kubectl create secret generic sla-device-token -n "$NS_MON" --from-literal=token="$token" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  echo "[✓] Device token of the SLA monitor issued by the IAM."
}
# ConfigMap with public data (certificates, public keys): rewritten at every deploy.
apply_configmap() {
  local ns="$1" name="$2"; shift 2
  kubectl create configmap "$name" -n "$ns" "$@" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
}
# True if the TLS certificate of the Secret exists and does not expire in the next 30 days.
cert_valid() {
  kubectl get secret -n "$1" "$2" -o 'jsonpath={.data.tls\.crt}' 2>/dev/null | base64 -d 2>/dev/null \
    | openssl x509 -noout -checkend 2592000 >/dev/null 2>&1
}
replace_tls_secret() {
  kubectl delete secret -n "$1" "$2" --ignore-not-found >/dev/null 2>&1 || true
  kubectl create secret tls "$2" -n "$1" --cert="$3" --key="$4" >/dev/null
}

if kind get clusters 2>/dev/null | grep -q "^${CLUSTER_NAME}$"; then
  echo "[=] KinD cluster '$CLUSTER_NAME' exists: data and secrets are kept (to start from scratch: make reset)."
  NODES=$(kind get nodes --name "$CLUSTER_NAME")
  docker start $NODES >/dev/null
  for _i in $(seq 1 60); do
    if kubectl get --raw=/readyz >/dev/null 2>&1; then break; fi
    sleep 2
  done
  kubectl wait --for=condition=Ready nodes --all --timeout=180s
  # An installation in the default namespace cannot be moved into the zone namespaces: moving the
  # database to another namespace means creating a new one, and the deploy never deletes data on its own.
  if kubectl get cluster.postgresql.cnpg.io diabetes-pg -n default >/dev/null 2>&1; then
    echo "[-] Found an installation in the default namespace (database included)." >&2
    echo "    Each zone has its own namespace: recreate the cluster with 'make reset'." >&2
    exit 1
  fi
else
  echo "[+] Creating the KinD cluster (1 master + 2 workers, Secrets encrypted in etcd, audit log)..."
  CLUSTER_NAME="$CLUSTER_NAME" bash scripts/create_cluster.sh
fi
# Keeps the KinD nodes from restarting automatically when the development PC boots (restart policy no).
docker update --restart=no $(kind get nodes --name "$CLUSTER_NAME") >/dev/null

echo "[+] Step 2: Zone namespaces (Pod Security restricted, quotas, no mounted token)..."
# Server-side apply: the default ServiceAccount is created by the controller together with the
# namespace, so it must be updated (token not mounted), not created.
kubectl apply --server-side --force-conflicts -f k8s/namespaces.yaml

echo "[+] Step 3: Loading the pinned images into the KinD nodes..."
kind load docker-image "diabetes-api:${IMAGE_TAG}" --name "$CLUSTER_NAME"
kind load docker-image "diabetes-saas-api:${IMAGE_TAG}" --name "$CLUSTER_NAME"
kind load docker-image "diabetes-frontend:${IMAGE_TAG}" --name "$CLUSTER_NAME"
kind load docker-image "diabetes-trainer:${IMAGE_TAG}" --name "$CLUSTER_NAME"

echo "[+] Step 4: Verifying the checksums of the third-party manifests saved in k8s/vendor..."
sha256sum -c k8s/vendor/nginx-ingress-f5-v5.8.1.yaml.sha256 \
  k8s/vendor/metrics-server-v0.7.2.yaml.sha256 k8s/vendor/cnpg-1.30.2.yaml.sha256
kubectl apply -f k8s/vendor/nginx-ingress-f5-v5.8.1.yaml
# 600s: pulling the controller image on KinD often takes more than 3 minutes.
kubectl wait --namespace nginx-ingress --for=condition=ready pod \
  --selector=app.kubernetes.io/name=nginx-ingress --timeout=600s
# Hardening check: -enable-snippets=false in the Deployment, server-tokens in the ConfigMap.
SNIPPETS=$(kubectl get deployment nginx-ingress-controller -n nginx-ingress \
  -o jsonpath='{.spec.template.spec.containers[0].args}' 2>/dev/null || true)
if echo "$SNIPPETS" | grep -q -- "-enable-snippets=false"; then
  echo "[✓] -enable-snippets=false confirmed in the F5 controller args."
else
  echo "[-] -enable-snippets=false not found in the Deployment args." >&2
  exit 1
fi
SERVER_TOKENS=$(kubectl get cm nginx-ingress -n nginx-ingress -o jsonpath='{.data.server-tokens}' 2>/dev/null || true)
if [ "$SERVER_TOKENS" = "false" ]; then
  echo "[✓] server-tokens=false confirmed on the F5 controller ConfigMap."
else
  echo "[-] server-tokens=false expected, found '${SERVER_TOKENS:-empty}'." >&2
  exit 1
fi

# metrics-server for autoscaling (HPA): manifest saved in the repository, already with --kubelet-insecure-tls.
kubectl apply -f k8s/vendor/metrics-server-v0.7.2.yaml
kubectl rollout status deployment/metrics-server -n kube-system --timeout=120s || true

# Edge TLS certificate for localhost: created at the first installation, renewed 30 days before
# it expires. It lives in the dmz with the VirtualServer; only the public certificate goes to the SLA
# monitor, which connects to the gateway like an external client.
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
  echo "[✓] Edge TLS Secret 'diabetes-tls-cert' issued."
else
  echo "[=] Edge TLS certificate valid: kept."
fi
apply_configmap "$NS_MON" gateway-ca \
  --from-literal=tls.crt="$(secret_field "$NS_DMZ" diabetes-tls-cert 'tls\.crt')"

# Internal CA: generated at the first installation and kept in the 'internal-ca-key' Secret,
# so the service certificates can be renewed without changing the CA.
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
  echo "[+] Internal CA generated (valid 10 years)."
fi

for ns in $PROJECT_NAMESPACES; do
  apply_configmap "$ns" internal-ca --from-file=ca.crt="${TMP_TLS_DIR}/ca.crt"
done

# Issues the certificate only if it is missing, expires within 30 days or the CA is new.
# issue_internal_cert NAMESPACE SECRET SERVICE [EXTRA NAMES]: the certificate is valid for the
# short name (clients in the same namespace) and for <service>.<namespace>.svc (other zones).
issue_internal_cert() {
  local ns="$1" secret_name="$2" svc="$3" extra="${4:-}"
  if [ "$NEW_CA" = 0 ] && cert_valid "$ns" "$secret_name"; then
    return 0
  fi
  local san="DNS:${svc},DNS:${svc}.${ns}.svc,DNS:${svc}.${ns}.svc.cluster.local${extra:+,${extra}},DNS:localhost,IP:127.0.0.1"
  # Explicit SKI/AKI: Python 3.14 verifies X.509 strictly and rejects
  # certificates without an Authority Key Identifier. OpenSSL 3 adds them by itself,
  # LibreSSL (default on macOS) does not.
  openssl req -newkey rsa:2048 -nodes \
    -keyout "${TMP_TLS_DIR}/${secret_name}.key" -out "${TMP_TLS_DIR}/${secret_name}.csr" \
    -subj "/CN=${svc}/O=DiabetesInternal" 2>/dev/null
  openssl x509 -req -in "${TMP_TLS_DIR}/${secret_name}.csr" \
    -CA "${TMP_TLS_DIR}/ca.crt" -CAkey "${TMP_TLS_DIR}/ca.key" -CAcreateserial \
    -out "${TMP_TLS_DIR}/${secret_name}.crt" -days 365 \
    -extfile <(printf "subjectAltName=%s\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n" "$san") 2>/dev/null
  replace_tls_secret "$ns" "$secret_name" "${TMP_TLS_DIR}/${secret_name}.crt" "${TMP_TLS_DIR}/${secret_name}.key"
  CERTS_RENEWED=1
  echo "[+] Internal certificate '${ns}/${secret_name}' issued."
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
echo "[✓] Internal TLS certificates verified (CA + 8 services)."

# Passwords, tokens and keys: read back from the existing Secrets, generated only at the first installation.
# Regenerating them would invalidate the device tokens, the signatures of the published models and
# the database access of the roles already created.
pw_or_new() { local v; v=$(secret_field "$1" "$2" "$3"); echo "${v:-$(openssl rand -hex "${4:-16}")}"; }
PG_PASS=$(pw_or_new "$NS_DATA" saas-pg-auth password)
IAM_PW=$(pw_or_new "$NS_DATA" pg-role-iam password)
PATIENT_PW=$(pw_or_new "$NS_DATA" pg-role-patient password)
DOCTOR_PW=$(pw_or_new "$NS_DATA" pg-role-doctor password)
MANAGER_PW=$(pw_or_new "$NS_DATA" pg-role-manager password)
WORKER_PW=$(pw_or_new "$NS_DATA" pg-role-worker password)
TRAINER_PW=$(pw_or_new "$NS_DATA" pg-role-trainer password)
AGG_PW=$(pw_or_new "$NS_DATA" pg-role-aggregator password)
RET_PW=$(pw_or_new "$NS_DATA" pg-role-retention password)
SLA_PW=$(pw_or_new "$NS_DATA" pg-role-sla password)
# SLA monitor test patient: password (the token of its device is issued by the IAM, below).
SLA_PATIENT_PW=$(pw_or_new "$NS_MON" sla-monitor-secrets SLA_PATIENT_PASSWORD 24)
TRAIN_SALT=$(pw_or_new "$NS_DATA" migrator-secrets TRAINING_PSEUDO_SALT)

REDIS_PASS=$(pw_or_new "$NS_ID" redis-secrets REDIS_PASSWORD)
REDIS_REV_PASS=$(pw_or_new "$NS_ID" redis-secrets REDIS_REVOCATION_PASSWORD)
REDIS_RL_PASS=$(pw_or_new "$NS_ID" redis-secrets REDIS_RATELIMIT_PASSWORD)
# Ingestion queue: separate Redis instance, one user for the producer and one for the consumer.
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
  # Ed25519 pairs (IAM JWT + ML manifest signature) and X25519 (asymmetric backup with the private key outside the cluster)
  read -r NEW_JWT_PRIV_B64 NEW_JWT_PUB_B64 NEW_MOD_PRIV_B64 NEW_MOD_PUB_B64 NEW_BK_PRIV_B64 NEW_BK_PUB_B64 \
    < <("$PY_BIN" -m common.keygen --shell)
  if [ -z "$JWT_PRIV_PEM" ] || [ -z "$JWT_PUB_PEM" ]; then
    JWT_PRIV_PEM=$(printf '%s' "$NEW_JWT_PRIV_B64" | base64 -d)
    JWT_PUB_PEM=$(printf '%s' "$NEW_JWT_PUB_B64" | base64 -d)
    kubectl delete secret iam-secrets -n "$NS_ID" --ignore-not-found >/dev/null 2>&1 || true
    echo "[+] New Ed25519 pair for the IAM tokens."
  fi
  if [ -z "$MOD_PRIV_PEM" ] || [ -z "$MOD_PUB_PEM" ]; then
    MOD_PRIV_PEM=$(printf '%s' "$NEW_MOD_PRIV_B64" | base64 -d)
    MOD_PUB_PEM=$(printf '%s' "$NEW_MOD_PUB_B64" | base64 -d)
    kubectl delete secret training-secrets -n "$NS_TRAIN" --ignore-not-found >/dev/null 2>&1 || true
    echo "[+] New Ed25519 pair for model signing."
  fi
  if [ -z "$BK_PUB_B64" ]; then
    BK_PUB_B64="$NEW_BK_PUB_B64"
    # The backup private key stays STRICTLY OUTSIDE THE CLUSTER (V6).
    # An existing key is never overwritten: it is needed to decrypt the backups already taken.
    BK_DIR="${HOME}/.config/scc-cluster"
    mkdir -p "$BK_DIR"
    chmod 700 "$BK_DIR"
    if [ -f "${BK_DIR}/backup_private.b64" ]; then
      mv "${BK_DIR}/backup_private.b64" "${BK_DIR}/backup_private.$(date -u +%Y%m%d%H%M%S).b64"
    fi
    printf '%s\n' "$NEW_BK_PRIV_B64" > "${BK_DIR}/backup_private.b64"
    chmod 600 "${BK_DIR}/backup_private.b64"
    echo "[+] New X25519 pair for the backups (private key in ${BK_DIR}/backup_private.b64)."
  fi
fi

# --- data: credentials of the PostgreSQL roles (CNPG managed.roles, zero CREATEROLE) and of the jobs.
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
create_pg_role_secret pg-role-worker saas_worker "$WORKER_PW"
create_pg_role_secret pg-role-trainer saas_trainer "$TRAINER_PW"
create_pg_role_secret pg-role-aggregator saas_aggregator "$AGG_PW"
create_pg_role_secret pg-role-retention saas_retention "$RET_PW"
create_pg_role_secret pg-role-sla saas_sla "$SLA_PW"

# Public keys: only in the namespaces of the services that use them.
apply_configmap "$NS_DATA" pg-backup-public --from-literal=BACKUP_PUBLIC_KEY_B64="$BK_PUB_B64"
# The ingestion endpoint (dmz) verifies the device tokens with it.
for ns in "$NS_ID" "$NS_APP" "$NS_DMZ"; do
  apply_configmap "$ns" iam-jwt-public --from-literal=JWT_PUBLIC_KEY_PEM="$JWT_PUB_PEM"
done
for ns in "$NS_APP" "$NS_DATA"; do
  apply_configmap "$ns" model-signing-public --from-literal=MODEL_SIGNING_PUBLIC_KEY_PEM="$MOD_PUB_PEM"
done

PG_SSL_PARAMS="sslmode=verify-full&sslrootcert=/etc/pg-ca/ca.crt"
# SQLAlchemy URL of a PostgreSQL role: TLS verified with the CA of the CNPG cluster, which
# lives in the data zone (name qualified with the namespace).
pg_url() { echo "postgresql+psycopg://$1:$2@diabetes-pg-rw.${NS_DATA}.svc:5432/diabetes_saas?${PG_SSL_PARAMS}"; }

ensure_secret "$NS_DATA" migrator-secrets generic \
  --from-literal=POSTGRES_PASSWORD="$PG_PASS" \
  --from-literal=MIGRATOR_DATABASE_URL="$(pg_url saas_migrator "$PG_PASS")" \
  --from-literal=TRAINING_PSEUDO_SALT="$TRAIN_SALT"
ensure_secret "$NS_DATA" aggregator-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_aggregator "$AGG_PW")"
ensure_secret "$NS_DATA" retention-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_retention "$RET_PW")"
# The Model Repository receives only the publishing token, not the signing key.
ensure_secret "$NS_DATA" model-repo-secrets generic \
  --from-literal=MODEL_REPO_UPLOAD_TOKEN="$MODEL_REPO_TOKEN"
# The seed job creates the SLA monitor test patient with these credentials.
ensure_secret "$NS_DATA" sla-monitor-secrets generic \
  --from-literal=SLA_PATIENT_PASSWORD="$SLA_PATIENT_PW"

# --- identity
ensure_secret "$NS_ID" iam-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_iam "$IAM_PW")" \
  --from-literal=JWT_PRIVATE_KEY_PEM="$JWT_PRIV_PEM" \
  --from-literal=IAM_PROVISION_TOKEN="$PROVISION_TOKEN"
# AES-256 key of the TOTP secrets: a separate Secret, mounted only in the IAM. If it were
# lost, doctors and managers would have to enable the second factor again.
ensure_secret "$NS_ID" iam-totp-key generic \
  --from-literal=TOTP_ENCRYPTION_KEY="$(openssl rand -hex 32)"
ensure_secret "$NS_ID" redis-secrets generic \
  --from-literal=REDIS_PASSWORD="$REDIS_PASS" \
  --from-literal=REDIS_REVOCATION_PASSWORD="$REDIS_REV_PASS" \
  --from-literal=REDIS_RATELIMIT_PASSWORD="$REDIS_RL_PASS"

# --- app
# The patient service does not register patients: no provisioning token.
ensure_secret "$NS_APP" patient-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_patient "$PATIENT_PW")"
ensure_secret "$NS_APP" doctor-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_doctor "$DOCTOR_PW")" \
  --from-literal=IAM_PROVISION_TOKEN="$PROVISION_TOKEN"
# manager-secrets holds NO IAM credential (V1)
ensure_secret "$NS_APP" manager-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_manager "$MANAGER_PW")"
ensure_secret "$NS_APP" worker-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_worker "$WORKER_PW")"
ensure_secret "$NS_APP" redis-queue-secrets generic \
  --from-literal=REDIS_QUEUE_INGEST_PASSWORD="$QUEUE_INGEST_PASS" \
  --from-literal=REDIS_QUEUE_WORKER_PASSWORD="$QUEUE_WORKER_PASS"

# --- dmz: the ingestion endpoint holds only the queue URL (set below), no database credential.
kubectl delete secret pg-role-ingest -n "$NS_DATA" --ignore-not-found >/dev/null 2>&1 || true
kubectl create secret generic ingest-secrets -n "$NS_DMZ" --from-literal=REDIS_URL="" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null

# --- training: the only namespace with the model signing private key.
ensure_secret "$NS_TRAIN" training-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_trainer "$TRAINER_PW")" \
  --from-literal=MODEL_REPO_UPLOAD_TOKEN="$MODEL_REPO_TOKEN" \
  --from-literal=MODEL_SIGNING_PRIVATE_KEY_PEM="$MOD_PRIV_PEM"

# --- monitoring. ALERT_WEBHOOK_URL (administrators' notification channel) is added by hand.
ensure_secret "$NS_MON" sla-monitor-secrets generic \
  --from-literal=DATABASE_URL="$(pg_url saas_sla "$SLA_PW")" \
  --from-literal=SLA_PATIENT_PASSWORD="$SLA_PATIENT_PW"

# Redis URL of each component: derived from the passwords, rewritten at every deploy so
# they follow the topology (identity store in the identity zone, queue in the app zone).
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

echo "[✓] Per-zone secrets and Ed25519/X25519 keys present (existing ones kept, missing ones generated)."

echo "[+] Step 5: Installing the CloudNativePG Operator (v1.30.2), PostgreSQL HA (managed.roles) and NetworkPolicy..."
# CloudNativePG 1.30.2: latest stable release (1.31 is still an RC). It supports PostgreSQL
# 15-18 and Kubernetes 1.34-1.36, which is why the kind node is pinned to 1.34.11.
kubectl apply --server-side --force-conflicts -f k8s/vendor/cnpg-1.30.2.yaml
kubectl rollout status deployment/cnpg-controller-manager -n cnpg-system --timeout=180s

kubectl apply -f k8s/networkpolicy.yaml
kubectl apply -f k8s/postgres-ha.yaml
apply_tagged k8s/pg-backup-cronjob.yaml
echo "[+] Waiting for the PostgreSQL HA cluster 'diabetes-pg' (2 instances + managed.roles) to be ready..."
kubectl wait --for=condition=Ready cluster/diabetes-pg -n "$NS_DATA" --timeout=600s

# CA of the PostgreSQL cluster (created by CloudNativePG in the data zone): the clients of the other
# zones receive a copy of the certificate only, at every deploy (CNPG renews it by itself).
# No workload of the DMZ reaches PostgreSQL, so the DMZ receives no copy.
kubectl delete secret diabetes-pg-ca -n "$NS_DMZ" --ignore-not-found >/dev/null 2>&1 || true
PG_CA_CRT=$(kubectl get secret -n "$NS_DATA" diabetes-pg-ca -o 'jsonpath={.data.ca\.crt}' | base64 -d)
for ns in "$NS_ID" "$NS_APP" "$NS_TRAIN" "$NS_MON"; do
  kubectl create secret generic diabetes-pg-ca -n "$ns" --from-literal=ca.crt="$PG_CA_CRT" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
done

kubectl annotate cluster diabetes-pg -n "$NS_DATA" "scc.cluster/roles-sync=$(date -u +%Y%m%d%H%M%S)" --overwrite >/dev/null
# The migrations grant permissions only to the roles that exist: the deploy waits until CloudNativePG
# has created (or updated) each role with the password of its Secret.
wait_pg_role() {
  local secret=$1 role=$2 expected current=""
  expected=$(kubectl get secret -n "$NS_DATA" "$secret" -o jsonpath='{.metadata.resourceVersion}')
  for _i in $(seq 1 60); do
    current=$(kubectl get cluster diabetes-pg -n "$NS_DATA" -o jsonpath="{.status.managedRolesStatus.passwordStatus.${role}.resourceVersion}" 2>/dev/null || true)
    [ "$current" = "$expected" ] && return 0
    sleep 1
  done
  echo "[-] Timeout syncing CNPG managed.roles for ${role} (expected rv=${expected}, found=${current:-empty})." >&2
  exit 1
}
for pair in iam:saas_iam patient:saas_patient doctor:saas_doctor manager:saas_manager \
  worker:saas_worker trainer:saas_trainer aggregator:saas_aggregator retention:saas_retention sla:saas_sla; do
  wait_pg_role "pg-role-${pair%%:*}" "${pair#*:}"
done
echo "[✓] All 9 PostgreSQL roles reconciled by CloudNativePG."

echo "[+] Step 6: Starting TLS Redis, TLS Model Repository, Ed25519 baseline signature and Alembic migrations..."
# Redis has no volume: a restart empties the queue and the identity store, so it is restarted
# only when the certificates have been renewed (at the first start the pods are born up to date).
kubectl apply -f k8s/redis.yaml
apply_tagged k8s/model-repo.yaml
if [ "$CERTS_RENEWED" = 1 ]; then
  kubectl rollout restart deployment/diabetes-redis-queue -n "$NS_APP"
  kubectl rollout restart deployment/diabetes-redis-identity -n "$NS_ID"
fi
# The Model Repository keeps the versions on the PVC (Recreate strategy): the restart loses
# nothing and loads the freshly built image, which has the same tag.
kubectl rollout restart deployment/diabetes-model-repo -n "$NS_DATA"
kubectl rollout status deployment/diabetes-redis-queue -n "$NS_APP" --timeout=120s
kubectl rollout status deployment/diabetes-redis-identity -n "$NS_ID" --timeout=120s
kubectl rollout status deployment/diabetes-model-repo -n "$NS_DATA" --timeout=120s

# Signs the baseline 1.0.0 manifest with Ed25519 and publishes it to the Model Repository
kubectl port-forward -n "$NS_DATA" svc/diabetes-model-repo 18002:443 >/dev/null 2>&1 &
REPO_PF_PID=$!
sleep 2
MODEL_REPO_UPLOAD_TOKEN="$MODEL_REPO_TOKEN" MODEL_SIGNING_PRIVATE_KEY_PEM="$MOD_PRIV_PEM" \
  "$PY_BIN" scripts/publish_baseline_model.py
kill "$REPO_PF_PID" >/dev/null 2>&1 || true

kubectl delete job diabetes-saas-seed -n "$NS_DATA" --ignore-not-found >/dev/null 2>&1 || true
apply_tagged k8s/seed-job.yaml
kubectl wait --for=condition=complete job/diabetes-saas-seed -n "$NS_DATA" --timeout=180s
# The migrations may have revoked the permissions of a role marked ensure: absent: a new
# reconciliation lets CloudNativePG drop it straight away.
kubectl annotate cluster diabetes-pg -n "$NS_DATA" "scc.cluster/roles-sync=$(date -u +%Y%m%d%H%M%S)-post-migration" --overwrite >/dev/null

echo "[+] Step 7: Deploying the per-zone microservices (ML+HPA, IAM+HPA, patient+HPA, doctor, Manager, Ingest, Worker, Frontend, Trainer CronJob, Ingress)..."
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
# A VirtualServer (or VirtualServerRoute) that NGINX rejects leaves the earlier configuration
# in use, with pod IPs that the following rollout removes: the deploy stops instead of
# leaving the gateway without services.
# A Warning state whose only message is "No endpoints found" is expected at the first installation: the
# controller computes the state when the resource is applied, before the pods are ready, and
# updates the upstreams (not the state) when the endpoints appear.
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
    case "$state" in
      Valid | Invalid) break ;;
      # A Warning about routes not yet processed by the controller is transient: keep waiting.
      Warning) gateway_only_missing_endpoints "$1" "$2" "$3" && break ;;
    esac
    sleep 2
  done
  if [ "$state" = "Valid" ]; then
    continue
  elif [ "$state" = "Warning" ] && gateway_only_missing_endpoints "$1" "$2" "$3"; then
    echo "    $1 $2/$3: applied, endpoints not ready yet (expected after the following rollout)."
  else
    echo "[-] $1 $2/$3 state '${state:-missing}': $(kubectl get "$1" -n "$2" "$3" -o jsonpath='{.status.message}')" >&2
    exit 1
  fi
done
echo "[✓] Gateway: VirtualServer and 6 VirtualServerRoutes accepted by NGINX."

# Stateless Deployments per namespace: restarted to load the freshly built images.
DEPLOYMENTS="$NS_APP:diabetes-forecasting-api $NS_ID:diabetes-iam-api $NS_APP:diabetes-patient-api \
$NS_APP:diabetes-doctor-api $NS_APP:diabetes-manager-api $NS_DMZ:diabetes-ingest-api \
$NS_APP:diabetes-ingestion-worker $NS_DMZ:diabetes-frontend $NS_MON:diabetes-sla-monitor"
for d in $DEPLOYMENTS; do
  kubectl rollout restart "deployment/${d#*:}" -n "${d%%:*}"
done
for d in $DEPLOYMENTS; do
  kubectl rollout status "deployment/${d#*:}" -n "${d%%:*}" --timeout=180s
done

# Token of the SLA monitor's simulated device: issued by the IAM (the only holder of the signing
# key) at every deploy, stored in a Secret mounted by the monitor, which renews it in memory.
refresh_sla_device_token
kubectl rollout restart deployment/diabetes-sla-monitor -n "$NS_MON"
kubectl rollout status deployment/diabetes-sla-monitor -n "$NS_MON" --timeout=120s

echo "[✓] Per-zone HA deployment with end-to-end TLS, EdDSA and HPA completed successfully!"
kubectl get nodes -o wide
kubectl get cluster diabetes-pg -n "$NS_DATA"
kubectl get hpa -A
for ns in $PROJECT_NAMESPACES; do
  kubectl get pods -n "$ns" -o wide
done
