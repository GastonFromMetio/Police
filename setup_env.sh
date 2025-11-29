#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$( cd -- "$( dirname "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
VENV_PATH="${PROJECT_DIR}/.venv"

PYTHON_BIN="${PYTHON_BIN:-python3}"

if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
    echo "Python interpreter '${PYTHON_BIN}' introuvable." >&2
    exit 1
fi

if [ ! -d "${VENV_PATH}" ]; then
    echo "Création de l'environnement virtuel dans ${VENV_PATH}..."
    "${PYTHON_BIN}" -m venv "${VENV_PATH}"
else
    echo "Environnement virtuel déjà présent dans ${VENV_PATH}."
fi

source "${VENV_PATH}/bin/activate"

echo "Mise à jour de pip..."
python -m pip install --upgrade pip

echo "Installation des dépendances..."
pip install -r "${PROJECT_DIR}/requirements.txt"

echo "Environnement prêt. Activez-le avec :"
echo "source ${VENV_PATH}/bin/activate"
