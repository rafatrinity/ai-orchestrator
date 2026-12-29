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


TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.PROPOSED: frozenset({TaskState.CONSENSUS}),
    # Sem convergência, volta para proposta reformulada (ou escala).
    TaskState.CONSENSUS: frozenset({TaskState.READY, TaskState.PROPOSED}),
    TaskState.READY: frozenset({TaskState.IN_PROGRESS}),
    TaskState.IN_PROGRESS: frozenset({TaskState.CI_PENDING}),
    # CI vermelho volta para implementação; verde segue para revisão.
    TaskState.CI_PENDING: frozenset({TaskState.IN_REVIEW, TaskState.IN_PROGRESS}),
    TaskState.IN_REVIEW: frozenset(
        {
            TaskState.ACTION_REQUIRED,
            TaskState.READY_TO_MERGE,
            TaskState.WAITING_REVIEWER,
        }
    ),
    # Sem família distinta disponível estaciona; nunca autoaprova.
    TaskState.WAITING_REVIEWER: frozenset({TaskState.IN_REVIEW}),
    TaskState.ACTION_REQUIRED: frozenset({TaskState.RETEST}),
    TaskState.RETEST: frozenset({TaskState.CI_PENDING, TaskState.IN_REVIEW}),
    # Gate pode reabrir (novo achado, CI quebrou) antes do merge.
    TaskState.READY_TO_MERGE: frozenset(
        {TaskState.MERGED, TaskState.ACTION_REQUIRED}
    ),
    TaskState.MERGED: frozenset({TaskState.POST_MERGE_CHECK}),
    # Terminal: falha no pós-merge vira tarefa nova (revert/correção),
    # não reabre esta.
    TaskState.POST_MERGE_CHECK: frozenset(),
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
