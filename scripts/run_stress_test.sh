#!/usr/bin/env bash
# FILE: scripts/run_stress_test.sh
# PURPOSE: Stress test runner with wrk and automatic SLA validator.
#   - Target 'internal' (default): runs a pre-flight check through a port-forward
#     and then launches `wrk` in-cluster (ephemeral pod with the label app=diabetes-patient-api
#     allowed by the NetworkPolicy) towards https://diabetes-forecasting-service/predict (pod in the app namespace),
#     watching the HPA during the run (V2).
#   - Target 'fullpath': logs in on https://localhost/api/auth/login and
#     launches `wrk` on the end-to-end path gateway (VirtualServer in the dmz, VirtualServerRoute in the app zone) -> patient service -> ML -> PostgreSQL
#     (/api/patient/meals) with the HttpOnly cookie.
#   - Saves the raw output in evidence/audit_reports/wrk_<date>.txt.
#   - F5 NGINX Ingress gateway: routing and limits are defined by the CRDs VirtualServer
#     `diabetes-gateway`, VirtualServerRoute and Policy (`api-rate-limit`, `api-conn-limit`, `patient-auth`).
#     The script modifies the CRDs and restores them on exit.
#   - Rate limit (point 10): the SLA is an aggregate load of many users, while wrk uses a
#     single IP and a single account. In the 'fullpath' target the script applies a temporary,
#     declared exception: it raises the per-IP limits of the API Policies and disables the per-user
#     limits on the patient service, then restores them on exit (also on error or Ctrl-C). The exception
#     is written in the report. With STRESS_KEEP_LIMITS=1 the test runs with the real limits and shows
#     the 429 responses.
#   - Role-based routing (point 11): with STRESS_NO_GATEWAY_AUTH=1 the script temporarily
#     removes the `patient-auth` Policy from the /api/patient route (VirtualServerRoute
#     app/patient-api, Policy in the dmz), to
#     measure the latency with and without the IAM check on the same cluster. Restored
#     on exit.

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
# Zones: gateway Policies in the dmz, patient route and application services in the app zone.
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

# Index (0-based) of the subroute with the given path inside the VirtualServerRoute.
route_index0() {
    local path="$1" idx
    idx=$(kubectl get virtualserverroute "$VSR_NAME" -n "$NS_APP" \
          -o jsonpath='{range .spec.subroutes[*]}{.path}{"\n"}{end}' | grep -nxF "$path" | cut -d: -f1)
    [ -n "$idx" ] && echo "$((idx - 1))"
}

# Index (0-based) of the given Policy among those referenced by a subroute.
policy_index0() {
    local ridx="$1" name="$2" idx
    idx=$(kubectl get virtualserverroute "$VSR_NAME" -n "$NS_APP" \
          -o jsonpath="{.spec.subroutes[$ridx].policies[*].name}" | tr ' ' '\n' | grep -nxF "$name" | cut -d: -f1)
    [ -n "$idx" ] && echo "$((idx - 1))"
}

remove_gateway_auth() {
    AUTH_ROUTE_IDX0=$(route_index0 "$PATIENT_ROUTE_PATH")
    if [ -z "$AUTH_ROUTE_IDX0" ]; then
        echo "[-] Route $PATIENT_ROUTE_PATH not found in the VirtualServerRoute $NS_APP/$VSR_NAME." >&2
        exit 1
    fi
    AUTH_POLICY_IDX0=$(policy_index0 "$AUTH_ROUTE_IDX0" "$PATIENT_AUTH_POLICY")
    if [ -z "$AUTH_POLICY_IDX0" ]; then
        echo "[-] Policy $PATIENT_AUTH_POLICY not referenced by the route $PATIENT_ROUTE_PATH." >&2
        exit 1
    fi
    GATEWAY_AUTH_REMOVED=1
    echo "[!] Comparison measure: externalAuth Policy ($PATIENT_AUTH_POLICY) removed from the route $PATIENT_ROUTE_PATH until the end of the test."
    kubectl patch virtualserverroute "$VSR_NAME" -n "$NS_APP" --type=json \
      -p "[{\"op\":\"remove\",\"path\":\"/spec/subroutes/$AUTH_ROUTE_IDX0/policies/$AUTH_POLICY_IDX0\"}]" >/dev/null
    sleep 3  # NGINX (F5) configuration reload
}

restore_gateway_auth() {
    [ "$GATEWAY_AUTH_REMOVED" -eq 1 ] || return 0
    GATEWAY_AUTH_REMOVED=0
    kubectl patch virtualserverroute "$VSR_NAME" -n "$NS_APP" --type=json \
      -p "[{\"op\":\"add\",\"path\":\"/spec/subroutes/$AUTH_ROUTE_IDX0/policies/$AUTH_POLICY_IDX0\",\"value\":{\"name\":\"$PATIENT_AUTH_POLICY\",\"namespace\":\"$NS_DMZ\"}}]" >/dev/null 2>&1 || true
    echo "[✓] externalAuth Policy ($PATIENT_AUTH_POLICY) restored on the route $PATIENT_ROUTE_PATH."
}

relax_rate_limits() {
    ORIG_RL_RATE=$(kubectl get policies.k8s.nginx.org "$API_RL_POLICY" -n "$NS_DMZ" -o jsonpath='{.spec.rateLimit.rate}')
    ORIG_RL_BURST=$(kubectl get policies.k8s.nginx.org "$API_RL_POLICY" -n "$NS_DMZ" -o jsonpath='{.spec.rateLimit.burst}')
    ORIG_CONN=$(kubectl get policies.k8s.nginx.org "$API_CONN_POLICY" -n "$NS_DMZ" -o jsonpath='{.spec.connectionLimit.connections}')
    LIMITS_RELAXED=1
    echo "[!] Stress test exception: per-IP limits of the Policies ($API_RL_POLICY, $API_CONN_POLICY) and per-user limits on the patient service suspended until the end of the test."
    kubectl patch policies.k8s.nginx.org "$API_RL_POLICY" -n "$NS_DMZ" --type=merge \
      -p '{"spec":{"rateLimit":{"rate":"1000r/s","burst":1000}}}' >/dev/null
    kubectl patch policies.k8s.nginx.org "$API_CONN_POLICY" -n "$NS_DMZ" --type=merge \
      -p '{"spec":{"connectionLimit":{"connections":1000}}}' >/dev/null
    kubectl set env -n "$NS_APP" deployment/diabetes-patient-api USER_RATE_LIMIT_PER_MIN=0 MEAL_RATE_LIMIT_PER_MIN=0 >/dev/null
    kubectl rollout status -n "$NS_APP" deployment/diabetes-patient-api --timeout=180s >/dev/null
    sleep 3  # NGINX (F5) configuration reload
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
    echo "[✓] Rate limits restored (Policy $API_RL_POLICY rate=${ORIG_RL_RATE:-10r/s} burst=${ORIG_RL_BURST:-50}, per-user limits on the patient service)."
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
        echo "[-] Error: kubectl is required for the 'internal' target."
        exit 1
    fi
    IN_CLUSTER=1
    echo "[+] Pre-flight check through a temporary port-forward on svc/diabetes-forecasting-service (18000 -> 443 internal TLS)..."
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
        echo "[-] Error: the 'fullpath' target requires STRESS_PASSWORD (password of an active IAM user)." >&2
        exit 1
    fi
    TMP_COOKIE=$(mktemp)
    LOGIN_STATUS=$(curl -k -s -c "$TMP_COOKIE" -o /dev/null -w "%{http_code}" \
      -X POST "https://localhost/api/auth/login" \
      -H "Content-Type: application/json" \
      -d "{\"username\":\"${STRESS_USER}\",\"password\":\"${STRESS_PASSWORD}\"}")
    if [ "$LOGIN_STATUS" != "200" ]; then
        rm -f "$TMP_COOKIE"
        echo "[-] Fullpath login failed for '${STRESS_USER}' (HTTP ${LOGIN_STATUS}). Check that the password does not need to be changed." >&2
        exit 1
    fi
    COOKIE_NAME="${COOKIE_NAME:-__Host-scc_session}"
    COOKIE_VAL=$(awk -v cname="$COOKIE_NAME" '$6 == cname {print $7}' "$TMP_COOKIE")
    rm -f "$TMP_COOKIE"
    if [ -z "$COOKIE_VAL" ]; then
        echo "[-] Cookie ${COOKIE_NAME} not received from the login." >&2
        exit 1
    fi
    # 0 g meals, like the SLA monitor: the path is the same (gateway, patient service,
    # forecast, meal and audit write), but the meals do not add up. With a single
    # account, thousands of 45 g meals in a few seconds would exceed the model's carbohydrate
    # range and would be rejected (422 CARB_LOAD_OUT_OF_RANGE).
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
echo " STARTING THE SLA CERTIFICATION STRESS TEST WITH WRK"
echo " Target: $WRK_URL (mode=${1:-internal})"
echo " Load: $THREADS threads, $CONNECTIONS connections, duration $DURATION"
echo " Objective: >= 83.33 RPS (5000 req/min), Latency <= 1.0s, Errors <= 0.50%"
echo "=========================================================="

if [ -n "$PREFLIGHT_URL" ]; then
    echo "[+] Pre-flight check on $PREFLIGHT_URL..."
    PREFLIGHT_STATUS=$(curl $CURL_ARGS -X POST "$PREFLIGHT_URL" \
      -H "Content-Type: application/json" \
      -d '{"patient_id":"PREFLIGHT","glucose_history":[4.2,4.0,3.8,3.6,3.5,3.7,3.9,4.3,5.0,5.5,6.1,6.7,7.3],"exogenous_inputs":[3.6,0.0,3.8,0.0,3.9,0.0,4.1,0.0,4.2,0.0,4.3,0.0,4.5,0.0]}' || echo "000")

    if [ -n "$PF_PID" ]; then
        kill "$PF_PID" >/dev/null 2>&1 || true
        PF_PID=""
    fi

    if [ "$PREFLIGHT_STATUS" = "308" ] || [ "$PREFLIGHT_STATUS" = "404" ]; then
        echo "[-] PRE-FLIGHT ERROR (HTTP $PREFLIGHT_STATUS): /predict is not exposed on the Ingress."
        echo "    Use the internal target: ./scripts/run_stress_test.sh internal 30s 4 100"
        exit 1
    elif [ "$PREFLIGHT_STATUS" != "200" ]; then
        echo "[-] PRE-FLIGHT ERROR: /predict answered HTTP $PREFLIGHT_STATUS (expected 200 OK)."
        echo "    Make sure the KinD cluster and the ML pods are running (make deploy)."
        exit 1
    fi
    echo "[✓] Pre-flight completed successfully (HTTP 200 OK)."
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
    echo "Rate limit: TEMPORARY EXCEPTION active (Policy $API_RL_POLICY at 1000r/s instead of ${ORIG_RL_RATE}, connection limit at 1000, per-user limits on the patient service disabled); restored at the end of the test."
  else
    echo "Rate limit: real limits active."
  fi
  if [ "$TARGET_HOST" = "fullpath" ]; then
    if [ "$GATEWAY_AUTH_REMOVED" -eq 1 ]; then
      echo "IAM check at the gateway (externalAuth): SUSPENDED for the comparison measure."
    else
      echo "IAM check at the gateway (externalAuth): active, no cache (Gate 1b exception)."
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
    # Pod compliant with the restricted level of the app zone (non-root user, no privileges) and
    # with explicit resources: the namespace defaults would be too low for wrk.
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
echo "[✓] Raw wrk output saved in $REPORT_FILE"

echo ""
echo "=========================================================="
echo " SERVICE LEVEL AGREEMENT (SLA) VALIDATION REPORT"
echo "=========================================================="

RPS=$(grep "Requests/sec:" "$TMP_OUTPUT" | awk '{print $2}' | head -n 1 || true)
if [ -z "$RPS" ]; then RPS="0.0"; fi

# Anchored at the start of the line so "68.99%" (+/- Stdev) is not mistaken for "99%".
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

# Socket errors (connect, read, write, wrk's 2 s timeout): requests without a
# valid response, which count as errors. Timed-out requests are not among the
# completed ones, so they are also added to the total.
read -r SOCK_CONNECT SOCK_READ SOCK_WRITE SOCK_TIMEOUT < <(
    grep "Socket errors:" "$TMP_OUTPUT" | sed -E 's/.*connect ([0-9]+), read ([0-9]+), write ([0-9]+), timeout ([0-9]+).*/\1 \2 \3 \4/' || true) || true
SOCK_CONNECT=${SOCK_CONNECT:-0}; SOCK_READ=${SOCK_READ:-0}; SOCK_WRITE=${SOCK_WRITE:-0}; SOCK_TIMEOUT=${SOCK_TIMEOUT:-0}
ERRORS=$((NON_2XX + SOCK_CONNECT + SOCK_READ + SOCK_WRITE + SOCK_TIMEOUT))
TOTAL_REQ=$((TOTAL_REQ + SOCK_CONNECT + SOCK_TIMEOUT))
ERROR_PERCENT=$(awk -v err="$ERRORS" -v tot="$TOTAL_REQ" 'BEGIN { printf "%.2f", (err/tot)*100 }')
rm -f "$TMP_OUTPUT"

SLA_PASSED=1

echo -n " 1. Throughput:       $RPS RPS (Objective: >= 83.33 RPS) ... "
if awk -v rps="$RPS" 'BEGIN { exit !(rps >= 83.33) }'; then
    echo "[PASS]"
else
    echo "[FAIL]"
    SLA_PASSED=0
fi

echo -n " 2. p99 latency:      $P99_MS ms (Objective: <= 1000.0 ms) ... "
if awk -v lat="$P99_MS" 'BEGIN { exit !(lat <= 1000.0) }'; then
    echo "[PASS]"
else
    echo "[FAIL]"
    SLA_PASSED=0
fi

echo -n " 3. Error rate:       $ERROR_PERCENT % (Objective: <= 0.50 %) ... "
if awk -v err="$ERROR_PERCENT" 'BEGIN { exit !(err <= 0.50) }'; then
    echo "[PASS]"
else
    echo "[FAIL]"
    SLA_PASSED=0
fi

echo "=========================================================="
if [ "$SLA_PASSED" -eq 1 ]; then
    echo "[✓] OUTCOME: All SLA requirements are FULLY MET!"
    exit 0
else
    echo "[X] OUTCOME: At least one SLA requirement was violated."
    exit 1
fi
