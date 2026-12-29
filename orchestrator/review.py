"""Validador do review estruturado e cálculo do gate de merge.

Nenhum PR fica pronto para merge com item REV-XXX pendente, autor e
revisor da mesma família, docs desatualizados ou CI não verde.

Famílias de autor/revisor vêm da allowlist do núcleo
(``orchestrator/families.py``, issue #9): desconhecida é erro de
schema, com normalização strip/casefold antes da checagem.

Fail-closed em tudo: valor ausente, de tipo errado ou não confirmado
bloqueia — nunca libera. Em especial, o gate exige ``ci_green is
True`` explícito; ``None``/omitido significa "CI não confirmado" e
bloqueia. ``REJECTED_WITH_RATIONALE`` exige, além da justificativa,
evidência de concordância do revisor (``reviewer_agreed is True``) ou
referência de arbitragem registrada (``arbitration_ref`` não vazia).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .families import KNOWN_FAMILIES, normalize_family

VERDICTS = frozenset({"APPROVED", "REJECTED", "CHANGES_REQUESTED"})
DOCS_SYNC_VALUES = frozenset({"SYNCED", "STALE"})
SEVERITIES = frozenset({"BLOCKER", "IMPROVEMENT", "EXTRA_TEST", "NIT"})
DISPOSITIONS = frozenset(
    {"PENDING", "FIXED_IN_PR", "DEFERRED_TO_ISSUE", "REJECTED_WITH_RATIONALE"}
)
# Teto decidido por Rafael em 2026-12-29: 3 -> 5. Rodadas de nits e
# a entrada tardia da LICENSE no PR #25 estouraram o teto antigo sem
# impasse de arbitragem; escalação por não-convergência continua.
MAX_REVIEW_ROUNDS = 5

# fullmatch sempre: "$" casaria antes de um "\n" final e deixaria
# "REV-001\n" passar como id distinto, burlando a deduplicação.
# [0-9] e não \d: \d casa dígitos Unicode (ex.: "REV-٠١٢").
_ITEM_ID = re.compile(r"REV-[0-9]{3}")
_COMMIT_SHA = re.compile(r"[0-9a-f]{7,40}")
# head_sha do review: 40 hex exatos. SHA curto no review.json gerava
# falso negativo (workflow compara com o SHA completo do head) e
# ambiguidade; commit_sha de item segue 7-40.
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) \
        and value > 0


def review_round_cap(review: Any) -> int:
    """Teto aplicável: 5, ou 6 com exceção registrada válida.

    Exceção é decisão humana registrada no próprio review
    (``round_cap_exception`` com quem autorizou, data, motivo,
    referência e ``max_round``): concede **uma** rodada extra,
    nunca renumera nem vira teto novo. Autodeclaração não basta
    (REV-008 do PR #35): a exceção exige ``evidence`` apontando
    um comentário do GitHub no próprio PR
    (``{"type": "github_issue_comment", "pr_number": N,
    "comment_id": ID}``) e só vale depois de
    ``evidence.round_cap_exception_reasons`` conferir via API
    que o comentário existe, é do owner do repo
    (``author_association=OWNER``), está neste PR e carrega o
    marcador da autorização — sem essa verificação o gate
    bloqueia fail-closed (review_gate/mission). Aqui só a
    forma da evidência é exigida.
    """
    if not isinstance(review, dict):
        return MAX_REVIEW_ROUNDS
    exc = review.get("round_cap_exception")
    if not isinstance(exc, dict):
        return MAX_REVIEW_ROUNDS
    max_round = exc.get("max_round")
    evidence = exc.get("evidence")
    if (
        not isinstance(max_round, int)
        or isinstance(max_round, bool)
        or max_round != MAX_REVIEW_ROUNDS + 1
        or not _nonempty_str(exc.get("authorized_by"))
        or not _nonempty_str(exc.get("reason"))
        or not _nonempty_str(exc.get("ref"))
        or not isinstance(exc.get("date"), str)
        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
                            exc["date"])
        or not isinstance(evidence, dict)
        or evidence.get("type") != "github_issue_comment"
        or not _positive_int(evidence.get("pr_number"))
        or not _positive_int(evidence.get("comment_id"))
    ):
        return MAX_REVIEW_ROUNDS
    return max_round


def _one_of(value: Any, allowed: frozenset[str]) -> bool:
    # isinstance antes da pertinência: list/dict são não hashables e
    # "in frozenset" levantaria TypeError em vez de erro de schema.
    return isinstance(value, str) and value in allowed


def _validate_item(item: Any, index: int, seen_ids: set[str]) -> list[str]:
    prefix = f"items[{index}]"
    if not isinstance(item, dict):
        return [f"{prefix}: deve ser objeto"]
    errors: list[str] = []

    item_id = item.get("id")
    if not _nonempty_str(item_id) or not _ITEM_ID.fullmatch(item_id):
        errors.append(f"{prefix}.id: deve seguir o padrão REV-XXX")
    elif item_id in seen_ids:
        errors.append(f"{prefix}.id: duplicado ({item_id})")
    else:
        seen_ids.add(item_id)

    if not _one_of(item.get("severity"), SEVERITIES):
        errors.append(f"{prefix}.severity: deve ser um de {sorted(SEVERITIES)}")
    for name in ("category", "location", "description", "suggested_fix"):
        if not _nonempty_str(item.get(name)):
            errors.append(f"{prefix}.{name}: obrigatório e não vazio")

    disposition = item.get("disposition")
    if not _one_of(disposition, DISPOSITIONS):
        errors.append(
            f"{prefix}.disposition: deve ser um de {sorted(DISPOSITIONS)}"
        )
        return errors

    # Cada fechamento exige sua evidência; sem ela o item não fecha.
    if disposition == "FIXED_IN_PR":
        sha = item.get("commit_sha")
        if not _nonempty_str(sha) or not _COMMIT_SHA.fullmatch(sha):
            errors.append(
                f"{prefix}.commit_sha: FIXED_IN_PR exige SHA (7-40 hex minúsculo)"
            )
    elif disposition == "DEFERRED_TO_ISSUE":
        issue = item.get("issue_number")
        # bool é subclasse de int; True não é número de issue.
        if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
            errors.append(
                f"{prefix}.issue_number: DEFERRED_TO_ISSUE exige inteiro positivo"
            )
        if not _nonempty_str(item.get("rationale")):
            errors.append(
                f"{prefix}.rationale: DEFERRED_TO_ISSUE exige justificativa"
            )
    elif disposition == "REJECTED_WITH_RATIONALE":
        if not _nonempty_str(item.get("rationale")):
            errors.append(
                f"{prefix}.rationale: REJECTED_WITH_RATIONALE exige justificativa"
            )
        # Tipo validado sempre que a chave está presente e não-None,
        # mesmo se o outro campo já satisfizer: campo malformado não
        # passa despercebido atrás de um campo válido.
        if "reviewer_agreed" in item and item["reviewer_agreed"] is not None:
            if not isinstance(item["reviewer_agreed"], bool):
                errors.append(
                    f"{prefix}.reviewer_agreed: deve ser booleano"
                )
        if "arbitration_ref" in item and item["arbitration_ref"] is not None:
            if not _nonempty_str(item["arbitration_ref"]):
                errors.append(
                    f"{prefix}.arbitration_ref: deve ser string não vazia"
                )
        # Justificativa sozinha é o autor se absolvendo: exige a
        # concordância do revisor ou a arbitragem registrada.
        if item.get("reviewer_agreed") is not True and not _nonempty_str(
            item.get("arbitration_ref")
        ):
            errors.append(
                f"{prefix}: REJECTED_WITH_RATIONALE exige reviewer_agreed=true "
                "ou arbitration_ref não vazia"
            )
    return errors


def validate_review(review: Any) -> list[str]:
    """Retorna a lista de erros de schema; vazia significa válido."""
    if not isinstance(review, dict):
        return ["review: deve ser objeto"]
    errors: list[str] = []

    if not _one_of(review.get("verdict"), VERDICTS):
        errors.append(f"verdict: deve ser um de {sorted(VERDICTS)}")
    for name in ("author_family", "reviewer_family"):
        if not _nonempty_str(review.get(name)):
            errors.append(f"{name}: obrigatório e não vazio")
        elif normalize_family(review[name]) is None:
            # Allowlist (issue #9): typo não cria família nova capaz de
            # satisfazer author_family != reviewer_family sem revisão
            # cruzada real. Normalização strip/casefold antes da checagem.
            errors.append(
                f"{name}: família desconhecida {review[name]!r}; "
                f"allowlist: {sorted(KNOWN_FAMILIES)}"
            )

    cap = review_round_cap(review)
    if "round_cap_exception" in review and cap == MAX_REVIEW_ROUNDS:
        errors.append(
            "round_cap_exception: exige authorized_by/reason/ref "
            "não vazios, date AAAA-MM-DD, max_round="
            f"{MAX_REVIEW_ROUNDS + 1} e evidence "
            "{type: github_issue_comment, pr_number, comment_id} "
            "de comentário do owner no próprio PR (uma rodada "
            "extra registrada e verificável; autodeclaração não "
            "basta)")
    round_no = review.get("round")
    if (
        not isinstance(round_no, int)
        or isinstance(round_no, bool)
        or not 1 <= round_no <= cap
    ):
        errors.append(f"round: inteiro entre 1 e {cap}")

    head_sha = review.get("head_sha")
    if not _nonempty_str(head_sha) or not _FULL_SHA.fullmatch(head_sha):
        errors.append(
            "head_sha: obrigatório, SHA completo (40 hex minúsculo) "
            "do commit revisado"
        )
    if not _one_of(review.get("docs_sync"), DOCS_SYNC_VALUES):
        errors.append(f"docs_sync: deve ser um de {sorted(DOCS_SYNC_VALUES)}")

    items = review.get("items")
    if not isinstance(items, list):
        errors.append("items: deve ser lista (pode ser vazia)")
    else:
        seen_ids: set[str] = set()
        for index, item in enumerate(items):
            errors.extend(_validate_item(item, index, seen_ids))
    return errors


@dataclass(frozen=True)
class GateResult:
    allowed: bool
    reasons: list[str] = field(default_factory=list)


def evaluate_gate(review: Any, *, ci_green: bool | None = None) -> GateResult:
    """Calcula se o PR pode mergear. Qualquer motivo bloqueia."""
    errors = validate_review(review)
    if errors:
        return GateResult(False, [f"review inválido: {e}" for e in errors])

    reasons: list[str] = []
    if review["verdict"] != "APPROVED":
        reasons.append(f"veredito não aprovado: {review['verdict']}")
    # validate_review já garantiu famílias da allowlist; normalizar de
    # novo aqui mantém a comparação imune a caixa/espaço.
    author = normalize_family(review["author_family"])
    reviewer = normalize_family(review["reviewer_family"])
    if author == reviewer:
        reasons.append(
            "autor e revisor da mesma família "
            f"({review['author_family']}); revisão cruzada é obrigatória"
        )
    if review["docs_sync"] != "SYNCED":
        reasons.append("documentação desatualizada (docs_sync != SYNCED)")
    pending = [i["id"] for i in review["items"] if i["disposition"] == "PENDING"]
    if pending:
        reasons.append(f"itens REV pendentes: {', '.join(pending)}")
    if ci_green is False:
        reasons.append("CI não verde no SHA do head")
    elif ci_green is not True:
        # Fail-closed: omitido/None/"true"/0 não é CI confirmado.
        reasons.append(
            f"CI não confirmado verde (ci_green={ci_green!r}); "
            "o gate exige True explícito"
        )
    return GateResult(not reasons, reasons)
