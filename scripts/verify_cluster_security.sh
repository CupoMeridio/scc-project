#!/usr/bin/env bash
# FILE: scripts/verify_cluster_security.sh
# RUOLO: verifica assertiva della sicurezza del cluster:
#   1. Secret cifrati in etcd: ogni Secret ha in etcd il prefisso del provider secretbox
#      (si confronta solo il prefisso, nessun valore viene stampato).
#   2. Audit log dell'API server: una lettura di un Secret compare nel log (utente, verbo,
#      oggetto), senza contenuto.
#   3. Pod Security restricted su ogni namespace del progetto: un pod privilegiato è rifiutato.
#   4. Nessun pod del progetto monta il token del service account (eccezione dichiarata: le
#      istanze PostgreSQL, a cui l'operatore CloudNativePG dà un token limitato al loro cluster).
#   5. Quota di risorse in ogni namespace del progetto.
# Esce con codice 1 se un controllo fallisce. Report in evidence/audit_reports/cluster_security_<data>.txt.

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

say "=== Verifica sicurezza del cluster | $(date -u +%Y-%m-%dT%H:%M:%SZ) | ${CLUSTER_NAME} ==="

say ""
say "[+] 1. Secret cifrati in etcd (provider secretbox)"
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
    prefix=$(etcdctl get "$key" --print-value-only | head -c 26 | tr -d '\0')
    if [ "$prefix" != "k8s:enc:secretbox:v1:key1:" ]; then
      plain=$((plain + 1))
      say "      non cifrato: ${key}"
    fi
  done
done
if [ "$total" -gt 0 ] && [ "$plain" -eq 0 ]; then
  ok "${total} Secret nei namespace del progetto, tutti cifrati (k8s:enc:secretbox:v1:key1)."
else
  fail "Secret non cifrati: ${plain} su ${total}."
fi
CONFIG_IN_ETCD=$(etcdctl get --prefix /registry --keys-only | grep -c "encryption" || true)
say "    chiavi etcd che contengono 'encryption': ${CONFIG_IN_ETCD} (la chiave sta in un file del nodo, non in etcd)"

say ""
say "[+] 2. Audit log dell'API server"
# Il livello Metadata non scrive il contenuto delle richieste: la modifica si riconosce da verbo,
# risorsa e oggetto, contando le voci prima e dopo.
count_ns_patches() {
  docker exec "$CONTROL_NODE" sh -c "grep '\"resource\":\"namespaces\"' /var/log/kubernetes/audit/audit.log | grep '\"name\":\"monitoring\"' | grep -c '\"verb\":\"patch\"'" || true
}
PATCHES_BEFORE=$(count_ns_patches)
kubectl get secret pg-role-iam -n data -o name >/dev/null
kubectl annotate namespace monitoring "scc.audit/check=$(date -u +%s)" --overwrite >/dev/null
sleep 3
ENTRY=$(docker exec "$CONTROL_NODE" sh -c "grep '\"resource\":\"secrets\"' /var/log/kubernetes/audit/audit.log | grep '\"name\":\"pg-role-iam\"' | grep '\"verb\":\"get\"' | tail -n 1" || true)
if [ -n "$ENTRY" ]; then
  python3 -c 'import json,sys; e=json.loads(sys.argv[1]); o=e["objectRef"]; print("    lettura registrata: user=%s verb=%s %s/%s/%s level=%s" % (e["user"]["username"], e["verb"], o.get("namespace"), o["resource"], o["name"], e["level"])); assert "requestObject" not in e and "responseObject" not in e' "$ENTRY" | tee -a "$REPORT"
  ok "la lettura del Secret data/pg-role-iam è nel log, senza contenuto (livello Metadata)."
else
  fail "nessuna voce di lettura del Secret nel log."
fi
if [ "$(count_ns_patches)" -gt "$PATCHES_BEFORE" ]; then
  ok "la modifica del namespace monitoring è nel log (verbo patch, senza contenuto)."
else
  fail "modifica del namespace non registrata."
fi
kubectl annotate namespace monitoring scc.audit/check- >/dev/null

say ""
say "[+] 3. Pod Security restricted"
for ns in $PROJECT_NAMESPACES; do
  level=$(kubectl get namespace "$ns" -o jsonpath='{.metadata.labels.pod-security\.kubernetes\.io/enforce}')
  out=$(kubectl run psa-check -n "$ns" --image=busybox:1.36 --restart=Never --dry-run=server \
    --overrides='{"spec":{"containers":[{"name":"psa-check","image":"busybox:1.36","securityContext":{"privileged":true}}]}}' 2>&1 || true)
  if [ "$level" = "restricted" ] && printf '%s' "$out" | grep -q "violates PodSecurity"; then
    ok "${ns}: enforce=restricted, pod privilegiato rifiutato."
  else
    fail "${ns}: enforce=${level:-assente}, esito: ${out%%$'\n'*}"
  fi
done

say ""
say "[+] 4. Token del service account non montato"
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
    ok "${ns}: nessun pod del progetto con il token montato."
  else
    fail "${ns}: token montato in: $(echo $mounted)"
  fi
done
PG_TOKEN_PODS=$(kubectl get pods -n data -l cnpg.io/cluster=diabetes-pg -o name | wc -l)
say "    eccezione dichiarata: ${PG_TOKEN_PODS} istanze PostgreSQL (token dato dall'operatore CloudNativePG)."

say ""
say "[+] 5. Quote di risorse"
for ns in $PROJECT_NAMESPACES; do
  if kubectl get resourcequota zone-quota -n "$ns" >/dev/null 2>&1; then
    used=$(kubectl get resourcequota zone-quota -n "$ns" -o jsonpath='{.status.used.limits\.cpu}/{.status.hard.limits\.cpu} cpu, {.status.used.limits\.memory}/{.status.hard.limits\.memory}, pod {.status.used.pods}/{.status.hard.pods}')
    ok "${ns}: zone-quota (${used})."
  else
    fail "${ns}: quota assente."
  fi
done

say ""
if [ "$FAILED" -eq 0 ]; then
  say "[✓] Sicurezza del cluster verificata. Report: ${REPORT}"
  exit 0
fi
say "[-] Verifica FALLITA. Report: ${REPORT}"
exit 1
