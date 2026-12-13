# F5 NGINX Ingress Controller 5.8.1-alpine (OSS)

## Sostituzione del controller community

Il controller community `kubernetes/ingress-nginx` v1.15.1 (29C/107H, progetto archiviato)
è stato sostituito con **F5 NGINX Ingress Controller** (`nginx/nginx-ingress`) **5.8.1-alpine** (OSS, 0C/3H).

## File vendorizzati

* **Manifest renderizzato:** `nginx-ingress-f5-v5.8.1.yaml`
* **Checksum SHA-256:** `nginx-ingress-f5-v5.8.1.yaml.sha256`
  (`sha256sum -c k8s/vendor/nginx-ingress-f5-v5.8.1.yaml.sha256`)
* **Origine:** `helm template nginx/nginx-ingress --version 2.9.1 -f kind-values.yaml --namespace nginx-ingress`
  (chart Helm ufficiale F5, renderizzato offline e vendorizzato; nessun download a runtime)
* **Immagine:** `nginx/nginx-ingress@sha256:2eaf40bb187507ba7f0d0fcde48dcc2e51da8707e90432fa2d556ba86aec7982`
  (tag `5.8.1-alpine`, base Alpine 3.24, digest pinnato)

## Contenuto del manifest

* **4 CRD:** VirtualServer, VirtualServerRoute, Policy (usate dal progetto) e TransportServer
  (non usata, ma il controller la osserva sempre: senza, il pod non diventa mai pronto;
  presa da `config/crd/bases` del tag v5.8.1)
* **2 ConfigMap:** `nginx-ingress` (config globale: `server-tokens: "false"`) e `nginx-ingress-leader-election`
* **1 Deployment:** `nginx-ingress-controller` con `hostPort` 80/443 (non `hostNetwork`: col traffico
  in uscita dall'IP del nodo le NetworkPolicy non riconoscerebbero il controller), `nodeSelector: ingress-ready: "true"`,
  arg `-enable-snippets=false`, `seccompProfile: RuntimeDefault`, `runAsUser: 101`
* **1 IngressClass:** `nginx` con `controller: nginx.org/ingress-controller` (non predefinita)
* **RBAC:** ServiceAccount, Role, RoleBinding, ClusterRole, ClusterRoleBinding
* **Namespace:** `nginx-ingress`, aggiunto a mano dopo il render: `helm template` non lo emette
* **Strategia:** `Recreate`; con `hostPort` su un solo nodo un `RollingUpdate` resta bloccato
  perché il pod nuovo non trova libere le porte 80/443
* **Telemetria:** `-enable-telemetry-reporting=false`; il default del chart invia dati a F5
  (`oss.edge.df.f5.com`)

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

# Altri manifest di terze parti

Anche questi manifest sono salvati nel repository e verificati con il checksum a ogni deploy,
invece di essere scaricati da Internet:

| File | Origine | Modifiche locali |
|---|---|---|
| `metrics-server-v0.7.2.yaml` | `components.yaml` della release v0.7.2 di kubernetes-sigs/metrics-server | `--kubelet-insecure-tls` (kubelet di KinD con certificati autofirmati); immagine pinnata per digest |
| `cnpg-1.30.2.yaml` | `releases/cnpg-1.30.2.yaml` del branch release-1.30 di cloudnative-pg | immagine dell'operatore pinnata per digest (anche in `OPERATOR_IMAGE_NAME`); `imagePullPolicy: IfNotPresent` |

Verifica: `sha256sum -c k8s/vendor/*.sha256`
