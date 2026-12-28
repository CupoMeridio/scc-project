# Secure Cloud Computing - ML Serving SaaS su Kubernetes

**Lingua:** [English](README.md) | **Italiano**

[![Kubernetes](https://img.shields.io/badge/Kubernetes-KinD_v0.33_·_k8s_1.34-blue.svg)](https://kubernetes.io/)
[![NGINX](https://img.shields.io/badge/Gateway-F5_NGINX_Ingress_5.8.1--alpine-green.svg)](https://docs.nginx.com/nginx-ingress-controller/)
[![Container Hardening](https://img.shields.io/badge/Security-Non--Root_UID_10001-blue.svg)](docker/Dockerfile)
[![FastAPI](https://img.shields.io/badge/Framework-FastAPI_%2B_ONNX-teal.svg)](https://fastapi.tiangolo.com/)
[![Cross-Platform](https://img.shields.io/badge/Platform-Linux_%7C_macOS_%7C_Windows-orange.svg)](README.it.md)

---

## 1. Panoramica del Progetto & Contesto Clinico

> **[Consulta la traccia ufficiale del progetto](docs/traccia.pdf)** per i requisiti accademici e i vincoli di consegna completi.

### Traccia assegnata: Opzione 1 — Diabete di Tipo 1

La traccia chiede la *previsione dell'assunzione di insulina per pazienti con diabete di Tipo 1* (previsione di serie temporali). Il progetto la realizza sul dataset reale OhioT1DM con un'interpretazione deliberata, dettata dalla sicurezza clinica:

- **Cosa prevede il modello:** la glicemia a 30 minuti, $G(t+6)$, e la sua classe di rischio clinico (7 fasce). L'insulina è un input: quella somministrata finora e quella programmata nei prossimi 30 minuti ($I(t+1..t+6)$, dal profilo insulinico del paziente).
- **Cosa non fa:** non suggerisce mai una dose di insulina. Come chiarito dal docente, il dosaggio farmacologico è responsabilità esclusiva del medico, quindi il SaaS agisce da sistema di allerta precoce per ipoglicemie e iperglicemie imminenti.
- **Cosa inserisce il paziente:** solo i carboidrati del pasto; le letture di glicemia arrivano dal sensore CGM, simulato nella demo rileggendo il dataset.

### Mappa dell'Architettura: Separazione a Zone e Minimo Privilegio (`attach/arch.pdf`)

```text
Browser / Utente (Paziente, Diabetologo, Center Manager)
        ↓ HTTPS obbligatorio (redirect 308 da HTTP)
Ingress NGINX (Gateway: TLS, Rate Limiting, Path-Based Routing)
   ├── "/"                     ──▶ Frontend (2 repliche NGINX non-root, HTML/CSS/JS + Chart.js locale)
   ├── "/api/auth/*"           ──▶ IAM Zone (`diabetes-iam-api`, 2 repliche, ruolo `saas_iam`, firma Ed25519)
   ├── "/api/patient/*"        ──▶ Servizio paziente (`diabetes-patient-api`, 2–4 repliche con HPA, ruolo `saas_patient`, senza nomi ed email)
   │                                  ├──▶ Verifica locale JWT EdDSA + identity store `redis-identity` (`revocation_ro`, TLS)
   │                                  └──▶ ML Inference (`diabetes-forecasting-service`, 3–6 repliche via HPA, HTTPS)
   ├── "/api/doctor/*"         ──▶ Servizio medico (`diabetes-doctor-api`, 2 repliche, ruolo `saas_doctor`)
   │                                  └──▶ IAM solo per la registrazione dei pazienti in due passi (nessuna rotta verso il modello)
   └── "/api/manager/*"        ──▶ Manager Zone (`diabetes-manager-api`, 2 repliche, ruolo `saas_manager` su viste SQL)

Solo Interni (NON esposti da Ingress):
   ├── CGM Ingestion (`diabetes-ingest-service`, ruolo `saas_ingest`) ──▶ Coda Redis (`redis-queue`, TLS) ──▶ Worker (`saas_worker`) ──┐
   ├── PostgreSQL HA (CNPG Primary + Standby, `verify-full` + `pg_dump` cifrato X25519/HKDF-SHA256/AES-256-GCM)              ◀┘
   └── Training Zone CronJob (`diabetes-model-trainer`, ruolo `saas_trainer` su `v_training_cgm_series`)
          └── Gate Champion/Challenger ──▶ Model Repository (`diabetes-model-repo`, PVC + SHA-256 + firma Ed25519)
                                              └──▶ Sync Fail-Closed + Rolling Restart su `diabetes-forecasting-api`
```

Il gateway **Ingress NGINX** espone verso l'esterno solo il portale statico (`/`) e le zone API separate (`/api/auth/*`, `/api/patient/*`, `/api/doctor/*`, `/api/manager/*`), forzando HTTPS, e instrada per ruolo: prima di inoltrare al servizio del paziente, del medico o del manager chiede allo IAM di verificare identità, stato dell'account e ruolo (`auth-url` → `/api/auth/verify?role=…`, cache 30 s, fail-closed), così un paziente non raggiunge mai il servizio del medico o del manager (`ssl-redirect: "true"` + `force-ssl-redirect: "true"`, `backend-protocol: HTTPS`). I servizi del paziente, del medico e del manager verificano localmente i JWT **EdDSA (Ed25519)** e controllano la revoca (`jti`/`pwdv`) su Redis ACL in sola lettura (`revocation_ro` su `rediss://`); la zona Manager non ha alcun accesso di rete né credenziali verso IAM. Ogni zona è un **namespace** Kubernetes (`dmz`, `identity`, `app`, `data`, `training`, `monitoring`) con Pod Security `restricted`, una quota di risorse, nessun token del service account montato e **NetworkPolicy `default-deny` + allowlist** che indicano namespace e label; ogni servizio usa un proprio ruolo PostgreSQL dedicato (`saas_iam`, `saas_patient`, `saas_doctor`, `saas_manager`, `saas_ingest`, `saas_worker`, `saas_trainer`, `saas_aggregator`, `saas_retention`): `saas_manager` legge solo viste aggregate materializzate (`v_manager_*`, che nascondono i gruppi con meno di 5 pazienti ed escludono gli account di test), rigenerate ogni 15 minuti dal CronJob di aggregazione, il cui ruolo `saas_aggregator` ha su di esse il solo privilegio `MAINTAIN`, e `saas_trainer` legge solo la vista pseudonimizzata (`v_training_cgm_series` con SHA-256 + salt, solo pazienti con consenso). Il medico registra il consenso del paziente alla registrazione e la sua revoca; senza consenso il worker scarta i campioni, e un CronJob di retention giornaliero (`saas_retention`, che può solo cancellare) elimina i dati oltre il periodo di conservazione (`RETENTION_DAYS`, 365), tutti i dati e l'account dei pazienti che hanno revocato il consenso e i token scaduti, registrando ogni cancellazione nell'audit log. Il **Model Repository** conserva su PVC ogni versione validata del modello (`versions/<versione>/` immutabili, puntatore atomico alla versione attiva e registro di pubblicazioni e rollback), distribuisce il Champion attivo con verifica SHA-256 + firma Ed25519, separa pubblicazione e messa in servizio: il CronJob di retraining (fine-tuning del Champion, gate su RMSE, accuratezza delle fasce e riconoscimento delle ipoglicemie) può solo pubblicare una versione firmata, con l'esito del gate nel manifest firmato; la versione resta in attesa finché un amministratore non la valuta e la mette in servizio (`make model-versions`, `make model-show`, `make model-promote`, `make model-rollback [MODEL_VERSION=x.y.z]`), e una versione che non ha superato il gate si promuove solo con `FORCE=1 REASON="..."`, che resta nel registro del repository; la zona di training non ha permessi Kubernetes né accesso al kube-apiserver con sincronizzazione **fail-closed** sulle repliche ML (3–6 pod scalati da Kubernetes `HorizontalPodAutoscaler`, distribuiti sui worker con `topologySpreadConstraints`, e un `PDB`). I backup giornalieri `pg_dump` usano cifratura asimmetrica autenticata (**X25519 + HKDF-SHA256 + AES-256-GCM**, con chiave privata custodita fuori cluster). L'API server cifra i Secret in etcd (secretbox, chiave in un file sul nodo di controllo) e scrive un audit log di chi legge un Secret, apre una shell o un port-forward in un pod o modifica un carico. Vedi [Mappa di corrispondenza architettura](evidence/mappa_architettura.md).

---

## 2. Mappatura Task della Traccia d'Esame (Tasks A – H)

La traccia ufficiale dell'esame definisce 8 compiti sequenziali. La tabella seguente illustra la corrispondenza esatta tra ciascun task accademico, il comando automatizzato e i file implementativi:

| Task Traccia | Descrizione Formale del Requisito | Comando Linux/macOS (Make) | Comando Windows (PowerShell) | File Chiave |
| :--- | :--- | :--- | :--- | :--- |
| **Task A** | Addestramento offline del modello ML | `make train` | `.\venv\Scripts\python.exe model/train_lstm.py` | [`model/train_lstm.py`](model/train_lstm.py) |
| **Task B** | Salvataggio artefatto e costruzione Web App per inferenza | `make test` | `.\venv\Scripts\pytest.exe tests/ -v` | [`app/main.py`](app/main.py), [`app/schemas.py`](app/schemas.py) |
| **Task C** | Containerizzazione multi-stage non-root con Docker Desktop | `make build` | `docker build -t diabetes-api:1.0.0 -f docker/Dockerfile .` | [`docker/Dockerfile`](docker/Dockerfile), [`docker/Dockerfile.saas`](docker/Dockerfile.saas), [`docker/Dockerfile.frontend`](docker/Dockerfile.frontend) |
| **Task D & E** | Analisi vulnerabilità CVE e patching con Docker Scout | `make scan` | `docker scout cves diabetes-api:1.0.0` (richiede `docker login`) | [`evidence/report_sicurezza_immagini.md`](evidence/report_sicurezza_immagini.md) |
| **Task F** | Creazione cluster Kubernetes (1 Control-Plane + 2 Worker) | `make cluster-up` | `.\scripts\deploy_k8s.ps1` | [`k8s/kind-config.yaml`](k8s/kind-config.yaml) |
| **Task G** | Benchmark `wrk` e validazione automatica dei vincoli SLA su Linux/macOS | `make stress-test-full` (percorso completo), `make stress-test` (solo modello), `make fault-tests` | `.\scripts\run_stress_test.ps1 -TargetHost fullpath` | [`scripts/run_fullpath_stress.py`](scripts/run_fullpath_stress.py), [`scripts/test_meals.lua`](scripts/test_meals.lua), [`scripts/run_fault_tests.py`](scripts/run_fault_tests.py) |
| **Task H** | Deployment finale della Web App sul cluster Kubernetes | `make deploy` | `.\scripts\deploy_k8s.ps1` | [`k8s/deployment.yaml`](k8s/deployment.yaml), [`k8s/ingress.yaml`](k8s/ingress.yaml) |

---

## 3. Guida Passo-Passo per Nuovi Utenti (Quickstart Guide)

### Prerequisiti Minimi di Sistema
Assicurarsi che l'ambiente host soddisfi i seguenti requisiti tecnici prima dell'avvio:
* **Strumenti:** Docker (Docker Desktop su macOS/Windows, Docker CE su Linux) con il plugin CLI **Docker Scout**, **KinD v0.33 o successivo** (richiesto: i nodi sono pinnati a Kubernetes 1.34 e kind 0.25 non lo conosce), **kubectl**, **wrk**, **jq**, `make`, `git`, `curl` e Python **3.14** con supporto `venv` (`python3.14` su Linux/macOS, `py -3.14` su Windows). Le immagini Docker includono già Python 3.14.
* **Si installano con il gestore di pacchetti del sistema**, ad esempio:
  * **macOS (Homebrew):** `brew install python@3.14 kind kubectl wrk jq` e `brew install --cask docker`.
  * **Debian/Ubuntu:** `sudo apt install python3-venv wrk jq curl`, più Docker CE dal [repository ufficiale Docker](https://docs.docker.com/engine/install/debian/), [kubectl](https://kubernetes.io/docs/tasks/tools/install-kubectl-linux/), [KinD](https://kind.sigs.k8s.io/docs/user/quick-start/#installation) e la [CLI di Docker Scout](https://github.com/docker/scout-cli). Aggiungere l'utente al gruppo `docker` (`sudo usermod -aG docker $USER`, poi `newgrp docker`).
  * **Windows (10/11):** Docker Desktop con backend WSL2, poi `winget install Kubernetes.kubectl Kubernetes.kind` in PowerShell. `wrk` viene eseguito automaticamente dentro un container Docker.
* **Limiti inotify del kernel:** con tre nodi kind e decine di pod il valore predefinito (128 istanze) si esaurisce, e un nodo riavviato non avvia kube-proxy (`too many open files`, [problema noto di kind](https://kind.sigs.k8s.io/docs/user/known-issues/#pod-errors-due-to-too-many-open-files)). Su Linux: `sudo sysctl fs.inotify.max_user_instances=512 fs.inotify.max_user_watches=524288`; su Docker Desktop: `docker run --rm --privileged alpine sysctl -w fs.inotify.max_user_instances=512 fs.inotify.max_user_watches=524288` (va ripetuto dopo ogni riavvio di Docker Desktop).

---

### Approvvigionamento del Dataset (OhioT1DM)

Il dataset clinico **non** è distribuito con questo repository e **non** è incluso in alcuna immagine container. Il repository GitHub è pubblico e OhioT1DM è rilasciato sotto un accordo d'uso che ne vieta la ridistribuzione.

* **Fonte:** il bundle ufficiale OhioT1DM `GlucoseClassification`, ottenuto sotto tale accordo (12 pazienti, 24 file CSV).
* **Dove collocarlo (in locale):** nella radice del repository, con questa struttura: `Diabetes/GlucoseClassification/<codice_paziente>/<codice_paziente>-ws-testing(t+30).csv` (e `-ws-training(t+30).csv`). Questo percorso viene letto direttamente da `make train` e `make simulate-cgm`.
* **Come raggiunge il Seed Job (nel cluster):** [`k8s/kind-config.yaml`](k8s/kind-config.yaml) dichiara `extraMounts`, che mappa la cartella locale `Diabetes/GlucoseClassification/` su `/mnt/ohiot1dm` in ogni nodo KinD. Il Job di seed demo ([`k8s/seed-demo-job.yaml`](k8s/seed-demo-job.yaml)) monta quel percorso in sola lettura e lo legge tramite la variabile d'ambiente `DATASET_DIR`. I volumi `hostPath` ignorano `fsGroup`: i file CSV devono essere leggibili da tutti (es. `chmod -R a+r Diabetes`).
* **Senza la cartella locale:** `make train` non può essere eseguito e `make seed-demo` crea comunque gli account demo ma registra un avviso e non carica alcuna serie storica CGM.
* **Cosa è simulato e come si usano gli split (nessun addestramento sul test set):**

  | Dati | Usati da | Entrano nel cluster? |
  |---|---|---|
  | CSV `*-ws-training` (primo 80% / ultimo 20%) | `make train`: training e validazione del Champion | No |
  | `*-ws-testing`, prima metà (**replay**) | Job di seed e `simulate_cgm_patient.py`: la rileggono come sensore CGM e microinfusore di ogni paziente; il CronJob di retraining la vede poi come dati nuovi dei pazienti | Sì |
  | `*-ws-testing`, seconda metà dopo 18 righe di distacco (**held-out**) | `make train`: `heldout_test_metrics`, il benchmark per il Champion e per ogni modello riaddestrato | Mai |

  La divisione è definita in un solo punto, [`common/dataset_split.py`](common/dataset_split.py). Sensore e microinfusore sono simulati; i pasti del seed sono i pasti reali del dataset e le loro previsioni vengono dal modello in esercizio.

---

### Opzione A: Workflow Completo su Debian 13

#### Passo 1: Strumenti di sistema
Installare gli strumenti elencati in *Prerequisiti Minimi di Sistema* (Docker CE, Docker Scout, KinD, kubectl, wrk, jq, python3-venv).

#### Passo 2: Ambiente virtuale Python
Crea in `.venvs/` l'ambiente CPU con PyTorch per l'addestramento offline (`make env-cpu-minimal` ne crea uno più leggero senza PyTorch, sufficiente per test e deploy):
```bash
make env-cpu-train
```

#### Passo 3: Addestramento offline del modello (Task A)
Addestramento della rete neurale ed esportazione del file `model/model.onnx` con i metadati SHA256 in `model/model_metadata.json`:
```bash
make train
```

#### Passo 4: Esecuzione dei test automatizzati (Task B)
Verifica dei contratti dell'API, della forma del payload clinico (13 campioni di glucosio e 14 variabili esogene) e del rifiuto di valori non validi o NaN/Inf:
```bash
make test
```

#### Passo 5: Compilazione immagine Docker e Scansione di Sicurezza (Task C, D, E)
Compilazione dell'immagine multi-stage con utente non-root (UID 10001) e scansione CVE con Docker Scout:
```bash
make build
make scan
```

#### Passo 6: Deployment completo (Task F + H)
Il comando compila le immagini, crea il cluster KinD a 3 nodi se non esiste, installa l'NGINX Ingress Controller e distribuisce l'applicazione. Si può rilanciare in qualsiasi momento: un cluster esistente conserva database, volumi, Secret e chiavi, e vengono aggiornati solo immagini e manifest. Segreti e chiavi sono generati solo alla prima installazione; i certificati vengono rinnovati 30 giorni prima della scadenza.
```bash
make deploy
```
Per ripartire da uno stato vergine, `make reset` chiede conferma, **elimina il cluster e tutti i suoi dati** (database, volumi, Secret, chiavi) e poi esegue `make deploy` (`make reset CONFIRM=yes` salta la conferma).

`make cluster-up` resta disponibile per dimostrare separatamente il Task F.

#### Passo 8: Verifica degli Endpoint e Portale Web HTTPS
Verifica diretta dell'isolamento Ingress, redirect HTTPS e salute SaaS da riga di comando:
```bash
make test-endpoint
```
Accesso al portale web HTTPS (con cookie HttpOnly e RBAC server-side per Paziente, Diabetologo e Center Manager):
* **Portale Web SaaS (Login & Dashboard):** [https://localhost](https://localhost)
* **Health / Readiness SaaS:** [https://localhost/api/health](https://localhost/api/health) / [https://localhost/api/ready](https://localhost/api/ready)
* **Seed Demo opzionale (Job dedicato):** `make seed-demo` — genera password demo casuali e le stampa una sola volta nel terminale. Il Job di seed le applica quando crea gli account demo (database vuoto). Nessuna credenziale demo è nel repository o viene applicata da `make deploy`.

#### Passo 8b: Simulazione Stream Sensore CGM dal Dataset Reale (OhioT1DM)
Per eseguire la simulazione in-process (senza cluster):
```bash
make simulate-cgm
```
I dispositivi inviano i campioni attraverso il gateway, come i sensori CGM reali: `https://localhost/api/cgm/ingest` con il token del dispositivo nell'header `Authorization: Bearer`. Ogni trasmissione porta le letture dell'ultima ora, così le letture perse durante un guasto vengono salvate con la successiva (il worker ignora quelle già presenti). Il token è firmato dall'IAM, indica il dispositivo e il suo paziente e vale 24 ore; il dispositivo lo rinnova su `/api/auth/device/renew` prima della scadenza. L'endpoint di ingestione controlla solo firma e scadenza e non raggiunge nessun database; il worker di ingestione salva i campioni solo se il dispositivo è ancora associato al paziente e il consenso del paziente è attivo. Il medico riceve il primo token quando registra il paziente e dalla pagina del paziente può sostituire o revocare un dispositivo perso.
```bash
make device-token PATIENT=591          # token emesso dall'IAM nel suo pod
make simulate-cgm-ingest PATIENT=591   # ottiene un token e invia i campioni
```
Su Windows, `scripts/simulate_cgm_ingest.ps1` esegue lo stesso flusso (ottiene il token dall'IAM ed esegue il simulatore).

**SLA monitor.** Il Deployment `diabetes-sla-monitor` (una replica) misura il servizio dall'esterno: ogni 30 s un paziente di test dichiara un pasto attraverso il gateway, ogni 5 minuti il suo dispositivo simulato invia i campioni, ogni 10 minuti legge dal Model Repository l'ultimo report di qualità del Champion. Le misure vanno in `sla_measures` (ruolo `saas_sla`: solo INSERT) e compaiono nel cruscotto del manager (disponibilità, p95/p99 delle ultime 24 ore). Gli avvisi finiscono nel log come `[ALERT]` (`kubectl logs deploy/diabetes-sla-monitor | grep ALERT`) e, se nel Secret `sla-monitor-secrets` si aggiunge `ALERT_WEBHOOK_URL`, vengono inviati a quel webhook. Gli account di test sono esclusi dalle statistiche del centro e dai dati di training.

#### Passo 9: Stress Test di Carico e Validazione SLA (Task G)
Esecuzione del benchmark automatizzato con `wrk` per convalidare i requisiti stringenti di Service Level Agreement stabiliti dalla traccia (Throughput $\ge 83.33\text{ RPS}$, Latenza $p99 \le 1000\text{ ms}$, Tasso di Errore $< 0.5\%$, corrispondente a una disponibilità del $99.5\%$):
```bash
make stress-test-full   # percorso completo di una dichiarazione di pasto, quello a cui si riferisce lo SLA
make stress-test        # solo il servizio di previsione (capacità del modello)
make fault-tests        # test di guasto con wrk in esecuzione (CASES=pg-primary,queue per alcuni)
```
Il percorso completo (`scripts/run_fullpath_stress.py`) crea 1.000 pazienti di test con il Job di seed (password nel Secret `stress-test-secrets`), li autentica e fa dichiarare i pasti a `wrk` con il cookie di un paziente dopo l'altro (`scripts/test_meals.lua`, 88 richieste/s a cadenza fissa, circa 5,3 pasti per paziente al minuto), mentre il simulatore dei dispositivi (`scripts/stress_tools.py fleet`) invia 10.000 trasmissioni al minuto, il caso peggiore dello SLA. Un riscaldamento di due minuti alza il carico in quattro gradini, come cresce il carico della giornata dall'inizio della finestra di servizio, così l'autoscaler aggiunge le repliche prima del minuto misurato. I limiti per utente e per dispositivo restano attivi; durante il test si alzano solo i limiti per indirizzo del gateway e del login dell'IAM, perché tutte le richieste partono da un solo computer, e vengono ripristinati alla fine. I test di guasto (`scripts/run_fault_tests.py`) cancellano pod, il primario e lo standby di PostgreSQL, l'identity store e la coda, fermano un worker ed eseguono un rolling update, ognuno con `wrk` in esecuzione, e misurano il tempo di ripristino rispetto allo SLA. I report finiscono in `evidence/audit_reports/`.

Su Windows, `.\scripts\run_stress_test.ps1 -TargetHost fullpath` esegue lo stesso test del percorso completo; `wrk` gira dall'immagine `williamyeh/wrk` con la rete dell'host (Docker Desktop: Settings > Resources > Network > Enable host networking).

#### Passo 10: Ispezione Log e Dismissione del Cluster
* Visualizzazione in tempo reale dei flussi di log aggregati delle 3 repliche:
  ```bash
  make logs
  ```
* Al termine dei collaudi, distruzione del cluster KinD per rilasciare integralmente la memoria RAM del sistema:
  ```bash
  make cluster-down
  ```

---

### Opzione B: Workflow su macOS (Docker Desktop + Homebrew)

#### Passo 1: Installazione degli strumenti
Con Homebrew installato, installare i prerequisiti elencati sopra (Docker Desktop, KinD, kubectl, `wrk`, `jq`, Python 3.14). Avviare Docker Desktop e attendere che il motore sia pronto:
```bash
open -a Docker
docker info
```

#### Passo 2: Ambiente Python e test
```bash
make env-cpu-train
make train
make test
```

#### Passo 3: Build e deployment
Usare gli stessi comandi Make del workflow Linux per build, deployment su KinD (`make reset` per ripartire da un cluster vergine) e stress test:
```bash
make build
make scan
make deploy
make test-endpoint
make stress-test
```

---

### Opzione C: Workflow su Windows (Docker Desktop + PowerShell)

#### Passo 1: Installazione strumenti
Installare i prerequisiti elencati sopra (Docker Desktop con WSL2, poi KinD e kubectl via `winget`).

#### Passo 2: Configurazione Ambiente Python
```powershell
.\scripts\setup_env.ps1 cpu-train
```

#### Passo 3: Compilazione e Audit Docker Scout
```powershell
docker build -t diabetes-api:1.0.0 -f docker/Dockerfile .
docker build -t diabetes-saas-api:1.0.0 -f docker/Dockerfile.saas .
docker build -t diabetes-frontend:1.0.0 -f docker/Dockerfile.frontend .
docker build -t diabetes-trainer:1.0.0 -f docker/Dockerfile.trainer .
docker scout quickview diabetes-api:1.0.0
docker scout cves diabetes-api:1.0.0
```

#### Passo 4: Deployment Automatico sul Cluster
Lo script crea il cluster se non esiste e conserva dati, Secret e chiavi di quello esistente. Con `-Reset` chiede conferma ed **elimina il cluster e tutti i suoi dati** prima del deploy (`-Reset -Force` salta la conferma).
```powershell
.\scripts\deploy_k8s.ps1
.\scripts\deploy_k8s.ps1 -Reset   # stato vergine
```
*(Crea il cluster KinD, carica le immagini `:1.0.0`, installa F5 NGINX Ingress Controller 5.8.1-alpine, CloudNativePG HA, Redis, Seed Job Alembic, SaaS API, Worker e Frontend)*.

#### Passo 5: Test degli endpoint
```powershell
curl.exe -s -o NUL -w "%{http_code}\n" http://localhost/          # atteso 308
curl.exe -s -k -o NUL -w "%{http_code}\n" https://localhost/predict  # atteso 404 (solo interno)
curl.exe -s -k https://localhost/api/health
curl.exe -s -k https://localhost/api/ready
```
Accesso a [https://localhost](https://localhost) nel browser per il portale web autenticato.

#### Passo 6: Esecuzione Stress Test con `wrk` (tramite container Docker)
```powershell
.\scripts\run_stress_test.ps1
```
Di default (`-TargetHost internal`), lo script apre un `kubectl port-forward` verso il servizio ML interno, salva l'output grezzo in `evidence/audit_reports/wrk_<data>.txt` e verifica programmaticamente throughput $\ge 83.33$ RPS, latenza p99 $\le 1000$ ms ed errori $\le 0.50\%$, uscendo con codice diverso da zero in caso di fallimento.

---

## 4. Service Level Agreement (SLA) & Dimensionamento

La traccia definisce i seguenti livelli di servizio per l'Opzione 1:
- **Uptime Operativo:** dalle 6:00 alle 22:00, **7 giorni su 7** (16 ore al giorno).
- **Bacino Utenti:** Circa **50.000 pazienti / clienti registrati**.
- **Carico di Picco:** Fino a **5.000 richieste al minuto** (come definito dalla traccia; non significa 5.000 richieste simultanee).
- **Throughput Target:** $\frac{5000 \text{ req}}{60 \text{ s}} \approx \mathbf{83.33 \text{ RPS}}$ (Richieste al Secondo).
- **Tempo di Risposta (Latenza):** $\le \mathbf{1.0 \text{ secondo}}$ per singola risposta.
- **Disponibilità richiesta:** $\ge \mathbf{99.5\%}$ del tempo operativo. Su un mese di 30 giorni operativi (480 ore) il margine di indisponibilità è di circa **2,4 ore**; misurato sul singolo giorno (16 ore) sarebbe di soli 4,8 minuti, già superati da un'unica interruzione di 30 minuti. La disponibilità si valuta quindi su base mensile, l'unica finestra coerente con l'interruzione massima di 30 minuti.
- **Tolleranza Guasti (Outage):** Durata massima interruzione 30 minuti, tempo medio di ripristino (MTTR) $\le \mathbf{3 \text{ minuti}}$.

### Decisioni Ingegneristiche Chiave:
1. **FastAPI + Uvicorn + ONNX Runtime:**
   L'esportazione del grafo da PyTorch a formato standard ONNX consente l'esecuzione ad alte prestazioni su CPU tramite ONNX Runtime C++, riducendo sensibilmente l'overhead di memoria ed eliminando il peso del runtime di addestramento PyTorch in produzione, garantendo tempi di elaborazione ampiamente conformi all'SLA (< 1.0 s).
2. **Repliche e Resilienza Pod Kubernetes:**
   La distribuzione di 3 repliche pod su 2 nodi worker tramite `podAntiAffinity` (preferred) massimizza la ridondanza applicativa. Il PodDisruptionBudget (`minAvailable: 2`) protegge dalle interruzioni volontarie come lo svuotamento di un nodo (non dalla cancellazione o dal crash di un pod), e il `RollingUpdate` (`maxSurge: 1`, `maxUnavailable: 0`) sostituisce un'istanza alla volta. Sono pensati per rispettare l'obiettivo del 99,5%; il comportamento sotto carico durante failover e aggiornamenti non è ancora stato misurato (vedi [Mappa di corrispondenza architettura](evidence/mappa_architettura.md)).
3. **NGINX Ingress come Perimetro di Sicurezza & Terminazione TLS:**
   Configurato come gateway perimetrale con Rate Limiting per IP dimensionato sullo SLA di 83.33 RPS (API: 10 RPS con burst 5x e 20 connessioni per IP; portale statico: 20 RPS; `/api/auth/login`: 20 richieste/min per IP senza burst), risposte `429` (`limit-req-status-code`) e limiti per singolo utente nell'applicazione (120 richieste/min per account autenticato, 6 dichiarazioni di pasto/min per paziente, 12 tentativi di login/min per IP e, per account, un ritardo crescente dopo 5 errori consecutivi (non un blocco), contatori condivisi tra repliche su Redis con l'utente ACL `ratelimit_rw`). Lo stress test del percorso completo alza solo i limiti per indirizzo durante la misura (tutte le richieste partono da un solo computer) e mantiene quelli per utente e per dispositivo; terminazione TLS su porta 443 con certificato e chiave generati on-the-fly con SAN (`DNS:localhost, IP:127.0.0.1`), redirect HTTP→HTTPS obbligatorio (`ssl-redirect: "true"` e `force-ssl-redirect: "true"`) e nessuna annotazione snippet personalizzata (`allow-snippet-annotations=false`). I verbi di scrittura non ammessi (`PUT`/`DELETE`) ricevono `405` da `frontend/nginx.conf` su `/` e dal routing FastAPI su `/api/*`.

---

## 5. Architettura di Sicurezza & Controlli Perimetrali

| Controllo di Sicurezza | Modello di Minaccia & Motivazione | Meccanismo di Implementazione |
| :--- | :--- | :--- |
| **Container Non-Root** | Previene Container Breakout ed escalation dei privilegi sul nodo host. | `USER 10001:10001` (`101` per NGINX non-root su Alpine), `runAsNonRoot: true`, `readOnlyRootFilesystem: true`. |
| **Multi-Stage Build** | Riduce la superficie d'attacco; compilatori e strumenti di build sono esclusi dall'immagine finale. | Dockerfile a doppio stadio (`builder` -> `runner`), base image fissata per digest (`python:3.14.11-slim@sha256:03d49e06…`). |
| **Scansione CVE con Docker Scout** | Identifica Common Vulnerabilities and Exposures nel sistema operativo e nelle librerie Python prima del rilascio. | `docker scout cves` & `docker scout quickview` (salvati in `evidence/audit_reports/`). |
| **Rate Limiting** | Previene attacchi Denial of Service (DoS) e garantisce la corretta ripartizione della capacità tra client concorrenti. | `Policy` del gateway (per IP, 429 al rifiuto): `api-rate-limit` 10 r/s burst 50, `login-rate-limit` 20 r/m burst 20, `frontend-rate-limit` 20 r/s burst 100. Applicazione per utente: `USER_RATE_LIMIT_PER_MIN=120`, `MEAL_RATE_LIMIT_PER_MIN=6`. |
| **Connection Limiting** | Mitiga attacchi Slowloris e l'esaurimento della tabella dei socket/connessioni sul gateway. | `Policy` del gateway `api-conn-limit` (20 connessioni/IP) e `login-conn-limit` (5). |
| **Terminazione TLS / HTTPS** | Cifratura end-to-end dei dati biometrici in transito (HIPAA & GDPR Art. 32). | `VirtualServer` `tls.secret: diabetes-tls-cert` su porta 443 con `redirect.code: 308`; upstream HTTPS (`tls.enable: true`). |
| **Dimensione Massima Body HTTP** | Previene attacchi di esaurimento memoria (Memory Starvation) dato che il payload clinico pesa < 2 KB. | `VirtualServer` upstream `client-max-body-size: 1m` (`16k` sull'upstream di login). |
| **Restrizione Metodi HTTP** | Principio del Minimo Privilegio: il portale statico accetta solo `GET`/`HEAD` (`405` altrimenti); le API SaaS instradano solo i verbi validi (`405` su `PUT`/`DELETE`). | Applicato nativamente in `frontend/nginx.conf` e nei router FastAPI (zero snippet Ingress). |
| **Header HTTP OWASP** | Difesa in profondità (Defense-in-Depth) per imporre standard moderni di sicurezza HTTP. | Iniettati da `frontend/nginx.conf` e middleware FastAPI (`X-Frame-Options`, `X-Content-Type-Options`, `CSP`, `HSTS`). |
| **Namespace per Zona** | Un pod compromesso resta nella sua zona; una label copiata in un altro namespace non apre nessun flusso. | Un namespace per zona (`k8s/namespaces.yaml`): Pod Security `restricted` (enforce/audit/warn), `ServiceAccount` di default senza token, peer delle NetworkPolicy con `namespaceSelector` + `podSelector`. Verificato da `make verify-netpol`. |
| **Quote di Risorse K8s** | Previene attacchi DoS interni e monopolio delle risorse CPU/RAM sul nodo host (Noisy Neighbor). | `ResourceQuota` `zone-quota` e `LimitRange` per namespace, più i limiti dei container su ogni pod (ML `500m`/`256Mi`, SaaS, Worker, Redis, PostgreSQL HA). |
| **Secret Cifrati in etcd** | Una copia dei dati di etcd non rivela password né chiavi. | `EncryptionConfiguration` con `secretbox`; la chiave è generata da `scripts/create_cluster.sh` fuori dal repository e montata solo sul nodo di controllo. |
| **Audit Log dell'API Server** | Registra le azioni con cui un amministratore potrebbe raggiungere i dati sanitari (insider malevolo). | `k8s/control-plane/audit-policy.yaml`, livello `Metadata` (nessun contenuto delle richieste): letture e modifiche dei Secret, `exec`/`attach`/`port-forward`, modifiche ai carichi. Verificato da `make verify-cluster-security`. |

### 5.1 Validazione dei Dati e Ciclo di Vita del Modello
- **Contratto dell'Input:** Pydantic v2 garantisce l'integrità strutturale della serie temporale (13 misurazioni di glucosio in mmol/L e 14 variabili esogene), bloccando valori fuori range fisiologico e valori non numerici (`NaN`, `Inf`) con `HTTP 422 Unprocessable Entity` prima dell'esecuzione dell'algebra lineare.
- **Safety Clamp Fisiologico & Early Warning:** L'output è vincolato nel range vitale $[1.0, 35.0]\text{ mmol/L}$ e categorizzato su 7 classi di rischio per allertare il paziente in anticipo su ipo/iperglicemie.
- **Readiness Gate Fail-Closed:** `/ready` restituisce `HTTP 503 Service Unavailable` se la sessione ONNX o i parametri di normalizzazione dello scaler non sono caricati e validati in memoria, escludendo il pod dal routing prima di generare errori utente.
- **Supply Chain Security & Checksum SHA256:** Gli artefatti `model.onnx` e `model.onnx.data` sono verificati all'avvio confrontando l'impronta crittografica SHA256 con quella archiviata in `model/model_metadata.json`.
- **Perimetro Clinico — Non è un Dispositivo Medico, Nessuna Dose di Insulina:** Il servizio prevede la glicemia **a +30 minuti** in 7 classi di rischio come solo supporto decisionale di allerta precoce. **Non** calcola, consiglia né valida dosi di insulina o rapporti carboidrati; insulina attiva (IOB) e calcolo del bolo sono esplicitamente fuori perimetro e non devono mai essere derivati da questo output. È un artefatto prototipale, non un dispositivo medico certificato (nessuna marcatura CE/FDA), e non sostituisce il giudizio clinico.
- **Limiti del Modello (dichiarati, non nascosti):** La LSTM è addestrata sulla coorte **OhioT1DM** (piccola, monocentrica) con 13 passi di storia CGM e 14 variabili esogene. La precisione degrada con dati del sensore mancanti/radi, pasti non annunciati, attività fisica e pazienti fuori dalla distribuzione di addestramento. MAE e bias sono mostrati solo quando esiste almeno una coppia previsione/verità a terra; altrimenti la UI mostra «dati insufficienti» anziché un numero inventato.

### 5.2 Stato del Ciclo di Vita del Gateway e Uso del Dataset
- **Gateway migrato al F5 NGINX Ingress Controller (OSS) 5.8.1-alpine:** il controller community `kubernetes/ingress-nginx` v1.15.1 (29 Critical / 107 High, progetto upstream archiviato il 24 marzo 2026) è stato sostituito con l'**F5 NGINX Ingress Controller** (`nginx/nginx-ingress`) **5.8.1-alpine**, manutenuto e pinnato per digest. Una scansione `docker scout` aggiornata sullo stesso digest restituisce **0 Critical / 3 High / 0 Medium / 1 Low** (verificato il 9 dicembre 2026; output grezzo in `evidence/audit_reports/scout_f5_nginx-ingress_5.8.1-alpine_*.txt`). Routing, TLS, rate limit e autenticazione esterna per ruolo sono dichiarati con le risorse CRD-native **`VirtualServer`** e **`Policy`** ([k8s/ingress.yaml](/home/cupomeridio/scc-project/k8s/ingress.yaml)); gli snippet arbitrari sono disabilitati (`-enable-snippets=false`) e i server tokens soppressi (`server-tokens: "false"`). Immagine e manifest renderizzato da Helm sono vendorizzati in `k8s/vendor/` con checksum SHA-256 (nessun download a runtime).
- **CVE High residue (dichiarate, non nascoste):** `protobuf` CVE-2026-0994 (*not fixed* a monte), `musl` CVE-2026-107891 (fix in 1.2.6-r6) e `busybox` CVE-2026-140044 (fix in 1.38.0-r9). Le due correggibili dipendono da un aggiornamento della base Alpine da parte del vendor; vengono riverificate a ogni release del controller.
- **Uso del dataset OhioT1DM:** Il dataset clinico **non è ridistribuito** in questo repository pubblico. È utilizzato secondo l'accordo d'uso di OhioT1DM ed è montato in sola lettura nel Seed Job da un volume locale (`k8s/seed-demo-job.yaml`); né la storia Git né alcuna immagine container contengono i CSV.

---

## 6. Struttura del Repository e note sulle piattaforme

```
scc-project/
├── docs/
│   ├── traccia.pdf                       # Traccia ufficiale del progetto d'esame
│   ├── Analisi architettura funzionale/  # Relazione e diagrammi requisiti funzionali SaaS (LaTeX)
│   ├── Architettura cloud/               # Relazione e diagrammi architettura cloud (LaTeX)
│   └── Architettura Kubernetes/          # Relazione architettura Kubernetes (LaTeX)
├── Diabetes/                # (solo locale, NON versionato) CSV OhioT1DM montati in sola lettura dal Seed Job
├── .dockerignore            # Esclusione file non necessari dal contesto di build
├── .gitattributes           # Normalizzazione terminatori di riga (LF per Linux, CRLF per PowerShell)
├── .gitignore               # Esclusione cache, venv e file temporanei
├── Makefile                 # Automazione unificata per Linux/macOS
├── requirements.txt         # Dipendenze minimali runtime ML (FastAPI, ONNX Runtime)
├── requirements.lock        # Lock con hash per l'immagine ML (pip-compile --generate-hashes)
├── requirements-saas.txt    # Dipendenze backend SaaS (FastAPI, SQLAlchemy, psycopg, PyJWT, bcrypt)
├── requirements-saas.lock   # Lock con hash per l'immagine SaaS/Worker/Seed
├── requirements-train.txt   # Dipendenze offline per l'addestramento (PyTorch, ONNX)
├── requirements-test.txt    # Dipendenze per la suite di test (pytest, httpx)
├── common/
│   └── __init__.py          # Costanti cliniche condivise (CLASS_BINS, classify_glucose)
├── app/                     # Microservizio interno di inferenza ONNX fail-closed (`MODEL_REPO_URL`)
├── saas_app/                # Servizi isolati per zona (`SERVICE_MODE=iam|patient|doctor|manager|ingest`), `iam_client`, `model_repo`, Worker e seed Alembic
├── frontend/                # Portale HTML/CSS/JS classico + Chart.js locale + NGINX non-root
├── model/                   # Training LSTM offline, pipeline Champion/Challenger `retrain_pipeline.py`, metadati e ONNX
├── docker/                  # Dockerfile multi-stage non-root (`ML`, `SaaS/Repo/Worker/Seed`, `Frontend`, `Trainer`)
├── k8s/                     # Topologia KinD (Secret cifrati in etcd, audit log), namespace per zona, CNPG HA, CronJob `pg_dump` cifrato, Redis, Model Repo PVC, Training CronJob, 5 Deployment SaaS isolati, HPA su ML (3–6), IAM e servizio paziente (2–4), PDB, NetworkPolicy per zona, Ingress
├── tests/                   # Test automatizzati (`test_api.py`, `test_saas_api.py`, `test_zone_architecture.py`, `test_simulate_cgm_ingest.py`)
├── evidence/
│   ├── mappa_architettura.md             # Mappa progettazione / implementazione
│   ├── report_sicurezza_immagini.md      # Analisi e correzioni Docker Scout (Task D, E)
│   └── audit_reports/                    # Output grezzi: ultimo report per controllo e scansioni Scout citate dal report di sicurezza; le nuove esecuzioni sono ignorate da git
└── scripts/                 # Ambienti Python, deploy KinD, simulatore CGM e benchmark wrk interno
```

### 6.1 Ambienti virtuali Python

[`scripts/setup_env.sh`](scripts/setup_env.sh) / [`scripts/setup_env.ps1`](scripts/setup_env.ps1) creano due profili solo CPU in `.venvs/` e puntano il link `venv` a quello scelto. Non ci sono profili GPU: il modello è già addestrato e incluso nel repo, e l'addestramento su CPU basta a riprodurlo.

| Profilo | Dipendenze Installate | Utilizzo |
| :--- | :--- | :--- |
| **`cpu-minimal`** | FastAPI, ONNX Runtime, Pydantic, uvicorn, onnx, pytest, httpx. **Zero PyTorch** (~100 MB). | Test, script di deploy, build Docker. |
| **`cpu-train`** *(default)* | Tutto di `cpu-minimal` + PyTorch CPU, NumPy e pandas. | Addestramento offline (`make train`). |

---

## 7. Risoluzione Problemi e Domande Frequenti (Troubleshooting & FAQ)

### D: Errore "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"
* **Causa:** Il servizio di sistema di Docker non è attivo in background.
* **Soluzione (Linux):** Avviare il daemon Docker tramite:
  ```bash
  sudo systemctl start docker
  ```
* **Soluzione (Windows):** Avviare l'applicazione **Docker Desktop** e attendere lo stato attivo (icona verde stabile).
* **Soluzione (macOS):** Avviare Docker Desktop con `open -a Docker` e verificare la disponibilità del motore con `docker info`.

### D: Errore "permission denied while trying to connect to the Docker daemon" su Linux
* **Causa:** La sessione utente attiva non ha ancora caricato l'appartenenza al gruppo di sistema `docker`.
* **Soluzione:** Eseguire nel terminale:
  ```bash
  newgrp docker
  ```
  oppure effettuare una disconnessione e nuova autenticazione della sessione utente.

### D: Errore "failed to bind port 0.0.0.0:80: address already in use"
* **Causa:** Un servizio web locale preesistente sul sistema host (es. Apache o NGINX) occupa la porta 80.
* **Soluzione:** Individuare il processo attivo e procedere all'arresto del servizio:
  ```bash
  sudo ss -tulpn | grep :80
  sudo systemctl stop apache2 2>/dev/null || sudo systemctl stop nginx 2>/dev/null
  ```

### D: Come verificare lo stato di nodi, pod e ingress in Kubernetes?
I comandi standard di `kubectl` consentono l'ispezione dello stato operativo in qualsiasi momento:
```bash
kubectl get nodes -o wide                  # Mostra i nodi del cluster (1 master + 2 worker) e gli IP interni
kubectl get pods -n app -o wide            # Servizi paziente, medico, manager e ML, coda e worker, con il nodo
kubectl get virtualserver,virtualserverroute -A   # Route del gateway (dmz) delegate alle zone identity e app
kubectl get resourcequota -A               # Uso delle quote per zona
```
