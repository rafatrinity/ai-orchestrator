#!/usr/bin/env bash
# Instalação limpa (issue #20): venv novo, instala o pacote a partir
# do checkout e roda os entrypoints instalados — prova que o CLI
# funciona fora da árvore de fontes, sem PYTHONPATH do repo.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

python3 -m venv "$TMP/venv"
"$TMP/venv/bin/python" -m pip install --disable-pip-version-check -q "$ROOT"
cd "$TMP"
"$TMP/venv/bin/ai-orchestrator-review-gate" --help > /dev/null
"$TMP/venv/bin/ai-orchestrator-profile" "$ROOT/orchestrator.yml"
"$TMP/venv/bin/python" -c \
  "import orchestrator; print('ai-orchestrator', orchestrator.__version__)"
echo "clean install OK"
