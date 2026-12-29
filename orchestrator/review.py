"""Validador do review estruturado e cálculo do gate de merge.

Nenhum PR fica pronto para merge com item REV-XXX pendente, autor e
revisor da mesma família, docs desatualizados ou CI não verde.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

VERDICTS = frozenset({"APPROVED", "REJECTED", "CHANGES_REQUESTED"})
DOCS_SYNC_VALUES = frozenset({"SYNCED", "STALE"})
SEVERITIES = frozenset({"BLOCKER", "IMPROVEMENT", "EXTRA_TEST", "NIT"})
DISPOSITIONS = frozenset(
    {"PENDING", "FIXED_IN_PR", "DEFERRED_TO_ISSUE", "REJECTED_WITH_RATIONALE"}
)
MAX_REVIEW_ROUNDS = 3

_ITEM_ID = re.compile(r"^REV-\d{3}$")
_COMMIT_SHA = re.compile(r"^[0-9a-f]{7,40}$")


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _validate_item(item: Any, index: int, seen_ids: set[str]) -> list[str]:
    prefix = f"items[{index}]"
    if not isinstance(item, dict):
        return [f"{prefix}: deve ser objeto"]
    errors: list[str] = []

    item_id = item.get("id")
    if not _nonempty_str(item_id) or not _ITEM_ID.match(item_id):
        errors.append(f"{prefix}.id: deve seguir o padrão REV-XXX")
    elif item_id in seen_ids:
        errors.append(f"{prefix}.id: duplicado ({item_id})")
    else:
        seen_ids.add(item_id)

    if item.get("severity") not in SEVERITIES:
        errors.append(f"{prefix}.severity: deve ser um de {sorted(SEVERITIES)}")
    for name in ("category", "location", "description"):
        if not _nonempty_str(item.get(name)):
            errors.append(f"{prefix}.{name}: obrigatório e não vazio")

    disposition = item.get("disposition")
    if disposition not in DISPOSITIONS:
        errors.append(
            f"{prefix}.disposition: deve ser um de {sorted(DISPOSITIONS)}"
        )
        return errors

    # Cada fechamento exige sua evidência; sem ela o item não fecha.
    if disposition == "FIXED_IN_PR":
        sha = item.get("commit_sha")
        if not _nonempty_str(sha) or not _COMMIT_SHA.match(sha):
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
    return errors


def validate_review(review: Any) -> list[str]:
    """Retorna a lista de erros de schema; vazia significa válido."""
    if not isinstance(review, dict):
        return ["review: deve ser objeto"]
    errors: list[str] = []

    if review.get("verdict") not in VERDICTS:
        errors.append(f"verdict: deve ser um de {sorted(VERDICTS)}")
    for name in ("author_family", "reviewer_family"):
        if not _nonempty_str(review.get(name)):
            errors.append(f"{name}: obrigatório e não vazio")

    round_no = review.get("round")
    if (
        not isinstance(round_no, int)
        or isinstance(round_no, bool)
        or not 1 <= round_no <= MAX_REVIEW_ROUNDS
    ):
        errors.append(f"round: inteiro entre 1 e {MAX_REVIEW_ROUNDS}")

    if review.get("docs_sync") not in DOCS_SYNC_VALUES:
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
    author = review["author_family"].strip().casefold()
    reviewer = review["reviewer_family"].strip().casefold()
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
    return GateResult(not reasons, reasons)
