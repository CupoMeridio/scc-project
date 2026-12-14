#!/usr/bin/env bash
# FILE: scripts/run_stress_test.sh
# RUOLO: Esecutore dello stress test con wrk e validatore automatico dell'SLA.
#   - Target 'internal' (default): esegue un pre-flight check via port-forward
#     e poi lancia `wrk` in-cluster (pod effimero con label app=diabetes-patient-api
#     consentita da NetworkPolicy) verso https://diabetes-forecasting-service/predict (pod nel namespace app),
#     monitorando l'HPA durante l'esecuzione (V2).
#   - Target 'fullpath': esegue il login su https://localhost/api/auth/login e
#     lancia `wrk` sul percorso end-to-end gateway (VirtualServer nella dmz, VirtualServerRoute nella zona app) -> servizio paziente -> ML -> PostgreSQL
#     (/api/patient/meals) con cookie HttpOnly.
#   - Salva l'output grezzo in evidence/audit_reports/wrk_<data>.txt.
#   - Gateway F5 NGINX Ingress: routing e limiti sono definiti dalle CRD VirtualServer
#     `diabetes-gateway`, VirtualServerRoute e Policy (`api-rate-limit`, `api-conn-limit`, `patient-auth`), non più
#     da annotazioni. Lo script modifica le CRD e le ripristina all'uscita.
#   - Rate limit (punto 10): lo SLA è un carico aggregato di molti utenti, mentre wrk usa un
#     solo IP e un solo account. Nel target 'fullpath' lo script applica un'eccezione
#     temporanea e dichiarata: alza i limiti per IP delle Policy API e disattiva quelli per
#     utente sul servizio paziente, poi li ripristina all'uscita (anche su errore o Ctrl-C). L'eccezione
#     è scritta nel report. Con STRESS_KEEP_LIMITS=1 il test gira con i limiti reali e mostra
#     le risposte 429.
#   - Instradamento per ruolo (punto 11): con STRESS_NO_GATEWAY_AUTH=1 lo script toglie
#     temporaneamente la Policy `patient-auth` dalla route /api/patient (VirtualServerRoute
#     app/patient-api, Policy nella dmz), per
#     misurare la latenza con e senza la verifica dello IAM sullo stesso cluster. Ripristinata
#     all'uscita.

set -euo pipefail
export LC_ALL=C

TARGET_HOST="${1:-internal}"
DURATION="${2:-30s}"
THREADS="${3:-4}"
CONNECTIONS="${4:-100}"
LUA_SCRIPT="$(dirname "$0")/test_predict.lua"
PF_PID=""
HPA_PID=""
IN_CLUSTER=0
CM_NAME="wrk-lua-bench"
POD_NAME="wrk-bench"
TMP_LUA=""
LIMITS_RELAXED=0
ORIG_RL_RATE=""
ORIG_RL_BURST=""
ORIG_CONN=""
# Zone: Policy del gateway nella dmz, route del paziente e servizi applicativi nella zona app.
NS_DMZ="dmz"
NS_APP="app"
VSR_NAME="patient-api"
API_RL_POLICY="api-rate-limit"
API_CONN_POLICY="api-conn-limit"
PATIENT_AUTH_POLICY="patient-auth"
PATIENT_ROUTE_PATH="/api/patient"
GATEWAY_AUTH_REMOVED=0
AUTH_ROUTE_IDX0=""
AUTH_POLICY_IDX0=""

# Indice (0-based) della subroute con il path indicato dentro la VirtualServerRoute.
route_index0() {
    local path="$1" idx
    idx=$(kubectl get virtualserverroute "$VSR_NAME" -n "$NS_APP" \
          -o jsonpath='{range .spec.subroutes[*]}{.path}{"\n"}{end}' | grep -nxF "$path" | cut -d: -f1)
    [ -n "$idx" ] && echo "$((idx - 1))"
}

# Indice (0-based) della Policy indicata fra quelle referenziate da una subroute.
policy_index0() {
    local ridx="$1" name="$2" idx
    idx=$(kubectl get virtualserverroute "$VSR_NAME" -n "$NS_APP" \
          -o jsonpath="{.spec.subroutes[$ridx].policies[*].name}" | tr ' ' '\n' | grep -nxF "$name" | cut -d: -f1)
    [ -n "$idx" ] && echo "$((idx - 1))"
}

remove_gateway_auth() {
    AUTH_ROUTE_IDX0=$(route_index0 "$PATIENT_ROUTE_PATH")
    if [ -z "$AUTH_ROUTE_IDX0" ]; then
        echo "[-] Route $PATIENT_ROUTE_PATH non trovata nella VirtualServerRoute $NS_APP/$VSR_NAME." >&2
        exit 1
    fi
    AUTH_POLICY_IDX0=$(policy_index0 "$AUTH_ROUTE_IDX0" "$PATIENT_AUTH_POLICY")
    if [ -z "$AUTH_POLICY_IDX0" ]; then
        echo "[-] Policy $PATIENT_AUTH_POLICY non referenziata dalla route $PATIENT_ROUTE_PATH." >&2
        exit 1
    fi
    GATEWAY_AUTH_REMOVED=1
    echo "[!] Misura di confronto: Policy externalAuth ($PATIENT_AUTH_POLICY) rimossa dalla route $PATIENT_ROUTE_PATH fino alla fine del test."
    kubectl patch virtualserverroute "$VSR_NAME" -n "$NS_APP" --type=json \
      -p "[{\"op\":\"remove\",\"path\":\"/spec/subroutes/$AUTH_ROUTE_IDX0/policies/$AUTH_POLICY_IDX0\"}]" >/dev/null
    sleep 3  # ricarica della configurazione NGINX (F5)
}

restore_gateway_auth() {
    [ "$GATEWAY_AUTH_REMOVED" -eq 1 ] || return 0
    GATEWAY_AUTH_REMOVED=0
    kubectl patch virtualserverroute "$VSR_NAME" -n "$NS_APP" --type=json \
      -p "[{\"op\":\"add\",\"path\":\"/spec/subroutes/$AUTH_ROUTE_IDX0/policies/$AUTH_POLICY_IDX0\",\"value\":{\"name\":\"$PATIENT_AUTH_POLICY\",\"namespace\":\"$NS_DMZ\"}}]" >/dev/null 2>&1 || true
    echo "[✓] Policy externalAuth ($PATIENT_AUTH_POLICY) ripristinata sulla route $PATIENT_ROUTE_PATH."
}

relax_rate_limits() {
    ORIG_RL_RATE=$(kubectl get policies.k8s.nginx.org "$API_RL_POLICY" -n "$NS_DMZ" -o jsonpath='{.spec.rateLimit.rate}')
    ORIG_RL_BURST=$(kubectl get policies.k8s.nginx.org "$API_RL_POLICY" -n "$NS_DMZ" -o jsonpath='{.spec.rateLimit.burst}')
    ORIG_CONN=$(kubectl get policies.k8s.nginx.org "$API_CONN_POLICY" -n "$NS_DMZ" -o jsonpath='{.spec.connectionLimit.connections}')
    LIMITS_RELAXED=1
    echo "[!] Eccezione stress test: limiti per IP delle Policy ($API_RL_POLICY, $API_CONN_POLICY) e limiti per utente sul servizio paziente sospesi fino alla fine del test."
    kubectl patch policies.k8s.nginx.org "$API_RL_POLICY" -n "$NS_DMZ" --type=merge \
      -p '{"spec":{"rateLimit":{"rate":"1000r/s","burst":1000}}}' >/dev/null
    kubectl patch policies.k8s.nginx.org "$API_CONN_POLICY" -n "$NS_DMZ" --type=merge \
      -p '{"spec":{"connectionLimit":{"connections":1000}}}' >/dev/null
    kubectl set env -n "$NS_APP" deployment/diabetes-patient-api USER_RATE_LIMIT_PER_MIN=0 MEAL_RATE_LIMIT_PER_MIN=0 >/dev/null
    kubectl rollout status -n "$NS_APP" deployment/diabetes-patient-api --timeout=180s >/dev/null
    sleep 3  # ricarica della configurazione NGINX (F5)
}

restore_rate_limits() {
    [ "$LIMITS_RELAXED" -eq 1 ] || return 0
    LIMITS_RELAXED=0
    kubectl patch policies.k8s.nginx.org "$API_RL_POLICY" -n "$NS_DMZ" --type=merge \
      -p "{\"spec\":{\"rateLimit\":{\"rate\":\"${ORIG_RL_RATE:-10r/s}\",\"burst\":${ORIG_RL_BURST:-50}}}}" >/dev/null 2>&1 || true
    kubectl patch policies.k8s.nginx.org "$API_CONN_POLICY" -n "$NS_DMZ" --type=merge \
      -p "{\"spec\":{\"connectionLimit\":{\"connections\":${ORIG_CONN:-20}}}}" >/dev/null 2>&1 || true
    kubectl set env -n "$NS_APP" deployment/diabetes-patient-api USER_RATE_LIMIT_PER_MIN- MEAL_RATE_LIMIT_PER_MIN- >/dev/null 2>&1 || true
    kubectl rollout status -n "$NS_APP" deployment/diabetes-patient-api --timeout=180s >/dev/null 2>&1 || true
    echo "[✓] Rate limit ripristinati (Policy $API_RL_POLICY rate=${ORIG_RL_RATE:-10r/s} burst=${ORIG_RL_BURST:-50}, limiti per utente sul servizio paziente)."
}

cleanup() {
    restore_gateway_auth
    restore_rate_limits
    if [ -n "$HPA_PID" ]; then
        kill "$HPA_PID" >/dev/null 2>&1 || true
    fi
    if [ -n "$PF_PID" ]; then
        kill "$PF_PID" >/dev/null 2>&1 || true
    fi
    if [ -n "$TMP_LUA" ]; then
        rm -f "$TMP_LUA" >/dev/null 2>&1 || true
    fi
    if [ "$IN_CLUSTER" -eq 1 ]; then
        kubectl delete pod "$POD_NAME" -n "$NS_APP" --ignore-not-found >/dev/null 2>&1 || true
        kubectl delete configmap "$CM_NAME" -n "$NS_APP" --ignore-not-found >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

CURL_ARGS="-s -o /dev/null -w %{http_code}"
if [ "$TARGET_HOST" = "internal" ]; then
    if ! command -v kubectl &> /dev/null; then
        echo "[-] Errore: kubectl richiesto per il target 'internal'."
        exit 1
    fi
    IN_CLUSTER=1
    echo "[+] Verifica pre-flight tramite port-forward temporaneo su svc/diabetes-forecasting-service (18000 -> 443 TLS interno)..."
    kubectl port-forward -n "$NS_APP" svc/diabetes-forecasting-service 18000:443 >/dev/null 2>&1 &
    PF_PID=$!
    sleep 2
    PREFLIGHT_URL="https://127.0.0.1:18000/predict"
    WRK_URL="https://diabetes-forecasting-service/predict"
    CURL_ARGS="-k $CURL_ARGS"
elif [ "$TARGET_HOST" = "fullpath" ]; then
    STRESS_USER="${STRESS_USER:-patient_591}"
    STRESS_PASSWORD="${STRESS_PASSWORD:-}"
    if [ -z "$STRESS_PASSWORD" ]; then
        echo "[-] Errore: il target 'fullpath' richiede STRESS_PASSWORD (password utente attivo su IAM)." >&2
        exit 1
    fi
    TMP_COOKIE=$(mktemp)
    LOGIN_STATUS=$(curl -k -s -c "$TMP_COOKIE" -o /dev/null -w "%{http_code}" \
      -X POST "https://localhost/api/auth/login" \
      -H "Content-Type: application/json" \
      -d "{\"username\":\"${STRESS_USER}\",\"password\":\"${STRESS_PASSWORD}\"}")
    if [ "$LOGIN_STATUS" != "200" ]; then
        rm -f "$TMP_COOKIE"
        echo "[-] Login fullpath fallito per '${STRESS_USER}' (HTTP ${LOGIN_STATUS}). Verifica che la password non sia da cambiare." >&2
        exit 1
    fi
    COOKIE_NAME="${COOKIE_NAME:-__Host-scc_session}"
    COOKIE_VAL=$(awk -v cname="$COOKIE_NAME" '$6 == cname {print $7}' "$TMP_COOKIE")
    rm -f "$TMP_COOKIE"
    if [ -z "$COOKIE_VAL" ]; then
        echo "[-] Cookie ${COOKIE_NAME} non ricevuto dal login." >&2
        exit 1
    fi
    # Pasti da 0 g, come lo SLA monitor: il percorso è lo stesso (gateway, servizio paziente,
    # previsione, scrittura del pasto e dell'audit), ma i pasti non si sommano. Con un solo
    # account, migliaia di pasti da 45 g in pochi secondi supererebbero l'intervallo di
    # carboidrati del modello e verrebbero rifiutati (422 CARB_LOAD_OUT_OF_RANGE).
    TMP_LUA=$(mktemp --suffix=.lua)
    cat > "$TMP_LUA" <<EOF
wrk.method = "POST"
wrk.headers["Content-Type"] = "application/json"
wrk.headers["Cookie"] = "${COOKIE_NAME}=${COOKIE_VAL}"
wrk.body = '{"carbs_g":0.0}'
EOF
    LUA_SCRIPT="$TMP_LUA"
    WRK_URL="https://localhost/api/patient/meals"
    PREFLIGHT_URL=""
    if [ "${STRESS_KEEP_LIMITS:-0}" != "1" ]; then
        relax_rate_limits
    fi
    if [ "${STRESS_NO_GATEWAY_AUTH:-0}" = "1" ]; then
        remove_gateway_auth
    fi
else
    WRK_URL="$TARGET_HOST/predict"
    PREFLIGHT_URL="$TARGET_HOST/predict"
    CURL_ARGS="-k $CURL_ARGS"
fi

echo "=========================================================="
echo " AVVIO STRESS TEST PER CERTIFICAZIONE SLA CON WRK"
echo " Target: $WRK_URL (mode=${1:-internal})"
echo " Carico: $THREADS threads, $CONNECTIONS connessioni, durata $DURATION"
echo " Obiettivo: >= 83.33 RPS (5000 req/min), Latenza <= 1.0s, Errori <= 0.50%"
echo "=========================================================="

if [ -n "$PREFLIGHT_URL" ]; then
    echo "[+] Verifica pre-flight su $PREFLIGHT_URL..."
    PREFLIGHT_STATUS=$(curl $CURL_ARGS -X POST "$PREFLIGHT_URL" \
      -H "Content-Type: application/json" \
      -d '{"patient_id":"PREFLIGHT","glucose_history":[4.2,4.0,3.8,3.6,3.5,3.7,3.9,4.3,5.0,5.5,6.1,6.7,7.3],"exogenous_inputs":[3.6,0.0,3.8,0.0,3.9,0.0,4.1,0.0,4.2,0.0,4.3,0.0,4.5,0.0]}' || echo "000")

    if [ -n "$PF_PID" ]; then
        kill "$PF_PID" >/dev/null 2>&1 || true
        PF_PID=""
    fi

    if [ "$PREFLIGHT_STATUS" = "308" ] || [ "$PREFLIGHT_STATUS" = "404" ]; then
        echo "[-] ERRORE PRE-FLIGHT (HTTP $PREFLIGHT_STATUS): /predict non e esposto sull'Ingress."
        echo "    Usare il target interno: ./scripts/run_stress_test.sh internal 30s 4 100"
        exit 1
    elif [ "$PREFLIGHT_STATUS" != "200" ]; then
        echo "[-] ERRORE PRE-FLIGHT: /predict ha risposto HTTP $PREFLIGHT_STATUS (atteso 200 OK)."
        echo "    Assicurarsi che il cluster KinD e i pod ML siano operativi (make deploy)."
        exit 1
    fi
    echo "[✓] Pre-flight completato con successo (HTTP 200 OK)."
fi

mkdir -p evidence/audit_reports
REPORT_TS=$(date -u +%Y%m%d-%H%M%SZ)
REPORT_FILE="evidence/audit_reports/wrk_${TARGET_HOST}_${REPORT_TS}.txt"
TMP_OUTPUT=$(mktemp)
HPA_LOG=$(mktemp)

{
  echo "=== wrk Stress Test Report ==="
  echo "Date (UTC): $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "Command: wrk -t${THREADS} -c${CONNECTIONS} -d${DURATION} -s ${LUA_SCRIPT} --latency ${WRK_URL}"
  echo "Target mode: ${TARGET_HOST}"
  if [ "$LIMITS_RELAXED" -eq 1 ]; then
    echo "Rate limit: ECCEZIONE TEMPORANEA attiva (Policy $API_RL_POLICY a 1000r/s al posto di ${ORIG_RL_RATE}, limite connessioni a 1000, limiti per utente sul servizio paziente disattivati); ripristinati a fine test."
  else
    echo "Rate limit: limiti reali attivi."
  fi
  if [ "$TARGET_HOST" = "fullpath" ]; then
    if [ "$GATEWAY_AUTH_REMOVED" -eq 1 ]; then
      echo "Verifica IAM all'ingresso (externalAuth): SOSPESA per la misura di confronto."
    else
      echo "Verifica IAM all'ingresso (externalAuth): attiva, nessuna cache (eccezione Gate 1b)."
    fi
  fi
  if command -v kubectl >/dev/null 2>&1; then
    echo "--- Deployments & Replicas (Pre-Run) ---"
    kubectl get deployment -n "$NS_APP" diabetes-forecasting-api diabetes-patient-api -o wide 2>&1 || true
    echo "--- HPA State (Pre-Run) ---"
    kubectl get hpa -A 2>&1 || true
    echo "--- Pod Images & Resources ---"
    kubectl get pods -n "$NS_APP" -l 'app in (diabetes-forecasting-api,diabetes-patient-api)' -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.containers[0].image}{"\treq="}{.spec.containers[0].resources.requests}{"\tlim="}{.spec.containers[0].resources.limits}{"\tstatus="}{.status.phase}{"\n"}{end}' 2>&1 || true
  fi
  echo "--- Raw wrk Output ---"
} > "$REPORT_FILE"

if command -v kubectl >/dev/null 2>&1; then
    kubectl get hpa -n "$NS_APP" -w > "$HPA_LOG" 2>&1 &
    HPA_PID=$!
fi

if [ "$IN_CLUSTER" -eq 1 ]; then
    kubectl create configmap "$CM_NAME" -n "$NS_APP" --from-file=test_predict.lua="$LUA_SCRIPT" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    kubectl delete pod "$POD_NAME" -n "$NS_APP" --ignore-not-found >/dev/null 2>&1 || true
    # Pod conforme al livello restricted della zona app (utente non root, nessun privilegio) e
    # con risorse esplicite: i valori di default del namespace sarebbero troppo bassi per wrk.
    SEC="\"securityContext\":{\"allowPrivilegeEscalation\":false,\"capabilities\":{\"drop\":[\"ALL\"]}}"
    RES="\"resources\":{\"requests\":{\"cpu\":\"500m\",\"memory\":\"64Mi\"},\"limits\":{\"cpu\":\"2\",\"memory\":\"256Mi\"}}"
    OVERRIDES="{\"spec\":{\"automountServiceAccountToken\":false,\"securityContext\":{\"runAsNonRoot\":true,\"runAsUser\":65534,\"seccompProfile\":{\"type\":\"RuntimeDefault\"}},\"containers\":[{\"name\":\"${POD_NAME}\",\"image\":\"williamyeh/wrk\",\"args\":[\"-t${THREADS}\",\"-c${CONNECTIONS}\",\"-d${DURATION}\",\"-s\",\"/scripts/test_predict.lua\",\"--latency\",\"${WRK_URL}\"],${SEC},${RES},\"volumeMounts\":[{\"name\":\"lua\",\"mountPath\":\"/scripts\"}]}],\"volumes\":[{\"name\":\"lua\",\"configMap\":{\"name\":\"${CM_NAME}\"}}]}}"
    kubectl run "$POD_NAME" -n "$NS_APP" --rm -i --restart=Never --image=williamyeh/wrk \
      --labels="app=diabetes-patient-api" --overrides="$OVERRIDES" | tee "$TMP_OUTPUT" | tee -a "$REPORT_FILE"
elif command -v wrk >/dev/null 2>&1; then
    wrk -t"$THREADS" -c"$CONNECTIONS" -d"$DURATION" -s "$LUA_SCRIPT" --latency "$WRK_URL" | tee "$TMP_OUTPUT" | tee -a "$REPORT_FILE"
else
    docker run --rm --network host -v "${LUA_SCRIPT}:/scripts/bench.lua:ro" williamyeh/wrk \
      -t"$THREADS" -c"$CONNECTIONS" -d"$DURATION" -s /scripts/bench.lua --latency "$WRK_URL" | tee "$TMP_OUTPUT" | tee -a "$REPORT_FILE"
fi

if [ -n "$HPA_PID" ]; then
    kill "$HPA_PID" >/dev/null 2>&1 || true
    wait "$HPA_PID" 2>/dev/null || true
    HPA_PID=""
fi

if command -v kubectl >/dev/null 2>&1; then
    {
      echo "--- HPA Timeline (kubectl get hpa -w) ---"
      cat "$HPA_LOG"
      echo "--- HPA & Pod State (Post-Run) ---"
      kubectl get hpa -A 2>&1 || true
      kubectl top pods -n "$NS_APP" 2>&1 || true
    } >> "$REPORT_FILE"
fi
rm -f "$HPA_LOG"
echo "[✓] Output grezzo wrk salvato in $REPORT_FILE"

echo ""
echo "=========================================================="
echo " REPORT DI CONVALIDA SERVICE LEVEL AGREEMENT (SLA)"
echo "=========================================================="

RPS=$(grep "Requests/sec:" "$TMP_OUTPUT" | awk '{print $2}' | head -n 1 || true)
if [ -z "$RPS" ]; then RPS="0.0"; fi

# Ancoriamo a inizio riga per non confondere "68.99%" (+/- Stdev) con "99%"!
P99_RAW=$(grep -E '^[[:space:]]*99%' "$TMP_OUTPUT" | awk '{print $2}' | head -n 1 || true)
if [ -z "$P99_RAW" ]; then P99_RAW="0ms"; fi

P99_MS="0"
if [[ "$P99_RAW" =~ ([0-9.]+)ms ]]; then
    P99_MS="${BASH_REMATCH[1]}"
elif [[ "$P99_RAW" =~ ([0-9.]+)s ]]; then
    P99_MS=$(awk -v s="${BASH_REMATCH[1]}" 'BEGIN { print s * 1000 }')
elif [[ "$P99_RAW" =~ ([0-9.]+)us ]]; then
    P99_MS=$(awk -v us="${BASH_REMATCH[1]}" 'BEGIN { print us / 1000 }')
fi

NON_2XX=$(grep "Non-2xx or 3xx responses:" "$TMP_OUTPUT" | awk '{print $5}' || true)
if [ -z "$NON_2XX" ]; then NON_2XX="0"; fi

TOTAL_REQ=$(grep "requests in" "$TMP_OUTPUT" | awk '{print $1}' || true)
if [ -z "$TOTAL_REQ" ] || [ "$TOTAL_REQ" -eq 0 ]; then TOTAL_REQ="1"; fi

# Errori di socket (connessione, lettura, scrittura, timeout di 2 s di wrk): richieste senza
# risposta valida, che contano come errori. Le richieste in timeout non sono tra quelle
# completate, quindi si aggiungono anche al totale.
read -r SOCK_CONNECT SOCK_READ SOCK_WRITE SOCK_TIMEOUT < <(
    grep "Socket errors:" "$TMP_OUTPUT" | sed -E 's/.*connect ([0-9]+), read ([0-9]+), write ([0-9]+), timeout ([0-9]+).*/\1 \2 \3 \4/' || true) || true
SOCK_CONNECT=${SOCK_CONNECT:-0}; SOCK_READ=${SOCK_READ:-0}; SOCK_WRITE=${SOCK_WRITE:-0}; SOCK_TIMEOUT=${SOCK_TIMEOUT:-0}
ERRORS=$((NON_2XX + SOCK_CONNECT + SOCK_READ + SOCK_WRITE + SOCK_TIMEOUT))
TOTAL_REQ=$((TOTAL_REQ + SOCK_CONNECT + SOCK_TIMEOUT))
ERROR_PERCENT=$(awk -v err="$ERRORS" -v tot="$TOTAL_REQ" 'BEGIN { printf "%.2f", (err/tot)*100 }')
rm -f "$TMP_OUTPUT"

SLA_PASSED=1

echo -n " 1. Throughput:       $RPS RPS (Obiettivo: >= 83.33 RPS) ... "
if awk -v rps="$RPS" 'BEGIN { exit !(rps >= 83.33) }'; then
    echo "[PASS]"
else
    echo "[FAIL]"
    SLA_PASSED=0
fi

echo -n " 2. Latenza p99:      $P99_MS ms (Obiettivo: <= 1000.0 ms) ... "
if awk -v lat="$P99_MS" 'BEGIN { exit !(lat <= 1000.0) }'; then
    echo "[PASS]"
else
    echo "[FAIL]"
    SLA_PASSED=0
fi

echo -n " 3. Tasso di Errori:  $ERROR_PERCENT % (Obiettivo: <= 0.50 %) ... "
if awk -v err="$ERROR_PERCENT" 'BEGIN { exit !(err <= 0.50) }'; then
    echo "[PASS]"
else
    echo "[FAIL]"
    SLA_PASSED=0
fi

echo "=========================================================="
if [ "$SLA_PASSED" -eq 1 ]; then
    echo "[✓] ESITO: Tutti i requisiti SLA sono PIENAMENTE RISPETTATI!"
    exit 0
else
    echo "[X] ESITO: Almeno un requisito SLA e stato violato."
    exit 1
fi
