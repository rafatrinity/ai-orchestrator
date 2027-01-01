"""Store SQLite do motor determinístico.

Estado operacional (tarefas, eventos, runs, locks, registros de gate,
estado de provedores/leases/orçamentos do gateway — schema v2;
rodadas de review persistidas por PR — schema v3; reservas de
orçamento/uso por canal — schema v4; missões do walking
skeleton — schema v5; fencing de locks — v7;
lease half-open exclusiva — v8) vive
fora do repositório versionado: o caminho default é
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
- **Eventos e registros de gate append-only.** Triggers recusam
  UPDATE/DELETE em `events` e `gate_records`; cada `record_gate`
  também grava evento `gate_recorded` na mesma transação.
- **Locks lógicos com expiração.** Lock expirado pode ser tomado;
  lock vigente de outro dono não; só o dono libera.
- **Rodada de review persistida e monotônica (issue #15).** O teto
  de 5 rodadas é do motor, não do ``round`` declarado no
  ``review.json``: registrar rodada menor que a já registrada para
  o mesmo repo+PR, ou a mesma rodada com outro SHA, é conflito —
  PR novo da mesma missão não reseta o contador se o motor reusar
  a identidade (repo+PR) registrada. Registros append-only.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from .review import MAX_REVIEW_ROUNDS, GateResult
from .states import (
    RESUME_TARGETS,
    InvalidTransition,
    TaskState,
    transition as _check_transition,
)

SCHEMA_VERSION = 9

_GATED_TARGETS = frozenset({TaskState.READY_TO_MERGE, TaskState.MERGED})
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")


def _valid_head(value: object) -> str | None:
    """Head válido (40 hex minúsculo exatos) ou None se ausente/inválido.

    SHA curto é ambíguo e não é identidade para decisão de gate
    (issue #18): valor legado curto/vazio conta como desconhecido,
    nunca como head utilizável.
    """
    if isinstance(value, str) and _COMMIT_SHA.fullmatch(value):
        return value
    return None


def _require_head(value: object, *, allow_none: bool) -> str | None:
    """Valida head_sha informado: None (se permitido) ou 40 hex exatos."""
    if value is None and allow_none:
        return None
    head = _valid_head(value)
    if head is None:
        raise StoreError(
            "head_sha deve ser SHA completo (40 hex minúsculo): "
            f"{value!r}"
        )
    return head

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
    expires_at REAL NOT NULL,
    fencing_token INTEGER NOT NULL DEFAULT 0
        CHECK (fencing_token >= 0)
);
CREATE TABLE IF NOT EXISTS gate_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    head_sha TEXT NOT NULL,
    allowed INTEGER NOT NULL,
    reasons TEXT NOT NULL DEFAULT '[]',
    recorded_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS gate_records_no_update
BEFORE UPDATE ON gate_records
BEGIN SELECT RAISE(ABORT, 'gate_records é append-only'); END;
CREATE TRIGGER IF NOT EXISTS gate_records_no_delete
BEFORE DELETE ON gate_records
BEGIN SELECT RAISE(ABORT, 'gate_records é append-only'); END;
CREATE TABLE IF NOT EXISTS provider_state (
    channel_id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    channel TEXT NOT NULL,
    family TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'HEALTHY', 'COOLDOWN_QUOTA', 'DEGRADED_LATENCY',
        'DEGRADED_AUTH', 'DISABLED'
    )),
    cooldown_until REAL,
    breaker_epoch INTEGER NOT NULL DEFAULT 0
        CHECK (breaker_epoch >= 0),
    capabilities TEXT NOT NULL DEFAULT '[]',
    concurrency_limit INTEGER NOT NULL CHECK (concurrency_limit >= 1),
    consecutive_latency_failures INTEGER NOT NULL DEFAULT 0
        CHECK (consecutive_latency_failures >= 0),
    last_error_kind TEXT,
    disabled_from_status TEXT,
    rpm_limit INTEGER CHECK (rpm_limit IS NULL OR rpm_limit >= 1),
    tpm_limit INTEGER CHECK (tpm_limit IS NULL OR tpm_limit >= 1),
    rpd_limit INTEGER CHECK (rpd_limit IS NULL OR rpd_limit >= 1),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_leases (
    lease_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES provider_state(channel_id),
    probe INTEGER NOT NULL DEFAULT 0 CHECK (probe IN (0, 1)),
    half_open INTEGER NOT NULL DEFAULT 0 CHECK (half_open IN (0, 1)),
    breaker_cooldown_until REAL,
    breaker_epoch INTEGER CHECK (breaker_epoch IS NULL OR breaker_epoch >= 0),
    acquired_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL REFERENCES provider_state(channel_id),
    kind TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS provider_events_no_update
BEFORE UPDATE ON provider_events
BEGIN SELECT RAISE(ABORT, 'provider_events é append-only'); END;
CREATE TRIGGER IF NOT EXISTS provider_events_no_delete
BEFORE DELETE ON provider_events
BEGIN SELECT RAISE(ABORT, 'provider_events é append-only'); END;
CREATE TABLE IF NOT EXISTS review_rounds (
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL CHECK (pr_number > 0),
    round INTEGER NOT NULL CHECK (round >= 1),
    head_sha TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    PRIMARY KEY (repo, pr_number, round)
);
CREATE TRIGGER IF NOT EXISTS review_rounds_no_update
BEFORE UPDATE ON review_rounds
BEGIN SELECT RAISE(ABORT, 'review_rounds é append-only'); END;
CREATE TRIGGER IF NOT EXISTS review_rounds_no_delete
BEFORE DELETE ON review_rounds
BEGIN SELECT RAISE(ABORT, 'review_rounds é append-only'); END;
CREATE TABLE IF NOT EXISTS budget_reservations (
    lease_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    channel_id TEXT NOT NULL,
    reserved_rounds INTEGER NOT NULL CHECK (reserved_rounds >= 0),
    reserved_requests INTEGER NOT NULL CHECK (reserved_requests >= 0),
    reserved_tokens INTEGER NOT NULL CHECK (reserved_tokens >= 0),
    actual_rounds INTEGER CHECK (actual_rounds IS NULL OR actual_rounds >= 0),
    actual_requests INTEGER CHECK (actual_requests IS NULL OR actual_requests >= 0),
    actual_tokens INTEGER CHECK (actual_tokens IS NULL OR actual_tokens >= 0),
    discrepancy TEXT NOT NULL DEFAULT '{}',
    authorized_calls INTEGER NOT NULL DEFAULT 0
        CHECK (authorized_calls >= 0),
    created_at REAL NOT NULL,
    reconciled_at REAL
);
CREATE TABLE IF NOT EXISTS provider_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id TEXT NOT NULL,
    requests INTEGER NOT NULL,
    tokens INTEGER NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS provider_usage_channel_time
    ON provider_usage (channel_id, created_at);
CREATE TABLE IF NOT EXISTS missions (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    repo TEXT NOT NULL,
    issue_number INTEGER NOT NULL CHECK (issue_number > 0),
    data TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS task_budgets (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id),
    max_rounds INTEGER NOT NULL CHECK (max_rounds >= 0),
    max_requests INTEGER NOT NULL CHECK (max_requests >= 0),
    max_tokens INTEGER NOT NULL CHECK (max_tokens >= 0),
    used_rounds INTEGER NOT NULL DEFAULT 0 CHECK (used_rounds >= 0),
    used_requests INTEGER NOT NULL DEFAULT 0 CHECK (used_requests >= 0),
    used_tokens INTEGER NOT NULL DEFAULT 0 CHECK (used_tokens >= 0),
    updated_at REAL NOT NULL
);
"""


class StoreError(RuntimeError):
    """Erro de uso do store (tarefa inexistente, conflito, guard)."""


class RunIdConflict(StoreError):
    """``run_id`` reusado com payload diferente do original."""


class GuardRejected(StoreError):
    """Guard gate↔transições reprovou a transição."""


class FencingError(StoreError):
    """Executor com fencing token obsoleto tentou escrever (#33)."""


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
        self._conn = sqlite3.connect(self.path, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        # Decisão medida (issue #18): contenção multi-processo com
        # BEGIN IMMEDIATE + busy_timeout de 5s serializou sem erro
        # (espera máxima observada < 0,1s em 8 processos); WAL não
        # entrou — journal rollback mantém backup/restore de um
        # arquivo só. Revisitar se espera real se aproximar do teto.
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self.migrate()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- schema -----------------------------------------------------

    def migrate(self) -> None:
        """Aplica o schema; idempotente e seguro de reaplicar.

        Sem ``executescript`` (que faz commit implícito antes): as
        instruções rodam uma a uma dentro de uma transação explícita,
        e banco de versão futura é recusado antes de qualquer DDL.
        """
        conn = self._conn
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN IMMEDIATE")
        try:
            has_meta = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name='schema_meta'"
            ).fetchone()
            if has_meta:
                row = conn.execute(
                    "SELECT value FROM schema_meta WHERE key='schema_version'"
                ).fetchone()
                if row is not None:
                    try:
                        current = int(row["value"])
                    except (TypeError, ValueError):
                        raise StoreError(
                            f"schema_version inválida: {row['value']!r}; "
                            "recusando interpretar"
                        ) from None
                    if current < 1:
                        raise StoreError(
                            f"schema_version inválida: {row['value']!r}; "
                            "recusando interpretar"
                        )
                    if current > SCHEMA_VERSION:
                        raise StoreError(
                            f"banco em schema v{row['value']}, motor suporta "
                            f"até v{SCHEMA_VERSION}; recusando interpretar"
                        )
            statement = ""
            for line in _SCHEMA.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    conn.execute(statement)
                    statement = ""
            if statement.strip():
                conn.execute(statement)
            # v3 -> v4: colunas de limite de taxa em tabela existente.
            cols = {r[1] for r in conn.execute(
                "PRAGMA table_info(provider_state)")}
            for col in ("rpm_limit", "tpm_limit", "rpd_limit"):
                if cols and col not in cols:
                    conn.execute(
                        f"ALTER TABLE provider_state ADD COLUMN {col}"
                        f" INTEGER CHECK ({col} IS NULL OR {col} >= 1)"
                    )
            # v5 -> v6: authorized_calls distingue a reserva inicial
            # (autorização da 1ª chamada) das chamadas seguintes.
            rcols = {r[1] for r in conn.execute(
                "PRAGMA table_info(budget_reservations)")}
            if rcols and "authorized_calls" not in rcols:
                conn.execute(
                    "ALTER TABLE budget_reservations ADD COLUMN"
                    " authorized_calls INTEGER NOT NULL DEFAULT 0"
                    " CHECK (authorized_calls >= 0)")
                # Reserva VIVA anterior à v6 pode já ter consumido
                # chamada sem authorize_call (o mecanismo não
                # existia): marcá-la com 0 trataria a próxima
                # chamada como "1ª autorizada pela reserva inicial"
                # e subcobriria o orçamento. Fail-closed: viva
                # migra como já autorizada; só reserva nova nasce 0.
                conn.execute(
                    "UPDATE budget_reservations"
                    " SET authorized_calls = 1"
                    " WHERE reconciled_at IS NULL")
            # v6 -> v7: fencing token monotônico nos locks (#33).
            # Lock legado migra com token 0; a próxima aquisição
            # (takeover ou renovação após expiração) emite token 1+,
            # e escrita com token 0/obsoleto é recusada.
            lcols = {r[1] for r in conn.execute(
                "PRAGMA table_info(locks)")}
            if lcols and "fencing_token" not in lcols:
                conn.execute(
                    "ALTER TABLE locks ADD COLUMN fencing_token"
                    " INTEGER NOT NULL DEFAULT 0"
                    " CHECK (fencing_token >= 0)")
            # v7 -> v8: lease half-open exclusiva (#46 rodada 2).
            # half_open marca a única chamada real pós-cooldown;
            # breaker_cooldown_until é o snapshot do cooldown que
            # ela está provando — resultado de lease de época
            # anterior (snapshot divergente) não sobrescreve um
            # cooldown rearmado. Lease legada migra normal (0/NULL):
            # resultado dela nunca reabilita canal degradado.
            pcols = {r[1] for r in conn.execute(
                "PRAGMA table_info(provider_leases)")}
            if pcols and "half_open" not in pcols:
                conn.execute(
                    "ALTER TABLE provider_leases ADD COLUMN half_open"
                    " INTEGER NOT NULL DEFAULT 0"
                    " CHECK (half_open IN (0, 1))")
            if pcols and "breaker_cooldown_until" not in pcols:
                conn.execute(
                    "ALTER TABLE provider_leases ADD COLUMN"
                    " breaker_cooldown_until REAL")
            # v8 -> v9: época monotônica do breaker (#46 rodada 4).
            # O snapshot breaker_cooldown_until colide quando um
            # rearm produz o mesmo timestamp; breaker_epoch é o
            # fencing token: provider_state incrementa a cada
            # transição/rearm e a lease grava a época provada.
            # Lease legada migra NULL: resultado dela nunca fecha
            # probe/half-open (fail-closed).
            scols = {r[1] for r in conn.execute(
                "PRAGMA table_info(provider_state)")}
            if scols and "breaker_epoch" not in scols:
                conn.execute(
                    "ALTER TABLE provider_state ADD COLUMN breaker_epoch"
                    " INTEGER NOT NULL DEFAULT 0"
                    " CHECK (breaker_epoch >= 0)")
            if pcols and "breaker_epoch" not in pcols:
                conn.execute(
                    "ALTER TABLE provider_leases ADD COLUMN breaker_epoch"
                    " INTEGER CHECK (breaker_epoch IS NULL"
                    " OR breaker_epoch >= 0)")
            # DDL é todo IF NOT EXISTS (v1 -> v2 só acrescenta tabelas);
            # a versão gravada avança na mesma transação.
            conn.execute(
                "INSERT INTO schema_meta (key, value)"
                " VALUES ('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )
        except BaseException:
            if started:
                conn.rollback()
            raise
        if started:
            conn.commit()

    @property
    def schema_version(self) -> int:
        row = self._conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        return int(row["value"])

    def backup(self, destination: str | Path) -> Path:
        """Backup consistente via API do SQLite (não cópia de arquivo).

        Funciona com o store aberto e escritores concorrentes; o
        destino é um banco completo e íntegro, restaurável abrindo
        um ``Store`` nele. Recusa sobrescrever o próprio banco.
        """
        dest = Path(destination)
        if dest.resolve() == self.path.resolve():
            raise StoreError("backup não pode sobrescrever o próprio banco")
        dest.parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(dest)
        try:
            self._conn.backup(target)
        finally:
            target.close()
        return dest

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
        head_sha = _require_head(head_sha, allow_none=True)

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

    def _event(self, task_id, run_id, kind, from_state, to_state, head_sha, ts,
               detail: dict[str, Any] | None = None):
        self._conn.execute(
            "INSERT INTO events (task_id, run_id, kind, from_state, to_state,"
            " head_sha, detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, run_id, kind, from_state, to_state, head_sha,
             json.dumps(detail or {}, sort_keys=True), ts),
        )

    # -- gate ---------------------------------------------------------

    def record_gate(
        self, task_id: str, head_sha: str, gate: GateResult,
        *, now: float | None = None,
    ) -> None:
        """Registra o veredito do gate para um SHA exato (append).

        Também grava evento ``gate_recorded`` na mesma transação.
        Sem ``run_id``: cada chamada é um registro novo (o mais
        recente para o SHA é o que vale no guard).
        """
        head = _require_head(head_sha, allow_none=False)
        if head_sha != head or not _COMMIT_SHA.fullmatch(head):
            raise StoreError(
                "head_sha do gate deve ser SHA completo (40 hex minúsculo)"
            )
        ts = time.time() if now is None else now
        # Leitura da tarefa dentro da mesma transação de escrita
        # (BEGIN IMMEDIATE): o estado gravado no evento é o vigente
        # no commit, e a FK de gate_records/events é conferida com
        # a linha travada — sem janela entre get_task e INSERT.
        started = not self._conn.in_transaction
        if started:
            self._conn.execute("BEGIN IMMEDIATE")
        try:
            task = self.get_task(task_id)
            if task is None:
                raise StoreError(f"tarefa inexistente: {task_id!r}")
            self._conn.execute(
                "INSERT INTO gate_records (task_id, head_sha, allowed, reasons,"
                " recorded_at) VALUES (?, ?, ?, ?, ?)",
                (
                    task_id, head, 1 if gate.allowed is True else 0,
                    json.dumps(list(gate.reasons)), ts,
                ),
            )
            self._event(
                task_id, None, "gate_recorded", task["state"], task["state"],
                head, ts,
                detail={"allowed": gate.allowed is True,
                        "reasons": list(gate.reasons)},
            )
        except BaseException:
            if started:
                self._conn.rollback()
            raise
        if started:
            self._conn.commit()

    def _latest_gate(self, task_id: str, head_sha: str | None):
        if not head_sha:
            return None
        return self._conn.execute(
            "SELECT allowed, reasons FROM gate_records"
            " WHERE task_id = ? AND head_sha = ? ORDER BY id DESC LIMIT 1",
            (task_id, head_sha),
        ).fetchone()

    def latest_gate(self, task_id: str,
                    head_sha: str | None) -> dict[str, Any] | None:
        """Último gate registrado p/ o head exato (leitura pública).

        Consumo de READY_TO_MERGE revalida contra este registro +
        base atual; estado sozinho nunca autoriza merge.
        """
        row = self._latest_gate(task_id, head_sha)
        if row is None:
            return None
        return {"allowed": row["allowed"] == 1,
                "reasons": json.loads(row["reasons"])}

    # -- transições ---------------------------------------------------

    def transition(
        self,
        task_id: str,
        target: TaskState | str,
        *,
        run_id: str,
        head_sha: str | None = None,
        now: float | None = None,
        fence: tuple[str, str, int] | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else now
        head_sha = _require_head(head_sha, allow_none=True)
        target_state = TaskState(target) if not isinstance(target, TaskState) else target

        def _do() -> dict[str, Any]:
            # Fencing dentro da mesma transação da escrita: executor
            # obsoleto não transiciona nem com check-then-write.
            self._assert_fence_locked(fence, now=ts)
            row = self._conn.execute(
                "SELECT state, head_sha FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise StoreError(f"tarefa inexistente: {task_id!r}")
            origin = TaskState(row["state"])
            # Máquina pura primeiro: fora do mapa, nada grava.
            _check_transition(origin, target_state)

            known_head = _valid_head(row["head_sha"])
            effective_head = head_sha if head_sha is not None else known_head

            if target_state in _GATED_TARGETS:
                # Gate é do SHA exato conhecido: informar outro SHA
                # não pode reusar gate antigo nem sobrescrever o head.
                if known_head is not None and head_sha not in (None, known_head):
                    raise GuardRejected(
                        f"{origin.value} -> {target_state.value} com head "
                        f"divergente do registrado ({known_head!r} != "
                        f"{head_sha!r}); gate antigo não vale para SHA novo"
                    )
                if not effective_head:
                    raise GuardRejected(
                        f"{origin.value} -> {target_state.value} exige head "
                        "conhecido e gate registrado para ele"
                    )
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

            if (origin in RESUME_TARGETS
                    or target_state in RESUME_TARGETS) \
                    and target_state is not TaskState.CANCELLED:
                # Estacionar/escalar e retomar não trocam o head
                # (REV-001 PR #23): commit novo informado aqui
                # pularia CI/reteste ao voltar para IN_REVIEW.
                # Head novo só entra pelo fluxo normal
                # (IN_PROGRESS -> CI_PENDING), nunca pela retomada.
                if head_sha is not None and head_sha != known_head:
                    raise GuardRejected(
                        f"{origin.value} -> {target_state.value} não "
                        f"pode trocar o head registrado "
                        f"({known_head!r} != {head_sha!r}); commit novo "
                        "exige CI_PENDING"
                    )

            if origin in RESUME_TARGETS and target_state is not TaskState.CANCELLED:
                # Retomada de ESCALATED/WAITING_AUTH restrita pela
                # origem registrada no evento de entrada (issue #11):
                # estacionar/escalar não é atalho para pular CI/gate.
                entry = self._conn.execute(
                    "SELECT from_state FROM events WHERE task_id = ?"
                    " AND kind = 'transition' AND to_state = ?"
                    " ORDER BY id DESC LIMIT 1",
                    (task_id, origin.value),
                ).fetchone()
                parked_from = entry["from_state"] if entry else None
                allowed = RESUME_TARGETS[origin].get(
                    TaskState(parked_from)) if parked_from else None
                if allowed is None or target_state not in allowed:
                    raise GuardRejected(
                        f"{origin.value} -> {target_state.value} sem "
                        f"origem válida registrada (estacionou de "
                        f"{parked_from!r}); retomada só para "
                        f"{sorted(t.value for t in allowed) if allowed else []}"
                    )

            if origin is TaskState.RETEST and target_state is TaskState.IN_REVIEW:
                # Critério (issue #10): só sem novo commit. Head novo ou
                # desconhecido não tem CI confirmado — volta por CI_PENDING.
                if known_head is None or (head_sha is not None and head_sha != known_head):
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

        if fence is not None:
            self.assert_fence(fence, now=ts)
        return self._run_once(
            run_id, "transition",
            {"task_id": task_id, "target": target_state.value,
             "head_sha": head_sha},
            _do,
        )

    # -- rodadas de review (issue #15) --------------------------------

    def record_review_round(
        self, repo: str, pr_number: int, round_no: int, head_sha: str,
        *, now: float | None = None,
        max_round: int = MAX_REVIEW_ROUNDS,
    ) -> dict[str, Any]:
        """Registra a rodada vinculada a repo+PR+SHA; monotônica.

        Mesma rodada+SHA de novo é idempotente; rodada menor que a
        máxima registrada (reset declarado) ou mesma rodada com SHA
        diferente é conflito. Acima do teto, recusado — teto só
        sobe p/ ``MAX+1`` com exceção registrada validada pelo
        review-gate (``review.review_round_cap``).
        """
        if (not isinstance(max_round, int)
                or isinstance(max_round, bool)
                or not MAX_REVIEW_ROUNDS <= max_round
                <= MAX_REVIEW_ROUNDS + 1):
            raise StoreError("max_round fora do teto/exceção válida")
        if not isinstance(repo, str) or not repo.strip():
            raise StoreError("repo obrigatório para registrar rodada")
        if (not isinstance(pr_number, int) or isinstance(pr_number, bool)
                or pr_number <= 0):
            raise StoreError("pr_number deve ser inteiro positivo")
        if (not isinstance(round_no, int) or isinstance(round_no, bool)
                or not 1 <= round_no <= max_round):
            raise StoreError(
                f"round deve ser inteiro entre 1 e {max_round}")
        head = _require_head(head_sha, allow_none=False)
        if head_sha != head or not re.fullmatch(r"[0-9a-f]{40}", head):
            raise StoreError("head_sha da rodada deve ser SHA completo (40 hex)")
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            rows = self._conn.execute(
                "SELECT round, head_sha FROM review_rounds"
                " WHERE repo = ? AND pr_number = ? ORDER BY round",
                (repo, pr_number),
            ).fetchall()
            if rows and round_no < rows[-1]["round"]:
                raise StoreError(
                    f"round declarado {round_no} menor que o já "
                    f"registrado ({rows[-1]['round']}) para "
                    f"{repo}#{pr_number}; teto não reseta")
            for row in rows:
                if row["round"] == round_no and row["head_sha"] == head:
                    return {"repo": repo, "pr_number": pr_number,
                            "round": round_no, "head_sha": head,
                            "recorded": False}
                if row["round"] == round_no:
                    raise StoreError(
                        f"rodada {round_no} do PR {repo}#{pr_number} já "
                        f"registrada para outro SHA ({row['head_sha']})")
            self._conn.execute(
                "INSERT INTO review_rounds (repo, pr_number, round,"
                " head_sha, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (repo, pr_number, round_no, head, ts),
            )
            return {"repo": repo, "pr_number": pr_number,
                    "round": round_no, "head_sha": head, "recorded": True}

    def review_rounds(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT repo, pr_number, round, head_sha FROM review_rounds"
            " WHERE repo = ? AND pr_number = ? ORDER BY round",
            (repo, pr_number),
        ).fetchall()
        return [dict(r) for r in rows]

    # -- missões (walking skeleton, issue #16) -------------------------

    def save_mission(self, task_id: str, repo: str, issue_number: int,
                     data: dict[str, Any], *, now: float | None = None,
                     fence: tuple[str, str, int] | None = None) -> dict[str, Any]:
        """Upsert do registro operacional da missão (JSON validado pelo runner)."""
        if self.get_task(task_id) is None:
            raise StoreError(f"tarefa inexistente: {task_id!r}")
        if not isinstance(repo, str) or not repo.strip():
            raise StoreError("repo da missão obrigatório")
        if (not isinstance(issue_number, int) or isinstance(issue_number, bool)
                or issue_number <= 0):
            raise StoreError("issue_number deve ser inteiro positivo")
        if not isinstance(data, dict):
            raise StoreError("data da missão deve ser objeto")
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            self._assert_fence_locked(fence, now=ts)
            self._conn.execute(
                "INSERT INTO missions (task_id, repo, issue_number, data,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(task_id) DO UPDATE SET repo=excluded.repo,"
                " issue_number=excluded.issue_number, data=excluded.data,"
                " updated_at=excluded.updated_at",
                (task_id, repo, issue_number,
                 json.dumps(data, sort_keys=True), ts, ts))
        return self.get_mission(task_id)  # type: ignore[return-value]

    def record_review_checkpoint(
        self, task_id: str, repo: str, issue_number: int,
        data: dict[str, Any], *, head_sha: str, gate: GateResult,
        pr_number: int, round_no: int, now: float | None = None,
        fence: tuple[str, str, int] | None = None,
    ) -> dict[str, Any]:
        """Checkpoint de review atômico: missão + gate + rodada.

        Uma única transação grava o ``pending_review`` da missão, o
        registro de gate (com evento) e a rodada monotônica do PR.
        Interromper depois disto e retomar reaplica o checkpoint sem
        rechamar revisor, recobrar orçamento nem duplicar rodada;
        interromper antes não grava nenhum dos três. Rodada já
        registrada com mesmo SHA é idempotente; com outro SHA, ou
        rodada menor que a máxima, é conflito e nada grava.
        """
        head = _require_head(head_sha, allow_none=False)
        if head_sha != head or not _COMMIT_SHA.fullmatch(head):
            raise StoreError("head_sha do checkpoint deve ser SHA completo")
        if (not isinstance(pr_number, int) or isinstance(pr_number, bool)
                or pr_number <= 0):
            raise StoreError("pr_number deve ser inteiro positivo")
        if (not isinstance(round_no, int) or isinstance(round_no, bool)
                or not 1 <= round_no <= MAX_REVIEW_ROUNDS):
            raise StoreError(
                f"round deve ser inteiro entre 1 e {MAX_REVIEW_ROUNDS}")
        if not isinstance(data, dict):
            raise StoreError("data da missão deve ser objeto")
        ts = time.time() if now is None else now
        started = not self._conn.in_transaction
        if started:
            self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._assert_fence_locked(fence, now=ts)
            task = self.get_task(task_id)
            if task is None:
                raise StoreError(f"tarefa inexistente: {task_id!r}")
            rows = self._conn.execute(
                "SELECT round, head_sha FROM review_rounds"
                " WHERE repo = ? AND pr_number = ? ORDER BY round",
                (repo, pr_number)).fetchall()
            if rows and round_no < rows[-1]["round"]:
                raise StoreError(
                    f"round {round_no} menor que o registrado "
                    f"({rows[-1]['round']}) para {repo}#{pr_number}")
            for row in rows:
                if row["round"] == round_no and row["head_sha"] != head:
                    raise StoreError(
                        f"rodada {round_no} de {repo}#{pr_number} já "
                        f"registrada para outro SHA ({row['head_sha']})")
            self._conn.execute(
                "INSERT INTO missions (task_id, repo, issue_number, data,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(task_id) DO UPDATE SET repo=excluded.repo,"
                " issue_number=excluded.issue_number, data=excluded.data,"
                " updated_at=excluded.updated_at",
                (task_id, repo, issue_number,
                 json.dumps(data, sort_keys=True), ts, ts))
            self._conn.execute(
                "INSERT INTO gate_records (task_id, head_sha, allowed,"
                " reasons, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (task_id, head, 1 if gate.allowed is True else 0,
                 json.dumps(list(gate.reasons)), ts))
            self._event(
                task_id, None, "gate_recorded", task["state"],
                task["state"], head, ts,
                detail={"allowed": gate.allowed is True,
                        "reasons": list(gate.reasons),
                        "checkpoint": True})
            if not any(r["round"] == round_no for r in rows):
                self._conn.execute(
                    "INSERT INTO review_rounds (repo, pr_number, round,"
                    " head_sha, recorded_at) VALUES (?, ?, ?, ?, ?)",
                    (repo, pr_number, round_no, head, ts))
        except BaseException:
            if started:
                self._conn.rollback()
            raise
        if started:
            self._conn.commit()
        return self.get_mission(task_id)  # type: ignore[return-value]

    def get_mission(self, task_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT task_id, repo, issue_number, data, created_at, updated_at"
            " FROM missions WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        out = dict(row); out["data"] = json.loads(out["data"]); return out

    # -- locks --------------------------------------------------------

    def acquire_lock(
        self, resource: str, owner: str, *, ttl_seconds: float,
        now: float | None = None,
    ) -> bool:
        """True se adquiriu/renovou; False se outro dono vigente segura."""
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
            or not math.isfinite(ttl_seconds)
            or ttl_seconds <= 0
        ):
            raise StoreError("ttl_seconds deve ser finito e positivo")
        for name, value in (("resource", resource), ("owner", owner)):
            if not isinstance(value, str) or not value.strip():
                raise StoreError(f"{name} do lock obrigatório e não vazio")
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


    # -- lock com fencing (#33) ---------------------------------------
    #
    # Lock comum (acquire_lock) só exclui; fencing invalida a
    # escrita de quem perdeu o lock: cada takeover emite token
    # monotônico maior e toda escrita da missão confere
    # (resource, owner, token) vigente na mesma transação.

    @staticmethod
    def _check_lock_args(resource: str, owner: str,
                         ttl_seconds: float) -> None:
        if (isinstance(ttl_seconds, bool)
                or not isinstance(ttl_seconds, (int, float))
                or not math.isfinite(ttl_seconds) or ttl_seconds <= 0):
            raise StoreError("ttl_seconds deve ser finito e positivo")
        for name, value in (("resource", resource), ("owner", owner)):
            if not isinstance(value, str) or not value.strip():
                raise StoreError(f"{name} do lock obrigatório e não vazio")

    def acquire_fenced_lock(
        self, resource: str, owner: str, *, ttl_seconds: float,
        now: float | None = None,
    ) -> int | None:
        """Token de fencing se adquiriu/renovou; None se outro vigente.

        Renovação do dono vigente mantém o token; takeover de lock
        expirado (ou reaquisição após expiração, mesmo dono) emite
        token+1 — escrita com token anterior é obsoleta.
        """
        self._check_lock_args(resource, owner, ttl_seconds)
        ts = time.time() if now is None else now
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT owner, expires_at, fencing_token FROM locks"
                " WHERE resource = ?", (resource,)).fetchone()
            if row is not None and row["expires_at"] > ts:
                if row["owner"] != owner:
                    return None
                token = int(row["fencing_token"]) or 1
                self._conn.execute(
                    "UPDATE locks SET expires_at = ?, fencing_token = ?"
                    " WHERE resource = ?",
                    (ts + ttl_seconds, token, resource))
                return token
            token = (int(row["fencing_token"]) + 1) if row else 1
            self._conn.execute(
                "INSERT INTO locks (resource, owner, acquired_at,"
                " expires_at, fencing_token) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(resource) DO UPDATE SET"
                " owner = excluded.owner,"
                " acquired_at = excluded.acquired_at,"
                " expires_at = excluded.expires_at,"
                " fencing_token = excluded.fencing_token",
                (resource, owner, ts, ts + ttl_seconds, token))
            return token

    def _assert_fence_locked(
            self, fence: tuple[str, str, int] | None, *,
            now: float) -> None:
        if fence is None:
            return
        resource, owner, token = fence
        row = self._conn.execute(
            "SELECT owner, expires_at, fencing_token FROM locks"
            " WHERE resource = ?", (resource,)).fetchone()
        if row is None or row["owner"] != owner \
                or int(row["fencing_token"]) != token \
                or row["expires_at"] <= now:
            raise FencingError(
                f"fencing obsoleto p/ {resource}: executor não é o "
                "dono vigente do lock; escrita recusada")

    def assert_fence(self, fence: tuple[str, str, int], *,
                     now: float | None = None) -> None:
        ts = time.time() if now is None else now
        self._assert_fence_locked(fence, now=ts)

    def release_fenced_lock(self, resource: str, owner: str,
                            token: int) -> bool:
        """Só o dono com o token vigente libera.

        A linha fica como tombstone expirado (não DELETE): o token
        é monotônico para sempre, próximo acquire emite token+1 e
        escrita obsoleta nunca volta a casar por reset do contador.
        """
        with self._conn:
            cur = self._conn.execute(
                "UPDATE locks SET expires_at = 0 WHERE resource = ?"
                " AND owner = ? AND fencing_token = ?"
                " AND expires_at > 0", (resource, owner, token))
            return cur.rowcount == 1
