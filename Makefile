# FILE: Makefile
# PURPOSE: Automation hub and single interface for all the exam commands.

# .PHONY: tells Make that the listed names are NOT files on disk but targets to always run.
# Without .PHONY, a directory with the same name as a target would stop it from running.
.PHONY: help env env-cpu-minimal env-cpu-train train retrain model-versions model-reports model-show model-promote model-rollback test test-pg build scan cluster-up cluster-start cluster-stop deploy reset verify-netpol verify-db-roles verify-cluster-security verify-backup seed-demo test-endpoint simulate-cgm simulate-cgm-ingest stress-test cluster-down logs clean

# VARIABLES:
# ?= means "assign this value if the variable has not already been defined externally".
CLUSTER_NAME ?= scc-cluster
IMAGE_TAG ?= 1.0.0
IMAGE_NAME ?= diabetes-api:$(IMAGE_TAG)
SAAS_IMAGE_NAME ?= diabetes-saas-api:$(IMAGE_TAG)
FRONTEND_IMAGE_NAME ?= diabetes-frontend:$(IMAGE_TAG)
TRAINER_IMAGE_NAME ?= diabetes-trainer:$(IMAGE_TAG)

# OhioT1DM patient used by the simulator and by the ingestion targets.
PATIENT ?= 591

# Automatic detection of the Python and Pytest executables in the active virtual environment (venv/)
# If venv/bin/python3 exists it uses the virtualenv one, otherwise the system interpreter.
PYTHON ?= $(shell if [ -f venv/bin/python3 ]; then echo "venv/bin/python3"; else echo "python3"; fi)
PYTEST ?= $(shell if [ -f venv/bin/pytest ]; then echo "venv/bin/pytest"; else echo "pytest"; fi)

# DEFAULT TARGET (run by typing just 'make' without arguments):
# Shows the interactive guide with all available commands.
help:
	@echo "Commands available in the Secure Cloud Computing project:"
	@echo "  make env              - Creates/activates the project venv (CPU PyTorch, like env-cpu-train)"
	@echo "  make env-cpu-minimal  - Creates/activates a minimal venv: runtime, deploy and tests (~100MB)"
	@echo "  make env-cpu-train    - Creates/activates a venv with CPU PyTorch to retrain offline"
	@echo "  make train            - Runs the offline training and generates the model.onnx artifact"
	@echo "  make retrain          - Starts the Champion/Challenger Job: publishes the Challenger with the gate outcome, without putting it in service"
	@echo "  make model-versions   - Lists the model versions: in service (*) and awaiting promotion (?)"
	@echo "  make model-show       - Metrics and gate outcome of the most recent version (or MODEL_VERSION=x.y.z)"
	@echo "  make model-reports    - Latest reports of the weekly Champion quality check"
	@echo "  make model-promote    - Puts the published version (or MODEL_VERSION=x.y.z) in service and restarts the ML pods;"
	@echo "                          if it did not pass the gate it needs FORCE=1 REASON=\"reason\""
	@echo "  make model-rollback   - Restores the previous version (or MODEL_VERSION=x.y.z) and restarts the ML pods"
	@echo "  make test             - Runs the automated test suite with pytest"
	@echo "  make test-pg          - Runs the real PostgreSQL 18 security tests (roles, views, triggers)"
	@echo "  make build            - Builds the non-root multi-stage Docker images (Step C; DOCKER_BUILD_FLAGS=--no-cache to skip the cache)"
	@echo "  make scan             - Runs Docker Scout on CVE vulnerabilities (Steps D, E)"
	@echo "  make cluster-up       - Creates the KinD cluster (1 master + 2 workers) with F5 NGINX Ingress (Step F)"
	@echo "  make cluster-start    - Starts the previously stopped KinD nodes"
	@echo "  make cluster-stop     - Stops the KinD nodes without destroying data/state (0 CPU/RAM)"
	@echo "  make deploy           - Repeatable deploy: creates the cluster if missing, keeps data and secrets"
	@echo "  make reset            - DESTRUCTIVE: deletes the cluster and its data, then runs make deploy"
	@echo "  make verify-netpol    - Assertive check of the NetworkPolicy enforcement (P4)"
	@echo "  make verify-db-roles  - Assertive check on the cluster of the PostgreSQL roles and permissions"
	@echo "  make verify-cluster-security - Secrets encrypted in etcd, audit log, Pod Security and quotas"
	@echo "  make verify-backup    - Assertive check of the X25519+AES-GCM encrypted backup and restore"
	@echo "  make seed-demo        - (OPT-IN) Loads demo data with random passwords and prints them"
	@echo "  make test-endpoint    - Sends test curl requests (/health and /predict)"
	@echo "  make simulate-cgm     - Simulates the continuous CGM sensor stream from the dataset"
	@echo "  make simulate-cgm-ingest - CGM ingestion towards the cluster (port-forward + device key)"
	@echo "  make stress-test      - Runs the wrk stress test with automatic SLA validation (Step G)"
	@echo "  make logs             - Shows the aggregated logs of the application pods"
	@echo "  make clean            - Removes Python caches, temporary files and test logs"
	@echo "  make cluster-down     - Destroys the KinD cluster, freeing the computer's resources"

# 1. PYTHON VIRTUAL ENVIRONMENTS (CPU only: the model is already trained and included in the repo).
# The host prerequisites (Docker, KinD, kubectl, wrk, jq, Python 3.14) are listed in the README.
env:
	./scripts/setup_env.sh cpu-train

env-cpu-minimal:
	./scripts/setup_env.sh cpu-minimal

env-cpu-train:
	./scripts/setup_env.sh cpu-train

# 2. OFFLINE TRAINING: runs the Python script that trains the LSTM and exports model.onnx
train:
	PYTHONPATH=. $(PYTHON) model/train_lstm.py

# 3. AUTOMATED TESTS: runs pytest with the -v flag (verbose: prints the name and outcome of each test)
test:
	$(PYTEST) tests/ -v

# 3b. REAL POSTGRESQL 18 INTEGRATION TESTS (V5):
# Starts an ephemeral PostgreSQL 18 container (the same major version as the server in k8s/postgres-ha.yaml),
# applies Alembic and checks roles, privileges, views and triggers.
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

# 4. DOCKER BUILD: builds the non-root multi-stage images (UID 10001 / 101).
# A single image (Dockerfile.saas) serves IAM, patient, doctor, Manager, Ingest, Worker, ModelRepo and Seed:
# each one differs only by SERVICE_MODE or start command in the manifests (P7).
# Dockerfile.trainer isolates CPU PyTorch + ONNX in the Training Zone only.
# DOCKER_BUILD_FLAGS is empty by default: the Docker cache is reused. With the base pinned by
# digest, the 'apt-get upgrade'/'apk upgrade' layer does NOT update by itself between builds;
# to download new patches run 'make build DOCKER_BUILD_FLAGS=--no-cache' (or change the digest).
DOCKER_BUILD_FLAGS ?=
build:
	docker build $(DOCKER_BUILD_FLAGS) -t $(IMAGE_NAME) -f docker/Dockerfile .
	docker build $(DOCKER_BUILD_FLAGS) -t $(SAAS_IMAGE_NAME) -f docker/Dockerfile.saas .
	docker build $(DOCKER_BUILD_FLAGS) -t $(FRONTEND_IMAGE_NAME) -f docker/Dockerfile.frontend .
	docker build $(DOCKER_BUILD_FLAGS) -t $(TRAINER_IMAGE_NAME) -f docker/Dockerfile.trainer .

# 5. SECURITY AUDIT (DOCKER SCOUT):
# Saves the raw output in evidence/audit_reports/scout_<date>.txt with command, date and image versions.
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
	  echo "[✓] Raw Docker Scout output saved in $$REPORT"'

# 6. KIND CLUSTER CREATION:
# Creates the multi-node cluster and installs the F5 NGINX Ingress controller from the vendored manifest.
# It downloads nothing from the Internet at runtime: it uses k8s/vendor/nginx-ingress-f5-v5.8.1.yaml
# with the 5.8.1-alpine image pinned by digest. -enable-snippets=false and server-tokens=false
# are preconfigured in the manifest (helm template with KinD values).
# Requires a running Docker and the kind/kubectl/sha256sum commands in the PATH.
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
	  echo "[-] -enable-snippets=false not found in the Deployment args." >&2; \
	  exit 1; \
	fi; \
	SERVER_TOKENS=$$(kubectl get cm nginx-ingress -n nginx-ingress -o jsonpath='{.data.server-tokens}' 2>/dev/null); \
	if [ "$$SERVER_TOKENS" != "false" ]; then \
	  echo "[-] server-tokens=false expected, found '$${SERVER_TOKENS:-empty}'." >&2; \
	  exit 1; \
	fi; \
	echo "[✓] F5 hardening verified: -enable-snippets=false, server-tokens=false."

# 7. REPEATABLE DEPLOYMENT:
# deploy_k8s.sh creates the KinD cluster only if it is missing and keeps data, secrets and keys.
deploy:
	CLUSTER_NAME=$(CLUSTER_NAME) IMAGE_TAG=$(IMAGE_TAG) ./scripts/deploy_k8s.sh

# Start from a clean state: deletes the cluster (database, volumes, Secrets and keys)
# and recreates it with make deploy. It asks for confirmation; for scripts: make reset CONFIRM=yes
reset:
	@if [ "$(CONFIRM)" != "yes" ]; then 	  echo "WARNING: the cluster '$(CLUSTER_NAME)' will be deleted together with database, volumes, Secrets and keys."; 	  printf "Type 'reset' to confirm: "; read ANSWER; 	  if [ "$$ANSWER" != "reset" ]; then echo "Cancelled."; exit 1; fi; 	fi
	kind delete cluster --name $(CLUSTER_NAME)
	$(MAKE) deploy

# 7b. NETWORKPOLICY ENFORCEMENT CHECK (P4):
# Runs the assertive script: it fails (exit 1) if the policies are not enforced by the CNI.
# The raw output is saved in evidence/audit_reports/netpol_<date>.txt.
verify-netpol:
	./scripts/verify_netpol.sh

verify-db-roles:
	./scripts/verify_db_roles.sh

verify-cluster-security:
	./scripts/verify_cluster_security.sh

verify-backup:
	./scripts/verify_backup.sh

# OPT-IN demo seed: generates random passwords and loads the data with those passwords.
# The seed is idempotent: on an empty database it inserts the demo accounts with the generated
# passwords; on an already seeded database it changes nothing. The credentials are never
# present in the repo or in the deploy script.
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
	  echo "[✓] Secret device-keys created with $$(echo "$$DEVICE_ARGS" | wc -l) device keys (N1)."; \
	else \
	  echo "[!] No device key in the Job logs (DB already populated?):"; \
	  echo "    the existing keys cannot be recovered (the DB keeps only the SHA-256 hash)."; \
	  echo "    Regenerate one with 'python3 -m saas_app.device_cli create --patient <CODE>' run with the"; \
	  echo "    saas_migrator role (MIGRATOR_DATABASE_URL of the migrator-secrets Secret, like the seed Job)."; \
	fi; \
	echo "[✓] Demo credentials just generated (they are not in the repository):"; \
	echo "  patients: $$DEMO_PATIENT_PASSWORD"; \
	echo "  doctors:  $$DEMO_DOCTOR_PASSWORD"; \
	echo "  manager:  $$DEMO_MANAGER_PASSWORD"

# 8. MANUAL TEST WITH CURL:
# Checks the public HTTPS portal (Frontend + SaaS API) and the Ingress isolation (no public /predict)
test-endpoint:
	@echo "[+] Checking the HTTP -> HTTPS redirect (308):"
	curl -s -o /dev/null -w "HTTP / -> %{http_code}\n" http://localhost/
	@echo "[+] Checking that /predict and /metrics are NOT publicly exposed on the Ingress (expected 404):"
	curl -s -k -o /dev/null -w "HTTPS /predict -> %{http_code}\n" https://localhost/predict
	curl -s -k -o /dev/null -w "HTTPS /metrics -> %{http_code}\n" https://localhost/metrics
	@echo "[+] Test SaaS Health & Ready via HTTPS:"
	curl -s -k -i https://localhost/api/health
	@echo "\n"
	curl -s -k -i https://localhost/api/ready
	@echo "\n"

# 9. CGM SENSOR SIMULATION (Continuous Glucose Monitor):
# Runs the time replay script from the OhioT1DM dataset in in-process mode (--local)
simulate-cgm:
	$(PYTHON) scripts/simulate_cgm_patient.py --local --patient $(PATIENT) --steps 15 --delay 0.3

# 9b. CGM INGESTION TOWARDS THE CLUSTER (internal endpoint: the port-forward is needed):
# Reads the device key from the `device-keys` Secret created by the seed Job (N1)
# and sends the samples through the gateway, like a real device (/api/cgm/ingest).
simulate-cgm-ingest:
	@KEY=$$(kubectl get secret device-keys -n data -o jsonpath='{.data.patient_$(PATIENT)}' 2>/dev/null | base64 -d); \
	if [ -z "$$KEY" ]; then \
	  echo "[-] Key of patient $(PATIENT) missing from the device-keys Secret."; \
	  echo "    Run 'make seed-demo' first and check with: kubectl get secret device-keys -n data"; \
	  exit 1; \
	fi; \
	$(PYTHON) scripts/simulate_cgm_patient.py --ingest --endpoint https://localhost --insecure \
	  --patient $(PATIENT) --steps 10 --delay 0.3 --device-key "$$KEY"

# 10. STRESS TEST WITH WRK:
# Runs the stress test against the internal ML service (not publicly exposed)
stress-test:
	./scripts/run_stress_test.sh internal 30s 4 100

# 10b. IN-CLUSTER RETRAINING (Champion/Challenger Training Zone):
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
	  echo "Job state: $${STATE:-timeout after 20 minutes}"; \
	  { \
	    echo "=== Model Retrain & Champion/Challenger Report (V3/V4) ==="; \
	    echo "Date (UTC): $$(date -u +%Y-%m-%dT%H:%M:%SZ)"; \
	    echo "Command: kubectl create job -n training --from=cronjob/diabetes-model-trainer diabetes-model-trainer-manual"; \
	    echo "--- ML Deployment After Job ---"; \
	    kubectl get deployment diabetes-forecasting-api -n app -o wide; \
	    echo "--- Trainer Job Logs ---"; \
	    kubectl logs job/diabetes-model-trainer-manual -n training; \
	    echo "--- Published version (gate outcome) ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo show; \
	  } | tee "$$REPORT"; \
	  echo "[✓] Retraining report saved in $$REPORT"; \
	  case "$$STATE" in *Complete*) ;; *) echo "[-] Retraining job not completed: see the report." >&2; exit 1;; esac'

# 10c. MODEL VERSIONS AND ROLLBACK (Model Repository):
# Rollback is an action of the operator with cluster access: it runs inside the repository
# pod, re-verifies hash and signature of the version and moves the pointer of the active
# version. Then the rolling update of the prediction pods loads the restored version.
model-versions:
	kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo versions

# Latest reports of the weekly Champion quality check (status ok, alert or insufficient data).
model-reports:
	kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo reports

# Metrics and gate outcome of a version (default: the most recent one, or MODEL_VERSION=x.y.z).
model-show:
	kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo show $(MODEL_VERSION)

# Promotion: the administrator puts in service the version published by retraining
# (by default the most recent one, or MODEL_VERSION=x.y.z), after reading the report of
# `make retrain` or `make model-show`. Hash and signature are re-verified before the switch.
# A version that did not pass the gate needs FORCE=1 and REASON="reason",
# which stay in the repository log. The reason is passed as an environment variable,
# not inside the command, so quotes or special characters cannot alter it.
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
	    echo "--- Versions in the repository ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo versions; \
	    echo "--- Log ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo history; \
	  } | tee "$$REPORT"; \
	  echo "[✓] Promotion report saved in $$REPORT"'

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
	    echo "--- Versions in the repository ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo versions; \
	    echo "--- Log ---"; \
	    kubectl exec -n data deploy/diabetes-model-repo -- python -m saas_app.model_repo history; \
	  } | tee "$$REPORT"; \
	  echo "[✓] Rollback report saved in $$REPORT"'

# 11. LOG OBSERVABILITY:
logs:
	kubectl logs -A -l 'app in (diabetes-forecasting-api,diabetes-iam-api,diabetes-patient-api,diabetes-doctor-api,diabetes-manager-api,diabetes-ingest-api,diabetes-ingestion-worker,diabetes-model-repo,diabetes-frontend,diabetes-sla-monitor)' -f --prefix --max-log-requests=25

# 11. CLUSTER START/STOP/CLEANUP:
# Starts the existing KinD node containers by hand (no automatic start when the PC boots).
cluster-start:
	@bash -euo pipefail -c '\
	  NODES=$$(kind get nodes --name $(CLUSTER_NAME) 2>/dev/null); \
	  if [ -z "$$NODES" ]; then echo "[-] No cluster '\''$(CLUSTER_NAME)'\'' found. Run '\''make deploy'\''." >&2; exit 1; fi; \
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
	  echo "[✓] Cluster '\''$(CLUSTER_NAME)'\'' started and ready (all services Ready)."'

# Stops the KinD node containers without deleting data, PVCs or secrets (disables automatic restart at boot).
cluster-stop:
	@NODES=$$(kind get nodes --name $(CLUSTER_NAME) 2>/dev/null); \
	if [ -z "$$NODES" ]; then echo "[!] No node found for '$(CLUSTER_NAME)'."; exit 0; fi; \
	docker update --restart=no $$NODES >/dev/null; \
	docker stop $$NODES >/dev/null; \
	echo "[✓] Cluster '$(CLUSTER_NAME)' stopped (0 CPU/RAM; restart it with 'make cluster-start')."

# Deletes the KinD cluster and removes all the containers, nodes and temporary volumes created
cluster-down:
	kind delete cluster --name $(CLUSTER_NAME)

# 12. TEMPORARY ARTIFACT CLEANUP:
# Removes Python bytecode caches, pytest temporary directories and ephemeral test files
clean:
	@echo "[+] Cleaning Python caches and temporary files..."
	rm -rf .pytest_cache __pycache__ app/__pycache__ tests/__pycache__ model/__pycache__
