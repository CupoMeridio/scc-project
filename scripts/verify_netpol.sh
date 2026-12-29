#!/usr/bin/env bash
# FILE: scripts/verify_netpol.sh
# PURPOSE: ASSERTIVE check of the NetworkPolicy enforcement across all zones (one per namespace).
#   Each probe runs in the namespace of the zone it represents, with the service label, and
#   reaches the other zones through <service>.<namespace>.svc.
#   1. Unauthorised pod (no label, app zone): blocked towards Redis, PG, ML, ModelRepo, IAM.
#   1b. Pod with the patient service label but in the dmz zone: the label alone opens no flow.
#   2. Patient service (`app=diabetes-patient-api`): reaches PG/ML/identity store, blocked from IAM/ModelRepo/queue.
#      Doctor service (`app=diabetes-doctor-api`): reaches IAM/PG/identity store, blocked from ML/ModelRepo/queue.
#   3. Application Manager pod (`app=diabetes-manager-api`): reaches PG/ML/identity store, blocked from IAM/ModelRepo/queue.
#   4. Training Zone pod (`app=diabetes-model-trainer`): reaches PG/ModelRepo, blocked from Redis/IAM/ML.
#      Ingestion endpoint (dmz) and SLA monitor (monitoring): only their own flows.
#   5. Gateway F5 NGINX Ingress (namespace nginx-ingress, label app.kubernetes.io/name=nginx-ingress):
#      reaches frontend/IAM/patient/doctor/Manager/Ingest, blocked towards internal Ingest/Redis/PG.
#   - Detects and checks the hard-coded IPs for kube-apiserver + kind subnet.
#   - hostNetwork NOTE: the F5 controller runs with hostNetwork:true (needed in KinD for the
#     port mapping), so the L3/L4 enforcement on its real traffic may be exempted by the CNI.
#     The test with a labelled pod checks the CORRECTNESS of the egress rule; the end-to-end
#     reachability of the real gateway is covered by `make test-endpoint`.
# Exits with code 1 if any assert fails. Output in evidence/audit_reports/netpol_<date>.txt.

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

say "=== Per-zone NetworkPolicy enforcement check | $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="

say ""
say "[+] kind version:"
say_cmd "$(kind version 2>&1 || echo 'kind not found in the PATH')"
say ""
say "[+] Pods in kube-system (CNI identification):"
say_cmd "$(kubectl get pods -n kube-system -o wide 2>&1 || echo 'kubectl not available')"
say ""
say "[+] Detected CNI:"
say_cmd "$(kubectl get pods -n kube-system --no-headers 2>/dev/null | grep -iE 'calico|cilium|kindnet|flannel|weave' || echo 'CNI not identified')"

say ""
say "[+] Step 0b: checking the hard-coded IPs in k8s/networkpolicy.yaml..."
APISERVER_IP="$(kubectl get svc kubernetes -n default -o jsonpath='{.spec.clusterIP}' 2>/dev/null || true)"
DOCKER_SUBNET="$(docker network inspect kind --format '{{range .IPAM.Config}}{{.Subnet}}{{"\n"}}{{end}}' 2>/dev/null | grep -E '^[0-9]+\.' | head -n 1 || true)"
say "    kube-apiserver ClusterIP detected: ${APISERVER_IP:-<not detected>}"
say "    kind docker network detected (IPv4): ${DOCKER_SUBNET:-<not detected>}"

POLICY_FILE="k8s/networkpolicy.yaml"
if [ -n "$APISERVER_IP" ]; then
  if grep -q "${APISERVER_IP}/32" "$POLICY_FILE"; then
    say "    [OK] ${APISERVER_IP}/32 present in ${POLICY_FILE}."
  else
    say "    [FAIL] ${APISERVER_IP}/32 NOT present in ${POLICY_FILE}."
    FAILED=1
  fi
fi
if [ -n "$DOCKER_SUBNET" ]; then
  if grep -q "${DOCKER_SUBNET}" "$POLICY_FILE"; then
    say "    [OK] ${DOCKER_SUBNET} present in ${POLICY_FILE}."
  else
    say "    [FAIL] ${DOCKER_SUBNET} NOT present in ${POLICY_FILE}."
    FAILED=1
  fi
fi

# The probes run in the zone namespaces (Pod Security restricted): non-root user, no
# privileges, no token. The container must have the pod's name: kubectl run merges the
# overrides by name (--override-type=strategic): with the default JSON merge the container
# list would be replaced and the probe command would be lost.
probe_overrides() {
  printf '{"spec":{"automountServiceAccountToken":false,"securityContext":{"runAsNonRoot":true,"runAsUser":65534,"seccompProfile":{"type":"RuntimeDefault"}},"containers":[{"name":"%s","image":"busybox:1.36","securityContext":{"allowPrivilegeEscalation":false,"readOnlyRootFilesystem":true,"capabilities":{"drop":["ALL"]}}}]}}' "$1"
}

# Service names qualified with the zone namespace.
IAM="diabetes-iam-service.identity.svc:443"
ID_STORE="redis-identity.identity.svc:6379"
QUEUE="redis-queue.app.svc:6379"
ML="diabetes-forecasting-service.app.svc:443"
PG="diabetes-pg-rw.data.svc:5432"
REPO="diabetes-model-repo.data.svc:443"
GATEWAY="nginx-ingress-controller.nginx-ingress.svc:443"

pod_ip() { kubectl get pod -n "$1" -l "$2" -o jsonpath='{.items[0].status.podIP}' 2>/dev/null || true; }

# Step 1: pod without labels -> direct traffic towards pod IPs blocked
say ""
say "[+] Step 1: UNAUTHORISED pod (no label, app zone) - all direct connections must FAIL..."
REDIS_POD_IP="$(pod_ip identity app=diabetes-redis-identity)"
QUEUE_POD_IP="$(pod_ip app app=diabetes-redis-queue)"
PG_POD_IP="$(pod_ip data cnpg.io/cluster=diabetes-pg)"
ML_POD_IP="$(pod_ip app app=diabetes-forecasting-api)"
REPO_POD_IP="$(pod_ip data app=diabetes-model-repo)"
IAM_POD_IP="$(pod_ip identity app=diabetes-iam-api)"
if [ -z "$REDIS_POD_IP" ] || [ -z "$QUEUE_POD_IP" ] || [ -z "$PG_POD_IP" ] || [ -z "$ML_POD_IP" ] || [ -z "$REPO_POD_IP" ] || [ -z "$IAM_POD_IP" ]; then
  say "    [FAIL] Cannot detect the target pod IPs."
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
  say "    [OK] all 6 direct connections blocked by the CNI."
else
  say "    [FAIL] expected 'reachable=0 blocked=6', found: ${UNAUTH_SUMMARY:-no summary}"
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
    say "    [FAIL] ${probe_ns}/${label_selector}: expected '${expected_summary}', found '${summary:-none}'"
    FAILED=1
  fi
}

# Step 1b: the patient service label in another zone (dmz) opens no flow: the
# policies always state namespace + label.
run_zone_probe "np-test-spoof" "app=diabetes-patient-api" \
  "" \
  "$ML $PG $ID_STORE" \
  "ZONE SUMMARY allow_ok=0 allow_fail=0 deny_ok=3 deny_fail=0" dmz

# Step 2: patient service -> PG/ML/identity store; blocked from the IAM (it does not register patients),
# ModelRepo e coda.
run_zone_probe "np-test-patient" "app=diabetes-patient-api" \
  "$PG $ML $ID_STORE" \
  "$IAM $REPO $QUEUE" \
  "ZONE SUMMARY allow_ok=3 allow_fail=0 deny_ok=3 deny_fail=0" app

# Step 2b: doctor service -> IAM (provisioning)/PG/identity store; blocked from the prediction
# service (it produces no forecasts), from ModelRepo and from the queue.
run_zone_probe "np-test-doctor" "app=diabetes-doctor-api" \
  "$IAM $PG $ID_STORE" \
  "$ML $REPO $QUEUE" \
  "ZONE SUMMARY allow_ok=3 allow_fail=0 deny_ok=3 deny_fail=0" app

# Step 3: Manager API -> reaches PG/ML/identity store; BLOCKED from IAM, ModelRepo and queue (V1)
run_zone_probe "np-test-manager" "app=diabetes-manager-api" \
  "$PG $ML $ID_STORE" \
  "$IAM $REPO $QUEUE" \
  "ZONE SUMMARY allow_ok=3 allow_fail=0 deny_ok=3 deny_fail=0" app

# Step 4: Training Zone -> reaches PG/ModelRepo, blocked from Redis/IAM/ML
run_zone_probe "np-test-trainer" "app=diabetes-model-trainer" \
  "$PG $REPO" \
  "$ID_STORE $QUEUE $IAM $ML" \
  "ZONE SUMMARY allow_ok=2 allow_fail=0 deny_ok=4 deny_fail=0" training

# Step 4b: ingestion endpoint (DMZ) -> only the queue: it checks the device token with the IAM
# public key and reaches neither PostgreSQL nor the identity store, the IAM or the prediction service.
run_zone_probe "np-test-ingest" "app=diabetes-ingest-api" \
  "$QUEUE" \
  "$PG $ID_STORE $IAM $ML" \
  "ZONE SUMMARY allow_ok=1 allow_fail=0 deny_ok=4 deny_fail=0" dmz

# Step 4c: SLA monitor (monitoring) -> gateway, PG (measures), ModelRepo (reports); no
# direct access to the services.
run_zone_probe "np-test-sla" "app=diabetes-sla-monitor" \
  "$GATEWAY $PG $REPO" \
  "$IAM $ID_STORE $ML" \
  "ZONE SUMMARY allow_ok=3 allow_fail=0 deny_ok=3 deny_fail=0" monitoring

# Step 5: F5 NGINX Ingress gateway (controller namespace + label) -> reaches the exposed
# services, including the device ingestion endpoint, not Redis and PostgreSQL.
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
  say "    [SKIP] nginx-ingress namespace missing: F5 controller not installed."
fi

say ""
if [ "$FAILED" -eq 0 ]; then
  say "[✓] Per-zone NetworkPolicies enforced correctly."
  say "[✓] Report saved in ${REPORT}."
  exit 0
fi
say "[-] NetworkPolicy check FAILED."
say "[-] Report saved in ${REPORT}."
exit 1
