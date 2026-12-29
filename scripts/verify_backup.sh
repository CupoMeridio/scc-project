#!/usr/bin/env bash
# FILE: scripts/verify_backup.sh
# PURPOSE: End-to-end assertive check (V3 / V6): runs the backup CronJob encrypted with the public key,
#        checks that the private key is absent from the cluster, decrypts with the external private key,
#        checks the failure on a tampered file and restores into a temporary DB comparing the counts.

set -euo pipefail

NAMESPACE="${NAMESPACE:-data}"
CONFIG_HOME="$HOME"
TMP_TEMPLATE="${TMPDIR:-/tmp}/scc-backup.XXXXXX"
PY_BIN="./venv/bin/python3"
case "$(uname -s)" in
  CYGWIN*|MINGW*|MSYS*)
    # Windows: python, kubectl and docker are native programs that do not understand the paths of this
    # shell, so the temporary folder is relative (and ignored by git). MSYS must not rewrite the
    # paths of the containers.
    export MSYS_NO_PATHCONV=1
    CONFIG_HOME="$(cygpath -u "$USERPROFILE")"
    TMP_TEMPLATE="./_tmp-backup.XXXXXX"
    PY_BIN="./venv/Scripts/python.exe"
    ;;
esac
PRIV_FILE="${BACKUP_PRIVATE_KEY_FILE:-${CONFIG_HOME}/.config/scc-cluster/backup_private.b64}"
if [ ! -x "$PY_BIN" ]; then
  PY_BIN="python3"
fi

if [ ! -f "$PRIV_FILE" ]; then
  echo "[-] Backup private key not found in ${PRIV_FILE}." >&2
  exit 1
fi
BK_PRIV_B64="$(tr -d '[:space:]' < "$PRIV_FILE")"

mkdir -p evidence/audit_reports
TS="$(date -u +%Y%m%d-%H%M%SZ)"
REPORT="evidence/audit_reports/backup_restore_${TS}.txt"
TMP_DIR="$(mktemp -d "$TMP_TEMPLATE")"
RESTORE_CID=""
cleanup() {
  kubectl delete job pg-backup-verify -n "$NAMESPACE" --ignore-not-found >/dev/null 2>&1 || true
  kubectl delete pod pg-backup-fetch -n "$NAMESPACE" --ignore-not-found >/dev/null 2>&1 || true
  if [ -n "$RESTORE_CID" ]; then
    docker rm -f "$RESTORE_CID" >/dev/null 2>&1 || true
  fi
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

say() { printf '%s\n' "$*" | tee -a "$REPORT"; }

{
  echo "=== Asymmetric Encrypted Backup & Restore Verification (V3 / V6) ==="
  echo "Date (UTC): $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "Command: $0"
} > "$REPORT"

# 1. Check that no Secret/ConfigMap in the cluster contains the private key
if kubectl get secret,cm -n "$NAMESPACE" -o yaml | grep -qF "$BK_PRIV_B64"; then
  say "[-] FAIL: the backup private key was found inside the cluster!"
  exit 1
fi
say "[OK] Private key absent from the cluster (only BACKUP_PUBLIC_KEY_B64 in pg-backup-public)."

# 2. Live CronJob run
kubectl delete job pg-backup-verify -n "$NAMESPACE" --ignore-not-found >/dev/null 2>&1 || true
kubectl create job --from=cronjob/diabetes-pg-backup pg-backup-verify -n "$NAMESPACE" >/dev/null
kubectl wait --for=condition=complete job/pg-backup-verify -n "$NAMESPACE" --timeout=180s >/dev/null
JOB_LOG="$(kubectl logs job/pg-backup-verify -n "$NAMESPACE")"
say "$JOB_LOG"

# 3. Extract the latest .dump.enc from the PVC
# Pod compliant with the restricted level of the data zone, with the same user as the backup job.
kubectl run pg-backup-fetch -n "$NAMESPACE" --restart=Never --image=busybox:1.36 \
  --overrides='{"spec":{"automountServiceAccountToken":false,"securityContext":{"runAsNonRoot":true,"runAsUser":10001,"runAsGroup":10001,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"fetch","image":"busybox:1.36","command":["sh","-c","sleep 60"],"securityContext":{"allowPrivilegeEscalation":false,"readOnlyRootFilesystem":true,"capabilities":{"drop":["ALL"]}},"volumeMounts":[{"name":"bk","mountPath":"/backups","readOnly":true}]}],"volumes":[{"name":"bk","persistentVolumeClaim":{"claimName":"pg-backups"}}]}}' >/dev/null
kubectl wait --for=condition=Ready pod/pg-backup-fetch -n "$NAMESPACE" --timeout=60s >/dev/null
ENC_NAME="$(kubectl exec -n "$NAMESPACE" pg-backup-fetch -- sh -c 'ls -t /backups/*.dump.enc | head -n1')"
kubectl cp "${NAMESPACE}/pg-backup-fetch:${ENC_NAME}" "${TMP_DIR}/backup.dump.enc" >/dev/null
kubectl delete pod pg-backup-fetch -n "$NAMESPACE" --ignore-not-found >/dev/null 2>&1 || true
say "[OK] Extracted ${ENC_NAME} ($(stat -c%s "${TMP_DIR}/backup.dump.enc") bytes)."

# 4. Check that tampering is rejected (GCM tag mismatch -> exit code != 0)
"$PY_BIN" - "${TMP_DIR}/backup.dump.enc" "${TMP_DIR}/tampered.dump.enc" <<'PY'
from pathlib import Path
import sys
b = bytearray(Path(sys.argv[1]).read_bytes())
b[len(b) // 2] ^= 0xFF
Path(sys.argv[2]).write_bytes(bytes(b))
PY
if "$PY_BIN" -m saas_app.backup_crypto open --in "${TMP_DIR}/tampered.dump.enc" --out "${TMP_DIR}/bad.dump" --private-key "$BK_PRIV_B64" >/dev/null 2>&1; then
  say "[-] FAIL: decryption of the tampered file did NOT fail!"
  exit 1
fi
say "[OK] Tampered encrypted backup rejected (InvalidTag)."

# 5. Valid decryption + restore into a temporary DB on PostgreSQL HA + row comparison
"$PY_BIN" -m saas_app.backup_crypto open --in "${TMP_DIR}/backup.dump.enc" --out "${TMP_DIR}/restored.dump" --private-key "$BK_PRIV_B64"
MAGIC="$(head -c 5 "${TMP_DIR}/restored.dump")"
if [ "$MAGIC" != "PGDMP" ]; then
  say "[-] FAIL: expected magic bytes 'PGDMP', found '${MAGIC}'."
  exit 1
fi

PG_MIG="$(kubectl get secret -n "$NAMESPACE" migrator-secrets -o jsonpath='{.data.POSTGRES_PASSWORD}' | base64 -d)"
RESTORE_CID="scc-pg-backup-restore-$$"
RESTORE_PW="$(openssl rand -hex 16)"
docker run -d --name "$RESTORE_CID" \
  -e POSTGRES_PASSWORD="$RESTORE_PW" \
  -e POSTGRES_DB=diabetes_restore \
  postgres:18-alpine@sha256:4239b4eefbca93fc6c8acc998198c6fdccfdf74d1c05f4aebf882998bdc01411 >/dev/null
for i in $(seq 1 40); do
  if docker exec "$RESTORE_CID" pg_isready -h 127.0.0.1 -p 5432 -U postgres -d diabetes_restore >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
for ROLE_NAME in saas_iam saas_patient saas_doctor saas_manager saas_worker saas_trainer saas_aggregator saas_retention saas_sla saas_migrator; do
  docker exec "$RESTORE_CID" psql -U postgres -d diabetes_restore -c "CREATE ROLE ${ROLE_NAME} NOLOGIN;" >/dev/null
done
docker cp "${TMP_DIR}/restored.dump" "${RESTORE_CID}:/tmp/restored.dump" >/dev/null
docker exec "$RESTORE_CID" pg_restore -U postgres -d diabetes_restore --no-owner /tmp/restored.dump >/dev/null
docker exec "$RESTORE_CID" rm -f /tmp/restored.dump >/dev/null

# The service stays in use during the check (the SLA monitor declares a meal every 30 s): the
# rows written after the dump are not in the backup. Each table has an increasing id, so the
# source is counted up to the last id present in the restored copy.
TABLES="users patients cgm_readings meals_predictions audit_logs"
DST_COUNTS=""; SRC_QUERY=""
for t in $TABLES; do
  read -r cnt maxid < <(docker exec "$RESTORE_CID" psql -U postgres -d diabetes_restore -At -F ' ' \
    -c "SELECT count(*), coalesce(max(id), 0) FROM ${t};")
  DST_COUNTS="${DST_COUNTS:+${DST_COUNTS}|}${cnt}"
  SRC_QUERY="${SRC_QUERY:+${SRC_QUERY}, }(SELECT count(*) FROM ${t} WHERE id <= ${maxid})"
done
SRC_COUNTS="$(kubectl exec -n "$NAMESPACE" "$(kubectl get cluster diabetes-pg -n "$NAMESPACE" -o jsonpath='{.status.currentPrimary}')" -c postgres -- env PGPASSWORD="$PG_MIG" psql -h 127.0.0.1 -U saas_migrator -d diabetes_saas -At -c "SELECT ${SRC_QUERY};")"

say "Source row counts up to the dump (users|patients|cgm|meals|audit): ${SRC_COUNTS}"
say "Restored row counts               (users|patients|cgm|meals|audit): ${DST_COUNTS}"
if [ "$SRC_COUNTS" != "$DST_COUNTS" ]; then
  say "[-] FAIL: source and restore counts do not match!"
  exit 1
fi
say "[✓] Encrypted backup decrypted, authenticated and restored with 100% row parity. Report: $REPORT"
