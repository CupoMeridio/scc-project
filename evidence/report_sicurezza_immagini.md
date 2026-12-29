# Report di sicurezza: analisi e correzione delle vulnerabilità delle immagini

**Data:** 8 dicembre 2026
**Punti della traccia:** D) *Check the vulnerabilities using Docker Scout* ed E) *Patch the WEB APP, detaching all the vulnerabilities that it is possible to remove*
**Strumento:** Docker Scout CLI v1.28.0 su Docker Desktop (macOS, Apple Silicon)
**Report grezzi:** `evidence/audit_reports/` (vedi §8)
**Aggiornamento del 14 dicembre 2026:** eliminate anche le 2 HIGH del frontend e la HIGH e la MEDIUM rimaste nelle immagini Python; restano solo 25 LOW per immagine Python (vedi §9). I §1–§8 descrivono il lavoro dell'8 dicembre.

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

Tutti i test automatici passano dopo le modifiche: 77 passati e 1 saltato (richiede PostgreSQL reale: si esegue con `make test-pg`). Le immagini sono state verificate anche in esecuzione (§6).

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

**Compromesso con la riproducibilità.** Il progetto fissa le immagini base per *digest*: lo stesso digest produce sempre la stessa immagine e nessuno può sostituirla.
- L'aggiornamento dei pacchetti alla build rende l'immagine finale dipendente dal giorno in cui viene costruita.
- Si è scelto così perché **la sicurezza prevale**: le correzioni arrivano nei repository ufficiali giorni o settimane prima che le immagini base vengano ricostruite, e nel frattempo l'immagine resterebbe vulnerabile.
- Il digest della base resta fissato, quindi il punto di partenza è comunque verificabile.
- Gli aggiornamenti provengono solo dai repository ufficiali firmati di Debian e Alpine.

**Risultato:** eliminate la CRITICAL di zlib, le 9 HIGH di OpenSSL nel frontend e le 3 HIGH di OpenSSL nelle immagini Python.

---

## 5. Rischio residuo

### 5.1 Immagini del progetto

*Situazione all'8 dicembre; le quattro righe HIGH/MEDIUM sono state risolte il 14 dicembre (§9).*

| Immagine | Pacchetto | Gravità | Motivo per cui resta |
|---|---|---|---|
| frontend | musl 1.2.6-r3 | HIGH (CVE-2026-107891) | La versione corretta (1.2.6-r6) non è ancora nei repository di Alpine 3.24. |
| frontend | busybox 1.37.0-r32 | HIGH (CVE-2026-140044) | La versione corretta (1.38.0-r9) non è ancora nei repository di Alpine 3.24. |
| Python | tar 1.35 | MEDIUM (CVE-2025-45582) | Debian: *not fixed*. |
| Python | glibc, systemd, coreutils, … | 27 LOW | Debian: *not fixed*; molte sono CVE storiche considerate non sfruttabili. |

Docker Scout non propone un'immagine base alternativa per il frontend: la base usata è già la più recente (`docker scout recommendations`: *This image version is up to date*). Prendere i pacchetti dal ramo di sviluppo di Alpine (*edge*) è stato scartato, perché introdurrebbe pacchetti non stabili in produzione.

**Verifica dell'8 dicembre 2026 (rieseguita, non ripresa dal report precedente).** Interrogando direttamente gli indici dei pacchetti di Alpine:
- `v3.24/main`: `musl 1.2.6-r3`, `busybox 1.37.0-r32` → le versioni corrette **non esistono** in questo ramo;
- `v3.25/main`: `musl 1.2.6-r7`, `busybox 1.38.0-r9` → le correzioni sono in Alpine 3.25.

Quindi le due HIGH non sono correggibili oggi, ma sono un problema di **tempo**: quando `nginxinc/nginx-unprivileged` verrà ricostruita su Alpine 3.25 servirà aggiornare il digest pinnato (oppure eseguire `make build DOCKER_BUILD_FLAGS=--no-cache`), perché il `RUN apk upgrade` installa le correzioni solo se il layer viene effettivamente rieseguito. Il digest attuale del tag `alpine-slim` (`sha256:a8cb0f33…`) coincide ancora con quello pinnato, quindi la ricostruzione upstream non è ancora avvenuta; con la base fissata e la cache Docker attiva, un semplice `make build` non scarica patch nuove. Le due CVE riguardano `musl` e `busybox`, cioé la libreria C e le utility di sistema: il container espone solo NGINX e non esegue comandi su input dell'utente.

**Misure che riducono l'impatto delle due HIGH residue** (`k8s/frontend-deployment.yaml`):
- il container gira come utente non-root (`runAsNonRoot: true`, UID 101);
- il filesystem del container è in sola lettura (`readOnlyRootFilesystem: true`);
- nessun aumento di privilegi (`allowPrivilegeEscalation: false`) e tutte le *capabilities* Linux rimosse;
- profilo `seccomp` *RuntimeDefault*, che limita le chiamate di sistema;
- nessun token di accesso a Kubernetes montato nel pod (`automountServiceAccountToken: false`);
- busybox fornisce la shell e le utility di sistema, ma il container espone solo NGINX (porta 8080) e non esegue comandi su input dell'utente;
- le NetworkPolicy limitano il traffico del frontend al solo NGINX Ingress Controller.

**Azione prevista:** quando Alpine pubblicherà le versioni corrette, aggiornare il digest della base (o eseguire `make build DOCKER_BUILD_FLAGS=--no-cache`) e rifare `make scan`. Non servono modifiche ai Dockerfile: `apk upgrade` è già presente, ma va eseguito davvero (la cache Docker lo salterebbe).

### 5.2 Immagini di terze parti usate nel cluster

Queste immagini non sono costruite dal progetto: sono scaricate già pronte e fissate per digest o versione.

| Immagine | Ruolo | C / H / M / L |
|---|---|---|
| `nginx/nginx-ingress:5.8.1-alpine` | **F5** NGINX Ingress Controller (gateway: load balancer, TLS, rate limit, auth) — **sostituisce** il controller community archiviato | **0** / **3** / 0 / 1 |
| ~~`registry.k8s.io/ingress-nginx/controller:v1.15.1`~~ | Controller community `kubernetes/ingress-nginx` archiviato il 24 marzo 2026 — **ritirato** | ~~29 / 107 / 58 / 10~~ |
| `ghcr.io/cloudnative-pg/postgresql:18.7-minimal-trixie` | PostgreSQL HA gestito da CloudNativePG + client `pg_dump` del CronJob | **0** / **0** / 8 / 124 |
| `redis:8-alpine` | Coda, revoca sessioni, rate limit | **0** / **1** / 1 / 0 |

Misure rifatte l'8 dicembre 2026 dopo l'aggiornamento, con `docker scout quickview` e
`docker scout cves --only-severity critical,high`; output grezzo in
`evidence/audit_reports/scout_thirdparty_20261208-215026Z.txt`. Il conteggio del controller F5 è stato
riacquisito il **9 dicembre 2026** sullo stesso digest dell'immagine in uso (`sha256:2eaf40bb…`);
output grezzo in `evidence/audit_reports/scout_f5_nginx-ingress_5.8.1-alpine_20261209-000245Z.txt`.

> **Prima delle correzioni** (scansione del 27 novembre, `scout_thirdparty_20261208-180216Z.txt`):
> `postgresql:16.4` 10 C / 97 H / 76 M / 14 L e `postgres:16-alpine` 4 / 42 / 34 / 8.
> La 16.4 era una minor di maggio 2024: il problema non era la major ma i due anni e mezzo
> di patch mancanti.
>
> **Varianti scartate:** `18.4` tag semplice (include Python e Barman Cloud) 2 C / 21 H;
> `18.7-minimal-bookworm` 0 C / **54 H**; `18.7-minimal-bullseye` non esiste. La base `bullseye`
> è fuori LTS, quindi la scelta è `18.7-minimal-trixie`, l'unica variante minimal a 0 C / 0 H.
>
> **Client `pg_dump`:** le 4 CRITICAL / 30 HIGH di `postgres:18-alpine` (Go stdlib 1.24.6 in `gosu`)
> sono state rimosse dal cluster sostituendo l'initContainer del CronJob con l'immagine CNPG
> minimal (`ghcr.io/cloudnative-pg/postgresql:18.7-minimal-trixie`, 0C/0H), che contiene
> `pg_dump` 18.7. I soli punti che mantengono `postgres:18-alpine` sono locali (non nel cluster):
> `make test-pg` e `scripts/verify_backup.sh` (server PG temporaneo per il restore test).

**Osservazioni:**
- **NGINX Ingress Controller (migrato al F5 il 9 dicembre 2026).** Il controller community `kubernetes/ingress-nginx` v1.15.1 (29 C / 107 H, progetto archiviato il 24 marzo 2026) è stato sostituito con l'**F5 NGINX Ingress Controller** (`nginx/nginx-ingress`) **5.8.1-alpine**, pinnato per digest. La scansione del 9 dicembre 2026 sullo stesso digest restituisce **0 C / 3 H / 0 M / 1 L**: le tre HIGH sono `protobuf` CVE-2026-0994 (*not fixed* a monte), `musl` CVE-2026-107891 (fix in 1.2.6-r6) e `busybox` CVE-2026-140044 (fix in 1.38.0-r9). Le due correggibili dipendono da un aggiornamento della base Alpine da parte del vendor e vanno riverificate a ogni release. Routing, TLS, rate limit e autenticazione sono dichiarati con le CRD `VirtualServer`/`Policy` (nessuno snippet arbitrario; `-enable-snippets=false`).
- **PostgreSQL 16.4 → 18.7 minimal (fatto l'8 dicembre 2026).** La 16.4 era una minor di maggio 2024: il problema non era la major ma i due anni e mezzo di patch mancanti.
  - **Operatore:** CloudNativePG **1.24.2 → 1.30.2**, l'ultima release stabile (la 1.31 è in RC). La 1.24 era EOL da maggio 2025.
  - **Perché 18.7 e perché trixie:** le release note di CNPG 1.30.2 (17 novembre 2026) indicano 18.7 come immagine di default e invitano a portare i cluster esistenti per le correzioni CVE. `18.7-minimal-bullseye` non esiste e bullseye è fuori LTS; `18.7-minimal-bookworm` ha 54 HIGH, quindi la scelta è **`18.7-minimal-trixie`** (0 C / 0 H).
  - **Matrice:** l'operatore 1.30 supporta PostgreSQL **15–18** (la 14 non riceve più fix dal 12 novembre 2026) e Kubernetes 1.34–1.36.
  - **Perché minimal:** il tag semplice include Python e Barman Cloud, che il progetto non usa (i backup sono un CronJob con `pg_dump`); la variante `minimal` ha gli stessi binari PostgreSQL, `pg_basebackup`/`pg_rewind` compresi, e passa da 2 CRITICAL / 21 HIGH a **0 / 0**.
  - **Cascata gestita:** i client `pg_dump`/`pg_restore` devono essere almeno della major del server. Il CronJob di backup usa ora l'immagine CNPG minimal (`ghcr.io/cloudnative-pg/postgresql:18.7-minimal-trixie`, 0C/0H). I soli punti che mantengono `postgres:18-alpine` sono locali: `scripts/verify_backup.sh` e `make test-pg` (server PG temporaneo, non nel cluster).
  - **Verificato a runtime:** il salto di major 16 → 18 è avvenuto ricreando il cluster (deploy distruttivo): CNPG non fa upgrade di major in-place. Il passaggio 18.4 → 18.7 è invece un **rolling update** sul cluster esistente, senza migrazioni: entrambe le istanze su PostgreSQL 18.7, cluster `2/2` sano, conteggi invariati (15 utenti / 12 pazienti / 6912 letture), `make verify-db-roles`, `make verify-backup` (parità righe 100%, manomissione rifiutata), `make test-endpoint` e `make verify-netpol` (`allow_fail=0`, `deny_fail=0`) verdi.
  - **Residuo:** 8 MEDIUM / 124 LOW nella minimal, pacchetti Debian marcati *not fixed*.
- **Redis 7.4 → 8 (9 dicembre 2026).** `redis:7.4-alpine` (1C/10H: zlib CRITICAL, 9 HIGH OpenSSL, 1 HIGH busybox) sostituita con `redis:8-alpine` (0C/1H: solo busybox CVE-2026-140044, fix disponibile in 1.37.0-r31). Redis 8 mantiene compatibilità con ACL, TLS e tutti i comandi usati dal progetto (`rpush`, `lpop`, `get`, `mget`, `incr`, `incrby`, `expire`, `multi`, `exec`, `ping`).

Queste immagini sono comunque raggiungibili solo dall'interno del cluster, con NetworkPolicy *default-deny*, TLS interno e autenticazione. Il controller Ingress è il punto esposto all'esterno: dopo la migrazione al controller F5 (0 C / 3 H) le HIGH residue sono non correggibili a monte o in attesa dell'aggiornamento della base Alpine da parte del vendor.

---

## 6. Verifica che l'applicazione funzioni ancora

| Verifica | Esito |
|---|---|
| Test automatici (`make test`) | 77 passati, 1 saltato (richiede PostgreSQL reale: si esegue con `make test-pg`), 0 falliti |
| `pip` assente nelle immagini Python | `ModuleNotFoundError: No module named 'pip'`, nessun eseguibile `pip*` |
| API ML in container (`docker run`) | `/health` → `healthy`, modello ONNX caricato |
| Immagine SaaS | import di tutti i moduli riuscito, OpenSSL 3.5.10 |
| Immagine trainer | import della pipeline di riaddestramento e di PyTorch riuscito |
| Frontend | `/healthz` e `change-password.html` rispondono 200, processo con `uid=101` |

**Deploy completo (8 dicembre 2026).** Il cluster è stato ricreato da zero, verificato con le nuove versioni e poi aggiornato a PostgreSQL 18.7 con un rolling update:

| Verifica | Esito |
|---|---|
| Nodi KinD | 3/3 Ready, Kubernetes **v1.34.11** (nodo pinnato per digest) |
| Operatore CloudNativePG | **1.30.2** in esecuzione |
| Cluster PostgreSQL | `diabetes-pg` 2/2 istanze, stato sano, **PostgreSQL 18.7** (Debian trixie) |
| Rolling update 18.4 → 18.7 | stessa major: due istanze aggiornate senza perdita di dati (conteggi invariati); il salto 16 → 18 è invece avvenuto ricreando il cluster |
| `make verify-db-roles` | tutti i privilegi per colonna, viste e trigger append-only OK |
| `make verify-backup` | dump + cifrato + ripristino, parità righe 100%, manomissione rifiutata |
| `make verify-netpol` | `allow_fail=0`, `deny_fail=0` su tutte le zone |
| `make test-endpoint` | `/api/health` e `/api/ready` → 200 con `database: ok` |
| Autenticazione Ingress→IAM | 401 senza cookie, 403 paziente su `/api/doctor`, 429 oltre il limite del login |
| Test automatici (`make test`) | 77 passati, 1 saltato (richiede PostgreSQL reale: si esegue con `make test-pg`), 0 falliti |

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

In `evidence/audit_reports/` (dei controlli ripetibili resta solo l'ultima esecuzione):

| File | Contenuto |
|---|---|
| `scout_prefix_20261208-180216Z.txt` | Scansione completa delle immagini **prima** delle correzioni (tag `:pre-fix`) |
| `scout_20261208-180613Z.txt` | Scansione completa delle immagini **dopo** le correzioni (`make scan`) |
| `scout_20261208-200753Z.txt` | Scansione delle immagini del progetto dopo gli aggiornamenti (api, saas, trainer, frontend) |
| `scout_thirdparty_20261208-180216Z.txt` | Immagini di terze parti **prima** (PostgreSQL 16.4, client 16) |
| `scout_thirdparty_20261208-215026Z.txt` | Immagini di terze parti **dopo** (PostgreSQL 18.7-minimal-trixie, client 18, Redis, Ingress) |
| `db_roles_20261214-173231Z.txt` | Verifica dei ruoli DB e del trigger append-only su PostgreSQL 18.7 (ultima esecuzione) |
| `backup_restore_20261214-174045Z.txt` | Backup cifrato, ripristino e prova di manomissione su PostgreSQL 18.7 (ultima esecuzione) |
| `netpol_20261214-173528.txt` | Verifica assertiva delle NetworkPolicy per zona (ultima esecuzione) |
| `scout_20261127-203631Z.txt` | Scansione precedente del 27 novembre, per confronto |
| `scout_20261214-111324Z.txt` | Scansione del 14 dicembre **prima** delle correzioni del §9 |
| `scout_20261214-115542Z.txt` | Scansione del 14 dicembre **dopo** le correzioni del §9 |

Per riprodurre: `make build DOCKER_BUILD_FLAGS=--no-cache` (altrimenti la cache riusa il layer
`apt-get upgrade`/`apk upgrade` e le patch nuove non entrano) e poi `make scan`. Serve il login a
Docker (`docker login` o Docker Desktop).

---

## 9. Aggiornamento del 14 dicembre 2026

La scansione del 14 dicembre (`scout_20261214-111324Z.txt`) confermava la situazione del §5.1, con una HIGH nuova nelle immagini Python:

| Immagine | Pacchetto | CVE | Correzione disponibile |
|---|---|---|---|
| Python (api, saas, trainer) | perl-base 5.40.1 | HIGH CVE-2026-148636 | No: Debian *not fixed* |
| Python (api, saas, trainer) | tar 1.35 | MEDIUM CVE-2025-45582 | No: Debian *not fixed* |
| frontend | busybox 1.37.0-r32 | HIGH CVE-2026-140044 | Solo in Alpine 3.25 (1.38.0-r9) |
| frontend | musl 1.2.6-r3 | HIGH CVE-2026-107891 | Solo in Alpine 3.25 (1.2.6-r7) |

### 9.1 Immagini Python: rimozione di `perl-base`, `tar` e `apt`

Per le prime due non esiste una versione corretta da installare, ma i pacchetti **non servono all'applicazione**: restano nell'immagine solo perché Debian li marca come *Essential*. Nei tre Dockerfile Python, nello stesso `RUN` degli aggiornamenti e dopo di essi:

```dockerfile
dpkg --purge --force-remove-essential --force-depends apt perl-base tar
```

- Si toglie anche `apt`: serve solo a installare pacchetti, e senza di esso un container compromesso non può installarne.
- La rimozione avviene **dopo** `apt-get upgrade` e dopo la creazione dell'utente (`adduser` è uno script Perl), quindi la build non ne ha più bisogno.
- La base passa da `python:3.14.10-slim` a `python:3.14.11-slim` (nuovo digest in `base_images_digests.txt`).

### 9.2 Frontend: base `alpine:3.25` con NGINX di Alpine

Le correzioni di musl e busybox esistono solo in Alpine 3.25, e `nginxinc/nginx-unprivileged:alpine-slim` è ancora costruita su Alpine 3.24 (stesso digest dell'8 dicembre). Il frontend ora parte da `alpine:3.25` fissata per digest e installa il pacchetto `nginx` ufficiale di Alpine (1.30.9), con la stessa configurazione non-root dell'immagine precedente (`frontend/nginx-main.conf`):
- processo con UID/GID 101, gli stessi del Deployment (`runAsUser`/`runAsGroup`);
- file pid e temporanei in `/tmp`, log su stdout/stderr (filesystem in sola lettura);
- `server_tokens off`; la configurazione del sito (`frontend/nginx.conf`) non cambia.

È stata scartata la via di prendere i pacchetti di Alpine 3.25 dentro un'immagine 3.24, perché mescola due rami di distribuzione.

### 9.3 Risultato e verifica

| Immagine | 14 dicembre, prima (C / H / M / L) | 14 dicembre, dopo (C / H / M / L) |
|---|---|---|
| `diabetes-api` | 0 / 1 / 1 / 27 | 0 / **0** / **0** / 25 |
| `diabetes-saas-api` | 0 / 1 / 1 / 27 | 0 / **0** / **0** / 25 |
| `diabetes-trainer` | 0 / 1 / 1 / 27 | 0 / **0** / **0** / 25 |
| `diabetes-frontend` | 0 / 2 / 0 / 0 | **0 / 0 / 0 / 0** |

Le 25 LOW residue (glibc, systemd, coreutils, sqlite3, dash, openssl, shadow, pam, util-linux, diffutils, librerie di apt) sono tutte *not fixed* in Debian e restano come rischio accettato.

| Verifica | Esito |
|---|---|
| `make deploy` sul cluster esistente | completato, 19 pod Running |
| `make test-endpoint` | superato |
| `verify_netpol.sh` | `allow_fail=0`, `deny_fail=0` su tutte le zone |
| Pagine del frontend | `/`, `patient.html`, `doctor.html`, `manager.html`, `change-password.html` → 200; POST → 405; header di sicurezza presenti |
| Processo del frontend | `uid=101(web) gid=101(nginx)`, nessun avviso all'avvio |
| Immagine trainer | import di PyTorch, ONNX, ONNX Runtime e della pipeline riuscito |
| Immagini Python | `perl`, `tar`, `apt` assenti |

