# Report di sicurezza: analisi e correzione delle vulnerabilità delle immagini

**Data:** 8 dicembre 2026
**Punti della traccia:** D) *Check the vulnerabilities using Docker Scout* ed E) *Patch the WEB APP, detaching all the vulnerabilities that it is possible to remove*
**Strumento:** Docker Scout CLI v1.28.0 su Docker Desktop (macOS, Apple Silicon)
**Report grezzi:** `docs/audit_reports/` (vedi §7)

---

## 1. Sintesi

| Immagine | Prima (C / H / M / L) | Dopo (C / H / M / L) |
|---|---|---|
| `diabetes-api` (servizio ML) | 0 / **9** / 3 / 39 | 0 / **0** / 1 / 27 |
| `diabetes-saas-api` (IAM, Clinical, Manager, Ingest, Worker, Model Repository) | 0 / **9** / 3 / 39 | 0 / **0** / 1 / 27 |
| `diabetes-trainer` (riaddestramento) | 0 / **9** / 3 / 39 | 0 / **0** / 1 / 27 |
| `diabetes-frontend` (NGINX) | **1** / **12** / 2 / 0 | 0 / **2** / 0 / 0 |

C = Critical, H = High, M = Medium, L = Low.

- Eliminate **tutte le vulnerabilità CRITICAL** e **37 HIGH su 39**.
- Le 2 HIGH residue sono nel frontend e **non hanno ancora una correzione pubblicata** nei repository ufficiali di Alpine 3.24 (§5).
- Le MEDIUM e LOW residue delle immagini Python sono marcate da Debian come *not fixed*, cioè non esiste una versione corretta da installare.

Tutti i test automatici passano dopo le modifiche: 76 passati e 2 saltati, perché richiedono PostgreSQL reale o PyTorch. Le immagini sono state verificate anche in esecuzione (§6).

---

## 2. Metodo

1. Costruzione delle 4 immagini del progetto (`make build`). Sono immagini multi-stage, con utente non-root e base fissata per digest.
2. Scansione di ogni immagine con `docker scout quickview` e `docker scout cves`, prima e dopo le correzioni. Le immagini precedenti sono state conservate con il tag `:pre-fix` per confrontarle sullo stesso database CVE.
3. Per ogni vulnerabilità sono stati individuati il **pacchetto di origine** e la sua **posizione nel filesystem** dell'immagine, ispezionando il container.
4. Per ogni correzione sono state verificate la disponibilità della versione corretta nei repository ufficiali (`apt list --upgradable`, `apk list --upgradable`) e l'assenza di regressioni (test e avvio dei container).
5. Le immagini di terze parti usate nel cluster sono state scansionate a parte (§5).

**Nota sul confronto con la scansione del 27 novembre.** Quel report (`scout_20261127-203631Z.txt`) indicava 6 HIGH per l'immagine ML. Con il database CVE aggiornato al 8 dicembre, le stesse immagini risultano avere 9 HIGH: nel frattempo sono state pubblicate 3 nuove CVE su OpenSSL. È il motivo per cui la scansione va ripetuta a ogni rilascio e non fatta una volta sola.

---

## 3. Vulnerabilità individuate e loro origine

### 3.1 Immagini Python (`diabetes-api`, `diabetes-saas-api`, `diabetes-trainer`)

Tutte e tre derivano da `python:3.14.10-slim` (Debian 13) e avevano le stesse 9 HIGH.

| Pacchetto | Versione | CVE HIGH | Origine | Versione corretta |
|---|---|---|---|---|
| msgpack | 1.1.2 | 3 | copia interna di **pip** (`pip/_vendor`) | 1.2.3 |
| urllib3 | 2.7.0 | 2, di cui una di *Improper Certificate Validation* | copia interna di **pip** | 2.8.0 |
| setuptools | 70.3.0 | 1 (*Path Traversal*, CVE-2025-47273) | copia interna di **pip** | 78.1.1 |
| openssl | 3.5.9-1~deb13u1 | 3 | sistema operativo (Debian) | 3.5.10-1~deb13u1 |

**Osservazione importante:** **nessuna** di queste vulnerabilità veniva dalle dipendenze dell'applicazione, che sono fissate con versione e hash nei file `requirements*.lock`.
- Sei venivano da `pip`, il gestore di pacchetti che l'immagine base Python lascia installato. `pip` contiene copie proprie di altre librerie (file `pip/_vendor/vendor.txt`) e Docker Scout le rileva come pacchetti a sé.
- Tre venivano da OpenSSL del sistema operativo. Debian aveva già pubblicato la correzione, ma l'immagine base `python:slim` non era ancora stata ricostruita con la versione nuova. Docker Scout segnalava le stesse 9 HIGH anche sull'immagine base più recente disponibile (`python:3.15.2-slim`), quindi aggiornare la base non sarebbe bastato.

### 3.2 Immagine frontend (`diabetes-frontend`)

Deriva da `nginxinc/nginx-unprivileged:alpine-slim` (Alpine 3.24).

| Pacchetto | Versione | CVE | Versione corretta |
|---|---|---|---|
| zlib | 1.3.2-r0 | 1 **CRITICAL** (CVE-2026-4738) + 1 HIGH | 1.4-r0 |
| openssl (libcrypto3, libssl3) | 3.5.9-r0 | 9 HIGH | 3.5.10-r0 |
| musl | 1.2.6-r2 | 1 HIGH (CVE-2026-107891) | 1.2.6-r6 |
| busybox | 1.37.0-r31 | 1 HIGH (CVE-2026-140044) | 1.38.0-r9 |

Anche qui l'origine è sempre il sistema operativo dell'immagine base. I file del frontend sono solo HTML, CSS e JavaScript statici.

---

## 4. Correzioni applicate e motivazioni

### 4.1 Rimozione di `pip` dall'immagine finale

File: `docker/Dockerfile`, `docker/Dockerfile.saas`, `docker/Dockerfile.trainer`

```dockerfile
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    rm -rf /var/lib/apt/lists/* && \
    python3 -m pip uninstall -y pip && \
    rm -rf /usr/local/lib/python3.14/ensurepip/_bundled
```

**Perché è corretto.**
- Le immagini sono *multi-stage*. Le dipendenze vengono installate con `pip` nello stadio `builder`, con `--require-hashes`, e solo il risultato viene copiato nello stadio finale.
- Nell'immagine che va in produzione `pip` non viene mai usato. È stato verificato che nessun file del codice (`app/`, `saas_app/`, `common/`, `model/`) lo invochi.
- Si rimuove anche la copia di `pip` usata da `ensurepip`, così non si può reinstallare.

**Beneficio di sicurezza oltre alle CVE.** Se un attaccante riuscisse a eseguire codice dentro un container, non avrebbe uno strumento pronto per scaricare e installare altri pacchetti. È un'applicazione del principio di **minimizzazione della superficie d'attacco**: nell'immagine finale resta solo ciò che serve per eseguire il servizio.

**Risultato:** eliminate 6 HIGH per immagine (msgpack, urllib3, setuptools).

### 4.2 Aggiornamenti di sicurezza del sistema operativo

**Immagini Python (Debian):** l'istruzione `apt-get upgrade` vista sopra installa gli aggiornamenti pubblicati da Debian 13 nel canale *stable-security*, tra cui OpenSSL 3.5.10. Poi cancella l'indice dei pacchetti (`/var/lib/apt/lists`), che non serve a runtime.

**Frontend (Alpine):** in `docker/Dockerfile.frontend`

```dockerfile
USER root
RUN apk upgrade --no-cache
USER 101:101
```

- L'immagine NGINX gira come utente non privilegiato 101.
- I privilegi di root servono **solo** per l'aggiornamento dei pacchetti, durante la build.
- Subito dopo si torna all'utente 101, quindi il container in esecuzione resta non-root (verificato: `uid=101(nginx)`).

**Compromesso con la riproducibilità.** Il progetto fissa le immagini base per *digest* (decisione D8): lo stesso digest produce sempre la stessa immagine e nessuno può sostituirla.
- L'aggiornamento dei pacchetti alla build rende l'immagine finale dipendente dal giorno in cui viene costruita.
- Si è scelto così perché **la sicurezza prevale**: le correzioni arrivano nei repository ufficiali giorni o settimane prima che le immagini base vengano ricostruite, e nel frattempo l'immagine resterebbe vulnerabile.
- Il digest della base resta fissato, quindi il punto di partenza è comunque verificabile.
- Gli aggiornamenti provengono solo dai repository ufficiali firmati di Debian e Alpine.

**Risultato:** eliminate la CRITICAL di zlib, le 9 HIGH di OpenSSL nel frontend e le 3 HIGH di OpenSSL nelle immagini Python.

---

## 5. Rischio residuo

### 5.1 Immagini del progetto

| Immagine | Pacchetto | Gravità | Motivo per cui resta |
|---|---|---|---|
| frontend | musl 1.2.6-r3 | HIGH (CVE-2026-107891) | La versione corretta (1.2.6-r6) non è ancora nei repository di Alpine 3.24. |
| frontend | busybox 1.37.0-r32 | HIGH (CVE-2026-140044) | La versione corretta (1.38.0-r9) non è ancora nei repository di Alpine 3.24. |
| Python | tar 1.35 | MEDIUM (CVE-2025-45582) | Debian: *not fixed*. |
| Python | glibc, systemd, coreutils, … | 27 LOW | Debian: *not fixed*; molte sono CVE storiche considerate non sfruttabili. |

Docker Scout non propone un'immagine base alternativa per il frontend: la base usata è già la più recente (`docker scout recommendations`: *This image version is up to date*). Prendere i pacchetti dal ramo di sviluppo di Alpine (*edge*) è stato scartato, perché introdurrebbe pacchetti non stabili in produzione.

**Misure che riducono l'impatto delle due HIGH residue** (`k8s/frontend-deployment.yaml`):
- il container gira come utente non-root (`runAsNonRoot: true`, UID 101);
- il filesystem del container è in sola lettura (`readOnlyRootFilesystem: true`);
- nessun aumento di privilegi (`allowPrivilegeEscalation: false`) e tutte le *capabilities* Linux rimosse;
- profilo `seccomp` *RuntimeDefault*, che limita le chiamate di sistema;
- nessun token di accesso a Kubernetes montato nel pod (`automountServiceAccountToken: false`);
- busybox fornisce la shell e le utility di sistema, ma il container espone solo NGINX (porta 8080) e non esegue comandi su input dell'utente;
- le NetworkPolicy limitano il traffico del frontend al solo NGINX Ingress Controller.

**Azione prevista:** ripetere `make build` e `make scan` quando Alpine pubblicherà le versioni corrette. Non servono modifiche ai Dockerfile, perché `apk upgrade` le installerà automaticamente.

### 5.2 Immagini di terze parti usate nel cluster

Queste immagini non sono costruite dal progetto: sono scaricate già pronte e fissate per digest o versione.

| Immagine | Ruolo | C / H / M / L |
|---|---|---|
| `registry.k8s.io/ingress-nginx/controller:v1.15.1` | NGINX Ingress Controller (load balancer, TLS, autenticazione) | **29** / **107** / 57 / 10 |
| `ghcr.io/cloudnative-pg/postgresql:16.4` | PostgreSQL HA gestito da CloudNativePG | **10** / **97** / 76 / 14 |
| `postgres:16-alpine` | Job di backup cifrato del database | **4** / **42** / 34 / 8 |
| `redis:7.4-alpine` | Coda, revoca sessioni, rate limit | **1** / **10** / 3 / 0 |

**Osservazioni:**
- **NGINX Ingress Controller.** Le CRITICAL sono nei pacchetti di sistema inclusi nel controller (curl, OpenSSL, zlib, brotli, grpc) e nelle librerie Go con cui è compilato. Il progetto *ingress-nginx* di Kubernetes ha annunciato il **ritiro** a fine 2025, con supporto solo *best-effort* fino a marzo 2026, quindi non sono previste nuove versioni con le correzioni (da riverificare sul blog di Kubernetes). La traccia richiede NGINX: l'alternativa mantenuta è **NGINX Ingress Controller di F5/NGINX** (`nginx/nginx-ingress`), che però ha una sintassi di configurazione diversa.
- **PostgreSQL 16.4.** È una versione del 2024. Le versioni minori successive della serie 16 correggono gran parte di queste CVE e sono compatibili. Basta aggiornare `imageName` in `k8s/postgres-ha.yaml` e l'immagine del job di backup, poi verificare backup e ripristino.
- **Redis.** La CRITICAL è in zlib. Un digest più recente di `redis:7.4-alpine` dovrebbe includere la correzione.

Queste immagini sono comunque raggiungibili solo dall'interno del cluster, con NetworkPolicy *default-deny*, TLS interno e autenticazione. Fa eccezione il controller Ingress, che è il punto esposto all'esterno ed è quindi **la priorità più alta** tra le azioni future.

---

## 6. Verifica che l'applicazione funzioni ancora

| Verifica | Esito |
|---|---|
| Test automatici (`make test`) | 76 passati, 2 saltati (richiedono PostgreSQL reale o PyTorch), 0 falliti |
| `pip` assente nelle immagini Python | `ModuleNotFoundError: No module named 'pip'`, nessun eseguibile `pip*` |
| API ML in container (`docker run`) | `/health` → `healthy`, modello ONNX caricato |
| Immagine SaaS | import di tutti i moduli riuscito, OpenSSL 3.5.10 |
| Immagine trainer | import della pipeline di riaddestramento e di PyTorch riuscito |
| Frontend | `/healthz` e `change-password.html` rispondono 200, processo con `uid=101` |

Il deploy completo sul cluster KinD con le nuove immagini va ancora rifatto; è il passo successivo della verifica.

---

## 7. Altri problemi di sicurezza emersi nella stessa sessione

Durante il primo deploy su Docker Desktop per macOS sono emersi due problemi, corretti prima di questo lavoro, che vale la pena documentare.

**7.1 Certificati TLS interni senza Authority Key Identifier.**
- Lo script di deploy genera una CA interna e i certificati dei servizi (TLS tra Ingress, servizi, Redis e Model Repository).
- Su macOS il comando `openssl` è in realtà LibreSSL, che a differenza di OpenSSL 3 non aggiunge automaticamente le estensioni *Subject/Authority Key Identifier*.
- Python 3.14 verifica i certificati in modo rigoroso (`VERIFY_X509_STRICT`) e li rifiutava. Di conseguenza ML, Clinical, Manager e Worker **non si avviavano**.
- **Il comportamento è corretto dal punto di vista della sicurezza.** I servizi si sono rifiutati di comunicare su un canale non verificabile (*fail-closed*) invece di disattivare la verifica.
- Correzione: estensioni dichiarate esplicitamente in `scripts/deploy_k8s.sh` e `scripts/deploy_k8s.ps1`, verificata con LibreSSL e con la verifica rigorosa di Python.

**7.2 Pagina di cambio password assente nell'immagine.**
- Il cambio password obbligatorio al primo accesso è imposto dal server.
- La pagina `change-password.html` però non era copiata nell'immagine NGINX, quindi gli utenti ricevevano un errore 404 e restavano bloccati.
- Non era una falla, perché il server negava comunque l'accesso, ma rendeva inutilizzabile la funzione. Corretto in `docker/Dockerfile.frontend`.

---

## 8. Report grezzi (evidenze)

In `docs/audit_reports/`:

| File | Contenuto |
|---|---|
| `scout_prefix_20261208-180216Z.txt` | Scansione completa delle immagini **prima** delle correzioni (tag `:pre-fix`) |
| `scout_20261208-180613Z.txt` | Scansione completa delle immagini **dopo** le correzioni (`make scan`) |
| `scout_thirdparty_20261208-180216Z.txt` | Scansione delle immagini di terze parti usate nel cluster (CRITICAL e HIGH) |
| `scout_20261127-203631Z.txt` | Scansione precedente del 27 novembre, per confronto |

Per riprodurre: `make build` e poi `make scan`. Serve il login a Docker (`docker login` o Docker Desktop).
