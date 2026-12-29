#!/usr/bin/env bash
# Verificação local e de CI: compilação, perfil YAML e testes.
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -m compileall -q orchestrator tests
python3 -c "import yaml; yaml.safe_load(open('orchestrator.yml'))"
python3 -m unittest discover -s tests -v
