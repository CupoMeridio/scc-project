#!/usr/bin/env bash
# FILE: scripts/verify_db_roles.sh
# RUOLO: Prova assertiva (V3) dei ruoli DB minimi (uno per servizio) e trigger append-only su PostgreSQL HA reale.
#        Esce con codice != 0 se un permesso o un trigger è rotto; salva output grezzo in evidence/audit_reports/.

set -euo pipefail

NAMESPACE="${NAMESPACE:-data}"
mkdir -p evidence/audit_reports
TS="$(date -u +%Y%m%d-%H%M%SZ)"
REPORT="evidence/audit_reports/db_roles_${TS}.txt"

say() { printf '%s\n' "$*" | tee -a "$REPORT"; }

{
  echo "=== PostgreSQL Least-Privilege Roles & Append-Only Trigger Report (V3) ==="
  echo "Date (UTC): $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "Command: $0"
  kubectl get cluster diabetes-pg -n "$NAMESPACE" 2>&1 || true
} > "$REPORT"

PG_IAM=$(kubectl get secret -n "$NAMESPACE" pg-role-iam -o jsonpath='{.data.password}' | base64 -d)
PG_PAT=$(kubectl get secret -n "$NAMESPACE" pg-role-patient -o jsonpath='{.data.password}' | base64 -d)
PG_DOC=$(kubectl get secret -n "$NAMESPACE" pg-role-doctor -o jsonpath='{.data.password}' | base64 -d)
PG_MGR=$(kubectl get secret -n "$NAMESPACE" pg-role-manager -o jsonpath='{.data.password}' | base64 -d)
PG_ING=$(kubectl get secret -n "$NAMESPACE" pg-role-ingest -o jsonpath='{.data.password}' | base64 -d)
PG_WRK=$(kubectl get secret -n "$NAMESPACE" pg-role-worker -o jsonpath='{.data.password}' | base64 -d)
PG_TRN=$(kubectl get secret -n "$NAMESPACE" pg-role-trainer -o jsonpath='{.data.password}' | base64 -d)
PG_AGG=$(kubectl get secret -n "$NAMESPACE" pg-role-aggregator -o jsonpath='{.data.password}' | base64 -d)
PG_RET=$(kubectl get secret -n "$NAMESPACE" pg-role-retention -o jsonpath='{.data.password}' | base64 -d)
PG_SLA=$(kubectl get secret -n "$NAMESPACE" pg-role-sla -o jsonpath='{.data.password}' | base64 -d)
# I controlli girano sul primario: su una replica le scritture fallirebbero per la sola
# lettura e un DENY risulterebbe superato senza merito.
PG_PRIMARY=$(kubectl get cluster diabetes-pg -n "$NAMESPACE" -o jsonpath='{.status.currentPrimary}')
PG_MIG=$(kubectl get secret -n "$NAMESPACE" migrator-secrets -o jsonpath='{.data.POSTGRES_PASSWORD}' | base64 -d)

expect_ok() {
  local role="$1" pw="$2" sql="$3"
  local out
  if out=$(kubectl exec -n "$NAMESPACE" "$PG_PRIMARY" -c postgres -- \
    env PGPASSWORD="$pw" psql -h 127.0.0.1 -U "$role" -d diabetes_saas -At -c "$sql" 2>&1); then
    say "[OK]   ALLOW ${role}: ${sql} -> ${out}"
  else
    say "[FAIL] EXPECTED ALLOW ${role}: ${sql} -> ${out}"
    exit 1
  fi
}

expect_deny() {
  local role="$1" pw="$2" sql="$3"
  local out
  if out=$(kubectl exec -n "$NAMESPACE" "$PG_PRIMARY" -c postgres -- \
    env PGPASSWORD="$pw" psql -h 127.0.0.1 -U "$role" -d diabetes_saas -At -c "$sql" 2>&1); then
    say "[FAIL] EXPECTED DENY ${role}: ${sql} -> ${out}"
    exit 1
  else
    say "[OK]   DENY  ${role}: ${sql} (${out%%$'\n'*})"
  fi
}

expect_ok saas_manager "$PG_MGR" "SELECT total_patients, total_doctors FROM v_manager_overview;"
expect_deny saas_manager "$PG_MGR" "SELECT count(*) FROM users;"
expect_deny saas_manager "$PG_MGR" "SELECT count(*) FROM patients;"
expect_deny saas_manager "$PG_MGR" "SELECT count(*) FROM cgm_readings;"
expect_deny saas_manager "$PG_MGR" "SELECT actor_username, detail_json FROM audit_logs;"
expect_deny saas_manager "$PG_MGR" "REFRESH MATERIALIZED VIEW CONCURRENTLY v_manager_overview;"
expect_ok saas_manager "$PG_MGR" "SELECT generated_at FROM v_manager_overview;"
expect_deny saas_manager "$PG_MGR" "SELECT count(*) FROM v_training_cgm_series;"

# Servizio medico: pazienti (con nome ed email), diete, flag e interventi; nessun pasto inserito.
expect_ok saas_doctor "$PG_DOC" "SELECT count(*) FROM patients;"
expect_ok saas_doctor "$PG_DOC" "SELECT count(full_name) FROM patients;"
expect_ok saas_doctor "$PG_DOC" "SELECT count(*) FROM doctor_profiles;"
expect_ok saas_doctor "$PG_DOC" "SELECT count(*) FROM interventions;"
expect_deny saas_doctor "$PG_DOC" "SELECT count(*) FROM users;"
expect_deny saas_doctor "$PG_DOC" "SELECT count(*) FROM revoked_tokens;"
expect_deny saas_doctor "$PG_DOC" "SELECT count(*) FROM refresh_tokens;"
expect_deny saas_doctor "$PG_DOC" "SELECT count(*) FROM devices;"
expect_deny saas_doctor "$PG_DOC" "INSERT INTO meals_predictions (patient_id, carbs_g) SELECT id, 1 FROM patients WHERE false;"
expect_deny saas_doctor "$PG_DOC" "UPDATE patients SET doctor_id = doctor_id WHERE false;"
expect_deny saas_manager "$PG_MGR" "SELECT count(*) FROM refresh_tokens;"

# Servizio paziente: profilo senza nome ed email, campioni e pasti; può solo inserire pasti.
expect_ok saas_patient "$PG_PAT" "SELECT count(patient_code) FROM patients;"
expect_ok saas_patient "$PG_PAT" "SELECT count(full_name) FROM doctor_profiles;"
expect_ok saas_patient "$PG_PAT" "SELECT count(*) FROM cgm_readings;"
expect_ok saas_patient "$PG_PAT" "SELECT count(*) FROM meals_predictions;"
expect_deny saas_patient "$PG_PAT" "SELECT count(full_name) FROM patients;"
expect_deny saas_patient "$PG_PAT" "SELECT count(email) FROM patients;"
expect_deny saas_patient "$PG_PAT" "SELECT count(email) FROM doctor_profiles;"
expect_deny saas_patient "$PG_PAT" "SELECT count(*) FROM users;"
expect_deny saas_patient "$PG_PAT" "SELECT count(*) FROM interventions;"
expect_deny saas_patient "$PG_PAT" "SELECT count(*) FROM devices;"
expect_deny saas_patient "$PG_PAT" "UPDATE patients SET diet_carb_limit_g = 1 WHERE false;"
expect_deny saas_patient "$PG_PAT" "UPDATE meals_predictions SET flag_reviewed_at = now() WHERE false;"

# Il ruolo del servizio unico precedente non esiste più (CloudNativePG, ensure: absent).
ROLE_GONE=$(kubectl exec -n "$NAMESPACE" "$PG_PRIMARY" -c postgres -- \
  psql -U postgres -d diabetes_saas -Atc "SELECT count(*) FROM pg_roles WHERE rolname='saas_clinical';" 2>/dev/null || echo "?")
if [ "$ROLE_GONE" = "0" ]; then
  say "[OK]   saas_clinical rimosso"
else
  say "[FAIL] saas_clinical ancora presente (count=${ROLE_GONE})"
  exit 1
fi

expect_ok saas_iam "$PG_IAM" "SELECT count(*) FROM users;"
expect_ok saas_iam "$PG_IAM" "SELECT count(token_hash) FROM refresh_tokens;"
expect_ok saas_iam "$PG_IAM" "SELECT count(totp_secret_enc) FROM users;"
expect_ok saas_iam "$PG_IAM" "SELECT count(patient_code) FROM patients;"
expect_deny saas_iam "$PG_IAM" "SELECT full_name FROM patients LIMIT 1;"
expect_deny saas_iam "$PG_IAM" "SELECT email FROM patients LIMIT 1;"
expect_deny saas_iam "$PG_IAM" "SELECT count(*) FROM cgm_readings;"

expect_ok saas_ingest "$PG_ING" "SELECT count(*) FROM devices;"
expect_ok saas_ingest "$PG_ING" "SELECT count(patient_code) FROM patients;"
expect_deny saas_ingest "$PG_ING" "SELECT full_name FROM patients LIMIT 1;"
expect_deny saas_ingest "$PG_ING" "SELECT email FROM patients LIMIT 1;"
expect_deny saas_ingest "$PG_ING" "SELECT diet_carb_limit_g FROM patients LIMIT 1;"
expect_deny saas_ingest "$PG_ING" "SELECT count(*) FROM users;"
expect_deny saas_ingest "$PG_ING" "SELECT count(*) FROM cgm_readings;"

expect_ok saas_worker "$PG_WRK" "SELECT count(*) FROM cgm_readings;"
expect_ok saas_worker "$PG_WRK" "SELECT count(patient_code) FROM patients;"
expect_deny saas_worker "$PG_WRK" "SELECT full_name FROM patients LIMIT 1;"
expect_deny saas_worker "$PG_WRK" "SELECT email FROM patients LIMIT 1;"
expect_deny saas_worker "$PG_WRK" "SELECT carbs_g FROM meals_predictions LIMIT 1;"
expect_deny saas_worker "$PG_WRK" "SELECT count(*) FROM users;"
expect_deny saas_worker "$PG_WRK" "SELECT count(*) FROM devices;"
expect_ok saas_worker "$PG_WRK" "SELECT count(*) FROM patients WHERE consent_given_at IS NOT NULL AND consent_withdrawn_at IS NULL;"
expect_deny saas_worker "$PG_WRK" "SELECT count(expires_at) FROM refresh_tokens;"
expect_deny saas_worker "$PG_WRK" "DELETE FROM revoked_tokens WHERE expires_at < now() - interval '100 years';"

# Job di retention: solo cancellazioni (con le colonne per scegliere le righe) e audit log.
expect_ok saas_retention "$PG_RET" "DELETE FROM cgm_readings WHERE recorded_at < now() - interval '100 years';"
expect_ok saas_retention "$PG_RET" "DELETE FROM revoked_tokens WHERE expires_at < now() - interval '100 years';"
expect_ok saas_retention "$PG_RET" "SELECT count(*) FROM patients WHERE consent_withdrawn_at IS NOT NULL;"
expect_deny saas_retention "$PG_RET" "SELECT glucose_mmol FROM cgm_readings LIMIT 1;"
expect_deny saas_retention "$PG_RET" "SELECT full_name, email FROM patients LIMIT 1;"
expect_deny saas_retention "$PG_RET" "SELECT password_hash FROM users LIMIT 1;"
expect_deny saas_retention "$PG_RET" "UPDATE patients SET consent_withdrawn_at = NULL WHERE false;"
expect_deny saas_retention "$PG_RET" "DELETE FROM audit_logs WHERE false;"
expect_ok saas_retention "$PG_RET" "DELETE FROM sla_measures WHERE measured_at < now() - interval '100 years';"
expect_ok saas_retention "$PG_RET" "SELECT count(*) FROM users WHERE is_test_account;"
expect_deny saas_retention "$PG_RET" "SELECT username FROM users LIMIT 1;"

# SLA monitor: scrive solo le proprie misure, non legge nulla (nemmeno le misure).
expect_ok saas_sla "$PG_SLA" "INSERT INTO sla_measures (measured_at, kind, ok) SELECT now(), 'forecast', true WHERE false;"
expect_deny saas_sla "$PG_SLA" "SELECT count(*) FROM sla_measures;"
expect_deny saas_sla "$PG_SLA" "SELECT count(*) FROM patients;"
expect_deny saas_sla "$PG_SLA" "SELECT glucose_mmol FROM cgm_readings LIMIT 1;"
expect_deny saas_sla "$PG_SLA" "DELETE FROM sla_measures WHERE false;"
expect_ok saas_manager "$PG_MGR" "SELECT count(*) FROM sla_measures;"
expect_deny saas_worker "$PG_WRK" "REFRESH MATERIALIZED VIEW CONCURRENTLY v_manager_overview;"

# Job di aggregazione: solo REFRESH (MAINTAIN), nessuna lettura delle viste o delle tabelle.
expect_ok saas_aggregator "$PG_AGG" "REFRESH MATERIALIZED VIEW CONCURRENTLY v_manager_overview;"
expect_ok saas_aggregator "$PG_AGG" "REFRESH MATERIALIZED VIEW CONCURRENTLY v_manager_risk_distribution;"
expect_ok saas_aggregator "$PG_AGG" "REFRESH MATERIALIZED VIEW CONCURRENTLY v_manager_weekly_interventions;"
expect_deny saas_aggregator "$PG_AGG" "SELECT * FROM v_manager_overview;"
expect_deny saas_aggregator "$PG_AGG" "SELECT count(*) FROM patients;"
expect_deny saas_aggregator "$PG_AGG" "SELECT count(*) FROM meals_predictions;"
expect_deny saas_worker "$PG_WRK" "SELECT * FROM v_manager_overview;"

expect_ok saas_trainer "$PG_TRN" "SELECT count(*) FROM v_training_cgm_series;"
expect_ok saas_trainer "$PG_TRN" "SELECT count(*) FROM v_training_forecasts;"
expect_deny saas_trainer "$PG_TRN" "SELECT count(*) FROM meals_predictions;"
expect_deny saas_manager "$PG_MGR" "SELECT count(*) FROM v_training_forecasts;"
expect_deny saas_trainer "$PG_TRN" "SELECT count(*) FROM users;"
expect_deny saas_trainer "$PG_TRN" "SELECT count(*) FROM patients;"

expect_deny saas_doctor "$PG_DOC" "UPDATE audit_logs SET action='TAMPER';"
expect_deny saas_doctor "$PG_DOC" "DELETE FROM audit_logs;"
expect_deny saas_patient "$PG_PAT" "TRUNCATE TABLE audit_logs;"
expect_deny saas_patient "$PG_PAT" "DROP TRIGGER audit_log_no_modification ON audit_logs;"
expect_deny saas_migrator "$PG_MIG" "DELETE FROM audit_logs;"

say "[✓] Tutti i controlli sui ruoli DB e sul trigger append-only sono passati. Report: $REPORT"
