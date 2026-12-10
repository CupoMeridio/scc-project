# F5 NGINX Ingress Controller 5.8.1-alpine (OSS)

## Sostituzione del controller community

Il controller community `kubernetes/ingress-nginx` v1.15.1 (29C/107H, progetto archiviato)
è stato sostituito con **F5 NGINX Ingress Controller** (`nginx/nginx-ingress`) **5.8.1-alpine** (OSS, 0C/3H).

## File vendorizzati

* **Manifest renderizzato:** `nginx-ingress-f5-v5.8.1.yaml`
* **Checksum SHA-256:** `nginx-ingress-f5.8.1.yaml.sha256`
  (`sha256sum -c k8s/vendor/nginx-ingress-f5-v5.8.1.yaml.sha256`)
* **Origine:** `helm template nginx/nginx-ingress --version 2.9.1 -f kind-values.yaml --namespace nginx-ingress`
  (chart Helm ufficiale F5, renderizzato offline e vendorizzato; nessun download a runtime)
* **Immagine:** `nginx/nginx-ingress@sha256:2eaf40bb187507ba7f0d0fcde48dcc2e51da8707e90432fa2d556ba86aec7982`
  (tag `5.8.1-alpine`, base Alpine 3.24, digest pinnato)

## Contenuto del manifest

* **3 CRD:** VirtualServer, VirtualServerRoute, Policy (le uniche necessarie al progetto)
* **2 ConfigMap:** `nginx-ingress` (config globale: `server-tokens: "false"`) e `nginx-ingress-leader-election`
* **1 Deployment:** `nginx-ingress-controller` con `hostNetwork: true`, `nodeSelector: ingress-ready: "true"`,
  arg `-enable-snippets=false`, `seccompProfile: RuntimeDefault`, `runAsUser: 101`
* **1 IngressClass:** `nginx` con `controller: nginx.org/ingress-controller` (non predefinita)
* **RBAC:** ServiceAccount, Role, RoleBinding, ClusterRole, ClusterRoleBinding

## Differenze con il community ingress-nginx

| Aspetto | Community v1.15.1 | F5 5.8.1-alpine |
|---|---|---|
| CVE | 29C / 107H | 0C / 3H (busybox fixable, musl fixable, protobuf not-fixed) |
| Paradigma | Annotation-driven (`nginx.ingress.kubernetes.io/*`) | CRD-native (VirtualServer, Policy) |
| Snippet | `allow-snippet-annotations: false` (ConfigMap patch) | `-enable-snippets=false` (arg del Deployment, preconfigurato) |
| Server tokens | `server-tokens: false` (ConfigMap patch) | `server-tokens: "false"` (ConfigMap preconfigurata) |
| Namespace | `ingress-nginx` | `nginx-ingress` |
| IngressClass | `nginx` (controller: `k8s.io/ingress-nginx`) | `nginx` (controller: `nginx.org/ingress-controller`) |
| Patch KinD | `kind-ingress-ready.patch` (nodeSelector aggiunto) | Non necessaria (nodeSelector preconfigurato nei valori Helm) |

## File legacy rimossi

I seguenti file del controller community sono stati rimossi:
* `ingress-nginx-controller-v1.15.1.yaml`
* `ingress-nginx-controller-v1.15.1.yaml.sha256`
* `kind-ingress-ready.patch`
