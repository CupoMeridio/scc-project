# Secure Cloud Computing - ML Serving SaaS on Kubernetes

**Language:** **English** | [Italiano](README.it.md)

[![Kubernetes](https://img.shields.io/badge/Kubernetes-KinD_v0.33_·_k8s_1.34-blue.svg)](https://kubernetes.io/)
[![NGINX](https://img.shields.io/badge/Gateway-F5_NGINX_Ingress_5.8.1--alpine-green.svg)](https://docs.nginx.com/nginx-ingress-controller/)
[![Container Hardening](https://img.shields.io/badge/Security-Non--Root_UID_10001-blue.svg)](docker/Dockerfile)
[![FastAPI](https://img.shields.io/badge/Framework-FastAPI_%2B_ONNX-teal.svg)](https://fastapi.tiangolo.com/)
[![Cross-Platform](https://img.shields.io/badge/Platform-Linux_%7C_macOS_%7C_Windows-orange.svg)](README.md)

---

## 1. Project Overview & Clinical Context

> **[Consult the official project assignment PDF](docs/traccia.pdf)** for complete academic criteria and submission guidelines.

### Assigned Track: Option 1 — Type 1 Diabetes

The assignment asks for *forecasting the insulin intake for patients affected by Type 1 diabetes* (time series forecasting). This project implements that track on the real OhioT1DM dataset with one deliberate, safety-driven interpretation:

- **What the model predicts:** glucose 30 minutes ahead, $G(t+6)$, and its clinical risk class (7 bands). Insulin is used as an input: the insulin delivered so far and the insulin scheduled for the next 30 minutes ($I(t+1..t+6)$, from the patient's insulin profile).
- **What it does not do:** it never suggests an insulin dose. As clarified by the instructor, pharmacological insulin dosing is strictly the physician's responsibility, so the SaaS acts as an Early Warning System for imminent hypo- and hyperglycaemia.
- **What the patient enters:** only the carbohydrates of a meal; glucose readings come from the CGM sensor, simulated in this demo by replaying the dataset.

### System Architecture: Zone Separation & Least Privilege (`attach/arch.pdf`)

```text
Browser / Client (Patient, Diabetologist, Center Manager)
        ↓ Mandatory HTTPS (308 redirect from HTTP)
Ingress NGINX (Gateway: TLS, Rate Limiting, Path-Based Routing)
   ├── "/"                     ──▶ Frontend (2 non-root NGINX replicas, static HTML/CSS/JS + local Chart.js)
   ├── "/api/auth/*"           ──▶ IAM Zone (`diabetes-iam-api`, 2 replicas, role `saas_iam`, Ed25519 signing)
   ├── "/api/patient/*"        ──▶ Patient service (`diabetes-patient-api`, 2–4 replicas via HPA, role `saas_patient`, no names/emails)
   │                                  ├──▶ Local EdDSA JWT verify + identity store `redis-identity` (`revocation_ro`, TLS)
   │                                  └──▶ ML Inference (`diabetes-forecasting-service`, 3–6 replicas via HPA, HTTPS)
   ├── "/api/doctor/*"         ──▶ Doctor service (`diabetes-doctor-api`, 2 replicas, role `saas_doctor`)
   │                                  └──▶ IAM only for two-step patient provisioning (no route to the model)
   └── "/api/manager/*"        ──▶ Manager Zone (`diabetes-manager-api`, 2 replicas, role `saas_manager` on SQL Views)

Internal Only (NOT exposed by Ingress):
   ├── CGM Ingestion (`diabetes-ingest-service`, role `saas_ingest`) ──▶ Redis queue (`redis-queue`, TLS) ──▶ Worker (`saas_worker`) ──┐
   ├── PostgreSQL HA (CNPG Primary + Standby, `verify-full` + X25519/HKDF-SHA256/AES-256-GCM Encrypted `pg_dump`)          ◀┘
   └── Training Zone CronJob (`diabetes-model-trainer`, role `saas_trainer` on `v_training_cgm_series`)
          └── Champion/Challenger Gate ──▶ Model Repository (`diabetes-model-repo`, PVC + SHA-256 + Ed25519 manifest)
                                              └──▶ Fail-Closed Sync + Rolling Restart on `diabetes-forecasting-api`
```

The **Ingress NGINX** gateway exposes only the static portal (`/`) and separated API zones (`/api/auth/*`, `/api/patient/*`, `/api/doctor/*`, `/api/manager/*`) over mandatory HTTPS, and routes by role: before forwarding to the patient, doctor or manager service it asks the IAM to verify identity, account status and role (`auth-url` → `/api/auth/verify?role=…`, 30 s cache, fail-closed), so a patient never reaches the doctor or manager service (`ssl-redirect: "true"` + `force-ssl-redirect: "true"`, `backend-protocol: HTTPS`). Sessions use 15-minute access tokens and single-use refresh tokens rotated at every use (session at most 8 hours; a reused refresh token closes the whole session), passwords are hashed with Argon2id and doctors and the center manager log in with a TOTP second factor whose secret is encrypted (AES-256-GCM) with a key only the IAM holds. The patient, doctor and manager services verify **EdDSA (Ed25519)** JWTs locally and check `jti`/`pwdv` revocation against read-only **Redis ACL** (`revocation_ro` over `rediss://`); the Manager zone has zero network or credential access to IAM. Each zone is a Kubernetes **namespace** (`dmz`, `identity`, `app`, `data`, `training`, `monitoring`) with Pod Security `restricted`, a resource quota, no service account token mounted, and least-privilege **NetworkPolicies (`default-deny` + explicit allowlists naming namespace and label)**; each service has its own dedicated PostgreSQL role (`saas_iam`, `saas_patient`, `saas_doctor`, `saas_manager`, `saas_ingest`, `saas_worker`, `saas_trainer`, `saas_aggregator`, `saas_retention`): `saas_manager` reads only aggregated materialized views (`v_manager_*`, which hide any group of fewer than 5 patients and exclude test accounts), regenerated every 15 minutes by the aggregation CronJob whose `saas_aggregator` role has only the `MAINTAIN` privilege on them, and `saas_trainer` reads only pseudonymized series (`v_training_cgm_series` with SHA-256 + salt, only patients with consent). The doctor records the patient's consent at registration and its withdrawal; without consent the ingestion worker discards the samples, and a daily retention CronJob (`saas_retention`, which can only delete) erases data older than the retention period (`RETENTION_DAYS`, 365), all the data and the account of patients who withdrew consent, and expired tokens, recording each deletion in the audit log. The **Model Repository** keeps every validated model version on PVC (immutable `versions/<version>/`, an atomic active pointer and a publish/rollback log), serves the active Champion with SHA-256 + Ed25519 signature verification, keeps publishing and serving separate: the retraining CronJob (fine-tuning of the Champion, gate on RMSE, band accuracy and hypoglycemia detection) can only publish a signed version, with the gate outcome in the signed manifest; the version waits until an administrator reviews it and puts it into service (`make model-versions`, `make model-show`, `make model-promote`, `make model-rollback [MODEL_VERSION=x.y.z]`), and a version that failed the gate is promoted only with `FORCE=1 REASON="..."`, recorded in the repository log; the training zone has no Kubernetes permission and no route to the API server, and syncs **fail-closed** to the ML replicas (3–6 pods managed by Kubernetes `HorizontalPodAutoscaler`, spread across the workers with `topologySpreadConstraints`, and a `PDB`). Daily `pg_dump` backups use asymmetric authenticated encryption (**X25519 + HKDF-SHA256 + AES-256-GCM**, private key kept strictly outside the cluster). The API server encrypts the Secrets in etcd (secretbox, key in a file on the control node) and writes an audit log of who read a Secret, opened a shell or port-forward into a pod, or changed a workload. See [Architecture Alignment Map](evidence/mappa_architettura.md) for the full PDF correspondence table.

---

## 2. Exam Assignment Task Mapping (Tasks A – H)

The official project assignment defines 8 sequential tasks. The table below maps each academic task to its automated command and primary source files:

| Task | Official Requirement Description | Linux/macOS Command (Make) | Windows Command (PowerShell) | Key Source Files |
| :--- | :--- | :--- | :--- | :--- |
| **Task A** | Train an ML model offline | `make train` | `.\venv\Scripts\python.exe model/train_lstm.py` | [`model/train_lstm.py`](model/train_lstm.py) |
| **Task B** | Save final model & build Web App for inference | `make test` | `.\venv\Scripts\pytest.exe tests/ -v` | [`app/main.py`](app/main.py), [`app/schemas.py`](app/schemas.py) |
| **Task C** | Containerize the Web App and serve on Docker Desktop | `make build` | `docker build -t diabetes-api:1.0.0 -f docker/Dockerfile .` | [`docker/Dockerfile`](docker/Dockerfile), [`docker/Dockerfile.saas`](docker/Dockerfile.saas), [`docker/Dockerfile.frontend`](docker/Dockerfile.frontend) |
| **Task D & E** | Scan and patch CVE vulnerabilities using Docker Scout | `make scan` | `docker scout cves diabetes-api:1.0.0` (requires `docker login`) | [`evidence/report_sicurezza_immagini.md`](evidence/report_sicurezza_immagini.md) |
| **Task F** | Create a Kubernetes cluster with 1 control node and 2+ workers | `make cluster-up` | `.\scripts\deploy_k8s.ps1` | [`k8s/kind-config.yaml`](k8s/kind-config.yaml) |
| **Task G** | Benchmark `wrk` and automated SLA verification on Linux/macOS | `make stress-test-full` (complete path), `make stress-test` (model alone), `make fault-tests` | `.\scripts\run_stress_test.ps1 -TargetHost fullpath` | [`scripts/run_fullpath_stress.py`](scripts/run_fullpath_stress.py), [`scripts/test_meals.lua`](scripts/test_meals.lua), [`scripts/run_fault_tests.py`](scripts/run_fault_tests.py) |
| **Task H** | Deploy the final Web App on the Kubernetes cluster | `make deploy` | `.\scripts\deploy_k8s.ps1` | [`k8s/deployment.yaml`](k8s/deployment.yaml), [`k8s/ingress.yaml`](k8s/ingress.yaml) |

---

## 3. Step-by-Step Execution Guide (Quickstart)

### Technical System Prerequisites
Ensure the host environment satisfies the following minimum prerequisites prior to execution:
* **Tools:** Docker (Docker Desktop on macOS/Windows, Docker CE on Linux) with the **Docker Scout** CLI plugin, **KinD v0.33 or later** (required: nodes are pinned to Kubernetes 1.34 and kind 0.25 cannot create it), **kubectl**, **wrk**, **jq**, `make`, `git`, `curl`, and Python **3.14** with `venv` support (`python3.14` on Linux/macOS, `py -3.14` on Windows). Docker images already include Python 3.14.
* **Install them with your package manager**, for example:
  * **macOS (Homebrew):** `brew install python@3.14 kind kubectl wrk jq` and `brew install --cask docker`.
  * **Debian/Ubuntu:** `sudo apt install python3-venv wrk jq curl`, plus Docker CE from the [official Docker repository](https://docs.docker.com/engine/install/debian/), [kubectl](https://kubernetes.io/docs/tasks/tools/install-kubectl-linux/), [KinD](https://kind.sigs.k8s.io/docs/user/quick-start/#installation) and the [Docker Scout CLI](https://github.com/docker/scout-cli). Add your user to the `docker` group (`sudo usermod -aG docker $USER`, then `newgrp docker`).
  * **Windows (10/11):** Docker Desktop with the WSL2 backend, then `winget install Kubernetes.kubectl Kubernetes.kind` in PowerShell. `wrk` runs automatically inside a Docker container.
* **Kernel inotify limits:** with three kind nodes and dozens of pods the default (128 instances) runs out, and a restarted node cannot start kube-proxy (`too many open files`, a [known kind issue](https://kind.sigs.k8s.io/docs/user/known-issues/#pod-errors-due-to-too-many-open-files)). On Linux: `sudo sysctl fs.inotify.max_user_instances=512 fs.inotify.max_user_watches=524288`; on Docker Desktop: `docker run --rm --privileged alpine sysctl -w fs.inotify.max_user_instances=512 fs.inotify.max_user_watches=524288` (repeat it after every Docker Desktop restart).

---

### Dataset Provisioning (OhioT1DM)

The clinical dataset is **not** distributed with this repository and is **not** baked into any container image. The GitHub repository is public and OhioT1DM is released under a data-usage agreement that forbids redistribution.

* **Source:** the official OhioT1DM `GlucoseClassification` bundle, obtained under that agreement (12 patients, 24 CSV files).
* **Where to place it (local):** at the repository root, so the layout is `Diabetes/GlucoseClassification/<patient_code>/<patient_code>-ws-testing(t+30).csv` (and `-ws-training(t+30).csv`). This path is read directly by `make train` and `make simulate-cgm`.
* **How it reaches the seed Job (in-cluster):** [`k8s/kind-config.yaml`](k8s/kind-config.yaml) declares `extraMounts`, mapping the local `Diabetes/GlucoseClassification/` folder to `/mnt/ohiot1dm` on every KinD node. The demo seed Job ([`k8s/seed-demo-job.yaml`](k8s/seed-demo-job.yaml)) mounts that path read-only and reads it through the `DATASET_DIR` environment variable. `hostPath` volumes ignore `fsGroup`, so the CSV files must be world-readable (e.g. `chmod -R a+r Diabetes`).
* **Without the local folder:** `make train` cannot run and `make seed-demo` still creates the demo accounts but logs a warning and loads no CGM history.
* **What is simulated and how the splits are used (no training on the test set):**

  | Data | Used by | Enters the cluster? |
  |---|---|---|
  | `*-ws-training` CSVs (first 80% / last 20%) | `make train`: Champion training / validation | No |
  | `*-ws-testing`, first half (**replay**) | seed Job and `simulate_cgm_patient.py`: they replay it as the CGM sensor and insulin pump of each patient; the retraining CronJob then sees it as new patient data | Yes |
  | `*-ws-testing`, second half after an 18-row gap (**held-out**) | `make train`: `heldout_test_metrics`, the benchmark for the Champion and any retrained model | Never |

  The split is defined once in [`common/dataset_split.py`](common/dataset_split.py). Sensor and pump are simulated; meals in the seed are the real dataset meals, and their forecasts come from the deployed model.

---

### Option A: Complete Workflow on Debian 13

#### Step 1: System Tools
Install the tools listed under *Technical System Prerequisites* (Docker CE, Docker Scout, KinD, kubectl, wrk, jq, python3-venv).

#### Step 2: Python Virtual Environment
Creates the CPU environment under `.venvs/` with PyTorch for offline training (`make env-cpu-minimal` creates a lighter one without PyTorch, enough for tests and deployment):
```bash
make env-cpu-train
```

#### Step 3: Offline Model Training (Task A)
Executes neural network training and exports `model/model.onnx` along with SHA256 cryptographic metadata in `model/model_metadata.json`:
```bash
make train
```

#### Step 4: Automated Verification Suite (Task B)
Validates API contracts, clinical input shapes (13 glucose readings and 14 exogenous features), and rejection of invalid or NaN/Inf values:
```bash
make test
```

#### Step 5: Multi-Stage Docker Image Compilation & Security Audit (Tasks C, D, E)
Builds the non-root multi-stage image (UID 10001) and executes Docker Scout CVE vulnerability inspection:
```bash
make build
make scan
```

#### Step 6: Complete deployment (Tasks F + H)
The command builds the images, creates the 3-node KinD cluster if it does not exist, installs the NGINX Ingress Controller and deploys the application. It can be run again at any time: an existing cluster keeps its database, volumes, Secrets and keys, and only the images and manifests are updated. Secrets and keys are generated only at the first installation; certificates are renewed 30 days before they expire.
```bash
make deploy
```
To start again from a clean state, `make reset` asks for confirmation, **deletes the cluster and all its data** (database, volumes, Secrets, keys) and then runs `make deploy` (`make reset CONFIRM=yes` skips the confirmation).

`make cluster-up` remains available to demonstrate Task F separately.

#### Step 8: Endpoint Verification & HTTPS Web Portal
Verify public HTTPS endpoints, HTTP->HTTPS redirect, and internal ML isolation via CLI:
```bash
make test-endpoint
```
Access the web portal over HTTPS (with HttpOnly session cookies and server-side RBAC for Patient, Diabetologist, and Center Manager):
* **SaaS Web Portal (Login & Dashboards):** [https://localhost](https://localhost)
* **SaaS Health / Readiness:** [https://localhost/api/health](https://localhost/api/health) / [https://localhost/api/ready](https://localhost/api/ready)
* **Optional Demo Seed Job:** `make seed-demo` — generates random demo passwords and prints them once to the terminal. The seed Job applies them when it creates the demo accounts (the database must be empty). No demo credentials are stored in the repository or applied by `make deploy`. At the first login every account changes its temporary password; doctors and the center manager then activate the second factor (TOTP, QR shown once on `/mfa.html`, any authenticator app), optional for patients from the "Sicurezza" button.

#### Step 8b: CGM Sensor Stream Simulation (OhioT1DM Replay)
To run the in-process replay (no cluster needed):
```bash
make simulate-cgm
```
Devices send their samples through the gateway, like real CGM devices: `https://localhost/api/cgm/ingest` with the device token in the `Authorization: Bearer` header. Every transmission carries the readings of the last hour, so readings lost during a fault are stored with the next one (the worker ignores those already stored). The token is signed by the IAM, names the device and its patient and is valid for 24 hours; the device renews it on `/api/auth/device/renew` before the expiry. The ingestion endpoint checks only the signature and the expiry and reaches no database; the ingestion worker stores the samples only if the device is still associated with the patient and the patient's consent is active. The doctor receives the first token when registering the patient and can replace or revoke a lost device from the patient's page.
```bash
make device-token PATIENT=591          # token issued by the IAM inside its pod
make simulate-cgm-ingest PATIENT=591   # gets a token and sends the samples
```
On Windows, `scripts/simulate_cgm_ingest.ps1` performs the same flow (gets the token from the IAM and runs the simulator).

**SLA monitor.** The `diabetes-sla-monitor` Deployment (one replica) measures the service from the outside: every 30 s a test patient declares a meal through the gateway, every 5 minutes its simulated device sends samples, every 10 minutes it reads the Champion's latest quality report from the Model Repository. Measures go to `sla_measures` (role `saas_sla`: INSERT only) and appear in the manager dashboard (availability, p95/p99 over the last 24 h). Alerts are logged as `[ALERT]` (`kubectl logs deploy/diabetes-sla-monitor | grep ALERT`) and, if `ALERT_WEBHOOK_URL` is added to the `sla-monitor-secrets` Secret, posted to that webhook. Test accounts are excluded from the center statistics and from training data.

#### Step 9: Load Stress Testing & SLA Verification (Task G)
Executes the automated `wrk` benchmark pipeline to validate all SLA criteria established by the project specification (Throughput $\ge 83.33\text{ RPS}$, Latency $p99 \le 1000\text{ ms}$, Error Rate $< 0.5\%$, corresponding to $99.5\%$ availability):
```bash
make stress-test-full   # complete path of a meal declaration, the one the SLA refers to
make stress-test        # prediction service alone (capacity of the model)
make fault-tests        # fault tests with wrk running (CASES=pg-primary,queue for some of them)
```
The complete path (`scripts/run_fullpath_stress.py`) creates 1,000 test patients with the seed Job (password in the `stress-test-secrets` Secret), logs them in, and lets `wrk` declare meals with the cookie of one patient after the other (`scripts/test_meals.lua`, 88 requests/s on a fixed schedule, about 5.6 meals per patient per minute) while the device simulator (`scripts/stress_tools.py fleet`) sends 10,000 transmissions per minute, the worst case of the SLA. A two-minute warm-up raises the load in four steps, as the load of the day grows from the start of the service window, so that the autoscaler adds the replicas before the measured minute. The per-user and per-device limits stay active; only the per-address limits of the gateway and of the IAM login are raised during the test, because every request comes from one computer, and they are restored at the end. The fault tests (`scripts/run_fault_tests.py`) delete pods, the PostgreSQL primary and standby, the identity store and the queue, stop a worker and run a rolling update, each with `wrk` running, and measure the time to recovery against the SLA. Reports go to `evidence/audit_reports/`.

On Windows, `.\scripts\run_stress_test.ps1 -TargetHost fullpath` runs the same complete-path test; `wrk` runs from the `williamyeh/wrk` image with the host network (Docker Desktop: Settings > Resources > Network > Enable host networking).

#### Step 10: Aggregated Log Inspection & Cluster Teardown
* Real-time aggregated log streams across all 3 replicas can be inspected via:
  ```bash
  make logs
  ```
* Upon completion of testing activities, destroy the KinD cluster to release host memory:
  ```bash
  make cluster-down
  ```

---

### Option B: Complete Workflow on macOS (Docker Desktop + Homebrew)

#### Step 1: Install host tools
With Homebrew installed, install the prerequisites listed above (Docker Desktop, KinD, kubectl, `wrk`, `jq`, Python 3.14). Launch Docker Desktop and wait for its engine to become ready:
```bash
open -a Docker
docker info
```

#### Step 2: Configure Python and run tests
```bash
make env-cpu-train
make train
make test
```

#### Step 3: Build and deploy
Use the same Make commands as the Linux workflow to build, deploy on KinD (`make reset` to start from a clean cluster), and run the stress test:
```bash
make build
make scan
make deploy
make test-endpoint
make stress-test
```

---

### Option C: Complete Workflow on Windows (Docker Desktop + PowerShell)

#### Step 1: Tool Installation
Install the prerequisites listed above (Docker Desktop with WSL2, then KinD and kubectl via `winget`).

#### Step 2: Python Virtual Environment Setup
```powershell
.\scripts\setup_env.ps1 cpu-train
```

#### Step 3: Container Build & Docker Scout Audit
```powershell
docker build -t diabetes-api:1.0.0 -f docker/Dockerfile .
docker build -t diabetes-saas-api:1.0.0 -f docker/Dockerfile.saas .
docker build -t diabetes-frontend:1.0.0 -f docker/Dockerfile.frontend .
docker build -t diabetes-trainer:1.0.0 -f docker/Dockerfile.trainer .
docker scout quickview diabetes-api:1.0.0
docker scout cves diabetes-api:1.0.0
```

#### Step 4: Automated Deployment to KinD Cluster
The script creates the cluster if it does not exist and keeps the data, Secrets and keys of an existing one. With `-Reset` it asks for confirmation and **deletes the cluster and all its data** before deploying (`-Reset -Force` skips the confirmation).
```powershell
.\scripts\deploy_k8s.ps1
.\scripts\deploy_k8s.ps1 -Reset   # clean state
```
*(Creates the KinD cluster, loads `:1.0.0` images, deploys the F5 NGINX Ingress Controller 5.8.1-alpine, CloudNativePG HA, Redis, Alembic Seed Job, SaaS API, Worker, and Frontend)*.

#### Step 5: Endpoint Verification
```powershell
curl.exe -s -o NUL -w "%{http_code}\n" http://localhost/          # expected 308
curl.exe -s -k -o NUL -w "%{http_code}\n" https://localhost/predict  # expected 404 (internal only)
curl.exe -s -k https://localhost/api/health
curl.exe -s -k https://localhost/api/ready
```
Access [https://localhost](https://localhost) in a browser for the authenticated SaaS portal.

#### Step 6: Dockerized Stress Testing with `wrk`
```powershell
.\scripts\run_stress_test.ps1
```
By default (`-TargetHost internal`), the script opens a `kubectl port-forward` to the internal ML service, saves the raw output to `evidence/audit_reports/wrk_<timestamp>.txt`, and verifies throughput $\ge 83.33$ RPS, p99 latency $\le 1000$ ms, and error rate $\le 0.50\%$, exiting non-zero if any check fails.

---

## 4. Service Level Agreement (SLA) & Capacity Planning

The official assignment specifies the following service levels for Option 1:
- **Operating Uptime:** 6:00 AM to 10:00 PM daily, **7 days a week** (16 hours/day).
- **Customer Base:** Approximately **50,000 registered patients/users**.
- **Peak Load:** Up to **5,000 requests per minute** (as defined by the assignment; this does not mean 5,000 simultaneous requests).
- **Target Throughput:** $\frac{5000 \text{ req}}{60 \text{ s}} \approx \mathbf{83.33 \text{ RPS}}$ (Requests Per Second).
- **Response Time (Latency):** $\le \mathbf{1.0 \text{ second}}$ per request.
- **Required Availability:** $\ge \mathbf{99.5\%}$ of operating time. Over a month of 30 operating days (480 hours) this leaves an error budget of about **2.4 hours**; measured per single day (16 hours) it would be only 4.8 minutes, which a single 30-minute outage would already exceed. Availability is therefore assessed on a monthly window, which is the only one consistent with the 30-minute maximum outage.
- **Outage Tolerance:** Maximum single outage 30 minutes, average recovery time (MTTR) $\le \mathbf{3 \text{ minutes}}$.

### Key Engineering Decisions:
1. **FastAPI + Uvicorn + ONNX Runtime:**
   Exporting the neural graph from PyTorch to standard ONNX enables high-performance execution on CPU via ONNX Runtime C++, substantially reducing runtime memory overhead compared to bundling the full PyTorch training framework in production and ensuring response times well within the SLA target (< 1.0 s).
2. **Kubernetes Multi-Node Pod Resilience:**
   Distributing 3 pod replicas across 2 worker nodes using `podAntiAffinity` (preferred) enhances application fault tolerance. The PodDisruptionBudget (`minAvailable: 2`) protects against voluntary disruptions such as node drains (not against a pod being deleted or crashing), and RollingUpdate (`maxSurge: 1`, `maxUnavailable: 0`) replaces one instance at a time. These are designed to meet the 99.5% target; failover and rolling-update behaviour under load have not been measured yet (see [Architecture Alignment Map](evidence/mappa_architettura.md)).
3. **NGINX Ingress Perimeter Security & TLS Termination:**
   Acts as an edge reverse proxy providing per-IP Rate Limiting sized on the 83.33 RPS SLA (API: 10 RPS with 5x burst and 20 connections per IP; static portal: 20 RPS; `/api/auth/login`: 20 requests/min per IP with no burst), `429` responses (`limit-req-status-code`), and per-user limits in the application (120 requests/min per authenticated account, 6 meal declarations/min per patient, 12 login attempts/min per IP and, per account, an increasing delay after 5 consecutive failures (1 s doubling up to 15 min, not a lockout; a browser that already logged in with the account is exempt), counters shared across replicas on Redis through the `ratelimit_rw` ACL user). The complete-path stress test raises only the per-address limits during the run (every request comes from one computer) and keeps the per-user and per-device limits; TLS termination on port 443 with self-signed certificate and SAN (`DNS:localhost, IP:127.0.0.1`), mandatory HTTPS redirect (`ssl-redirect: "true"` and `force-ssl-redirect: "true"`), and no custom NGINX snippet annotations (`allow-snippet-annotations=false`). Write methods (`PUT`/`DELETE`) are rejected (`405`) by `frontend/nginx.conf` on `/` and FastAPI routing on `/api/*`.

---

## 5. Security Architecture & Perimeter Controls

| Security Control | Threat Model & Rationale | Implementation Mechanism |
| :--- | :--- | :--- |
| **Non-Root Container** | Prevents container breakout and privilege escalation onto the host kernel. | `USER 10001:10001` (`101` for non-root NGINX on Alpine), `runAsNonRoot: true`, `readOnlyRootFilesystem: true`. |
| **Multi-Stage Build** | Minimizes attack surface; compilers and build toolchains are purged from final image. | Two-stage Dockerfile (`builder` -> `runner`), base image pinned by digest (`python:3.14.11-slim@sha256:03d49e06…`). |
| **Docker Scout CVE Scanning** | Identifies Common Vulnerabilities and Exposures in OS and Python libraries prior to deployment. | `docker scout cves` & `docker scout quickview` (saved in `evidence/audit_reports/`). |
| **Rate Limiting** | Prevents Denial of Service (DoS) and ensures fair resource distribution under high concurrency. | Gateway `Policy` (per IP, 429 on reject): `api-rate-limit` 10 r/s burst 50, `login-rate-limit` 20 r/m burst 20, `frontend-rate-limit` 20 r/s burst 100. Application per user: `USER_RATE_LIMIT_PER_MIN=120`, `MEAL_RATE_LIMIT_PER_MIN=6`. |
| **Connection Limiting** | Mitigates Slowloris attacks and socket table exhaustion on the ingress gateway. | Gateway `Policy` `api-conn-limit` (20 connections/IP) and `login-conn-limit` (5). |
| **TLS / HTTPS Termination** | End-to-end encryption of in-transit biometric data (HIPAA & GDPR Art. 32). | `VirtualServer` `tls.secret: diabetes-tls-cert` on port 443 with `redirect.code: 308`; HTTPS upstream (`tls.enable: true`). |
| **Maximum HTTP Body Size** | Prevents memory exhaustion (Memory Starvation) as valid time-series payloads weigh < 2 KB. | `VirtualServer` upstream `client-max-body-size: 1m` (`16k` on the login upstream). |
| **HTTP Verb Restriction** | Principle of Least Privilege: static portal permits `GET`/`HEAD` only (`405` otherwise); SaaS API routes only valid verbs (`405` on `PUT`/`DELETE`). | Enforced natively in `frontend/nginx.conf` and FastAPI routers (zero Ingress snippets). |
| **OWASP HTTP Security Headers** | Defense-in-Depth against MIME sniffing, clickjacking, XSS, and protocol downgrade. | Injected by `frontend/nginx.conf` and FastAPI middleware (`X-Frame-Options`, `X-Content-Type-Options`, `CSP`, `HSTS`). |
| **Zone Namespaces** | A compromised pod stays inside its zone; a label copied into another namespace opens no flow. | One namespace per zone (`k8s/namespaces.yaml`): Pod Security `restricted` (enforce/audit/warn), default `ServiceAccount` without token, NetworkPolicy peers with `namespaceSelector` + `podSelector`. Verified by `make verify-netpol`. |
| **K8s Resource Quotas** | Prevents noisy-neighbor starvation and internal CPU/RAM exhaustion across worker nodes. | `ResourceQuota` `zone-quota` and `LimitRange` per namespace, plus container limits on every pod (ML `500m`/`256Mi`, SaaS, Worker, Redis, PostgreSQL HA). |
| **Secrets Encrypted in etcd** | A copy of the etcd data reveals no password or key. | `EncryptionConfiguration` with `secretbox`; the key is generated by `scripts/create_cluster.sh` outside the repository and mounted only on the control node. |
| **API Server Audit Log** | Records the actions with which an administrator could reach health data (malicious insider). | `k8s/control-plane/audit-policy.yaml`, level `Metadata` (no request content): Secret reads and changes, `exec`/`attach`/`port-forward`, workload changes. Verified by `make verify-cluster-security`. |

### 5.1 Data Validation and Model Lifecycle
- **Input Contract:** Pydantic v2 enforces structural integrity of the time-series (13 glucose measurements in mmol/L and 14 exogenous features), immediately rejecting out-of-range clinical values and non-numeric entries (`NaN`, `Inf`) with `HTTP 422 Unprocessable Entity` before tensor multiplication.
- **Physiological Safety Clamp & Early Warning:** Application output is bounded by $[1.0, 35.0]\text{ mmol/L}$ and categorized across 7 risk classes to warn patients of pending hypo/hyperglycemia.
- **Fail-Closed Readiness Gate:** `/ready` returns `HTTP 503 Service Unavailable` if the ONNX session or scaler normalization parameters are unallocated or compromised, excluding the pod from traffic before client errors occur.
- **Supply Chain Security & SHA256 Checksums:** Model artifacts (`model.onnx` and `model.onnx.data`) are verified at startup against cryptographic hashes stored in `model/model_metadata.json`.
- **Clinical Scope — Not a Medical Device, No Insulin Dosing:** The service forecasts glucose **30 minutes ahead** into 7 risk classes as early-warning decision support only. It does **not** compute, recommend, or validate insulin doses or carbohydrate ratios; insulin-on-board and bolus calculation are explicitly out of scope and must never be derived from this output. It is a prototyping artifact, not a certified medical device (no CE/FDA marking), and does not replace clinical judgement.
- **Model Limitations (declared, not hidden):** The LSTM is trained on the small, single-center **OhioT1DM** cohort using a 13-step CGM history plus 14 exogenous features. Accuracy degrades with missing/sparse sensor data, unannounced meals, exercise, and patients outside the training distribution. MAE and bias are reported only when at least one forecast/ground-truth pair exists; otherwise the UI shows "insufficient data" rather than a fabricated number.

### 5.2 Gateway Lifecycle Status & Dataset Usage
- **Gateway migrated to the F5 NGINX Ingress Controller (OSS) 5.8.1-alpine:** the archived community `kubernetes/ingress-nginx` v1.15.1 (29 Critical / 107 High, upstream project archived on 24 March 2026) has been replaced by the maintained **F5 NGINX Ingress Controller** (`nginx/nginx-ingress`) **5.8.1-alpine**, pinned by digest. A fresh `docker scout` scan of the exact digest returns **0 Critical / 3 High / 0 Medium / 1 Low** (verified 9 Dec 2026; raw output in `evidence/audit_reports/scout_f5_nginx-ingress_5.8.1-alpine_*.txt`). Routing, TLS, rate limiting and per-role external authentication are declared with the CRD-native **`VirtualServer`** and **`Policy`** resources ([k8s/ingress.yaml](/home/cupomeridio/scc-project/k8s/ingress.yaml)); arbitrary snippets are disabled (`-enable-snippets=false`) and server tokens are suppressed (`server-tokens: "false"`). The controller image and the Helm-rendered manifest are vendored under `k8s/vendor/` with a SHA-256 checksum (no runtime downloads).
- **Residual High CVEs (declared, not hidden):** `protobuf` CVE-2026-0994 (*not fixed* upstream), `musl` CVE-2026-107891 (fixed in 1.2.6-r6) and `busybox` CVE-2026-140044 (fixed in 1.38.0-r9). The two fixable ones depend on an Alpine base refresh from the controller vendor; they are re-checked on every controller release.
- **OhioT1DM dataset usage:** The clinical dataset is **not redistributed** in this public repository. It is used under the OhioT1DM data usage agreement and is mounted read-only into the seed Job from a local volume (`k8s/seed-demo-job.yaml`); neither the Git history nor any container image contains the CSV files.

---

## 6. Repository Structure and Platform Notes

```
scc-project/
├── docs/
│   ├── traccia.pdf                       # Official course assignment PDF
│   ├── Analisi architettura funzionale/  # SaaS functional requirements report and diagrams (LaTeX)
│   ├── Architettura cloud/               # Cloud architecture report and diagrams (LaTeX)
│   └── Architettura Kubernetes/          # Kubernetes architecture report (LaTeX)
├── Diabetes/                # (local only, NOT committed) OhioT1DM CSVs mounted read-only by the seed Job
├── .dockerignore            # Exclusions for container build contexts
├── .gitattributes           # Line ending normalization (LF for Linux, CRLF for PowerShell)
├── .gitignore               # Ignored caches, venvs, and build artifacts
├── Makefile                 # Unified command automation for Linux/macOS
├── requirements.txt         # Minimal ML runtime dependencies (FastAPI, ONNX Runtime)
├── requirements.lock        # Hash-pinned lock for the ML image (pip-compile --generate-hashes)
├── requirements-saas.txt    # SaaS backend dependencies (FastAPI, SQLAlchemy, psycopg, PyJWT, argon2-cffi, pyotp)
├── requirements-saas.lock   # Hash-pinned lock for the SaaS/Worker/Seed image
├── requirements-train.txt   # Offline training dependencies (PyTorch, ONNX)
├── requirements-test.txt    # Automated testing dependencies (pytest, httpx)
├── common/
│   └── __init__.py          # Shared clinical thresholds (CLASS_BINS, classify_glucose)
├── app/                     # Internal fail-closed ONNX inference microservice (`MODEL_REPO_URL` sync)
├── saas_app/                # Isolated zone services (`SERVICE_MODE=iam|patient|doctor|manager|ingest`), `iam_client`, `model_repo`, Worker & Alembic seed
├── frontend/                # Classic HTML/CSS/JS portal + local Chart.js + non-root NGINX
├── model/                   # Offline LSTM training, Champion/Challenger `retrain_pipeline.py`, metadata & ONNX artifacts
├── docker/                  # Non-root multi-stage Dockerfiles (`ML`, `SaaS/Repo/Worker/Seed`, `Frontend`, `Trainer`)
├── k8s/                     # KinD config (Secrets encrypted in etcd, audit log), zone namespaces, CNPG HA, encrypted `pg_dump` CronJob, Redis, Model Repo PVC, Training CronJob, 5 isolated SaaS Deployments, HPA on ML (3–6), IAM and patient service (2–4), PDBs, zone NetworkPolicies, Ingress
├── tests/                   # Automated tests (`test_api.py`, `test_saas_api.py`, `test_zone_architecture.py`, `test_simulate_cgm_ingest.py`)
├── evidence/
│   ├── mappa_architettura.md             # Design-to-implementation map
│   ├── report_sicurezza_immagini.md      # Docker Scout analysis and fixes (Tasks D, E)
│   └── audit_reports/                    # Raw outputs: latest report per check, Scout scans cited by the security report; new runs are git-ignored
└── scripts/                 # Python venv setup, KinD deployment, CGM replay & internal wrk SLA benchmark
```

### 6.1 Python Virtual Environments

[`scripts/setup_env.sh`](scripts/setup_env.sh) / [`scripts/setup_env.ps1`](scripts/setup_env.ps1) create two CPU-only profiles under `.venvs/` and point the `venv` link at the selected one. GPU profiles are not provided: the model is already trained and committed, and CPU training is enough to reproduce it.

| Profile | Installed Packages | Use Case |
| :--- | :--- | :--- |
| **`cpu-minimal`** | FastAPI, ONNX Runtime, Pydantic, uvicorn, onnx, pytest, httpx. **Zero PyTorch** (~100 MB). | Tests, deployment scripts, Docker builds. |
| **`cpu-train`** *(default)* | Everything in `cpu-minimal` + PyTorch CPU, NumPy, and pandas. | Offline training (`make train`). |

---

## 7. Troubleshooting & Frequently Asked Questions (FAQ)

### Q: "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"
* **Cause:** The background Docker system daemon is not running.
* **Solution (Linux):** Start the Docker service via:
  ```bash
  sudo systemctl start docker
  ```
* **Solution (Windows):** Launch the **Docker Desktop** application and await steady operational status (green whale icon).
* **Solution (macOS):** Launch Docker Desktop with `open -a Docker` and verify the engine with `docker info`.

### Q: "permission denied while trying to connect to the Docker daemon socket" on Linux
* **Cause:** The current user session has not loaded the `docker` system group.
* **Solution:** Execute `newgrp docker` in the active shell or re-authenticate the user session:
  ```bash
  newgrp docker
  ```

### Q: "failed to bind port 0.0.0.0:80: address already in use"
* **Cause:** An existing web server daemon (such as Apache or NGINX on the host) is bound to port 80.
* **Solution:** Identify the conflicting process and terminate the host service:
  ```bash
  sudo ss -tulpn | grep :80
  sudo systemctl stop apache2 2>/dev/null || sudo systemctl stop nginx 2>/dev/null
  ```

### Q: How can Kubernetes nodes, pods, and ingress routing be inspected manually?
Standard `kubectl` inspection commands can be executed at any time:
```bash
kubectl get nodes -o wide                  # Displays all 3 cluster nodes (master + 2 workers) and internal IPs
kubectl get pods -n app -o wide            # Patient, doctor, manager and ML services, queue and worker
kubectl get virtualserver,virtualserverroute -A   # Gateway routes (dmz) delegated to the identity and app zones
kubectl get resourcequota -A               # Quota usage per zone
```
