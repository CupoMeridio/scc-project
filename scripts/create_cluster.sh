#!/usr/bin/env bash
# FILE: scripts/create_cluster.sh
# PURPOSE: creates the KinD cluster (1 control-plane node + 2 workers) with Secrets encrypted in etcd and
#        the API server audit log. The encryption key is generated at the first
#        creation in ~/.config/scc-cluster/control-plane (outside the repository, permissions 600)
#        and reused for later clusters; the audit log policy comes from the repository.
#        Used by `make cluster-up` and by scripts/deploy_k8s.sh.

set -euo pipefail

CLUSTER_NAME="${CLUSTER_NAME:-scc-cluster}"
PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CP_DIR="${SCC_CONTROL_PLANE_DIR:-${HOME}/.config/scc-cluster/control-plane}"
cd "$PROJECT_ROOT"

mkdir -p "$CP_DIR"
chmod 700 "$CP_DIR"
ENC_FILE="${CP_DIR}/encryption-config.yaml"
if [ ! -f "$ENC_FILE" ]; then
  # secretbox (XSalsa20-Poly1305): the local provider recommended by Kubernetes. The identity
  # provider stays last only to read any Secret written before encryption was enabled.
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
  echo "[+] Secret encryption key generated in ${ENC_FILE}."
fi
chmod 600 "$ENC_FILE"
install -m 600 k8s/control-plane/audit-policy.yaml "${CP_DIR}/audit-policy.yaml"

# Kernel inotify limits (Linux): with three nodes and dozens of pods the default of 128 instances runs
# out, and a restarted node cannot start kube-proxy ("too many open files"). Changing them needs root.
INOTIFY_INSTANCES="$(cat /proc/sys/fs/inotify/max_user_instances 2>/dev/null || echo 512)"
INOTIFY_WATCHES="$(cat /proc/sys/fs/inotify/max_user_watches 2>/dev/null || echo 524288)"
if [ "$INOTIFY_INSTANCES" -lt 512 ] || [ "$INOTIFY_WATCHES" -lt 524288 ]; then
  {
    echo "[!] Low inotify limits: instances=${INOTIFY_INSTANCES} (512 needed), watches=${INOTIFY_WATCHES} (524288 needed)."
    echo "    A restarted node may not come back. To raise them permanently:"
    echo "      printf 'fs.inotify.max_user_instances=512\\nfs.inotify.max_user_watches=524288\\n' | sudo tee /etc/sysctl.d/99-kind.conf"
    echo "      sudo sysctl --system"
  } >&2
fi

KIND_CONFIG=$(mktemp)
trap 'rm -f "$KIND_CONFIG"' EXIT
sed "s|__SCC_CONTROL_PLANE_DIR__|${CP_DIR}|" k8s/kind-config.yaml > "$KIND_CONFIG"
kind create cluster --name "$CLUSTER_NAME" --config "$KIND_CONFIG"
