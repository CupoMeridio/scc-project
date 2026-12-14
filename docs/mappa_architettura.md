# Mappa di corrispondenza progettazione / implementazione

Data aggiornamento: 8 dicembre 2026

## Criteri di stato

- **Fatto**: implementato e coperto da test o script assertivo.
- **Parziale**: implementato in parte oppure privo di una prova ripetibile.
- **Da verificare su infrastruttura**: richiede esecuzione live su Kubernetes.
- **Non realizzabile su KinD**: deliberata differenza mantenuta per limiti della demo locale.

## Corrispondenza principale

| Voce PDF | Implementazione attuale | Stato | Evidenza / limite |
|---|---|---|---|
| Zone IAM, Clinical, Manager, Ingest, Training e ML | Deployment separati e immagine SaaS condivisa selezionata con `SERVICE_MODE` | Fatto | `k8s/iam-deployment.yaml`, `k8s/clinical-deployment.yaml`, `k8s/manager-deployment.yaml`, `k8s/ingest-deployment.yaml`, `k8s/training-cronjob.yaml`, `k8s/deployment.yaml` |
| F5 NGINX Ingress come gateway HTTPS | Routing per path, HTTPS obbligatorio, upstream HTTPS, nessuno snippet (CRD `VirtualServer`/`Policy`) | Fatto | `k8s/ingress.yaml`; `make verify-netpol` |
| Protezione dal DoS | Rate limit per IP sul gateway (Policy API 10/s burst 50, login 20/min, frontend 20/s, risposta 429) e per utente nell'applicazione (120 richieste/min, 6 pasti/min) con contatori Redis condivisi tra repliche | Fatto | `k8s/ingress.yaml`, `saas_app/auth.py`, `k8s/redis.yaml`; eccezione temporanea nello stress test `fullpath` |
| Verifica dell'identità e del ruolo | Il gateway (Policy `externalAuth`) chiede allo IAM identità, stato dell'account e ruolo prima di inoltrare (`GET /api/auth/verify?role=…`, route per ruolo, fail-closed); Clinical e Manager riverificano il JWT Ed25519 localmente; cookie HttpOnly. Nessuna cache di auth (non supportata dalla Policy F5 — eccezione Gate 1b); revoca JWT immediata via Redis | Fatto | `k8s/ingress.yaml`, `saas_app/routers/auth.py`, `saas_app/auth.py`; test SaaS e test del manifest; latenza con e senza verifica: `STRESS_NO_GATEWAY_AUTH=1` |
| IAM raggiungibile solo dal load balancer | Manager non ha credenziali o rete verso IAM; Clinical usa solo provisioning dedicato | Fatto | `k8s/networkpolicy.yaml`; report NetworkPolicy |
| Isolamento del database per ruolo | Sei ruoli PostgreSQL con privilegi dedicati e viste aggregate/pseudonimizzate | Fatto | `k8s/postgres-ha.yaml`; `make verify-db-roles`; `make test-pg` |
| Consenso e retention | Consenso registrato dal medico alla registrazione e revocabile; senza consenso il worker scarta i campioni e il servizio paziente non tratta i dati; il CronJob di retention giornaliero (ruolo `saas_retention`, solo cancellazioni) elimina i dati oltre `RETENTION_DAYS`, tutti i dati e l'account dei pazienti che hanno revocato il consenso e i token scaduti, con una riga di audit per ogni cancellazione | Fatto | migrazione 005, `saas_app/retention.py`, `k8s/retention-cronjob.yaml`; `make test-pg`, `scripts/verify_db_roles.sh` |
| Vista aggregata manager | Il manager legge solo le viste materializzate `v_manager_*`, che nascondono i gruppi con meno di 5 pazienti ed escludono gli account di test; le rigenera ogni 15 minuti il CronJob di aggregazione con il ruolo `saas_aggregator`, che ha il solo privilegio `MAINTAIN`; la dashboard mostra quando sono state generate | Fatto | migrazione 004, `saas_app/aggregate.py`, `k8s/aggregation-cronjob.yaml`, `saas_app/services/manager_service.py`; `make test-pg` |
| Zona training con dati pseudonimizzati | Trainer legge solo `v_training_cgm_series` tramite ruolo dedicato | Fatto | `k8s/training-cronjob.yaml`; `saas_app/repositories.py` |
| Export dei dati di training dalla zona dati (§3.5) | Il trainer legge direttamente la vista pseudonimizzata su PostgreSQL (modello pull), invece di ricevere una copia esportata periodicamente e alla registrazione di un nuovo paziente | Divergenza | Il trainer ha quindi un percorso di rete e un ruolo verso il database, limitati alla sola vista |
| Pubblicazione e messa in servizio del modello | Il trainer pubblica soltanto, sempre, con l'esito del gate nel manifest firmato: la versione resta in attesa nel Model Repository. L'amministratore la valuta (`make model-show`) e la mette in servizio con `make model-promote` (hash e firma riverificati; se il gate non è superato servono `FORCE=1` e una motivazione, registrata), che poi chiede il rolling update di `diabetes-forecasting-api`, un pod alla volta. La zona training non ha permessi Kubernetes, né token del ServiceAccount, né rete verso il kube-apiserver | Divergenza | Il PDF prevede che i pod ML ricarichino da soli la nuova versione; qui il ricaricamento passa dal rolling update chiesto dall'amministratore |
| Training Champion/Challenger | Challenger ottenuto per fine-tuning del Champion (ricostruito dal suo ONNX firmato); split temporale con distacco di 18 finestre, soglia su RMSE, accuratezza e bootstrap 95%, più un controllo che il Challenger non riconosca peggio le ipoglicemie. Il gate non scarta il Challenger: ne decide l'esito, firmato nel manifest | Fatto | `model/retrain_pipeline.py`; job live: Challenger 1.0.1 pubblicato con gate non superato |
| Firma del manifesto modello | Manifesto Ed25519; chiave privata nel trainer e pubblica nel pod ML | Fatto | `common/model_signing.py`; test zone |
| Repository del modello e fail-closed | Versioni immutabili su PVC con puntatore alla versione attiva, pubblicazione autorizzata che non cambia la versione in servizio, verifica hash/firma prima dell'avvio, promozione e rollback dell'amministratore (`make model-promote`, `make model-rollback`) | Fatto | `saas_app/model_repo.py`, `k8s/model-repo.yaml`, `app/main.py` |
| HPA ML da 3 a 6 repliche | HPA Kubernetes con soglia CPU 70% | Fatto | `k8s/hpa.yaml`; benchmark live con 3 repliche iniziali |
| HPA sul servizio Clinical | HPA da 2 a 4 repliche: ogni dichiarazione di pasto passa da qui; IAM, Manager, Ingest e Frontend restano a 2 repliche fisse (scaliamo solo il percorso di previsione, che è quello misurato) | Fatto | `k8s/hpa.yaml`; nel test `fullpath` il Clinical è salito a 4 repliche |
| Alta disponibilità | PDB, topology spread constraints (repliche sui due worker, al più una di differenza), rolling update `maxUnavailable: 0` | Fatto | manifest Deployment/PDB; rollout live da verificare |
| Coda CGM | Istanza Redis dedicata (`redis-queue`) con worker, ack/retry/DLQ; utenti ACL separati per chi accoda e chi consuma | Fatto | `k8s/redis.yaml`, `saas_app/worker.py`, `saas_app/queue_client.py` |
| Autenticazione dispositivi CGM | Chiavi casuali conservate solo come hash; limite di frequenza | Fatto | `saas_app/models.py`, `saas_app/routers/ingestion.py`, `saas_app/auth.py` |
| Ingestione sensori | I dispositivi inviano attraverso il gateway (`/api/cgm/ingest`, limite per indirizzo), il servizio verifica la chiave e limita per dispositivo | Fatto | `k8s/ingress.yaml`, `k8s/networkpolicy.yaml`, `saas_app/routers/ingestion.py` |
| Componente di ingestione nella DMZ che si limita ad accodare | Il servizio di ingestione accoda su Redis, ma per riconoscere il dispositivo legge la tabella `devices` su PostgreSQL (ruolo `saas_ingest`, sole colonne necessarie) e, senza Redis configurato, scrive direttamente nel database | Divergenza | Il PDF vuole la DMZ senza accesso al database; versione ridotta possibile: la DMZ accoda anche l'hash della chiave e il worker verifica il dispositivo prima di salvare |
| Cifratura backup | X25519 + HKDF-SHA256 + AES-256-GCM; chiave privata fuori dal cluster | Fatto | `saas_app/backup_crypto.py`; `make verify-backup` |
| Riproducibilità del deploy | Ogni esecuzione di `make deploy` o `deploy_k8s.ps1` elimina e ricrea il cluster, senza riutilizzare dati, PVC, Secret o password DB | Fatto | `scripts/deploy_k8s.sh`, `scripts/deploy_k8s.ps1`; perdita completa dello stato applicativo prevista |
| TLS interno | TLS su tutti e 7 i servizi interni (CA `internal-ca`), upstream HTTPS del gateway (`tls.enable: true`) e PostgreSQL `sslmode=verify-full` | Fatto | `scripts/deploy_k8s.sh`, `k8s/ingress.yaml`, `k8s/postgres-ha.yaml`, `k8s/redis.yaml` |
| Audit append-only | Trigger SQL impedisce UPDATE, DELETE e TRUNCATE | Fatto | migrazione Alembic; `make test-pg`; `make verify-db-roles`; protegge dai servizi applicativi, non dall'amministratore del database, che può rimuovere il trigger (in produzione: catena di hash e copia dei log fuori dal database) |
| Firewall esterno e firewall interno | Gateway F5 NGINX Ingress come unico punto d'ingresso (TLS, rate limit, verifica IAM) e NetworkPolicy `default-deny` con allowlist per zona come filtro interno a livello di rete (L3/L4), più TLS su tutti i servizi interni | Parziale | Non ci sono due firewall distinti come nel PDF: il secondo è realizzato con NetworkPolicy, senza controllo applicativo (L7) tra le zone interne |
| Controllo freschezza CGM | Dati assenti, troppo vecchi o non consecutivi producono `NO_RECENT_DATA` | Fatto | `saas_app/services/patient_service.py` |
| Monitoraggio SLA | `/metrics` per pod ML e dashboard Manager | Parziale | manca alerting automatico; nessun monitor esterno persistente |
| Failover e aggiornamenti senza interruzione | Repliche multiple distribuite sui due worker (topology spread), PDB e rolling update `maxUnavailable: 0`; PostgreSQL con standby (CloudNativePG) | Da verificare su infrastruttura | Non ancora misurati sotto carico: kill di un pod applicativo, del primary PostgreSQL e di un nodo, e rolling update con `wrk` in parallelo. Il PDB protegge solo dalle interruzioni volontarie (drain), non dal crash o dalla cancellazione di un pod |
| Storage time series separato | PostgreSQL operativo unico con indice temporale e ruoli separati | Non realizzabile su KinD / miglioramento dichiarato | La separazione fisica può essere introdotta in produzione con partizionamento o TimescaleDB |
| Identity store separato | Istanza Redis dedicata (`redis-identity`): revoche, tentativi falliti, contatori; dopo un riavvio l'IAM ricarica le revoche da PostgreSQL e scrive il marcatore `revoked:loaded`, senza il quale i servizi rifiutano le sessioni | Fatto | `k8s/redis.yaml`, `saas_app/auth.py`, `saas_app/main.py` |
| Storage dati cifrato a riposo | Backup cifrati (X25519 + AES-256-GCM); il volume di PostgreSQL non è cifrato, perché KinD usa storage locale sul disco dell'host | Parziale / da produzione | Dichiarata come differenza rispetto al PDF; in produzione si usa uno storage class con cifratura del volume |
| Coda e identity store ad alta disponibilità | Un'istanza ciascuno, senza volume, ricreata su qualunque worker dopo 30 s | Limite dichiarato | In produzione un primario con repliche e failover automatico; sul cluster locale un volume legherebbe il pod al disco di un nodo |
| Load balancer ridondato | Un solo controller Ingress NGINX su KinD | Non realizzabile su KinD | In KinD il controller è legato alle porte del nodo di controllo; in produzione si usano più repliche dietro un load balancer esterno |
| Accesso degli amministratori ai dati | Ruoli applicativi separati e backup cifrati con chiave fuori dal cluster; chi ha accesso amministrativo al cluster (`kubectl exec`, superuser PostgreSQL) può però leggere i dati | Limite dichiarato | Il PDF elenca «nessun accesso diretto degli amministratori» tra le contromisure; nella demo a utente singolo su KinD non è garantibile |
| Multi-tenancy (più centri diabetologici) | Un solo centro: nessuna entità tenant nel modello dati | Limite dichiarato | Il dimensionamento per 50.000 clienti è architetturale; l'isolamento tra centri non è implementato |
| SLA monitor completo | `/metrics` ML + test ripetuti su servizio ML (3 run fisse + HPA 3→6) e percorso completo Ingress→Clinical→ML→PG (`POST /api/patient/meals`) | Parziale | Manca alerting automatico esterno; prove `wrk` complete in `docs/audit_reports/` (`103.24 RPS`, p99 `883.76 ms` end-to-end; `1674.59 RPS` media ML) |
| Test browser | Verifica end-to-end via curl/TestClient eseguita (`V1` con `IAM=0`, cambio password, cookie `__Host-scc_session`) | Da verificare | Rendering HTML/JS/Chart.js e flusso interattivo da aprire nel browser |

## Evidenza SLA e spiegazione varianze (V2)

- **Benchmark interno ML (`diabetes-forecasting-service`, TLS interno 443, repliche fisse 3/3):**
  - 3 run consecutive `20s`, `-t4 -c100`: `1628.17 RPS` (`p99 346.28 ms`), `1706.20 RPS` (`p99 96.52 ms`), `1689.40 RPS` (`p99 96.50 ms`) → **media `1674.59 RPS`**, `0.00%` errori.
- **Scaling HPA osservato su ML (`min=3`, `max=6`):**
  - Run `90s`, `-t4 -c150`: `1691.40 RPS`, `p99 149.65 ms`, `0.00%` errori; `diabetes-forecasting-hpa` scala da `3` a **`6` repliche** sotto picco CPU (`461%/70%` → `77%/70%` → `251%/70%`).
- **Percorso completo via Ingress (`POST https://localhost/api/patient/meals` con cookie HttpOnly, EdDSA, Redis TLS `mget`, ML HTTPS, PostgreSQL HA `verify-full`):**
  - Prima dell'ottimizzazione (`500m` CPU limit su `diabetes-pg`, 1 worker su `clinical`, PEM Ed25519 parsato ad ogni richiesta): saturazione CPU su `diabetes-pg-1` a `47.18 RPS` (`p99 1.89s`).
  - Dopo cache chiavi Ed25519 + `mget` Redis + `--workers 2` su `diabetes-clinical-api` + `1500m` CPU limit su `diabetes-pg`: **`103.24 RPS`** (obiettivo `>= 83.33`), **`p99 883.76 ms`** (`<= 1000 ms`), **`0.00%` errori** (`<= 0.50%`), con `diabetes-clinical-api` a `4` repliche.
- **Spiegazione differenza `~212 RPS` vs `~1674 RPS` nei vecchi report:** `~212 RPS` misurava il singolo tunnel SPDY di `kubectl port-forward` verso 1 solo pod con overhead client/port-forward locale, mentre `~1674 RPS` misura `wrk` in-cluster bilanciato da `kube-proxy` sulle 3 repliche.

## Scelte divergenti deliberate dal PDF

1. Il load balancer interroga l'IAM tramite `auth-url`, ma con una cache di 30 secondi per cookie e ruolo invece che a ogni singola richiesta: la disattivazione di un account ha effetto entro 30 secondi. I servizi riverificano comunque localmente la firma del JWT, la scadenza breve e la revoca.
2. Non viene creato un secondo cluster PostgreSQL in KinD: la separazione è applicata tramite privilegi dedicati, viste e NetworkPolicy. Il PDF è da considerare una raffigurazione target per una produzione su larga scala.
3. Il training usa un modello pull (il trainer legge la vista pseudonimizzata) anziché ricevere un export dalla zona dati, e l'aggiornamento dei pod ML passa dal rolling update chiesto dall'amministratore con la promozione, anziché da un ricaricamento autonomo dei pod.
4. L'ingestione CGM resta interna, per scelta, con chiavi per dispositivo e port-forward solo per simulazione: il sensore è simulato rileggendo il dataset dentro il cluster, quindi non serve esporre l'endpoint a Internet. Il componente di ingestione legge ancora la tabella dei dispositivi (vedi tabella).
5. Componenti aggiuntivi come Redis Sentinel, cert-manager, service mesh e monitor esterno non vengono introdotti prima della verifica delle risorse disponibili sul portatile.
6. Il modello prevede la glicemia a 30 minuti e non l'assunzione di insulina indicata dalla traccia: il dosaggio è responsabilità del medico, come chiarito dal docente, e l'insulina programmata entra nel modello come input.

## Verifiche ancora da eseguire sul cluster

- Rate limit del gateway e risposta 429; verifica IAM al gateway (Policy `externalAuth`), compresa la latenza con e senza (`STRESS_NO_GATEWAY_AUTH=1`).
- Versioni del modello, promozione e rollback (`make model-versions`, `make model-promote`, `make model-rollback`), privilegi per colonna e vista materializzata del manager (`make verify-db-roles`).
- Failover sotto carico e rolling update senza interruzioni (vedi tabella).
