#!/usr/bin/env bash
# Instalação limpa (issue #20): venv novo, instala o pacote a partir
# do checkout e roda os entrypoints instalados — prova que o CLI
# funciona fora da árvore de fontes, sem PYTHONPATH do repo.
# PYTHON escolhe o interpretador base do venv (CI passa o do
# setup-python); padrão python3 local.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"
PYTHON="${PYTHON:-python3}"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

"$PYTHON" -m venv "$TMP/venv"
"$TMP/venv/bin/python" -m pip install --disable-pip-version-check -q "$ROOT"
cd "$TMP"
"$TMP/venv/bin/ai-orchestrator-review-gate" --help > "$TMP/help.txt"
grep -q "usage:" "$TMP/help.txt"
"$TMP/venv/bin/ai-orchestrator-profile" "$ROOT/orchestrator.yml"
"$TMP/venv/bin/ai-orchestrator-mission" --help > "$TMP/mission-help.txt"
grep -q "usage:" "$TMP/mission-help.txt"
"$TMP/venv/bin/python" - <<'PYEOF'
import importlib.metadata
import orchestrator
assert importlib.metadata.version("ai-orchestrator") == orchestrator.__version__
print("ai-orchestrator", orchestrator.__version__)
PYEOF
echo "clean install OK"
