#!/usr/bin/env bash
# FILE: scripts/verify_netpol.sh
# RUOLO: Verifica ASSERTIVA dell'enforcement NetworkPolicy tra tutte le zone (una per namespace).
#   Ogni sonda gira nel namespace della zona che rappresenta, con la label del servizio, e
#   raggiunge le altre zone con <service>.<namespace>.svc.
#   1. Pod non autorizzato (nessuna label, zona app): bloccato verso Redis, PG, ML, ModelRepo, IAM.
#   1b. Pod con la label del servizio paziente ma nella zona dmz: la label da sola non apre flussi.
#   2. Servizio paziente (`app=diabetes-patient-api`): raggiunge PG/ML/identity store, bloccato da IAM/ModelRepo/coda.
#      Servizio medico (`app=diabetes-doctor-api`): raggiunge IAM/PG/identity store, bloccato da ML/ModelRepo/coda.
#   3. Pod Application Manager (`app=diabetes-manager-api`): raggiunge PG/ML/identity store, bloccato da IAM/ModelRepo/coda.
#   4. Pod Training Zone (`app=diabetes-model-trainer`): raggiunge PG/ModelRepo, bloccato da Redis/IAM/ML.
#      Endpoint di ingestione (dmz) e SLA monitor (monitoring): solo i rispettivi flussi.
#   5. Gateway F5 NGINX Ingress (namespace nginx-ingress, label app.kubernetes.io/name=nginx-ingress):
#      raggiunge frontend/IAM/paziente/medico/Manager/Ingest, bloccato verso Ingest interno/Redis/PG.
#   - Rileva e verifica gli IP cablati per kube-apiserver + subnet kind.
#   - NOTA hostNetwork: il controller F5 gira con hostNetwork:true (necessario in KinD per il
#     port-mapping), quindi l'enforcement L3/L4 sul suo traffico reale può essere esentato dal CNI.
#     La prova con pod etichettato verifica la CORRETTEZZA della regola di uscita; la reachability
#     end-to-end del gateway reale è coperta da `make test-endpoint`.
# Esce con codice 1 se qualunque assert fallisce. Output in evidence/audit_reports/netpol_<data>.txt.

set -euo pipefail

NAMESPACE="${NAMESPACE:-app}"
TIMEOUT=3
REPORT_DIR="evidence/audit_reports"
REPORT="${REPORT_DIR}/netpol_$(date -u +%Y%m%d-%H%M%S).txt"
FAILED=0

mkdir -p "$REPORT_DIR"
: > "$REPORT"

say() { printf '%s\n' "$*" | tee -a "$REPORT"; }
say_cmd() { printf '%s\n' "$*" | tee -a "$REPORT"; }

say "=== Verifica enforcement NetworkPolicy per Zone | $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="

say ""
say "[+] Versione kind:"
say_cmd "$(kind version 2>&1 || echo 'kind non trovato nel PATH')"
say ""
say "[+] Pod in kube-system (identificazione CNI):"
say_cmd "$(kubectl get pods -n kube-system -o wide 2>&1 || echo 'kubectl non disponibile')"
say ""
say "[+] CNI riconosciuto:"
say_cmd "$(kubectl get pods -n kube-system --no-headers 2>/dev/null | grep -iE 'calico|cilium|kindnet|flannel|weave' || echo 'CNI non identificato')"

say ""
say "[+] Step 0b: verifica IP cablati in k8s/networkpolicy.yaml..."
APISERVER_IP="$(kubectl get svc kubernetes -n default -o jsonpath='{.spec.clusterIP}' 2>/dev/null || true)"
DOCKER_SUBNET="$(docker network inspect kind --format '{{range .IPAM.Config}}{{.Subnet}}{{"\n"}}{{end}}' 2>/dev/null | grep -E '^[0-9]+\.' | head -n 1 || true)"
say "    kube-apiserver ClusterIP rilevato: ${APISERVER_IP:-<non rilevato>}"
say "    rete docker kind rilevata (IPv4): ${DOCKER_SUBNET:-<non rilevata>}"

POLICY_FILE="k8s/networkpolicy.yaml"
if [ -n "$APISERVER_IP" ]; then
  if grep -q "${APISERVER_IP}/32" "$POLICY_FILE"; then
    say "    [OK] ${APISERVER_IP}/32 presente in ${POLICY_FILE}."
  else
    say "    [FAIL] ${APISERVER_IP}/32 NON presente in ${POLICY_FILE}."
    FAILED=1
  fi
fi
if [ -n "$DOCKER_SUBNET" ]; then
  if grep -q "${DOCKER_SUBNET}" "$POLICY_FILE"; then
    say "    [OK] ${DOCKER_SUBNET} presente in ${POLICY_FILE}."
  else
    say "    [FAIL] ${DOCKER_SUBNET} NON presente in ${POLICY_FILE}."
    FAILED=1
  fi
fi

# Le sonde girano nei namespace delle zone (Pod Security restricted): utente non root, nessun
# privilegio, nessun token. Il container deve chiamarsi come il pod: kubectl run unisce le
# override per nome (--override-type=strategic): con il merge JSON di default la lista dei
# container verrebbe sostituita e il comando della sonda andrebbe perso.
probe_overrides() {
  printf '{"spec":{"automountServiceAccountToken":false,"securityContext":{"runAsNonRoot":true,"runAsUser":65534,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"%s","image":"busybox:1.36","securityContext":{"allowPrivilegeEscalation":false,"readOnlyRootFilesystem":true,"capabilities":{"drop":["ALL"]}}}]}}' "$1"
}

# Nomi dei servizi qualificati con il namespace della zona.
IAM="diabetes-iam-service.identity.svc:443"
ID_STORE="redis-identity.identity.svc:6379"
QUEUE="redis-queue.app.svc:6379"
ML="diabetes-forecasting-service.app.svc:443"
PG="diabetes-pg-rw.data.svc:5432"
REPO="diabetes-model-repo.data.svc:443"
GATEWAY="nginx-ingress-controller.nginx-ingress.svc:443"

pod_ip() { kubectl get pod -n "$1" -l "$2" -o jsonpath='{.items[0].status.podIP}' 2>/dev/null || true; }

# Step 1: pod senza label -> traffico diretto verso IP dei pod bloccato
say ""
say "[+] Step 1: pod NON autorizzato (nessuna label, zona app) - tutte le connessioni dirette devono FALLIRE..."
REDIS_POD_IP="$(pod_ip identity app=diabetes-redis-identity)"
QUEUE_POD_IP="$(pod_ip app app=diabetes-redis-queue)"
PG_POD_IP="$(pod_ip data cnpg.io/cluster=diabetes-pg)"
ML_POD_IP="$(pod_ip app app=diabetes-forecasting-api)"
REPO_POD_IP="$(pod_ip data app=diabetes-model-repo)"
IAM_POD_IP="$(pod_ip identity app=diabetes-iam-api)"
if [ -z "$REDIS_POD_IP" ] || [ -z "$QUEUE_POD_IP" ] || [ -z "$PG_POD_IP" ] || [ -z "$ML_POD_IP" ] || [ -z "$REPO_POD_IP" ] || [ -z "$IAM_POD_IP" ]; then
  say "    [FAIL] Impossibile rilevare i pod IP di destinazione."
  exit 1
fi

UNAUTH_OUT="$(kubectl run np-test-unauth --rm -i --restart=Never --image=busybox:1.36 \
  --namespace "$NAMESPACE" --timeout=60s --override-type=strategic --overrides="$(probe_overrides np-test-unauth)" -- \
  sh -c "
    reach=0; blocked=0;
    for pair in '${REDIS_POD_IP} 6379' '${QUEUE_POD_IP} 6379' '${PG_POD_IP} 5432' '${ML_POD_IP} 8000' '${REPO_POD_IP} 8002' '${IAM_POD_IP} 8001'; do
      set -- \$pair;
      if nc -w ${TIMEOUT} \"\$1\" \"\$2\" </dev/null >/dev/null 2>&1; then
        echo \"UNAUTH REACHABLE \$1:\$2\"; reach=\$((reach+1));
      else
        echo \"UNAUTH BLOCKED \$1:\$2\"; blocked=\$((blocked+1));
      fi;
    done;
    echo \"UNAUTH SUMMARY reachable=\$reach blocked=\$blocked\";
  " 2>&1 || true)"
say_cmd "$UNAUTH_OUT"
UNAUTH_SUMMARY="$(printf '%s\n' "$UNAUTH_OUT" | grep 'UNAUTH SUMMARY' || true)"
if [ "$UNAUTH_SUMMARY" = "UNAUTH SUMMARY reachable=0 blocked=6" ]; then
  say "    [OK] tutte e 6 le connessioni dirette bloccate dal CNI."
else
  say "    [FAIL] atteso 'reachable=0 blocked=6', trovato: ${UNAUTH_SUMMARY:-nessun riepilogo}"
  FAILED=1
fi

run_zone_probe() {
  local pod_name="$1"
  local label_selector="$2"
  local allow_list="$3"
  local deny_list="$4"
  local expected_summary="$5"
  local probe_ns="${6:-$NAMESPACE}"

  say ""
  say "[+] Probe zona '${label_selector}' (namespace ${probe_ns})..."
  local out
  out="$(kubectl run "$pod_name" --rm -i --restart=Never --image=busybox:1.36 \
    --namespace "$probe_ns" --timeout=60s --labels="${label_selector}" --override-type=strategic --overrides="$(probe_overrides "$pod_name")" -- \
    sh -c "
      allow_ok=0; allow_fail=0; deny_ok=0; deny_fail=0;
      allow='${allow_list}'; deny='${deny_list}';
      for pair in \$allow; do
        h=\${pair%:*}; p=\${pair#*:};
        if nc -w ${TIMEOUT} \"\$h\" \"\$p\" </dev/null >/dev/null 2>&1; then
          echo \"ALLOW OK \$h:\$p\"; allow_ok=\$((allow_ok+1));
        else
          echo \"ALLOW FAIL \$h:\$p\"; allow_fail=\$((allow_fail+1));
        fi;
      done;
      for pair in \$deny; do
        h=\${pair%:*}; p=\${pair#*:};
        if nc -w ${TIMEOUT} \"\$h\" \"\$p\" </dev/null >/dev/null 2>&1; then
          echo \"DENY BREACH \$h:\$p\"; deny_fail=\$((deny_fail+1));
        else
          echo \"DENY BLOCKED \$h:\$p\"; deny_ok=\$((deny_ok+1));
        fi;
      done;
      echo \"ZONE SUMMARY allow_ok=\$allow_ok allow_fail=\$allow_fail deny_ok=\$deny_ok deny_fail=\$deny_fail\";
    " 2>&1 || true)"
  say_cmd "$out"
  local summary
  summary="$(printf '%s\n' "$out" | grep 'ZONE SUMMARY' || true)"
  if [ "$summary" = "$expected_summary" ]; then
    say "    [OK] ${probe_ns}/${label_selector}: ${summary}"
  else
    say "    [FAIL] ${probe_ns}/${label_selector}: atteso '${expected_summary}', trovato '${summary:-nessuno}'"
    FAILED=1
  fi
}

# Step 1b: la label del servizio paziente in un'altra zona (dmz) non apre nessun flusso: le
# policy indicano sempre namespace + label.
run_zone_probe "np-test-spoof" "app=diabetes-patient-api" \
  "" \
  "$ML $PG $ID_STORE" \
  "ZONE SUMMARY allow_ok=0 allow_fail=0 deny_ok=3 deny_fail=0" dmz

# Step 2: servizio paziente -> PG/ML/identity store; bloccato da IAM (non registra pazienti),
# ModelRepo e coda.
run_zone_probe "np-test-patient" "app=diabetes-patient-api" \
  "$PG $ML $ID_STORE" \
  "$IAM $REPO $QUEUE" \
  "ZONE SUMMARY allow_ok=3 allow_fail=0 deny_ok=3 deny_fail=0" app

# Step 2b: servizio medico -> IAM (provisioning)/PG/identity store; bloccato dal servizio di
# previsione (non produce previsioni), da ModelRepo e coda.
run_zone_probe "np-test-doctor" "app=diabetes-doctor-api" \
  "$IAM $PG $ID_STORE" \
  "$ML $REPO $QUEUE" \
  "ZONE SUMMARY allow_ok=3 allow_fail=0 deny_ok=3 deny_fail=0" app

# Step 3: Manager API -> accede PG/ML/identity store; BLOCCATA da IAM, ModelRepo e coda (V1)
run_zone_probe "np-test-manager" "app=diabetes-manager-api" \
  "$PG $ML $ID_STORE" \
  "$IAM $REPO $QUEUE" \
  "ZONE SUMMARY allow_ok=3 allow_fail=0 deny_ok=3 deny_fail=0" app

# Step 4: Training Zone -> accede PG/ModelRepo, bloccata da Redis/IAM/ML
run_zone_probe "np-test-trainer" "app=diabetes-model-trainer" \
  "$PG $REPO" \
  "$ID_STORE $QUEUE $IAM $ML" \
  "ZONE SUMMARY allow_ok=2 allow_fail=0 deny_ok=4 deny_fail=0" training

# Step 4b: endpoint di ingestione (DMZ) -> accoda e verifica il dispositivo; non raggiunge
# l'identity store, l'IAM né il servizio di previsione.
run_zone_probe "np-test-ingest" "app=diabetes-ingest-api" \
  "$QUEUE $PG" \
  "$ID_STORE $IAM $ML" \
  "ZONE SUMMARY allow_ok=2 allow_fail=0 deny_ok=3 deny_fail=0" dmz

# Step 4c: SLA monitor (monitoring) -> gateway, PG (misure), ModelRepo (report); nessun
# accesso diretto ai servizi.
run_zone_probe "np-test-sla" "app=diabetes-sla-monitor" \
  "$GATEWAY $PG $REPO" \
  "$IAM $ID_STORE $ML" \
  "ZONE SUMMARY allow_ok=3 allow_fail=0 deny_ok=3 deny_fail=0" monitoring

# Step 5: Gateway F5 NGINX Ingress (namespace + label del controller) -> raggiunge i servizi
# esposti, compreso l'endpoint di ingestione dei dispositivi, non Redis e PostgreSQL.
say ""
say "[+] Step 5: controller F5 NGINX Ingress (namespace nginx-ingress)..."
if kubectl get namespace nginx-ingress >/dev/null 2>&1; then
  say_cmd "$(kubectl get pods -n nginx-ingress -o wide 2>&1 || true)"
  run_zone_probe "np-test-gateway" "app.kubernetes.io/name=nginx-ingress" \
    "diabetes-frontend-service.dmz.svc:80 $IAM diabetes-patient-service.app.svc:443 diabetes-doctor-service.app.svc:443 diabetes-manager-service.app.svc:443 diabetes-ingest-service.dmz.svc:443" \
    "$ID_STORE $QUEUE $PG" \
    "ZONE SUMMARY allow_ok=6 allow_fail=0 deny_ok=3 deny_fail=0" \
    "nginx-ingress"
else
  say "    [SKIP] namespace nginx-ingress assente: controller F5 non installato (gateway in fase di migrazione)."
fi

say ""
if [ "$FAILED" -eq 0 ]; then
  say "[✓] NetworkPolicy per zone enforce correttamente."
  say "[✓] Report salvato in ${REPORT}."
  exit 0
fi
say "[-] Verifica NetworkPolicy FALLITA."
say "[-] Report salvato in ${REPORT}."
exit 1
