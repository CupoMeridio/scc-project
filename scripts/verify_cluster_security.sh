#!/usr/bin/env bash
# FILE: scripts/verify_cluster_security.sh
# PURPOSE: assertive check of the cluster security:
#   1. Secrets encrypted in etcd: every Secret has the secretbox provider prefix in etcd
#      (only the prefix is compared, no value is printed).
#   2. API server audit log: a read of a Secret appears in the log (user, verb,
#      object), without content.
#   3. Pod Security restricted on every project namespace: a privileged pod is rejected.
#   4. No project pod mounts the service account token (declared exception: the
#      PostgreSQL instances, to which the CloudNativePG operator gives a token limited to their cluster).
#   5. Resource quota in every project namespace.
# Exits with code 1 if a check fails. Report in evidence/audit_reports/cluster_security_<date>.txt.

set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-scc-cluster}"
CONTROL_NODE="${CLUSTER_NAME}-control-plane"
PROJECT_NAMESPACES="dmz identity app data training monitoring"
REPORT_DIR="evidence/audit_reports"
REPORT="${REPORT_DIR}/cluster_security_$(date -u +%Y%m%d-%H%M%S).txt"
FAILED=0
mkdir -p "$REPORT_DIR"
: > "$REPORT"
say() { printf '%s\n' "$*" | tee -a "$REPORT"; }
ok() { say "    [OK] $*"; }
fail() { say "    [FAIL] $*"; FAILED=1; }

say "=== Cluster security check | $(date -u +%Y-%m-%dT%H:%M:%SZ) | ${CLUSTER_NAME} ==="

say ""
say "[+] 1. Secrets encrypted in etcd (secretbox provider)"
ETCD_POD="etcd-${CONTROL_NODE}"
etcdctl() {
  kubectl exec -n kube-system "$ETCD_POD" -- etcdctl --endpoints=https://127.0.0.1:2379 \
    --cacert=/etc/kubernetes/pki/etcd/ca.crt --cert=/etc/kubernetes/pki/etcd/server.crt \
    --key=/etc/kubernetes/pki/etcd/server.key "$@"
}
total=0; plain=0
for ns in $PROJECT_NAMESPACES; do
  for key in $(etcdctl get --prefix "/registry/secrets/${ns}/" --keys-only | grep -v '^$'); do
    total=$((total + 1))
    # head stops reading after the prefix: with process substitution the SIGPIPE of etcdctl
    # does not fail the check under pipefail.
    prefix=$(head -c 26 < <(etcdctl get "$key" --print-value-only) | tr -d '\0')
    if [ "$prefix" != "k8s:enc:secretbox:v1:key1:" ]; then
      plain=$((plain + 1))
      say "      not encrypted: ${key}"
    fi
  done
done
if [ "$total" -gt 0 ] && [ "$plain" -eq 0 ]; then
  ok "${total} Secrets in the project namespaces, all encrypted (k8s:enc:secretbox:v1:key1)."
else
  fail "Unencrypted Secrets: ${plain} of ${total}."
fi
CONFIG_IN_ETCD=$(etcdctl get --prefix /registry --keys-only | grep -c "encryption" || true)
say "    etcd keys containing 'encryption': ${CONFIG_IN_ETCD} (the key is in a file on the node, not in etcd)"

say ""
say "[+] 2. API server audit log"
# The Metadata level does not write the request content: the change is recognised by verb,
# resource and object, counting the entries before and after.
count_ns_patches() {
  docker exec "$CONTROL_NODE" sh -c "grep '\"resource\":\"namespaces\"' /var/log/kubernetes/audit/audit.log | grep '\"name\":\"monitoring\"' | grep -c '\"verb\":\"patch\"'" || true
}
PATCHES_BEFORE=$(count_ns_patches)
kubectl get secret pg-role-iam -n data -o name >/dev/null
kubectl annotate namespace monitoring "scc.audit/check=$(date -u +%s)" --overwrite >/dev/null
sleep 3
ENTRY=$(docker exec "$CONTROL_NODE" sh -c "grep '\"resource\":\"secrets\"' /var/log/kubernetes/audit/audit.log | grep '\"name\":\"pg-role-iam\"' | grep '\"verb\":\"get\"' | tail -n 1" || true)
if [ -n "$ENTRY" ]; then
  python3 -c 'import json,sys; e=json.loads(sys.argv[1]); o=e["objectRef"]; print("    read recorded: user=%s verb=%s %s/%s/%s level=%s" % (e["user"]["username"], e["verb"], o.get("namespace"), o["resource"], o["name"], e["level"])); assert "requestObject" not in e and "responseObject" not in e' "$ENTRY" | tee -a "$REPORT"
  ok "the read of the Secret data/pg-role-iam is in the log, without content (Metadata level)."
else
  fail "no Secret read entry in the log."
fi
if [ "$(count_ns_patches)" -gt "$PATCHES_BEFORE" ]; then
  ok "the change of the monitoring namespace is in the log (patch verb, without content)."
else
  fail "namespace change not recorded."
fi
kubectl annotate namespace monitoring scc.audit/check- >/dev/null

say ""
say "[+] 3. Pod Security restricted"
for ns in $PROJECT_NAMESPACES; do
  level=$(kubectl get namespace "$ns" -o jsonpath='{.metadata.labels.pod-security\.kubernetes\.io/enforce}')
  out=$(kubectl run psa-check -n "$ns" --image=busybox:1.36 --restart=Never --dry-run=server \
    --overrides='{"spec":{"containers":[{"name":"psa-check","image":"busybox:1.36","securityContext":{"privileged":true}}]}}' 2>&1 || true)
  if [ "$level" = "restricted" ] && printf '%s' "$out" | grep -q "violates PodSecurity"; then
    ok "${ns}: enforce=restricted, privileged pod rejected."
  else
    fail "${ns}: enforce=${level:-missing}, outcome: ${out%%$'\n'*}"
  fi
done

say ""
say "[+] 4. Service account token not mounted"
for ns in $PROJECT_NAMESPACES; do
  mounted=$(kubectl get pods -n "$ns" -o json | python3 -c '
import json, sys
for p in json.load(sys.stdin)["items"]:
    labels = p["metadata"].get("labels", {})
    if "cnpg.io/cluster" in labels:
        continue
    vols = [v["name"] for v in p["spec"].get("volumes", []) if v["name"].startswith("kube-api-access")]
    if vols or p["spec"].get("automountServiceAccountToken") is not False:
        print(p["metadata"]["name"])
')
  if [ -z "$mounted" ]; then
    ok "${ns}: no project pod with the token mounted."
  else
    fail "${ns}: token mounted in: $(echo $mounted)"
  fi
done
PG_TOKEN_PODS=$(kubectl get pods -n data -l cnpg.io/cluster=diabetes-pg -o name | wc -l)
say "    declared exception: ${PG_TOKEN_PODS} PostgreSQL instances (token given by the CloudNativePG operator)."

say ""
say "[+] 5. Resource quotas"
for ns in $PROJECT_NAMESPACES; do
  if kubectl get resourcequota zone-quota -n "$ns" >/dev/null 2>&1; then
    used=$(kubectl get resourcequota zone-quota -n "$ns" -o jsonpath='{.status.used.limits\.cpu}/{.status.hard.limits\.cpu} cpu, {.status.used.limits\.memory}/{.status.hard.limits\.memory}, pod {.status.used.pods}/{.status.hard.pods}')
    ok "${ns}: zone-quota (${used})."
  else
    fail "${ns}: quota missing."
  fi
done

say ""
if [ "$FAILED" -eq 0 ]; then
  say "[✓] Cluster security verified. Report: ${REPORT}"
  exit 0
fi
say "[-] Check FAILED. Report: ${REPORT}"
exit 1
