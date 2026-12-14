# FILE: Makefile
# RUOLO: Centro di automazione e interfaccia unificata per tutti i comandi dell'esame.

# .PHONY: Dichiara a Make che i nomi elencati NON sono file fisici su disco, ma "bersagli" (target) da eseguire sempre.
# Senza .PHONY, la presenza di una directory omonima ai target ne impedirebbe la regolare esecuzione.
.PHONY: help env env-cpu-minimal env-cpu-train train retrain model-versions model-reports model-show model-promote model-rollback test test-pg build scan cluster-up cluster-start cluster-stop deploy reset verify-netpol verify-db-roles verify-cluster-security verify-backup seed-demo test-endpoint simulate-cgm simulate-cgm-ingest stress-test cluster-down logs clean

# VARIABILI:
# ?= significa "assegna questo valore se la variabile non e gia stata definita esternamente".
CLUSTER_NAME ?= scc-cluster
IMAGE_TAG ?= 1.0.0
IMAGE_NAME ?= diabetes-api:$(IMAGE_TAG)
SAAS_IMAGE_NAME ?= diabetes-saas-api:$(IMAGE_TAG)
FRONTEND_IMAGE_NAME ?= diabetes-frontend:$(IMAGE_TAG)
TRAINER_IMAGE_NAME ?= diabetes-trainer:$(IMAGE_TAG)

# Paziente OhioT1DM usato dal simulatore e dai target di ingestione.
PATIENT ?= 591

# Rilevamento automatico dell'eseguibile Python e Pytest nell'ambiente virtuale attivo (venv/)
# Se esiste venv/bin/python3 usa quello del virtualenv, altrimenti usa l'interprete di sistema.
PYTHON ?= $(shell if [ -f venv/bin/python3 ]; then echo "venv/bin/python3"; else echo "python3"; fi)
PYTEST ?= $(shell if [ -f venv/bin/pytest ]; then echo "venv/bin/pytest"; else echo "pytest"; fi)

# TARGET PREDEFINITO (eseguito digitando semplicemente 'make' senza argomenti):
# Mostra la guida interattiva con tutti i comandi disponibili.
help:
	@echo "Comandi disponibili nel progetto Secure Cloud Computing:"
	@echo "  make env              - Crea/attiva il venv di progetto (PyTorch CPU, come env-cpu-train)"
	@echo "  make env-cpu-minimal  - Crea/attiva venv minimale: runtime, deploy e test (~100MB)"
	@echo "  make env-cpu-train    - Crea/attiva venv con PyTorch CPU per riaddestrare offline"
	@echo "  make train            - Esegue l'addestramento offline e genera l'artefatto model.onnx"
	@echo "  make retrain          - Avvia il Job Champion/Challenger: pubblica il Challenger con l'esito del gate, senza metterlo in servizio"
	@echo "  make model-versions   - Elenca le versioni del modello: in servizio (*) e in attesa di promozione (?)"
	@echo "  make model-show       - Metriche ed esito del gate della versione più recente (o MODEL_VERSION=x.y.z)"
	@echo "  make model-reports    - Ultimi report del controllo settimanale di qualità del Champion"
	@echo "  make model-promote    - Mette in servizio la versione pubblicata (o MODEL_VERSION=x.y.z) e riavvia i pod ML;"
	@echo "                          se non ha superato il gate servono FORCE=1 REASON=\"motivazione\""
	@echo "  make model-rollback   - Ripristina la versione precedente (o MODEL_VERSION=x.y.z) e riavvia i pod ML"
	@echo "  make test             - Esegue la suite di test automatizzati con pytest"
	@echo "  make test-pg          - Esegue i test di sicurezza PostgreSQL 18 reali (ruoli, viste, trigger)"
	@echo "  make build            - Compila le immagini Docker multi-stage non-root (Passo C; DOCKER_BUILD_FLAGS=--no-cache per ignorare la cache)"
	@echo "  make scan             - Esegue Docker Scout sulle vulnerabilita CVE (Passi D, E)"
	@echo "  make cluster-up       - Crea il cluster KinD (1 master + 2 workers) con F5 NGINX Ingress (Passo F)"
	@echo "  make cluster-start    - Avvia manualmente i nodi KinD precedentemente fermati"
	@echo "  make cluster-stop     - Ferma i nodi KinD senza distruggere dati/stato (0 CPU/RAM)"
	@echo "  make deploy           - Deploy ripetibile: crea il cluster se manca, conserva dati e segreti"
	@echo "  make reset            - DISTRUTTIVO: elimina il cluster e i suoi dati, poi esegue make deploy"
	@echo "  make verify-netpol    - Verifica assertiva dell'enforcement delle NetworkPolicy (P4)"
	@echo "  make verify-db-roles  - Verifica assertiva sul cluster dei ruoli PostgreSQL e dei permessi"
	@echo "  make verify-cluster-security - Secret cifrati in etcd, audit log, Pod Security e quote"
	@echo "  make verify-backup    - Verifica assertiva di backup cifrato X25519+AES-GCM e restore"
	@echo "  make seed-demo        - (OPT-IN) Carica dati demo con password casuali e le stampa a schermo"
	@echo "  make test-endpoint    - Invia richieste curl di prova (/health e /predict)"
	@echo "  make simulate-cgm     - Simula lo streaming continuo del sensore CGM dal dataset"
	@echo "  make simulate-cgm-ingest - Ingestione CGM dal cluster (port-forward + chiave dispositivo)"
	@echo "  make stress-test      - Esegue lo stress test wrk con validazione SLA automatica (Passo G)"
	@echo "  make logs             - Mostra i log aggregati dei pod applicativi"
	@echo "  make clean            - Rimuove cache Python, file temporanei e log di test"
	@echo "  make cluster-down     - Distrugge il cluster KinD liberando le risorse del computer"

# 1. AMBIENTI VIRTUALI PYTHON (solo CPU: il modello è già addestrato e incluso nel repo).
# I prerequisiti dell'host (Docker, KinD, kubectl, wrk, jq, Python 3.14) sono elencati nel README.
env:
	./scripts/setup_env.sh cpu-train

env-cpu-minimal:
	./scripts/setup_env.sh cpu-minimal

env-cpu-train:
	./scripts/setup_env.sh cpu-train

# 2. ADDESTRAMENTO OFFLINE: Esegue lo script Python per allenare la LSTM ed esportare model.onnx
train:
	PYTHONPATH=. $(PYTHON) model/train_lstm.py

# 3. TEST AUTOMATIZZATI: Esegue pytest con flag -v (verbose: stampa il nome di ogni singolo test e l'esito)
test:
	$(PYTEST) tests/ -v

# 3b. TEST INTEGRAZIONE POSTGRESQL 18 REALE (V5):
# Avvia un container PostgreSQL 18 effimero (la stessa major del server in k8s/postgres-ha.yaml),
# applica Alembic e verifica ruoli, privilegi, viste e trigger.
test-pg:
	@bash -euo pipefail -c '\
	  CID="scc-pg-test-$$$$"; \
	  PW="pgtest_$$(openssl rand -hex 8)"; \
	  trap "docker rm -f $$CID >/dev/null 2>&1 || true" EXIT; \
	  docker run -d --name "$$CID" -p 127.0.0.1:55432:5432 \
	    -e POSTGRES_USER=postgres -e POSTGRES_PASSWORD="$$PW" -e POSTGRES_DB=diabetes_saas_test \
	    postgres:18-alpine@sha256:4239b4eefbca93fc6c8acc998198c6fdccfdf74d1c05f4aebf882998bdc01411 >/dev/null; \
	  for i in $$(seq 1 40); do \
	    if docker exec "$$CID" pg_isready -h 127.0.0.1 -p 5432 -U postgres -d diabetes_saas_test >/dev/null 2>&1; then sleep 1; break; fi; \
	    sleep 1; \
	  done; \
	  PYTHONPATH=. PG_ADMIN_URL="postgresql+psycopg://postgres:$$PW@127.0.0.1:55432/diabetes_saas_test" \
	    $(PYTEST) tests/pg/ -v'

# 4. COMPILAZIONE DOCKER: Compilazione delle immagini multi-stage non-root (UID 10001 / 101).
# Una sola immagine (Dockerfile.saas) serve IAM, paziente, medico, Manager, Ingest, Worker, ModelRepo e Seed:
# ciascuno differisce solo per SERVICE_MODE o comando di avvio nei manifest (P7).
# Dockerfile.trainer isola PyTorch CPU + ONNX nella sola Training Zone.
# DOCKER_BUILD_FLAGS vuoto per default: la cache Docker viene riusata. Con la base pinnata per
# digest, il layer 'apt-get upgrade'/'apk upgrade' NON si aggiorna da solo tra un build e l'altro;
# per scaricare le patch nuove serve 'make build DOCKER_BUILD_FLAGS=--no-cache' (o cambiare il digest).
DOCKER_BUILD_FLAGS ?=
build:
	docker build $(DOCKER_BUILD_FLAGS) -t $(IMAGE_NAME) -f docker/Dockerfile .
	docker build $(DOCKER_BUILD_FLAGS) -t $(SAAS_IMAGE_NAME) -f docker/Dockerfile.saas .
	docker build $(DOCKER_BUILD_FLAGS) -t $(FRONTEND_IMAGE_NAME) -f docker/Dockerfile.frontend .
	docker build $(DOCKER_BUILD_FLAGS) -t $(TRAINER_IMAGE_NAME) -f docker/Dockerfile.trainer .

# 5. AUDIT DI SICUREZZA (DOCKER SCOUT):
# Salva l'output grezzo in evidence/audit_reports/scout_<data>.txt con comando, data e versione immagini.
scan:
	@bash -euo pipefail -c '\
	  mkdir -p evidence/audit_reports; \
	  REPORT="evidence/audit_reports/scout_$$(date -u +%Y%m%d-%H%M%SZ).txt"; \
	  { \
	    echo "=== Docker Scout CVE Report ==="; \
	    echo "Date (UTC): $$(date -u +%Y-%m-%dT%H:%M:%SZ)"; \
	    echo "Images: $(IMAGE_NAME) $(SAAS_IMAGE_NAME) $(FRONTEND_IMAGE_NAME) $(TRAINER_IMAGE_NAME)"; \
	    for img in $(IMAGE_NAME) $(SAAS_IMAGE_NAME) $(FRONTEND_IMAGE_NAME) $(TRAINER_IMAGE_NAME); do \
	      echo ""; \
	      echo "--- docker image inspect $$img (ID / Created) ---"; \
	      docker image inspect "$$img" --format "{{.Id}} {{.Created}}"; \
	      echo "--- docker scout quickview $$img ---"; \
	      docker scout quickview "$$img"; \
	      echo "--- docker scout cves $$img ---"; \
	      docker scout cves "$$img"; \
	    done; \
	  } 2>&1 | tee "$$REPORT"; \
	  echo "[✓] Output grezzo Docker Scout salvato in $$REPORT"'

# 6. CREAZIONE DEL CLUSTER KIND:
# Crea il cluster multi-nodo e installa il controller F5 NGINX Ingress dal manifest vendorizzato.
# Non scarica nulla da Internet a runtime: usa k8s/vendor/nginx-ingress-f5-v5.8.1.yaml
# con immagine 5.8.1-alpine pinnata per digest. -enable-snippets=false e server-tokens=false
# sono preconfigurati nel manifest (helm template con valori KinD).
# Richiede Docker attivo e i comandi kind/kubectl/sha256sum disponibili nel PATH.
cluster-up:
	CLUSTER_NAME=$(CLUSTER_NAME) bash scripts/create_cluster.sh
	docker update --restart=no $$(kind get nodes --name $(CLUSTER_NAME)) >/dev/null
	sha256sum -c k8s/vendor/nginx-ingress-f5-v5.8.1.yaml.sha256
	kubectl apply -f k8s/vendor/nginx-ingress-f5-v5.8.1.yaml
	kubectl wait --namespace nginx-ingress --for=condition=ready pod \
	  --selector=app.kubernetes.io/name=nginx-ingress --timeout=600s
	@SNIPPETS=$$(kubectl get deployment nginx-ingress-controller -n nginx-ingress \
	  -o jsonpath='{.spec.template.spec.containers[0].args}' 2>/dev/null); \
	if ! echo "$$SNIPPETS" | grep -q -- "-enable-snippets=false"; then \
	  echo "[-] -enable-snippets=false non trovato negli arg del Deployment." >&2; \
	  exit 1; \
	fi; \
	SERVER_TOKENS=$$(kubectl get cm nginx-ingress -n nginx-ingress -o jsonpath='{.data.server-tokens}' 2>/dev/null); \
	if [ "$$SERVER_TOKENS" != "false" ]; then \
	  echo "[-] server-tokens=false atteso, trovato '$${SERVER_TOKENS:-vuoto}'." >&2; \
	  exit 1; \
	fi; \
	echo "[✓] Hardening F5 verificato: -enable-snippets=false, server-tokens=false."

# 7. DEPLOYMENT DISTRUTTIVO DA ZERO:
# deploy_k8s.sh elimina il cluster KinD esistente, se presente, e lo ricrea senza preservare dati o credenziali.
deploy:
	CLUSTER_NAME=$(CLUSTER_NAME) IMAGE_TAG=$(IMAGE_TAG) ./scripts/deploy_k8s.sh

# Ripartenza da uno stato vergine: elimina il cluster (database, volumi, Secret e chiavi)
# e lo ricrea con make deploy. Chiede conferma; per gli script: make reset CONFIRM=yes
reset:
	@if [ "$(CONFIRM)" != "yes" ]; then 	  echo "ATTENZIONE: il cluster '$(CLUSTER_NAME)' verra' eliminato con database, volumi, Secret e chiavi."; 	  printf "Digita 'reset' per confermare: "; read ANSWER; 	  if [ "$$ANSWER" != "reset" ]; then echo "Annullato."; exit 1; fi; 	fi
	kind delete cluster --name $(CLUSTER_NAME)
	$(MAKE) deploy

# 7b. VERIFICA ENFORCEMENT NETWORKPOLICY (P4):
# Esegue lo script assertivo: fallisce (exit 1) se le policy non sono applicate dal CNI.
# L'output grezzo viene salvato in evidence/audit_reports/netpol_<data>.txt.
verify-netpol:
	./scripts/verify_netpol.sh

verify-db-roles:
	./scripts/verify_db_roles.sh

verify-cluster-security:
	./scripts/verify_cluster_security.sh

verify-backup:
	./scripts/verify_backup.sh

# Seed demo OPT-IN: genera password casuali e carica i dati con quelle password.
# Il flusso è destroy/recreate: il DB è vuoto, quindi il seed (idempotente)
# inserisce gli account demo con le password generate. Le credenziali non sono mai
# presenti nel repo né nello script di deploy.
seed-demo:
	@set -e; \
	DEMO_PATIENT_PASSWORD=$$(openssl rand -hex 12); \
	DEMO_DOCTOR_PASSWORD=$$(openssl rand -hex 12); \
	DEMO_MANAGER_PASSWORD=$$(openssl rand -hex 12); \
	kubectl delete secret demo-credentials -n data --ignore-not-found >/dev/null 2>&1 || true; \
	kubectl create secret generic demo-credentials -n data \
	  --from-literal=DEMO_PATIENT_PASSWORD="$$DEMO_PATIENT_PASSWORD" \
	  --from-literal=DEMO_DOCTOR_PASSWORD="$$DEMO_DOCTOR_PASSWORD" \
	  --from-literal=DEMO_MANAGER_PASSWORD="$$DEMO_MANAGER_PASSWORD" >/dev/null; \
	kubectl delete job diabetes-saas-demo -n data --ignore-not-found >/dev/null 2>&1 || true; \
	sed 's/:1\.0\.0/:$(IMAGE_TAG)/g' k8s/seed-demo-job.yaml | kubectl apply -f - >/dev/null; \
	kubectl wait --for=condition=complete job/diabetes-saas-demo -n data --timeout=180s >/dev/null; \
	DEVICE_ARGS=$$(kubectl logs job/diabetes-saas-demo -n data 2>/dev/null | sed -n 's/.*DEVICE_KEY \([^ ]*\) \([^ ]*\).*/--from-literal=\1=\2/p'); \
	if [ -n "$$DEVICE_ARGS" ]; then \
	  kubectl delete secret device-keys -n data --ignore-not-found >/dev/null 2>&1 || true; \
	  kubectl create secret generic device-keys -n data $$DEVICE_ARGS >/dev/null; \
	  echo "[✓] Secret device-keys creato con $$(echo "$$DEVICE_ARGS" | wc -l) chiavi dispositivo (N1)."; \
	else \
	  echo "[!] Nessuna chiave dispositivo nei log del Job (DB già popolato?):"; \
	  echo "    le chiavi esistenti non sono recuperabili (in DB resta solo l'hash SHA-256)."; \
	  echo "    Rigenerane una con 'python3 -m saas_app.device_cli create --patient <CODICE>' eseguito con il ruolo"; \
	  echo "    saas_migrator (MIGRATOR_DATABASE_URL del Secret migrator-secrets, come il Job di seed)."; \
	fi; \
	echo "[✓] Credenziali demo appena generate (non sono nel repository):"; \
	echo "  pazienti: $$DEMO_PATIENT_PASSWORD"; \
	echo "  medici:   $$DEMO_DOCTOR_PASSWORD"; \
	echo "  manager:  $$DEMO_MANAGER_PASSWORD"

# 8. TEST MANUALE CON CURL:
# Verifica il portale pubblico HTTPS (Frontend + SaaS API) e l'isolamento dell'Ingress (no /predict pubblico)
test-endpoint:
	@echo "[+] Verifica redirect HTTP -> HTTPS (308):"
	curl -s -o /dev/null -w "HTTP / -> %{http_code}\n" http://localhost/
	@echo "[+] Verifica che /predict e /metrics NON siano esposti pubblicamente sull'Ingress (atteso 404):"
	curl -s -k -o /dev/null -w "HTTPS /predict -> %{http_code}\n" https://localhost/predict
	curl -s -k -o /dev/null -w "HTTPS /metrics -> %{http_code}\n" https://localhost/metrics
	@echo "[+] Test SaaS Health & Ready via HTTPS:"
	curl -s -k -i https://localhost/api/health
	@echo "\n"
	curl -s -k -i https://localhost/api/ready
	@echo "\n"

# 9. SIMULAZIONE SENSORE CGM (Continuous Glucose Monitor):
# Esegue lo script di replay temporale dal dataset OhioT1DM in modalità in-process (--local)
simulate-cgm:
	$(PYTHON) scripts/simulate_cgm_patient.py --local --patient $(PATIENT) --steps 15 --delay 0.3

# 9b. INGESTIONE CGM VERSO IL CLUSTER (endpoint interno: serve il port-forward):
# Legge la chiave del dispositivo dal Secret `device-keys` creato dal Job di seed (N1)
# e invia i campioni attraverso il gateway, come un dispositivo reale (/api/cgm/ingest).
simulate-cgm-ingest:
	@KEY=$$(kubectl get secret device-keys -n data -o jsonpath='{.data.patient_$(PATIENT)}' 2>/dev/null | base64 -d); \
	if [ -z "$$KEY" ]; then \
	  echo "[-] Chiave del paziente $(PATIENT) assente nel Secret device-keys."; \
	  echo "    Esegui prima 'make seed-demo' e verifica con: kubectl get secret device-keys -n data"; \
	  exit 1; \
	fi; \
	$(PYTHON) scripts/simulate_cgm_patient.py --ingest --endpoint https://localhost --insecure \
	  --patient $(PATIENT) --steps 10 --delay 0.3 --device-key "$$KEY"

# 10. STRESS TEST CON WRK:
# Esegue lo stress test contro il servizio ML interno (non esposto pubblicamente)
stress-test:
	./scripts/run_stress_test.sh internal 30s 4 100

# 10b. RETRAINING IN-CLUSTER (Training Zone Champion/Challenger):
retrain:
	@bash -euo pipefail -c '\
	  mkdir -p evidence/audit_reports; \
	  REPORT="evidence/audit_reports/retrain_$$(date -u +%Y%m%d-%H%M%SZ).txt"; \
	  kubectl delete job diabetes-model-trainer-manual -n training --ignore-not-found >/dev/null; \
	  kubectl create job -n training --from=cronjob/diabetes-model-trainer diabetes-model-trainer-manual >/dev/null; \
	  for i in $$(seq 1 240); do \
	    STATE=$$(kubectl get job diabetes-model-trainer-manual -n training -o jsonpath="{.status.conditions[?(@.status==\"True\")].type}"); \
	    case "$$STATE" in *Complete*|*Failed*) break;; esac; sleep 5; \
	  done; \
	  echo "Stato del job: $${STATE:-timeout dopo 20 minuti}"; \
	  { \
	    echo "=== Model Retrain & Champion/Challenger Report (V3/V4) ==="; \
	    echo "Date (UTC): $$(date -u +%Y-%m-%dT%H:%M:%SZ)"; \
	    echo "Command: kubectl create job -n training --from=cronjob/diabetes-model-trainer diabetes-model-trainer-manual"; \
	    echo "--- ML Deployment After Job ---"; \
	    kubectl get deployment diabetes-forecasting-api -n app -o wide; \
	    echo "--- Trainer Job Logs ---"; \
	    kubectl logs job/diabetes-model-trainer-manual -n training; \
	    echo "--- Versione pubblicata (esito del gate) ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo show; \
	  } | tee "$$REPORT"; \
	  echo "[✓] Report retraining salvato in $$REPORT"; \
	  case "$$STATE" in *Complete*) ;; *) echo "[-] Job di retraining non completato: vedi il report." >&2; exit 1;; esac'

# 10c. VERSIONI DEL MODELLO E ROLLBACK (Model Repository):
# Il rollback è un'azione dell'operatore con accesso al cluster: gira dentro il pod del
# repository, riverifica hash e firma della versione e sposta il puntatore della versione
# attiva. Poi il rolling update dei pod di predizione carica la versione ripristinata.
model-versions:
	kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo versions

# Ultimi report del controllo settimanale di qualità del Champion (stato ok, alert o dati insufficienti).
model-reports:
	kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo reports

# Metriche ed esito del gate di una versione (default: la più recente, oppure MODEL_VERSION=x.y.z).
model-show:
	kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo show $(MODEL_VERSION)

# Promozione: l'amministratore mette in servizio la versione pubblicata dal retraining
# (per default la più recente, oppure MODEL_VERSION=x.y.z), dopo aver letto il report di
# `make retrain` o `make model-show`. Hash e firma vengono riverificati prima del cambio.
# Una versione che non ha superato il gate richiede FORCE=1 e REASON="motivazione",
# che restano nel registro del repository. La motivazione passa come variabile d'ambiente,
# non dentro il comando, così virgolette o caratteri speciali non lo alterano.
model-promote: export PROMOTE_REASON = $(REASON)
model-promote:
	@bash -euo pipefail -c '\
	  mkdir -p evidence/audit_reports; \
	  REPORT="evidence/audit_reports/model_promote_$$(date -u +%Y%m%d-%H%M%SZ).txt"; \
	  { \
	    echo "=== Model Promotion Report ==="; \
	    echo "Date (UTC): $$(date -u +%Y-%m-%dT%H:%M:%SZ)"; \
	    if [ "$(FORCE)" = "1" ]; then \
	      kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo promote $(if $(MODEL_VERSION),--to $(MODEL_VERSION)) --force --reason "$$PROMOTE_REASON"; \
	    else \
	      kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo promote $(if $(MODEL_VERSION),--to $(MODEL_VERSION)); \
	    fi; \
	    kubectl rollout restart deployment/diabetes-forecasting-api -n app; \
	    kubectl rollout status deployment/diabetes-forecasting-api -n app --timeout=180s; \
	    echo "--- Versioni nel repository ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo versions; \
	    echo "--- Registro ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo history; \
	  } | tee "$$REPORT"; \
	  echo "[✓] Report promozione salvato in $$REPORT"'

model-rollback:
	@bash -euo pipefail -c '\
	  mkdir -p evidence/audit_reports; \
	  REPORT="evidence/audit_reports/model_rollback_$$(date -u +%Y%m%d-%H%M%SZ).txt"; \
	  { \
	    echo "=== Model Rollback Report ==="; \
	    echo "Date (UTC): $$(date -u +%Y-%m-%dT%H:%M:%SZ)"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo rollback $(if $(MODEL_VERSION),--to $(MODEL_VERSION)); \
	    kubectl rollout restart deployment/diabetes-forecasting-api -n app; \
	    kubectl rollout status deployment/diabetes-forecasting-api -n app --timeout=180s; \
	    echo "--- Versioni nel repository ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo versions; \
	    echo "--- Registro ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo history; \
	  } | tee "$$REPORT"; \
	  echo "[✓] Report rollback salvato in $$REPORT"'

# 11. OSSERVABILITÀ DEI LOG:
logs:
	kubectl logs -A -l 'app in (diabetes-forecasting-api,diabetes-iam-api,diabetes-patient-api,diabetes-doctor-api,diabetes-manager-api,diabetes-ingest-api,diabetes-ingestion-worker,diabetes-model-repo,diabetes-frontend,diabetes-sla-monitor)' -f --prefix --max-log-requests=25

# 11. AVVIO/ARRESTO/PULIZIA DEL CLUSTER:
# Avvia manualmente i container nodo KinD esistenti (nessun avvio automatico al boot del PC).
cluster-start:
	@bash -euo pipefail -c '\
	  NODES=$$(kind get nodes --name $(CLUSTER_NAME) 2>/dev/null); \
	  if [ -z "$$NODES" ]; then echo "[-] Nessun cluster '\''$(CLUSTER_NAME)'\'' trovato. Esegui '\''make deploy'\''." >&2; exit 1; fi; \
	  docker update --restart=no $$NODES >/dev/null; \
	  docker start $$NODES >/dev/null; \
	  for _i in $$(seq 1 30); do \
	    if kubectl get --raw=/readyz >/dev/null 2>&1 && kubectl auth can-i get clusters.postgresql.cnpg.io -n data >/dev/null 2>&1; then break; fi; \
	    sleep 2; \
	  done; \
	  kubectl wait --for=condition=Ready nodes --all --timeout=120s; \
	  kubectl wait --namespace nginx-ingress --for=condition=ready pod --selector=app.kubernetes.io/name=nginx-ingress --timeout=120s; \
	  kubectl wait --for=condition=Ready cluster/diabetes-pg -n data --timeout=180s; \
	  kubectl wait --for=condition=Available -n identity deployment/diabetes-redis-identity deployment/diabetes-iam-api --timeout=180s; \
	  kubectl wait --for=condition=Available -n data deployment/diabetes-model-repo --timeout=180s; \
	  kubectl wait --for=condition=Available -n app deployment/diabetes-redis-queue deployment/diabetes-forecasting-api deployment/diabetes-patient-api deployment/diabetes-doctor-api deployment/diabetes-manager-api deployment/diabetes-ingestion-worker --timeout=180s; \
	  kubectl wait --for=condition=Available -n dmz deployment/diabetes-ingest-api deployment/diabetes-frontend --timeout=180s; \
	  kubectl wait --for=condition=Available -n monitoring deployment/diabetes-sla-monitor --timeout=180s; \
	  echo "[✓] Cluster '\''$(CLUSTER_NAME)'\'' avviato e pronto (tutti i servizi Ready)."'

# Ferma i container nodo KinD senza eliminare dati, PVC o segreti (disabilita restart automatico al boot).
cluster-stop:
	@NODES=$$(kind get nodes --name $(CLUSTER_NAME) 2>/dev/null); \
	if [ -z "$$NODES" ]; then echo "[!] Nessun nodo trovato per '$(CLUSTER_NAME)'."; exit 0; fi; \
	docker update --restart=no $$NODES >/dev/null; \
	docker stop $$NODES >/dev/null; \
	echo "[✓] Cluster '$(CLUSTER_NAME)' fermato (0 CPU/RAM; riavviabile con 'make cluster-start')."

# Elimina il cluster KinD e cancella tutti i container, nodi e volumi temporanei creati
cluster-down:
	kind delete cluster --name $(CLUSTER_NAME)

# 12. PULIZIA ARTEFATTI TEMPORANEI:
# Rimuove cache bytecode Python, directory temporanee pytest e file effimeri di test
clean:
	@echo "[+] Pulizia cache Python e file temporanei..."
	rm -rf .pytest_cache __pycache__ app/__pycache__ tests/__pycache__ model/__pycache__
