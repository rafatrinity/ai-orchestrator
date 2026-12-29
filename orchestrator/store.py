"""Store SQLite do motor determinístico.

Estado operacional (tarefas, eventos, runs, locks, registros de gate)
vive fora do repositório versionado: o caminho default é
``~/.local/state/ai-orchestrator/state.sqlite3`` (ou a variável de
ambiente ``ORCHESTRATOR_STATE_DB``); testes passam um caminho tmp.

Garantias:

- **Schema versionado, migração idempotente.** Reabrir o store ou
  reaplicar a migração não duplica nada; banco de versão futura é
  recusado em vez de interpretado errado.
- **Transição só pela máquina de estados, transacional.** Transição
  inválida (ou guard reprovado) não grava nada: nem estado, nem
  evento, nem run.
- **``run_id`` idempotente.** Repetir o mesmo ``run_id`` com o mesmo
  payload devolve o resultado gravado sem duplicar efeito; reusar o
  ``run_id`` com payload diferente é conflito explícito.
- **Guard gate↔transições (issue #10).** Entrar em
  ``READY_TO_MERGE`` ou ``MERGED`` exige um ``GateResult.allowed is
  True`` registrado para o SHA exato do head (o mais recente para
  aquele SHA). ``RETEST → IN_REVIEW`` só sem novo commit: o head
  precisa ser conhecido e igual ao registrado; head novo (ou
  desconhecido) volta por ``CI_PENDING``.
- **Eventos append-only.** Triggers no banco recusam UPDATE/DELETE
  na tabela de eventos.
- **Locks lógicos com expiração.** Lock expirado pode ser tomado;
  lock vigente de outro dono não; só o dono libera.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from .review import GateResult
from .states import InvalidTransition, TaskState, transition as _check_transition

SCHEMA_VERSION = 1

_GATED_TARGETS = frozenset({TaskState.READY_TO_MERGE, TaskState.MERGED})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    repo TEXT,
    state TEXT NOT NULL,
    head_sha TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    run_id TEXT,
    kind TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    head_sha TEXT,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS events_no_update
BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events é append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete
BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events é append-only'); END;
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    result TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS locks (
    resource TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    acquired_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS gate_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    head_sha TEXT NOT NULL,
    allowed INTEGER NOT NULL,
    reasons TEXT NOT NULL DEFAULT '[]',
    recorded_at REAL NOT NULL
);
"""


class StoreError(RuntimeError):
    """Erro de uso do store (tarefa inexistente, conflito, guard)."""


class RunIdConflict(StoreError):
    """``run_id`` reusado com payload diferente do original."""


class GuardRejected(StoreError):
    """Guard gate↔transições reprovou a transição."""


def default_db_path() -> Path:
    env = os.environ.get("ORCHESTRATOR_STATE_DB")
    if env:
        return Path(env)
    return Path.home() / ".local" / "state" / "ai-orchestrator" / "state.sqlite3"


def _payload_hash(operation: str, payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"operation": operation, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class Store:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self.migrate()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- schema -----------------------------------------------------

    def migrate(self) -> None:
        """Aplica o schema; idempotente e seguro de reaplicar."""
        with self._conn:
            self._conn.executescript(_SCHEMA)
            row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO schema_meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif int(row["value"]) > SCHEMA_VERSION:
                raise StoreError(
                    f"banco em schema v{row['value']}, motor suporta até "
                    f"v{SCHEMA_VERSION}; recusando interpretar"
                )

    @property
    def schema_version(self) -> int:
        row = self._conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        return int(row["value"])

    # -- idempotência -----------------------------------------------

    def _run_once(
        self, run_id: str, operation: str, payload: dict[str, Any], fn
    ) -> dict[str, Any]:
        """Executa ``fn`` uma única vez por ``run_id``+payload.

        Tudo numa transação: se ``fn`` levanta (transição inválida,
        guard), nada é gravado — nem o run — e o mesmo ``run_id``
        pode ser tentado de novo depois da correção.
        """
        if not isinstance(run_id, str) or not run_id.strip():
            raise StoreError("run_id obrigatório e não vazio")
        digest = _payload_hash(operation, payload)
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT payload_hash, result FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is not None:
                if row["payload_hash"] != digest:
                    raise RunIdConflict(
                        f"run_id {run_id!r} já usado com payload diferente"
                    )
                return json.loads(row["result"])
            result = fn()
            self._conn.execute(
                "INSERT INTO runs (run_id, operation, payload_hash, result,"
                " created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    run_id,
                    operation,
                    digest,
                    json.dumps(result, sort_keys=True),
                    time.time(),
                ),
            )
            return result

    # -- tarefas ------------------------------------------------------

    def create_task(
        self,
        task_id: str,
        *,
        run_id: str,
        repo: str | None = None,
        head_sha: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now

        def _create() -> dict[str, Any]:
            existing = self._conn.execute(
                "SELECT id FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if existing is not None:
                raise StoreError(f"tarefa já existe: {task_id!r}")
            self._conn.execute(
                "INSERT INTO tasks (id, repo, state, head_sha, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, repo, TaskState.PROPOSED.value, head_sha, ts, ts),
            )
            self._event(task_id, run_id, "created", None,
                        TaskState.PROPOSED.value, head_sha, ts)
            return {"task_id": task_id, "state": TaskState.PROPOSED.value}

        return self._run_once(
            run_id, "create_task",
            {"task_id": task_id, "repo": repo, "head_sha": head_sha}, _create,
        )

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT id, repo, state, head_sha FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def events(self, task_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT kind, from_state, to_state, head_sha, run_id FROM events"
            " WHERE task_id = ? ORDER BY id",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def _event(self, task_id, run_id, kind, from_state, to_state, head_sha, ts):
        self._conn.execute(
            "INSERT INTO events (task_id, run_id, kind, from_state, to_state,"
            " head_sha, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, run_id, kind, from_state, to_state, head_sha, ts),
        )

    # -- gate ---------------------------------------------------------

    def record_gate(
        self, task_id: str, head_sha: str, gate: GateResult,
        *, now: float | None = None,
    ) -> None:
        """Registra o veredito do gate para um SHA exato (append)."""
        if not isinstance(head_sha, str) or not head_sha.strip():
            raise StoreError("head_sha obrigatório para registrar gate")
        if self.get_task(task_id) is None:
            raise StoreError(f"tarefa inexistente: {task_id!r}")
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute(
                "INSERT INTO gate_records (task_id, head_sha, allowed, reasons,"
                " recorded_at) VALUES (?, ?, ?, ?, ?)",
                (
                    task_id, head_sha, 1 if gate.allowed is True else 0,
                    json.dumps(list(gate.reasons)), ts,
                ),
            )

    def _latest_gate(self, task_id: str, head_sha: str | None):
        if not head_sha:
            return None
        return self._conn.execute(
            "SELECT allowed, reasons FROM gate_records"
            " WHERE task_id = ? AND head_sha = ? ORDER BY id DESC LIMIT 1",
            (task_id, head_sha),
        ).fetchone()

    # -- transições ---------------------------------------------------

    def transition(
        self,
        task_id: str,
        target: TaskState | str,
        *,
        run_id: str,
        head_sha: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        target_state = TaskState(target) if not isinstance(target, TaskState) else target

        def _do() -> dict[str, Any]:
            row = self._conn.execute(
                "SELECT state, head_sha FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise StoreError(f"tarefa inexistente: {task_id!r}")
            origin = TaskState(row["state"])
            # Máquina pura primeiro: fora do mapa, nada grava.
            _check_transition(origin, target_state)

            known_head = row["head_sha"]
            effective_head = head_sha if head_sha is not None else known_head

            if target_state in _GATED_TARGETS:
                gate = self._latest_gate(task_id, effective_head)
                if gate is None:
                    raise GuardRejected(
                        f"{origin.value} -> {target_state.value} exige gate "
                        f"registrado para o SHA {effective_head!r}; nenhum registro"
                    )
                if gate["allowed"] != 1:
                    reasons = json.loads(gate["reasons"])
                    raise GuardRejected(
                        f"{origin.value} -> {target_state.value} com gate "
                        f"aberto para {effective_head!r}: {'; '.join(reasons)}"
                    )

            if origin is TaskState.RETEST and target_state is TaskState.IN_REVIEW:
                # Critério (issue #10): só sem novo commit. Head novo ou
                # desconhecido não tem CI confirmado — volta por CI_PENDING.
                if not known_head or (head_sha is not None and head_sha != known_head):
                    raise GuardRejected(
                        "RETEST -> IN_REVIEW só sem novo commit "
                        f"(head registrado {known_head!r}, informado "
                        f"{head_sha!r}); com commit novo, passe por CI_PENDING"
                    )

            self._conn.execute(
                "UPDATE tasks SET state = ?, head_sha = ?, updated_at = ?"
                " WHERE id = ?",
                (target_state.value, effective_head, ts, task_id),
            )
            self._event(task_id, run_id, "transition", origin.value,
                        target_state.value, effective_head, ts)
            return {
                "task_id": task_id,
                "from_state": origin.value,
                "to_state": target_state.value,
                "head_sha": effective_head,
            }

        return self._run_once(
            run_id, "transition",
            {"task_id": task_id, "target": target_state.value,
             "head_sha": head_sha},
            _do,
        )

    # -- locks --------------------------------------------------------

    def acquire_lock(
        self, resource: str, owner: str, *, ttl_seconds: float,
        now: float | None = None,
    ) -> bool:
        """True se adquiriu/renovou; False se outro dono vigente segura."""
        if ttl_seconds <= 0:
            raise StoreError("ttl_seconds deve ser positivo")
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT owner, expires_at FROM locks WHERE resource = ?",
                (resource,),
            ).fetchone()
            if row is not None and row["owner"] != owner and row["expires_at"] > ts:
                return False
            self._conn.execute(
                "INSERT INTO locks (resource, owner, acquired_at, expires_at)"
                " VALUES (?, ?, ?, ?)"
                " ON CONFLICT(resource) DO UPDATE SET owner = excluded.owner,"
                " acquired_at = excluded.acquired_at,"
                " expires_at = excluded.expires_at",
                (resource, owner, ts, ts + ttl_seconds),
            )
            return True

    def release_lock(self, resource: str, owner: str) -> bool:
        """Só o dono libera; liberar lock alheio/inexistente é False."""
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM locks WHERE resource = ? AND owner = ?",
                (resource, owner),
            )
            return cur.rowcount == 1

    def lock_owner(
        self, resource: str, *, now: float | None = None
    ) -> str | None:
        ts = time.time() if now is None else now
        row = self._conn.execute(
            "SELECT owner, expires_at FROM locks WHERE resource = ?",
            (resource,),
        ).fetchone()
        if row is None or row["expires_at"] <= ts:
            return None
        return row["owner"]
