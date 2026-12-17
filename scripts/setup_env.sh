#!/usr/bin/env bash
# =============================================================================
# FILE: scripts/setup_env.sh
# PURPOSE IN THE PROJECT: Creates the project's Python virtual environments (VENV).
#
# Two profiles, both CPU-only (the model is already trained and included in the repo):
#   cpu-minimal : runtime FastAPI, ONNX Runtime, deploy e test (zero PyTorch, ~100MB)
#   cpu-train   : all of cpu-minimal + CPU PyTorch to retrain offline (default)
# =============================================================================

# set -e: stops the script immediately if a command fails
# set -u: treats undefined variables as errors
# set -o pipefail: returns the error code of the last failed command in a pipeline
set -euo pipefail

HOST_OS="$(uname -s)"
PYTHON_BIN="${PYTHON_BIN:-python3.14}"

# Finds the project root folder one level above scripts/
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENVS_DIR="${PROJECT_ROOT}/.venvs"
SYMLINK_VENV="${PROJECT_ROOT}/venv"

# Creates the hidden .venvs directory if it does not exist yet
mkdir -p "${VENVS_DIR}"

PROFILE="${1:-cpu-train}"
case "${PROFILE}" in
    cpu-minimal|cpu-train) ;;
    *)
        echo "[-] Invalid profile: ${PROFILE}. Valid profiles: cpu-minimal, cpu-train."
        exit 1
        ;;
esac

TARGET_VENV="${VENVS_DIR}/${PROFILE}"

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
    echo "[-] Python 3.14 not found (command: ${PYTHON_BIN})."
    echo "    Install Python 3.14 with venv support or set PYTHON_BIN to its path."
    exit 1
fi

PYTHON_VERSION="$("${PYTHON_BIN}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if [ "${PYTHON_VERSION}" != "3.14" ]; then
    echo "[-] Python 3.14 is required; found Python ${PYTHON_VERSION}."
    exit 1
fi

echo ""
echo "====================================================================="
echo "[*] Selected profile:   [ ${PROFILE} ]"
echo "[*] Environment path:   ${TARGET_VENV}"
echo "====================================================================="

# -----------------------------------------------------------------------------
# BASIC REQUIREMENTS CHECK: python3-venv and ensurepip
# -----------------------------------------------------------------------------
if ! "${PYTHON_BIN}" -c "import ensurepip" >/dev/null 2>&1; then
    echo "[-] Error: the Python 'ensurepip' module is not installed on the host system yet."
    if [ "${HOST_OS}" = "Darwin" ]; then
        echo "    Install Python 3 with Homebrew (brew install python) and try again."
    else
        echo "    On Debian/Ubuntu venv management requires the 'python3-venv' package:"
        echo "        sudo apt update && sudo apt install -y python3-venv python3-pip"
    fi
    exit 1
fi

# -----------------------------------------------------------------------------
# CREAZIONE / AGGIORNAMENTO DELL'AMBIENTE VIRTUALE
# -----------------------------------------------------------------------------
if [ -d "${TARGET_VENV}" ]; then
    VENV_VERSION="unknown"
    if [ -x "${TARGET_VENV}/bin/python3" ]; then
        VENV_VERSION="$("${TARGET_VENV}/bin/python3" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
    fi
    if [ "${VENV_VERSION}" != "3.14" ]; then
        echo "[*] Recreating the profile '${PROFILE}' (Python ${VENV_VERSION}, 3.14 required)..."
        rm -rf -- "${TARGET_VENV}"
    fi
fi

if [ -d "${TARGET_VENV}" ] && [ -f "${TARGET_VENV}/bin/python3" ] && [ -f "${TARGET_VENV}/bin/pip" ]; then
    echo "[✓] The environment '${PROFILE}' already exists and is complete on Python 3.14."
    echo "[*] Switching the active 'venv' pointer..."
else
    echo "[+] Creating a new virtual environment in ${TARGET_VENV}..."
    "${PYTHON_BIN}" -m venv "${TARGET_VENV}"
    
    echo "[+] Upgrading pip, setuptools and wheel..."
    "${TARGET_VENV}/bin/pip" install --upgrade pip setuptools wheel
    
    echo "[+] Installing the base dependencies of the microservice, SaaS backend and test suite..."
    "${TARGET_VENV}/bin/pip" install --require-hashes \
        -r "${PROJECT_ROOT}/requirements.lock" \
        -r "${PROJECT_ROOT}/requirements-saas.lock" \
        -r "${PROJECT_ROOT}/requirements-test.lock"

    case "${PROFILE}" in
        cpu-minimal)
            echo "[+] Profile 'cpu-minimal': API runtime and tests without PyTorch."
            ;;

        cpu-train)
            echo "[+] Profile 'cpu-train': installing PyTorch..."
            if [ "${HOST_OS}" = "Darwin" ]; then
                "${TARGET_VENV}/bin/pip" install "torch==2.15.0"
            else
                "${TARGET_VENV}/bin/pip" install \
                    "torch==2.15.0" \
                    --index-url https://download.pytorch.org/whl/cpu
            fi
            echo "[+] Installing the scientific dependencies for offline training..."
            "${TARGET_VENV}/bin/pip" install --require-hashes -r "${PROJECT_ROOT}/requirements-train.lock"
            ;;
    esac
fi

# -----------------------------------------------------------------------------
# CREATION OF THE UNIFIED 'venv' SYMLINK
# -----------------------------------------------------------------------------
# ln -sfn:
# -s: creates a symbolic link
# -f: forces overwriting if the link already exists
# -n: treats a link to a directory as a normal file, avoiding recursion
echo "[+] Updating the symbolic link: ${SYMLINK_VENV} -> .venvs/${PROFILE}"
ln -sfn ".venvs/${PROFILE}" "${SYMLINK_VENV}"

# -----------------------------------------------------------------------------
# VALIDATION TEST OF THE ACTIVATED ENVIRONMENT
# -----------------------------------------------------------------------------
echo ""
echo "====================================================================="
echo "[✓] Virtual environment [ ${PROFILE} ] configured and linked successfully!"
echo "====================================================================="
echo "To activate it manually in the current shell, run:"
echo "    source venv/bin/activate"
echo ""
echo "Status of the components detected in this environment:"
"${SYMLINK_VENV}/bin/python3" -c "
import sys
print(f'  - Python Executable : {sys.executable}')
try:
    import fastapi
    print(f'  - FastAPI           : v{fastapi.__version__} (OK)')
except ImportError:
    print('  - FastAPI           : Missing')

try:
    import onnxruntime as ort
    print(f'  - ONNX Runtime      : v{ort.__version__} (OK)')
except ImportError:
    print('  - ONNX Runtime      : Missing')

try:
    import torch
    print(f'  - PyTorch           : v{torch.__version__} (CPU)')
except ImportError:
    print('  - PyTorch           : Not installed (lightweight mode)')
"
echo "====================================================================="
