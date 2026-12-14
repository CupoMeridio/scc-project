#!/usr/bin/env bash
# FILE: scripts/create_cluster.sh
# RUOLO: crea il cluster KinD (1 nodo di controllo + 2 worker) con i Secret cifrati in etcd e
#        l'audit log dell'API server. La chiave di cifratura viene generata alla prima
#        creazione in ~/.config/scc-cluster/control-plane (fuori dal repository, permessi 600)
#        e riusata per i cluster successivi; la policy dell'audit log viene dal repository.
#        Usato da `make cluster-up` e da scripts/deploy_k8s.sh.

set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-scc-cluster}"
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CP_DIR="${SCC_CONTROL_PLANE_DIR:-${HOME}/.config/scc-cluster/control-plane}"
cd "$PROJECT_ROOT"

mkdir -p "$CP_DIR"
chmod 700 "$CP_DIR"
ENC_FILE="${CP_DIR}/encryption-config.yaml"
if [ ! -f "$ENC_FILE" ]; then
  # secretbox (XSalsa20-Poly1305): il provider locale consigliato da Kubernetes. Il provider
  # identity resta per ultimo solo per leggere eventuali Secret scritti prima della cifratura.
  umask 077
  cat > "$ENC_FILE" <<CONF
apiVersion: apiserver.config.k8s.io/v1
kind: EncryptionConfiguration
resources:
  - resources:
      - secrets
    providers:
      - secretbox:
          keys:
            - name: key1
              secret: $(openssl rand -base64 32)
      - identity: {}
CONF
  echo "[+] Chiave di cifratura dei Secret generata in ${ENC_FILE}."
fi
chmod 600 "$ENC_FILE"
install -m 600 k8s/control-plane/audit-policy.yaml "${CP_DIR}/audit-policy.yaml"

KIND_CONFIG=$(mktemp)
trap 'rm -f "$KIND_CONFIG"' EXIT
sed "s|__SCC_CONTROL_PLANE_DIR__|${CP_DIR}|" k8s/kind-config.yaml > "$KIND_CONFIG"
kind create cluster --name "$CLUSTER_NAME" --config "$KIND_CONFIG"
