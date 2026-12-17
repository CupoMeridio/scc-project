# FILE: docker/Dockerfile
# PURPOSE: Build instructions for the application's Docker container image.

# ------------------------------------------------------------------------------
# STAGE 1: BUILDER (build environment and dependency download)
# ------------------------------------------------------------------------------
# FROM: Defines the base image, pinned by digest.
#   WHAT THE DIGEST GUARANTEES: it pins the BASE (same starting bytes, which third parties
#   cannot replace), NOT the final image. The 'RUN apt-get upgrade' below applies
#   the Debian security patches available when the layer runs, but with a pinned base
#   and a normal `docker build` Docker reuses that layer from the cache: two builds of the
#   same commit days apart produce the same image, not an updated one.
#   To really download the patches run `make build DOCKER_BUILD_FLAGS=--no-cache` (or
#   change the base digest, which invalidates the layer). After a build without cache
#   run `make scan` again, because the CVE counts may change.
# - python:3.14.11-slim: minimal official version based on Debian 13 (trixie) slim.
#   Compared with the standard 'python:3.14' image, 'slim' is much smaller
#   and has no C compilers, documentation or unused utilities, cutting the CVEs found by Docker Scout.
#   The digest is the one of the multi-arch index (output of `docker buildx imagetools inspect`,
#   archived in evidence/audit_reports/base_images_digests.txt): the tag alone can be re-pointed.
# - AS builder: gives a symbolic name to this intermediate stage. The files generated here
#   can be copied into the second stage; everything else is discarded automatically.
FROM python:3.14.11-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS builder

# WORKDIR /build: sets the current working folder inside the container.
# If the /build folder does not exist, Docker creates it.
WORKDIR /build

# COPY requirements.lock .: copies the lock (version + hash) before the source code
# to maximise Docker cache reuse in later builds.
COPY requirements.lock .

# RUN pip install ...:
# - --no-cache-dir: tells pip not to keep the downloaded .whl/.tar.gz files in the local cache (/root/.cache/pip),
#   saving disk space.
# - --require-hashes: installs a package only if its sha256 matches the one pinned
#   in the lock, as a defence against supply-chain tampering. No `pip install --upgrade pip`.
# - --user: installs the libraries in the user folder (/root/.local/lib/python3.14/site-packages)
#   instead of the global system directory (/usr/local), so they are easy to copy into the next stage.
# - -r requirements.lock: reads the list of pinned packages from the file.
RUN pip install --no-cache-dir --require-hashes --user -r requirements.lock

# ------------------------------------------------------------------------------
# STAGE 2: RUNNER (final production environment: minimal, secure and non-root)
# ------------------------------------------------------------------------------
# Starts from a clean image, pinned by the same digest as the build stage.
FROM python:3.14.11-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e AS runner

# ENV: sets permanent environment variables for all the container processes.
# - PYTHONDONTWRITEBYTECODE=1: stops the Python interpreter from writing compiled .pyc files to disk.
#   This speeds up startup and suits containers with a read-only filesystem.
# - PYTHONUNBUFFERED=1: disables Python's stdout and stderr buffering.
#   Log messages (print, logger.info) go to the console IMMEDIATELY, without waiting for the buffer,
#   so Kubernetes sees the logs in real time.
# - PATH: adds the binaries folder of the unprivileged user (/home/appuser/.local/bin) to the system path,
#   so the 'uvicorn' command can be run directly.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/home/appuser/.local/bin:$PATH" \
    PORT=8000 \
    HOST=0.0.0.0 \
    MODEL_PATH="model/model.onnx" \
    METADATA_PATH="model/model_metadata.json"

# Sets the main working folder of the application
WORKDIR /app

# CREATION OF THE NON-ROOT USER (KEY HARDENING MEASURE):
# By default containers run as 'root' (UID 0). If an attacker compromised the application,
# they would have administrator privileges and could escape the container (Container Escape).
# - addgroup --system --gid 10001 appgroup: creates a system group with the explicit numeric ID 10001.
# - adduser --system --uid 10001 ... appuser: creates a system user without a password and without sudo privileges,
#   with the home directory /home/appuser.
RUN addgroup --system --gid 10001 appgroup && \
    adduser --system --uid 10001 --ingroup appgroup --home /home/appuser appuser

# REMOVAL OF PIP FROM THE FINAL IMAGE (point E of the assignment, Docker Scout report):
# the python:slim base image includes pip, which holds its own copies of msgpack, urllib3 and
# setuptools (pip/_vendor) with 6 HIGH CVEs. The dependencies are already installed in the builder
# stage and pip is not needed at runtime: removing it eliminates the CVEs and prevents installing
# packages inside a compromised container. The ensurepip wheel is removed too.
# OPERATING SYSTEM SECURITY PATCHES: the base image stays pinned by digest, but
# Debian publishes fixes (e.g. OpenSSL 3.5.10, 3 HIGH CVEs) before the python:slim
# image is rebuilt. apt-get upgrade applies only the official Debian 13 updates
# (stable-security) and then the apt index is deleted so it does not stay in the image.
# REMOVAL OF apt, perl-base AND tar: Docker Scout reports a HIGH CVE in perl-base
# (CVE-2026-148636) and a MEDIUM one in tar (CVE-2025-45582) for which Debian has no
# fix yet. The application does not use them: they are there only because Debian marks them as essential.
# They are removed after the upgrades, together with apt, which is needed only to install packages;
# no Debian package can be installed inside the running container.
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    rm -rf /var/lib/apt/lists/* && \
    python3 -m pip uninstall -y pip && \
    rm -rf /usr/local/lib/python3.14/ensurepip/_bundled && \
    dpkg --purge --force-remove-essential --force-depends apt perl-base tar

# COPY --from=builder ...: takes files generated in the 'builder' stage.
# Copies the /root/.local folder (where pip installed FastAPI and ONNX Runtime) into /home/appuser/.local.
# --chown=appuser:appgroup: gives ownership of the files to the non-root user straight away.
COPY --from=builder --chown=appuser:appgroup /root/.local /home/appuser/.local

# Copies the API source code and only the artifacts needed for runtime inference
# (training scripts and raw PyTorch .pt weights are excluded, reducing the image size)
COPY --chown=appuser:appgroup common/ /app/common/
COPY --chown=appuser:appgroup app/ /app/app/
COPY --chown=appuser:appgroup model/model.onnx* /app/model/
COPY --chown=appuser:appgroup model/model_metadata.json /app/model/

# chown -R: recursively makes sure all folders belong to the unprivileged user
RUN chown -R appuser:appgroup /app /home/appuser

# USER: switches from the 'root' user to the 'appuser' user (UID 10001).
# From this line on, no command can run as administrator.
USER 10001:10001

# EXPOSE 8000: documentation instruction stating that the container listens on TCP port 8000.
# It does not open the port on the host, but Docker and Kubernetes use it to track it.
EXPOSE 8000

# HEALTHCHECK: Docker's internal mechanism to monitor the container health.
# - --interval=30s: check every 30 seconds.
# - --timeout=3s: the check fails if the app does not answer within 3 seconds.
# - --start-period=5s: grants 5 seconds at startup before the checks begin (cold start).
# - --retries=3: after 3 failures in a row the container is marked "unhealthy".
# - CMD python3 -c ...: runs a small Python script that calls the local /health endpoint.
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

# CMD: default command run when the container starts.
# The 'exec' form inside the shell makes uvicorn the PID 1 process,
# so it receives the OS kernel signals (SIGTERM/SIGINT) directly for a graceful shutdown in Kubernetes,
# while still supporting the HOST and PORT environment variables.
CMD ["sh", "-c", "exec uvicorn app.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-8000} --workers 1"]
