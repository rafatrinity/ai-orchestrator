"""Máquina de estados determinística da tarefa.

O fluxo vive em código, não em memória de prompt: transições fora do
mapa são rejeitadas com erro nomeando origem e destino.
"""

from __future__ import annotations

from enum import Enum


class TaskState(str, Enum):
    PROPOSED = "PROPOSED"
    CONSENSUS = "CONSENSUS"
    READY = "READY"
    IN_PROGRESS = "IN_PROGRESS"
    CI_PENDING = "CI_PENDING"
    IN_REVIEW = "IN_REVIEW"
    WAITING_REVIEWER = "WAITING_REVIEWER"
    ACTION_REQUIRED = "ACTION_REQUIRED"
    RETEST = "RETEST"
    READY_TO_MERGE = "READY_TO_MERGE"
    MERGED = "MERGED"
    POST_MERGE_CHECK = "POST_MERGE_CHECK"
    # Issue #11: escalação ao humano, cancelamento terminal e
    # estacionamento por auth degradada do canal (reflexo na tarefa
    # do DEGRADED_AUTH do provedor; não consome rodada de revisão).
    ESCALATED = "ESCALATED"
    CANCELLED = "CANCELLED"
    WAITING_AUTH = "WAITING_AUTH"


_CANCEL = frozenset({TaskState.CANCELLED})

TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PROPOSED: frozenset({TaskState.CONSENSUS}) | _CANCEL,
    # Sem convergência, volta para proposta reformulada ou escala
    # para o humano (invariant 5); canal sem auth estaciona.
    TaskState.CONSENSUS: frozenset({
        TaskState.READY, TaskState.PROPOSED, TaskState.ESCALATED,
        TaskState.WAITING_AUTH}) | _CANCEL,
    TaskState.READY: frozenset({TaskState.IN_PROGRESS}) | _CANCEL,
    TaskState.IN_PROGRESS: frozenset({
        TaskState.CI_PENDING, TaskState.WAITING_AUTH,
        TaskState.ESCALATED}) | _CANCEL,
    # CI vermelho volta para implementação; verde segue para revisão.
    TaskState.CI_PENDING: frozenset({
        TaskState.IN_REVIEW, TaskState.IN_PROGRESS}) | _CANCEL,
    TaskState.IN_REVIEW: frozenset({
        TaskState.ACTION_REQUIRED, TaskState.READY_TO_MERGE,
        TaskState.WAITING_REVIEWER, TaskState.ESCALATED,
        TaskState.WAITING_AUTH}) | _CANCEL,
    # Sem família distinta disponível estaciona; nunca autoaprova.
    TaskState.WAITING_REVIEWER: frozenset({
        TaskState.IN_REVIEW, TaskState.ESCALATED,
        TaskState.WAITING_AUTH}) | _CANCEL,
    TaskState.ACTION_REQUIRED: frozenset({
        TaskState.RETEST, TaskState.ESCALATED,
        TaskState.WAITING_AUTH}) | _CANCEL,
    TaskState.RETEST: frozenset({
        TaskState.CI_PENDING, TaskState.IN_REVIEW,
        TaskState.WAITING_AUTH, TaskState.ESCALATED}) | _CANCEL,
    # Gate pode reabrir (novo achado, CI quebrou) antes do merge.
    TaskState.READY_TO_MERGE: frozenset({
        TaskState.MERGED, TaskState.ACTION_REQUIRED}) | _CANCEL,
    # Merge feito não cancela nem escala: só pós-merge.
    TaskState.MERGED: frozenset({TaskState.POST_MERGE_CHECK}),
    # Terminal: falha no pós-merge vira tarefa nova (revert/correção),
    # não reabre esta.
    TaskState.POST_MERGE_CHECK: frozenset(),
    # Retomada após decisão humana registrada. O mapa puro lista os
    # destinos possíveis; o store restringe pelo estado de origem
    # (RESUME_TARGETS) para escalação não virar atalho de gate.
    TaskState.ESCALATED: frozenset({
        TaskState.PROPOSED, TaskState.CONSENSUS, TaskState.READY,
        TaskState.IN_PROGRESS, TaskState.RETEST, TaskState.IN_REVIEW,
        TaskState.WAITING_REVIEWER,
        TaskState.ACTION_REQUIRED}) | _CANCEL,
    # Terminal, sem saída.
    TaskState.CANCELLED: frozenset(),
    # Retomada após reauth só para o estado de origem (store impõe);
    # estacionar não consome rodada nem orçamento de review.
    TaskState.WAITING_AUTH: frozenset({
        TaskState.CONSENSUS, TaskState.IN_PROGRESS, TaskState.RETEST,
        TaskState.IN_REVIEW,
        TaskState.WAITING_REVIEWER, TaskState.ACTION_REQUIRED}) | _CANCEL,
}

# De onde a tarefa estacionou/escalou -> para onde pode retomar.
# WAITING_AUTH volta exatamente à origem; ESCALATED admite a decisão
# humana fechar o impasse (ex.: CONSENSUS -> READY), nunca pular
# para READY_TO_MERGE/MERGED.
RESUME_TARGETS: dict[TaskState, dict[TaskState, frozenset[TaskState]]] = {
    TaskState.WAITING_AUTH: {
        origin: frozenset({origin})
        for origin in (TaskState.CONSENSUS, TaskState.IN_PROGRESS,
                       TaskState.RETEST, TaskState.IN_REVIEW,
                       TaskState.WAITING_REVIEWER,
                       TaskState.ACTION_REQUIRED)
    },
    TaskState.ESCALATED: {
        TaskState.CONSENSUS: frozenset({
            TaskState.CONSENSUS, TaskState.READY, TaskState.PROPOSED}),
        TaskState.IN_REVIEW: frozenset({
            TaskState.IN_REVIEW, TaskState.ACTION_REQUIRED,
            TaskState.WAITING_REVIEWER}),
        TaskState.WAITING_REVIEWER: frozenset({
            TaskState.WAITING_REVIEWER, TaskState.IN_REVIEW}),
        TaskState.ACTION_REQUIRED: frozenset({
            TaskState.ACTION_REQUIRED, TaskState.IN_REVIEW}),
        # Orçamento/impasse na implementação: decisão humana retoma
        # exatamente onde parou (autor de novo), sem pular CI/gate.
        TaskState.IN_PROGRESS: frozenset({TaskState.IN_PROGRESS}),
        TaskState.RETEST: frozenset({TaskState.RETEST}),
    },
}

TERMINAL_STATES = frozenset(
    state for state, targets in TRANSITIONS.items() if not targets
)


class InvalidTransition(ValueError):
    """Transição fora do mapa, com origem e destino nomeados."""

    def __init__(self, origin: TaskState, target: TaskState) -> None:
        self.origin = origin
        self.target = target
        super().__init__(f"transição inválida: {origin.value} -> {target.value}")


def _coerce(value: TaskState | str) -> TaskState:
    if isinstance(value, TaskState):
        return value
    try:
        return TaskState(value)
    except ValueError:
        raise ValueError(f"estado desconhecido: {value!r}") from None


def can_transition(origin: TaskState | str, target: TaskState | str) -> bool:
    return _coerce(target) in TRANSITIONS[_coerce(origin)]


def transition(origin: TaskState | str, target: TaskState | str) -> TaskState:
    origin_state, target_state = _coerce(origin), _coerce(target)
    if target_state not in TRANSITIONS[origin_state]:
        raise InvalidTransition(origin_state, target_state)
    return target_state


def is_terminal(state: TaskState | str) -> bool:
    return _coerce(state) in TERMINAL_STATES
