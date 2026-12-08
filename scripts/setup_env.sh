#!/usr/bin/env bash
# =============================================================================
# FILE: scripts/setup_env.sh
# RUOLO NEL PROGETTO: Crea gli ambienti virtuali Python (VENV) del progetto.
#
# Due profili, entrambi solo CPU (il modello è già addestrato e incluso nel repo):
#   cpu-minimal : runtime FastAPI, ONNX Runtime, deploy e test (zero PyTorch, ~100MB)
#   cpu-train   : tutto di cpu-minimal + PyTorch CPU per riaddestrare offline (default)
# =============================================================================

# set -e: interrompe immediatamente lo script se un comando fallisce
# set -u: tratta variabili non definite come errori
# set -o pipefail: restituisce il codice di errore dell'ultimo comando fallito in una pipeline
set -euo pipefail

HOST_OS="$(uname -s)"
PYTHON_BIN="${PYTHON_BIN:-python3.14}"

# Individua la cartella radice del progetto risalendo di un livello rispetto a scripts/
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENVS_DIR="${PROJECT_ROOT}/.venvs"
SYMLINK_VENV="${PROJECT_ROOT}/venv"

# Crea la directory nascosta .venvs se non esiste ancora
mkdir -p "${VENVS_DIR}"

PROFILE="${1:-cpu-train}"
case "${PROFILE}" in
    cpu-minimal|cpu-train) ;;
    *)
        echo "[-] Profilo non valido: ${PROFILE}. Profili validi: cpu-minimal, cpu-train."
        exit 1
        ;;
esac

TARGET_VENV="${VENVS_DIR}/${PROFILE}"

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
    echo "[-] Python 3.14 non trovato (comando: ${PYTHON_BIN})."
    echo "    Installare Python 3.14 con supporto venv o impostare PYTHON_BIN al suo percorso."
    exit 1
fi

PYTHON_VERSION="$("${PYTHON_BIN}" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
if [ "${PYTHON_VERSION}" != "3.14" ]; then
    echo "[-] È richiesto Python 3.14; trovato Python ${PYTHON_VERSION}."
    exit 1
fi

echo ""
echo "====================================================================="
echo "[*] Profilo selezionato: [ ${PROFILE} ]"
echo "[*] Percorso ambiente  : ${TARGET_VENV}"
echo "====================================================================="

# -----------------------------------------------------------------------------
# CONTROLLO REQUISITI DI BASE: python3-venv e ensurepip
# -----------------------------------------------------------------------------
if ! "${PYTHON_BIN}" -c "import ensurepip" >/dev/null 2>&1; then
    echo "[-] Errore: il modulo 'ensurepip' di Python non e ancora installato sul sistema host."
    if [ "${HOST_OS}" = "Darwin" ]; then
        echo "    Installare Python 3 con Homebrew (brew install python) e riprovare."
    else
        echo "    Su Debian/Ubuntu la gestione dei venv richiede il pacchetto 'python3-venv':"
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
        echo "[*] Ricreo il profilo '${PROFILE}' (Python ${VENV_VERSION}, richiesto 3.14)..."
        rm -rf -- "${TARGET_VENV}"
    fi
fi

if [ -d "${TARGET_VENV}" ] && [ -f "${TARGET_VENV}/bin/python3" ] && [ -f "${TARGET_VENV}/bin/pip" ]; then
    echo "[✓] L'ambiente '${PROFILE}' esiste gia ed e completo su Python 3.14."
    echo "[*] Cambio istantaneo del puntatore 'venv' attivo..."
else
    echo "[+] Creazione nuovo ambiente virtuale in ${TARGET_VENV}..."
    "${PYTHON_BIN}" -m venv "${TARGET_VENV}"
    
    echo "[+] Aggiornamento pip, setuptools e wheel..."
    "${TARGET_VENV}/bin/pip" install --upgrade pip setuptools wheel
    
    echo "[+] Installazione dipendenze base del microservizio, backend SaaS e suite di test..."
    "${TARGET_VENV}/bin/pip" install --require-hashes \
        -r "${PROJECT_ROOT}/requirements.lock" \
        -r "${PROJECT_ROOT}/requirements-saas.lock" \
        -r "${PROJECT_ROOT}/requirements-test.lock"

    case "${PROFILE}" in
        cpu-minimal)
            echo "[+] Profilo 'cpu-minimal': runtime API e test senza PyTorch."
            ;;

        cpu-train)
            echo "[+] Profilo 'cpu-train': installazione PyTorch..."
            if [ "${HOST_OS}" = "Darwin" ]; then
                "${TARGET_VENV}/bin/pip" install "torch==2.15.0"
            else
                "${TARGET_VENV}/bin/pip" install \
                    "torch==2.15.0" \
                    --index-url https://download.pytorch.org/whl/cpu
            fi
            echo "[+] Installazione dipendenze scientifiche per addestramento offline..."
            "${TARGET_VENV}/bin/pip" install --require-hashes -r "${PROJECT_ROOT}/requirements-train.lock"
            ;;
    esac
fi

# -----------------------------------------------------------------------------
# CREAZIONE DEL SYMLINK UNIFICATO 'venv'
# -----------------------------------------------------------------------------
# ln -sfn:
# -s: crea un link simbolico
# -f: forza la sovrascrittura se il link esiste gia
# -n: tratta il link a directory come un file normale evitando ricorsioni
echo "[+] Aggiornamento link simbolico: ${SYMLINK_VENV} -> .venvs/${PROFILE}"
ln -sfn ".venvs/${PROFILE}" "${SYMLINK_VENV}"

# -----------------------------------------------------------------------------
# TEST DI VALIDAZIONE DELL'AMBIENTE ATTIVATO
# -----------------------------------------------------------------------------
echo ""
echo "====================================================================="
echo "[✓] Ambiente virtuale [ ${PROFILE} ] configurato ed agganciato con successo!"
echo "====================================================================="
echo "Per l'attivazione manuale nella shell corrente, eseguire:"
echo "    source venv/bin/activate"
echo ""
echo "Stato dei componenti rilevati in questo ambiente:"
"${SYMLINK_VENV}/bin/python3" -c "
import sys
print(f'  - Python Executable : {sys.executable}')
try:
    import fastapi
    print(f'  - FastAPI           : v{fastapi.__version__} (OK)')
except ImportError:
    print('  - FastAPI           : Assente')

try:
    import onnxruntime as ort
    print(f'  - ONNX Runtime      : v{ort.__version__} (OK)')
except ImportError:
    print('  - ONNX Runtime      : Assente')

try:
    import torch
    print(f'  - PyTorch           : v{torch.__version__} (CPU)')
except ImportError:
    print('  - PyTorch           : Non installato (modalita lightweight)')
"
echo "====================================================================="
