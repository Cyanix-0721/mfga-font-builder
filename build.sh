#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# 优先走 uv：无需手动建虚拟环境，依赖按 requirements.txt 自动拉取。
if command -v uv >/dev/null 2>&1; then
  exec uv run --with-requirements requirements.txt python scripts/build.py "$@"
fi

# 没有 uv 时回退到本地 venv + pip。
PYTHON_BIN="${PYTHON_BIN:-python3}"
VENV_DIR="${VENV_DIR:-.venv}"

if [ ! -d "$VENV_DIR" ]; then
  echo "[INFO] Creating virtual environment in $VENV_DIR..."
  "$PYTHON_BIN" -m venv "$VENV_DIR"
fi

# shellcheck disable=SC1091
source "$VENV_DIR/bin/activate"

python -m pip install --quiet --upgrade pip
python -m pip install --quiet -r requirements.txt

python scripts/build.py "$@"
