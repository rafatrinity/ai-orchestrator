#!/usr/bin/env bash
# Verificação local e de CI: compilação, perfil YAML e testes.
# Com coverage instalado (extra [dev]), mede e reporta cobertura —
# relatório, sem gate (issue #20). Sem coverage, roda a suíte direto.
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -m compileall -q orchestrator tests
python3 -m orchestrator.profile orchestrator.yml
if python3 -c "import coverage" 2>/dev/null; then
  python3 -m coverage run -m unittest discover -s tests -v
  python3 -m coverage report
else
  echo "verify: coverage não instalado (pip install '.[dev]'); sem relatório"
  python3 -m unittest discover -s tests -v
fi
