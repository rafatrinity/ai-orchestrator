"""CLI do check ``review-gate``.

Contrato (ver AGENTS.md): cada PR carrega ``.orchestrator/review.json``
na branch, com o review estruturado mais recente (schema de
``orchestrator.review``). Este CLI valida o arquivo e calcula o gate.

Fail-closed: arquivo ausente, JSON inválido, review inválido ou CI não
confirmado verde encerram com código 1 e a razão nomeada. ``--ci-green``
só deve ser ``true`` quando um job anterior confirmou o CI verde no
SHA do head (no workflow, o job ``review-gate`` depende do ``verify``);
qualquer outro valor bloqueia.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .review import evaluate_gate

DEFAULT_REVIEW_PATH = ".orchestrator/review.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="review-gate")
    parser.add_argument("--review", default=DEFAULT_REVIEW_PATH)
    parser.add_argument(
        "--ci-green",
        default="unknown",
        help="'true' somente com CI verde confirmado no SHA do head",
    )
    args = parser.parse_args(argv)

    path = Path(args.review)
    if not path.is_file():
        print(
            f"review-gate: arquivo de review ausente ({path}); "
            "fail-closed — todo PR carrega .orchestrator/review.json",
            file=sys.stderr,
        )
        return 1
    try:
        review = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"review-gate: review ilegível ({path}): {exc}", file=sys.stderr)
        return 1

    ci_green = True if args.ci_green == "true" else (
        False if args.ci_green == "false" else None
    )
    gate = evaluate_gate(review, ci_green=ci_green)
    if not gate.allowed:
        for reason in gate.reasons:
            print(f"review-gate: BLOQUEADO — {reason}", file=sys.stderr)
        return 1
    print("review-gate: gate fechado (review aprovado, sem REV pendente, CI verde)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
