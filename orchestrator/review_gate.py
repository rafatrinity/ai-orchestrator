"""CLI do check ``review-gate``.

Contrato (ver AGENTS.md invariant 8): cada PR carrega
``.orchestrator/review.json`` na branch, com o review estruturado mais
recente (schema de ``orchestrator.review``), incluindo ``head_sha`` —
o SHA exato do commit revisado.

Vínculo com o head real (fail-closed): ``--head-sha`` (no workflow,
``github.event.pull_request.head.sha``) precisa ser o ``head_sha``
revisado, ou um sucessor cujo diff desde o SHA revisado toque **só**
``.orchestrator/review.json`` (``--changed-since-review``, calculado
pelo workflow com ``git diff --name-only <revisado>..<head>``). É o
ciclo pós-veredito: o commit que grava o veredito não pode conter o
próprio SHA, então ele só atualiza o review.json sobre o commit
revisado. Aprovação antiga não passa em commit novo com código.

Arquivo ausente, JSON inválido, review inválido, head divergente ou
CI não confirmado verde encerram com código 1 e a razão nomeada.
``--ci-green`` só deve ser ``true`` com CI verde confirmado no SHA do
head (no workflow, o job ``review-gate`` depende do ``verify``).
"""

from __future__ import annotations

import argparse
import json
import os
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
    parser.add_argument(
        "--head-sha",
        default=os.environ.get("ORCHESTRATOR_HEAD_SHA", ""),
        help="SHA real do head do PR (obrigatório; fail-closed sem ele)",
    )
    parser.add_argument(
        "--changed-since-review",
        default="",
        help="arquivos alterados entre o head_sha revisado e o head "
        "real, separados por vírgula (workflow: git diff --name-only)",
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
    reasons = list(gate.reasons)

    reviewed = review.get("head_sha") if isinstance(review, dict) else None
    head = args.head_sha.strip()
    if not head:
        reasons.append(
            "head real do PR não informado (--head-sha); "
            "vínculo do review não confirmado"
        )
    elif isinstance(reviewed, str) and reviewed and head != reviewed:
        changed = [c.strip() for c in args.changed_since_review.split(",")
                   if c.strip()]
        # O sucessor pós-veredito só pode tocar o arquivo de review
        # efetivamente usado (--review), não um default fixo.
        review_path = Path(args.review)
        if review_path.is_absolute():
            try:
                review_path = review_path.relative_to(Path.cwd())
            except ValueError:
                pass  # fora do repo: diff relativo nunca casa (fail-closed)
        review_rel = review_path.as_posix()
        if review_rel.startswith("./"):
            review_rel = review_rel[2:]
        if changed != [review_rel]:
            reasons.append(
                f"review é do SHA {reviewed}, head real é {head} e o diff "
                f"desde o revisado não é só {review_rel} "
                f"({changed or 'não informado'}); aprovação antiga não vale"
            )

    if reasons:
        for reason in reasons:
            print(f"review-gate: BLOQUEADO — {reason}", file=sys.stderr)
        return 1
    print("review-gate: gate fechado (review aprovado no SHA do head, "
          "sem REV pendente, CI verde)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
