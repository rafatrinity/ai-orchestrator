"""CLI do check ``review-gate``.

Contrato (ver AGENTS.md invariants 8 e 11): cada PR carrega
``.orchestrator/review.json`` na branch, com o review estruturado
mais recente (schema de ``orchestrator.review``), incluindo
``head_sha`` — o SHA exato do commit revisado.

Vínculo com o head real (fail-closed): ``--head-sha`` (no workflow,
``github.event.pull_request.head.sha``) precisa ser o ``head_sha``
revisado, ou um sucessor cujo diff desde o SHA revisado toque **só**
o arquivo de review (``--changed-since-review-file``, NUL-separado
de ``git diff --name-only -z``; o argumento legado separado por
vírgula segue aceito, mas nome de arquivo com vírgula exige o
arquivo NUL). Caminhos são normalizados (``a/../a`` casa) e caminho
que escapa do repo nunca casa.

Evidência (issue #15, fatia 1 — existência, não proveniência):

- ``--verify-evidence``: ``FIXED_IN_PR`` exige commit existente,
  ancestral do head e checks exigidos verdes nele;
  ``DEFERRED_TO_ISSUE`` exige issue existente. Consulta via API do
  GitHub (``--github-repo``/``GITHUB_REPOSITORY`` + token em
  ``GITHUB_TOKEN``/``GH_TOKEN``); sem repo/token, bloqueia.
  ``round_cap_exception`` declarada torna a verificação
  obrigatória mesmo sem a flag (REV-008): exige ``--pr-number``
  e comentário de evidência do owner neste PR, conferido via
  API — autodeclaração de autorização não concede rodada extra.
- ``--required-checks a,b``: CI verde é calculado dos check-runs
  reais no SHA exato do head (configurável pelo perfil, não só
  ``verify`` hardcoded), substituindo o ``--ci-green`` declarado.
  Sem a flag, vale o ``--ci-green`` legado (só ``true`` libera).
- ``--changed-paths-file`` (NUL): ``docs_sync=SYNCED`` é conferido
  contra o diff do PR; código sem docs bloqueia.
- ``--state-db`` + ``--github-repo`` + ``--pr-number``: o ``round``
  declarado é conferido/registrado no store (monotônico por
  repo+PR+SHA); reset ou mesma rodada com outro SHA bloqueia.
  Execução reprovada **não** grava rodada: o registro append-only
  só acontece com o gate fechado, senão uma falha transitória
  consumiria/travaria a rodada para a correção seguinte.

Arquivo ausente, JSON inválido, review inválido, head divergente,
evidência falsa/ausente ou CI não confirmado encerram com código 1
e a razão nomeada. Attestation de proveniência e verificador
independente do PR **não** estão aqui: exigem o App (#5) — ADR 0002.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .evidence import (
    EvidenceError,
    GitHubEvidenceVerifier,
    checks_reasons,
    docs_sync_reasons,
    evidence_reasons,
    normalize_repo_path,
    parse_nul_paths,
)
from .review import evaluate_gate, review_round_cap

DEFAULT_REVIEW_PATH = ".orchestrator/review.json"


def _read_nul_paths(path: str) -> list[str] | None:
    try:
        return parse_nul_paths(Path(path).read_bytes())
    except OSError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="review-gate")
    parser.add_argument("--review", default=DEFAULT_REVIEW_PATH)
    parser.add_argument(
        "--ci-green",
        default="unknown",
        help="legado: 'true' somente com CI verde confirmado no SHA "
        "do head (prefira --required-checks, que consulta os checks)",
    )
    parser.add_argument(
        "--head-sha",
        default=os.environ.get("ORCHESTRATOR_HEAD_SHA", ""),
        help="SHA real do head do PR (obrigatório; fail-closed sem ele)",
    )
    parser.add_argument(
        "--changed-since-review",
        default="",
        help="legado: arquivos entre o SHA revisado e o head, "
        "separados por vírgula (prefira --changed-since-review-file)",
    )
    parser.add_argument(
        "--changed-since-review-file",
        default="",
        help="arquivo com paths NUL-separados (git diff --name-only -z) "
        "entre o SHA revisado e o head real",
    )
    parser.add_argument(
        "--changed-paths-file",
        default="",
        help="arquivo com paths NUL-separados do diff completo do PR; "
        "docs_sync=SYNCED é conferido contra ele",
    )
    parser.add_argument(
        "--verify-evidence",
        action="store_true",
        help="verifica existência de FIXED_IN_PR/DEFERRED_TO_ISSUE "
        "via API do GitHub (fail-closed sem repo/token)",
    )
    parser.add_argument(
        "--required-checks",
        default="",
        help="checks exigidos verdes no SHA exato, separados por "
        "vírgula (perfil do repo); consulta check-runs reais",
    )
    parser.add_argument(
        "--github-repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="owner/repo para consultas de evidência/checks/round",
    )
    parser.add_argument("--pr-number", type=int, default=0)
    parser.add_argument(
        "--state-db",
        default="",
        help="SQLite do motor: confere/registra o round monotônico "
        "por repo+PR+SHA (exige --github-repo e --pr-number)",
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

    required_checks = [c.strip() for c in args.required_checks.split(",")
                       if c.strip()]
    head = args.head_sha.strip()
    reasons: list[str] = []

    # Exceção de teto declarada torna a conferência de evidência
    # obrigatória (REV-008): sem verificador/PR a rodada extra
    # não vale, mesmo sem --verify-evidence.
    has_cap_exception = isinstance(review, dict) \
        and "round_cap_exception" in review
    # Verificador só é construído quando alguma checagem externa foi
    # pedida; pedido sem repo/token bloqueia (nunca degrada calado
    # para autodeclaração).
    verifier = None
    if args.verify_evidence or required_checks or has_cap_exception:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN", "")
        if not args.github_repo or not token:
            reasons.append(
                "verificação de evidência/checks pedida sem "
                "--github-repo/GITHUB_REPOSITORY ou token "
                "(GITHUB_TOKEN); fail-closed"
            )
        else:
            try:
                verifier = GitHubEvidenceVerifier(args.github_repo, token)
            except EvidenceError as exc:
                reasons.append(f"verificador indisponível: {exc}")

    if required_checks:
        # CI verde calculado, não declarado: sem verificador/head,
        # ci_green fica não-confirmado e o gate bloqueia.
        ci_green: bool | None = None
        if verifier is not None and head:
            check_reasons = checks_reasons(
                verifier, head, required_checks, label="CI do head")
            reasons.extend(check_reasons)
            ci_green = not check_reasons
    else:
        ci_green = True if args.ci_green == "true" else (
            False if args.ci_green == "false" else None
        )
    gate = evaluate_gate(review, ci_green=ci_green)
    reasons.extend(gate.reasons)

    reviewed = review.get("head_sha") if isinstance(review, dict) else None
    if not head:
        reasons.append(
            "head real do PR não informado (--head-sha); "
            "vínculo do review não confirmado"
        )
    elif isinstance(reviewed, str) and reviewed and head != reviewed:
        if args.changed_since_review_file:
            changed = _read_nul_paths(args.changed_since_review_file)
            if changed is None:
                changed = ["__diff_ilegivel__"]
        else:
            changed = [
                normalize_repo_path(c) or "__path_invalido__"
                for c in args.changed_since_review.split(",") if c.strip()
            ]
        # O sucessor pós-veredito só pode tocar o arquivo de review
        # efetivamente usado (--review), normalizado.
        review_path = Path(args.review)
        if review_path.is_absolute():
            try:
                review_path = review_path.relative_to(Path.cwd())
            except ValueError:
                pass  # fora do repo: diff relativo nunca casa (fail-closed)
        review_rel = normalize_repo_path(review_path.as_posix()) or "__fora__"
        if changed != [review_rel]:
            reasons.append(
                f"review é do SHA {reviewed}, head real é {head} e o diff "
                f"desde o revisado não é só {review_rel} "
                f"({changed or 'não informado'}); aprovação antiga não vale"
            )

    if args.changed_paths_file:
        changed_paths = _read_nul_paths(args.changed_paths_file)
        if changed_paths is None:
            reasons.append(
                "diff do PR ilegível (--changed-paths-file); "
                "docs_sync não conferido, fail-closed"
            )
        else:
            reasons.extend(docs_sync_reasons(review, changed_paths))
    elif isinstance(review, dict) and review.get("docs_sync") == "SYNCED" \
            and args.verify_evidence:
        # Com evidência ligada, SYNCED autodeclarado sem diff não passa.
        reasons.extend(docs_sync_reasons(review, None))

    if (args.verify_evidence or has_cap_exception) \
            and verifier is not None and head:
        reasons.extend(evidence_reasons(
            review, verifier, head_sha=head,
            required_checks=required_checks,
            pr_number=args.pr_number or None,
        ))
    elif has_cap_exception and verifier is None:
        reasons.append(
            "round_cap_exception sem verificador de evidência "
            "(repo/token); rodada extra não conferida, fail-closed")

    if args.state_db:
        if not args.github_repo or args.pr_number <= 0:
            reasons.append(
                "--state-db exige --github-repo e --pr-number para "
                "vincular o round; fail-closed"
            )
        elif isinstance(review, dict) and not reasons:
            # Só gate fechado consome rodada (REV-001 do PR #22):
            # gravar em execução reprovada travaria (repo, PR, round)
            # append-only e bloquearia correção no mesmo round.
            from .store import Store, StoreError

            try:
                with Store(args.state_db) as store:
                    store.record_review_round(
                        args.github_repo, args.pr_number,
                        review.get("round"), reviewed,
                        max_round=review_round_cap(review),
                    )
            except (StoreError, TypeError, ValueError) as exc:
                reasons.append(f"round persistido rejeitou o review: {exc}")

    if reasons:
        for reason in reasons:
            print(f"review-gate: BLOQUEADO — {reason}", file=sys.stderr)
        return 1
    print("review-gate: gate fechado (review aprovado no SHA do head, "
          "sem REV pendente, CI verde)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
