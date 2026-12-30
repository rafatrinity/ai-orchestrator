"""Provider gateway + circuit breaker determinístico (issue #3).

Nenhuma chamada real a provedor acontece aqui: este módulo decide
*qual canal pode ser chamado agora* e registra o resultado que o
chamador observou. Estado vive no SQLite do store (schema v2:
``provider_state``, ``provider_leases``, ``provider_events``
append-only, ``task_budgets``), fora do repositório.

Regras (fail-closed em tudo):

- **Família da allowlist** (``orchestrator/families.py``, issue #9):
  canal com família desconhecida não registra; autor desconhecido
  não pede revisão. Typo nunca cria família nova.
- **Revisão nunca na família do autor.** Sem canal de família
  distinta disponível, a seleção devolve ``WAITING_REVIEWER`` com o
  motivo e o próximo instante conhecido — autoaprovação não existe
  como caminho de código.
- **Cooldown é exato.** Quota (429) marca ``COOLDOWN_QUOTA`` com
  ``cooldown_until`` (``Retry-After`` quando o chamador o fornece,
  senão o default do gateway). Canal em cooldown não é selecionado
  nem depois de vencido: vencimento só o torna elegível a *probe*;
  volta a ``HEALTHY`` apenas com sucesso de probe registrado.
- **Auth/CAPTCHA não tem loop.** Marca ``DEGRADED_AUTH``, sem
  expiração automática e sem probe; só volta por recuperação
  explícita registrada (humano resolveu o login). O resultado sinaliza
  ``notify=True`` para o chamador avisar o humano uma vez.
- **Latência degrada com limiar.** Timeouts consecutivos até o
  limiar mantêm ``HEALTHY`` (contando); ao atingir, ``DEGRADED_LATENCY``
  com cooldown e o mesmo ciclo de probe do cooldown de quota.
- **Concorrência por lease com expiração.** Selecionar para uso é
  ``acquire``: escolha + lease numa transação só, respeitando
  ``concurrency_limit``. Lease expirado não conta (crash do chamador
  não trava o canal para sempre). ``select`` é só leitura (peek).
- **Tetos por tarefa.** Rodadas/requests/tokens com orçamento
  registrado no store; consumo é atômico e tudo-ou-nada: estourar
  qualquer teto não consome nada. Sem orçamento registrado, consumo
  é recusado (fail-closed). ``acquire`` com ``task_id`` consome o
  custo na mesma transação da lease — sem canal, sem consumo.

Relógio injetável (``clock`` no construtor ou ``now=`` por chamada)
para testes determinísticos de expiração e bordas.
"""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Iterator

from .families import family_for_model, normalize_family, require_family
from .states import TaskState
from .store import Store


class ProviderStatus(str, Enum):
    HEALTHY = "HEALTHY"
    COOLDOWN_QUOTA = "COOLDOWN_QUOTA"
    DEGRADED_LATENCY = "DEGRADED_LATENCY"
    DEGRADED_AUTH = "DEGRADED_AUTH"
    DISABLED = "DISABLED"


# Estados que só voltam via probe com sucesso após o cooldown vencer.
_PROBEABLE = frozenset(
    {ProviderStatus.COOLDOWN_QUOTA, ProviderStatus.DEGRADED_LATENCY}
)

CHANNEL_KINDS = frozenset({"api", "web"})
# Capabilities conhecidas do núcleo (issue #18): typo não registra
# canal que nunca seleciona nem estaciona tarefa em silêncio.
# Adicionar capability é mudança de código revisável.
KNOWN_CAPABILITIES = frozenset({"code", "review", "research", "plan", "verify"})
OUTCOMES = frozenset({"success", "quota", "auth", "timeout", "error",
                      "transient"})

_CHANNEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*")
_CAPABILITY = re.compile(r"[a-z0-9][a-z0-9_-]*")


class GatewayError(RuntimeError):
    """Uso inválido do gateway ou estado que recusa a operação."""


class BudgetExceeded(GatewayError):
    """Consumo estouraria um teto da tarefa; nada foi consumido."""


@dataclass(frozen=True)
class ProviderChannel:
    channel_id: str
    provider: str
    model: str
    channel: str
    family: str
    status: ProviderStatus
    cooldown_until: float | None
    capabilities: tuple[str, ...]
    concurrency_limit: int
    in_flight: int
    consecutive_latency_failures: int
    last_error_kind: str | None
    rpm_limit: int | None = None
    tpm_limit: int | None = None
    rpd_limit: int | None = None
    breaker_epoch: int = 0


@dataclass(frozen=True)
class Selection:
    """Resultado de select/acquire: canal ou motivo de espera."""

    channel: ProviderChannel | None
    reason: str
    lease_id: str | None = None
    # WAITING_REVIEWER quando a espera é por revisor de família
    # distinta; None para espera genérica (ex.: tudo em cooldown).
    waiting_state: TaskState | None = None
    next_available_at: float | None = None

    @property
    def available(self) -> bool:
        return self.channel is not None


@dataclass(frozen=True)
class OutcomeResult:
    channel_id: str
    status: ProviderStatus
    cooldown_until: float | None
    # True em DEGRADED_AUTH: o chamador deve notificar o humano (uma
    # vez, sem loop de retry contra CAPTCHA/login).
    notify: bool = False


@dataclass(frozen=True)
class Budget:
    task_id: str
    max_rounds: int
    max_requests: int
    max_tokens: int
    used_rounds: int = 0
    used_requests: int = 0
    used_tokens: int = 0

    @property
    def remaining(self) -> dict[str, int]:
        return {
            "rounds": self.max_rounds - self.used_rounds,
            "requests": self.max_requests - self.used_requests,
            "tokens": self.max_tokens - self.used_tokens,
        }


def _finite_number(value: object, *, field: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise GatewayError(f"{field} deve ser número finito: {value!r}")
    return float(value)


def _positive_seconds(value: object, *, field: str) -> float:
    seconds = _finite_number(value, field=field)
    if seconds <= 0:
        raise GatewayError(f"{field} deve ser positivo: {value!r}")
    return seconds


def _nonnegative_int(value: object, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GatewayError(f"{field} deve ser inteiro >= 0: {value!r}")
    return value


def _nonempty(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GatewayError(f"{field} obrigatório e não vazio: {value!r}")
    return value.strip()


def _capabilities(values: object) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not hasattr(values, "__iter__"):
        raise GatewayError(f"capabilities deve ser coleção de strings: {values!r}")
    normalized: set[str] = set()
    for value in values:  # type: ignore[union-attr]
        if not isinstance(value, str):
            raise GatewayError(f"capability deve ser string: {value!r}")
        capability = value.strip().casefold()
        if not _CAPABILITY.fullmatch(capability) or \
                capability not in KNOWN_CAPABILITIES:
            raise GatewayError(
                f"capability desconhecida: {value!r}; "
                f"conhecidas: {sorted(KNOWN_CAPABILITIES)}"
            )
        normalized.add(capability)
    if not normalized:
        raise GatewayError("capabilities não pode ser vazio")
    return tuple(sorted(normalized))


def _capability(value: object) -> str:
    if not isinstance(value, str):
        raise GatewayError(f"capability deve ser string: {value!r}")
    capability = value.strip().casefold()
    if not _CAPABILITY.fullmatch(capability) or \
            capability not in KNOWN_CAPABILITIES:
        raise GatewayError(
            f"capability desconhecida: {value!r}; "
            f"conhecidas: {sorted(KNOWN_CAPABILITIES)}"
        )
    return capability


class ProviderGateway:
    def __init__(
        self,
        store: Store,
        *,
        clock: Callable[[], float] = time.time,
        default_quota_cooldown_seconds: float = 3600.0,
        latency_failure_threshold: int = 3,
        latency_cooldown_seconds: float = 300.0,
        default_lease_ttl_seconds: float = 3600.0,
    ) -> None:
        self._store = store
        self._conn = store._conn  # mesmo pacote; transação compartilhada
        self._clock = clock
        self._quota_cooldown = _positive_seconds(
            default_quota_cooldown_seconds,
            field="default_quota_cooldown_seconds",
        )
        if (
            isinstance(latency_failure_threshold, bool)
            or not isinstance(latency_failure_threshold, int)
            or latency_failure_threshold < 1
        ):
            raise GatewayError(
                "latency_failure_threshold deve ser inteiro >= 1: "
                f"{latency_failure_threshold!r}"
            )
        self._latency_threshold = latency_failure_threshold
        self._latency_cooldown = _positive_seconds(
            latency_cooldown_seconds, field="latency_cooldown_seconds"
        )
        self._lease_ttl = _positive_seconds(
            default_lease_ttl_seconds, field="default_lease_ttl_seconds"
        )

    @classmethod
    def from_profile(cls, store: Store, profile, **kwargs) -> "ProviderGateway":
        """Defaults do gateway vêm do perfil validado (issue #17)."""
        return cls(
            store,
            default_quota_cooldown_seconds=(
                profile.default_quota_cooldown_seconds),
            latency_failure_threshold=profile.latency_failure_threshold,
            latency_cooldown_seconds=profile.latency_cooldown_seconds,
            default_lease_ttl_seconds=profile.default_lease_ttl_seconds,
            **kwargs,
        )

    # -- infra --------------------------------------------------------

    def _now(self, now: float | None) -> float:
        return _finite_number(self._clock() if now is None else now, field="now")

    @contextmanager
    def _write(self) -> Iterator[None]:
        conn = self._conn
        started = not conn.in_transaction
        if started:
            conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if started:
                conn.rollback()
            raise
        if started:
            conn.commit()

    def _event(self, channel_id: str, kind: str, ts: float,
               detail: dict[str, Any] | None = None) -> None:
        self._conn.execute(
            "INSERT INTO provider_events (channel_id, kind, detail, created_at)"
            " VALUES (?, ?, ?, ?)",
            (channel_id, kind, json.dumps(detail or {}, sort_keys=True), ts),
        )

    def _row(self, channel_id: str):
        return self._conn.execute(
            "SELECT * FROM provider_state WHERE channel_id = ?", (channel_id,)
        ).fetchone()

    def _require_row(self, channel_id: object):
        channel_id = _nonempty(channel_id, field="channel_id")
        row = self._row(channel_id)
        if row is None:
            raise GatewayError(f"canal inexistente: {channel_id!r}")
        return row

    def _in_flight(self, channel_id: str, ts: float) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM provider_leases"
            " WHERE channel_id = ? AND expires_at > ?",
            (channel_id, ts),
        ).fetchone()
        return int(row["n"])

    def _cleanup_expired_leases_locked(self, ts: float) -> None:
        """Remove leases vencidas; chamar dentro de ``_write``."""
        self._conn.execute(
            "DELETE FROM provider_leases WHERE expires_at <= ?", (ts,)
        )

    def _to_channel(self, row, ts: float) -> ProviderChannel:
        return ProviderChannel(
            channel_id=row["channel_id"],
            provider=row["provider"],
            model=row["model"],
            channel=row["channel"],
            family=row["family"],
            status=ProviderStatus(row["status"]),
            cooldown_until=row["cooldown_until"],
            capabilities=tuple(json.loads(row["capabilities"])),
            concurrency_limit=int(row["concurrency_limit"]),
            in_flight=self._in_flight(row["channel_id"], ts),
            consecutive_latency_failures=int(
                row["consecutive_latency_failures"]
            ),
            last_error_kind=row["last_error_kind"],
            rpm_limit=row["rpm_limit"],
            tpm_limit=row["tpm_limit"],
            rpd_limit=row["rpd_limit"],
            breaker_epoch=int(row["breaker_epoch"]),
        )

    # -- registro -----------------------------------------------------

    def register_channel(
        self,
        channel_id: str,
        *,
        provider: str,
        model: str,
        channel: str,
        family: str,
        capabilities,
        concurrency_limit: int = 1,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        rpd_limit: int | None = None,
        now: float | None = None,
    ) -> ProviderChannel:
        """Registra (ou atualiza metadados de) um canal.

        Re-registrar nunca reseta status/cooldown/falhas — recarregar
        a configuração não pode ser um bypass do circuit breaker — e
        a família de um canal existente é imutável.
        """
        ts = self._now(now)
        channel_id = _nonempty(channel_id, field="channel_id")
        if not _CHANNEL_ID.fullmatch(channel_id):
            raise GatewayError(f"channel_id inválido: {channel_id!r}")
        provider = _nonempty(provider, field="provider")
        model = _nonempty(model, field="model")
        channel = _nonempty(channel, field="channel").casefold()
        if channel not in CHANNEL_KINDS:
            raise GatewayError(
                f"channel deve ser um de {sorted(CHANNEL_KINDS)}: {channel!r}"
            )
        try:
            family = require_family(family, field="family")
        except ValueError as exc:
            raise GatewayError(str(exc)) from None
        model_family = family_for_model(model)
        if model_family is None:
            raise GatewayError(
                f"modelo desconhecido no registro do núcleo: {model!r}; "
                "adicione-o em orchestrator/families.py via PR revisável"
            )
        if model_family != family:
            raise GatewayError(
                f"modelo {model!r} é da família {model_family!r}, "
                f"não {family!r}; família não se declara contra o modelo"
            )
        caps = _capabilities(capabilities)
        limits = {}
        for name, value in (("rpm_limit", rpm_limit),
                            ("tpm_limit", tpm_limit),
                            ("rpd_limit", rpd_limit)):
            if value is not None and (
                    isinstance(value, bool) or not isinstance(value, int)
                    or value < 1):
                raise GatewayError(
                    f"{name} deve ser inteiro >= 1 ou None: {value!r}")
            limits[name] = value
        if (
            isinstance(concurrency_limit, bool)
            or not isinstance(concurrency_limit, int)
            or concurrency_limit < 1
        ):
            raise GatewayError(
                f"concurrency_limit deve ser inteiro >= 1: {concurrency_limit!r}"
            )
        with self._write():
            existing = self._row(channel_id)
            if existing is None:
                self._conn.execute(
                    "INSERT INTO provider_state (channel_id, provider, model,"
                    " channel, family, status, cooldown_until, capabilities,"
                    " concurrency_limit, consecutive_latency_failures,"
                    " last_error_kind, rpm_limit, tpm_limit, rpd_limit,"
                    " created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, 'HEALTHY', NULL, ?, ?, 0, NULL,"
                    " ?, ?, ?, ?, ?)",
                    (channel_id, provider, model, channel, family,
                     json.dumps(list(caps)), concurrency_limit,
                     limits["rpm_limit"], limits["tpm_limit"],
                     limits["rpd_limit"], ts, ts),
                )
                self._event(channel_id, "registered", ts,
                            {"family": family, "channel": channel})
            else:
                if existing["family"] != family:
                    raise GatewayError(
                        f"família do canal {channel_id!r} é imutável "
                        f"({existing['family']!r} != {family!r})"
                    )
                self._conn.execute(
                    "UPDATE provider_state SET provider = ?, model = ?,"
                    " channel = ?, capabilities = ?, concurrency_limit = ?,"
                    " rpm_limit = ?, tpm_limit = ?, rpd_limit = ?,"
                    " updated_at = ? WHERE channel_id = ?",
                    (provider, model, channel, json.dumps(list(caps)),
                     concurrency_limit, limits["rpm_limit"],
                     limits["tpm_limit"], limits["rpd_limit"],
                     ts, channel_id),
                )
                self._event(channel_id, "metadata_updated", ts, {})
            return self._to_channel(self._row(channel_id), ts)

    def get_channel(
        self, channel_id: str, *, now: float | None = None
    ) -> ProviderChannel | None:
        ts = self._now(now)
        row = self._row(_nonempty(channel_id, field="channel_id"))
        return self._to_channel(row, ts) if row is not None else None

    def list_channels(
        self, *, now: float | None = None
    ) -> list[ProviderChannel]:
        ts = self._now(now)
        rows = self._conn.execute(
            "SELECT * FROM provider_state ORDER BY channel_id"
        ).fetchall()
        return [self._to_channel(row, ts) for row in rows]

    def events(self, channel_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT kind, detail, created_at FROM provider_events"
            " WHERE channel_id = ? ORDER BY id",
            (_nonempty(channel_id, field="channel_id"),),
        ).fetchall()
        return [
            {"kind": r["kind"], "detail": json.loads(r["detail"]),
             "created_at": r["created_at"]}
            for r in rows
        ]

    # -- seleção ------------------------------------------------------

    def _rate_blocked_until(self, row, ts: float, requests: int,
                            tokens: int) -> float | None:
        """Instante em que a janela libera, ou None se cabe agora.

        Contadores RPM/TPM (60s) e RPD (86400s) sobre o uso
        registrado (reserva de pior caso, ajustada na reconciliação):
        cota se descobre antes da chamada, não só no 429.
        """
        checks = (
            (row["rpm_limit"], 60.0, "requests", requests),
            (row["tpm_limit"], 60.0, "tokens", tokens),
            (row["rpd_limit"], 86400.0, "requests", requests),
        )
        blocked_until = None
        for limit, window, column, cost in checks:
            if limit is None:
                continue
            if cost > int(limit):
                # Custo sozinho acima do teto nunca cabe, nem com a
                # janela vazia: prometer ts+window seria promessa
                # falsa. Infinito interno; _candidates não o expõe
                # como next_available_at.
                blocked_until = math.inf
                continue
            rows = self._conn.execute(
                f"SELECT SUM({column}) AS amount, created_at"
                " FROM provider_usage"
                " WHERE channel_id = ? AND created_at > ?"
                " GROUP BY created_at ORDER BY created_at",
                (row["channel_id"], ts - window),
            ).fetchall()
            total = sum(int(r["amount"]) for r in rows)
            if total + cost > int(limit):
                # Instante exato em que expira uso suficiente para
                # caber o custo — não só o mais antigo (que pode não
                # liberar o bastante e prometer cedo demais).
                excess = total + cost - int(limit)
                until = ts + window
                for r in rows:
                    excess -= int(r["amount"])
                    if excess <= 0:
                        until = float(r["created_at"]) + window
                        break
                blocked_until = (until if blocked_until is None
                                 else max(blocked_until, until))
        return blocked_until

    def _record_usage_locked(self, channel_id: str, requests: int,
                             tokens: int, ts: float) -> None:
        self._conn.execute(
            "INSERT INTO provider_usage (channel_id, requests, tokens,"
            " created_at) VALUES (?, ?, ?, ?)",
            (channel_id, requests, tokens, ts),
        )

    def _candidates(
        self, capability: str, exclude_family: str | None, ts: float,
        *, cost_requests: int = 1, cost_tokens: int = 0,
        exclude_channel_ids: frozenset[str] = frozenset(),
        half_open: bool = False,
    ) -> tuple[list[ProviderChannel], float | None, bool, bool]:
        """(selecionáveis, próximo instante, há família distinta, probe devido).

        Ordenação determinística: menor carga relativa, depois
        channel_id. Só HEALTHY com vaga de concorrência é selecionável.
        ``next_available`` é o menor instante futuro conhecido em que
        algo pode mudar: fim de cooldown ou expiração de lease de
        canal lotado. Cooldown já vencido não seleciona — vira probe
        devido (``probe_due``), e só sucesso de probe reabilita.
        """
        rows = self._conn.execute(
            "SELECT * FROM provider_state ORDER BY channel_id"
        ).fetchall()
        selectable: list[ProviderChannel] = []
        next_available: float | None = None
        has_distinct_family = False
        probe_due = False

        def _note(instant: float) -> None:
            nonlocal next_available
            next_available = (
                instant if next_available is None
                else min(next_available, instant)
            )

        for row in rows:
            # Defesa em profundidade: linha com família fora da
            # allowlist (só possível fora do gateway) nunca seleciona
            # nem conta como família distinta.
            family = normalize_family(row["family"])
            if family is None:
                continue
            caps = tuple(json.loads(row["capabilities"]))
            if capability not in caps:
                continue
            if exclude_family is not None and family == exclude_family:
                continue
            if row["channel_id"] in exclude_channel_ids:
                continue
            has_distinct_family = True
            channel = self._to_channel(row, ts)
            if channel.status is not ProviderStatus.HEALTHY:
                if channel.status in _PROBEABLE:
                    if channel.cooldown_until is None:
                        # Estado que o gateway nunca grava; fail-closed,
                        # sem probe nem seleção.
                        pass
                    elif channel.cooldown_until > ts:
                        _note(channel.cooldown_until)
                        continue
                    elif not half_open:
                        probe_due = True
                        continue
                    # half-open (#46): cooldown vencido, a chamada
                    # real do acquire é o probe (lease+orçamento
                    # normais; sucesso reabilita, transient rearma).
                    # EXCLUSIVO (rodada 2): só com ZERO leases ativas
                    # no canal — concurrency_limit não autoriza
                    # stampede pós-cooldown nem lease concorrente
                    # com probe/half-open em voo. acquire roda em
                    # BEGIN IMMEDIATE, então checar+inserir é
                    # atômico entre processos.
                    if channel.in_flight > 0:
                        lease = self._conn.execute(
                            "SELECT MIN(expires_at) AS expiry FROM"
                            " provider_leases WHERE channel_id = ?"
                            " AND expires_at > ?",
                            (channel.channel_id, ts),
                        ).fetchone()
                        if lease is not None and lease["expiry"] is not None:
                            _note(float(lease["expiry"]))
                        continue
                else:
                    continue
            blocked_until = self._rate_blocked_until(
                row, ts, cost_requests, cost_tokens)
            if blocked_until is not None:
                if math.isfinite(blocked_until):
                    _note(blocked_until)
                continue
            if channel.in_flight >= channel.concurrency_limit:
                lease = self._conn.execute(
                    "SELECT MIN(expires_at) AS expiry FROM provider_leases"
                    " WHERE channel_id = ? AND expires_at > ?",
                    (channel.channel_id, ts),
                ).fetchone()
                if lease is not None and lease["expiry"] is not None:
                    _note(float(lease["expiry"]))
                continue
            selectable.append(channel)
        selectable.sort(
            key=lambda c: (
                c.status is not ProviderStatus.HEALTHY,
                c.in_flight / c.concurrency_limit, c.channel_id)
        )
        return selectable, next_available, has_distinct_family, probe_due

    def _selection(
        self,
        capability: str,
        exclude_family: str | None,
        ts: float,
        *,
        for_review: bool,
        cost_requests: int = 1,
        cost_tokens: int = 0,
        exclude_channel_ids: frozenset[str] = frozenset(),
        half_open: bool = False,
    ) -> Selection:
        selectable, next_available, has_distinct, probe_due = (
            self._candidates(capability, exclude_family, ts,
                             cost_requests=cost_requests,
                             cost_tokens=cost_tokens,
                             exclude_channel_ids=exclude_channel_ids,
                             half_open=half_open)
        )
        if selectable:
            return Selection(selectable[0], "canal disponível")
        probe_note = (
            "; há canal com cooldown vencido aguardando probe com sucesso"
            if probe_due else ""
        )
        if for_review:
            if not has_distinct:
                reason = (
                    "nenhum canal de família distinta do autor com a "
                    f"capability {capability!r}; estacionando sem "
                    "autoaprovação"
                )
            else:
                reason = (
                    "canais de família distinta indisponíveis (cooldown, "
                    "degradados, desabilitados ou sem vaga de "
                    f"concorrência){probe_note}; estacionando sem "
                    "autoaprovação"
                )
            return Selection(
                None, reason,
                waiting_state=TaskState.WAITING_REVIEWER,
                next_available_at=next_available,
            )
        return Selection(
            None,
            f"nenhum canal HEALTHY com capability {capability!r} e vaga "
            f"de concorrência{probe_note}",
            next_available_at=next_available,
        )

    def select(
        self,
        capability: str,
        *,
        exclude_family: str | None = None,
        exclude_channel_ids: frozenset[str] | set[str] | None = None,
        now: float | None = None,
    ) -> Selection:
        """Peek de seleção (sem lease, sem consumo)."""
        ts = self._now(now)
        exclude = None
        if exclude_family is not None:
            try:
                exclude = require_family(exclude_family, field="exclude_family")
            except ValueError as exc:
                raise GatewayError(str(exc)) from None
        return self._selection(
            _capability(capability), exclude, ts, for_review=False,
            exclude_channel_ids=frozenset(
                _nonempty(c, field="exclude_channel_ids")
                for c in (exclude_channel_ids or ())),
        )

    def select_reviewer(
        self,
        author_family: str,
        *,
        capability: str = "review",
        exclude_channel_ids: frozenset[str] | set[str] | None = None,
        now: float | None = None,
    ) -> Selection:
        """Peek de revisor: família distinta ou WAITING_REVIEWER."""
        ts = self._now(now)
        try:
            author = require_family(author_family, field="author_family")
        except ValueError as exc:
            raise GatewayError(str(exc)) from None
        return self._selection(
            _capability(capability), author, ts, for_review=True,
            exclude_channel_ids=frozenset(
                _nonempty(c, field="exclude_channel_ids")
                for c in (exclude_channel_ids or ())),
        )

    def acquire(
        self,
        capability: str,
        *,
        exclude_family: str | None = None,
        exclude_channel_ids: frozenset[str] | set[str] | None = None,
        for_review: bool = False,
        author_family: str | None = None,
        task_id: str | None = None,
        cost_rounds: int = 0,
        cost_requests: int = 1,
        cost_tokens: int = 0,
        lease_ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> Selection:
        """Seleciona e reserva (lease) atomicamente.

        Com ``for_review=True``, ``author_family`` é obrigatório e a
        família do autor é excluída; sem revisor distinto devolve
        ``WAITING_REVIEWER`` sem lease e sem consumo. Com ``task_id``,
        o custo é consumido do orçamento na mesma transação; sem
        canal ou sem orçamento, nada é consumido nem reservado.
        """
        ts = self._now(now)
        capability = _capability(capability)
        if for_review:
            if author_family is None:
                raise GatewayError(
                    "acquire(for_review=True) exige author_family"
                )
            try:
                exclude = require_family(author_family, field="author_family")
            except ValueError as exc:
                raise GatewayError(str(exc)) from None
            if exclude_family is not None:
                raise GatewayError(
                    "informe author_family ou exclude_family, não ambos"
                )
        elif exclude_family is not None:
            try:
                exclude = require_family(exclude_family, field="exclude_family")
            except ValueError as exc:
                raise GatewayError(str(exc)) from None
        else:
            exclude = None
        costs = {
            "rounds": _nonnegative_int(cost_rounds, field="cost_rounds"),
            "requests": _nonnegative_int(cost_requests, field="cost_requests"),
            "tokens": _nonnegative_int(cost_tokens, field="cost_tokens"),
        }
        ttl = (
            self._lease_ttl
            if lease_ttl_seconds is None
            else _positive_seconds(lease_ttl_seconds, field="lease_ttl_seconds")
        )
        if task_id is not None:
            task_id = _nonempty(task_id, field="task_id")
            if costs["requests"] < 1:
                raise GatewayError(
                    "acquire com task_id consome pelo menos 1 request; "
                    "custo zero não fura o teto"
                )
        with self._write():
            self._cleanup_expired_leases_locked(ts)
            # Uso mais velho que a maior janela (RPD 86400s) não
            # influencia contador algum; podar evita crescimento
            # sem limite da tabela operacional.
            self._conn.execute(
                "DELETE FROM provider_usage WHERE created_at <= ?",
                (ts - 86400.0,))
            selection = self._selection(
                capability, exclude, ts, for_review=for_review,
                cost_requests=max(costs["requests"], 1),
                cost_tokens=costs["tokens"],
                exclude_channel_ids=frozenset(
                    _nonempty(c, field="exclude_channel_ids")
                    for c in (exclude_channel_ids or ())),
                half_open=True,
            )
            if not selection.available:
                return selection
            if task_id is not None:
                self._consume_budget_locked(task_id, costs, ts)
            lease_id = uuid.uuid4().hex
            half_open = (
                selection.channel.status is not ProviderStatus.HEALTHY)
            self._conn.execute(
                "INSERT INTO provider_leases (lease_id, channel_id, probe,"
                " half_open, breaker_cooldown_until, breaker_epoch,"
                " acquired_at, expires_at)"
                " VALUES (?, ?, 0, ?, ?, ?, ?, ?)",
                (lease_id, selection.channel.channel_id,
                 1 if half_open else 0,
                 selection.channel.cooldown_until if half_open else None,
                 selection.channel.breaker_epoch,
                 ts, ts + ttl),
            )
            # Reserva de pior caso: o orçamento já contou o custo
            # estimado; a reconciliação ajusta para o efetivo que o
            # adaptador reportar. Uso do canal conta a reserva.
            self._record_usage_locked(
                selection.channel.channel_id,
                max(costs["requests"], 1), costs["tokens"], ts)
            if task_id is not None:
                self._conn.execute(
                    "INSERT INTO budget_reservations (lease_id, task_id,"
                    " channel_id, reserved_rounds, reserved_requests,"
                    " reserved_tokens, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (lease_id, task_id, selection.channel.channel_id,
                     costs["rounds"], costs["requests"],
                     costs["tokens"], ts),
                )
            self._event(selection.channel.channel_id, "lease_acquired", ts,
                        {"capability": capability, "task_id": task_id,
                         "half_open": half_open})
            channel = self._to_channel(
                self._row(selection.channel.channel_id), ts
            )
            return Selection(channel, selection.reason, lease_id=lease_id)

    def release(self, lease_id: str) -> bool:
        """Libera lease normal; inexistente/já liberada/de probe é False.

        Lease de probe nunca sai por aqui: só ``record_probe_result``
        fecha probe, senão o half-open some sem veredito.
        """
        lease_id = _nonempty(lease_id, field="lease_id")
        with self._write():
            cur = self._conn.execute(
                "DELETE FROM provider_leases"
                " WHERE lease_id = ? AND probe = 0", (lease_id,)
            )
            return cur.rowcount == 1

    def authorize_call(
        self, lease_id: str, *, cost_requests: int = 1,
        cost_tokens: int = 0, now: float | None = None,
    ) -> dict[str, Any]:
        """Autoriza UMA chamada sob uma lease viva.

        REV-003 PR #27: adaptador multi-chamada (auto-verificação)
        não pode gastar além da reserva inicial do acquire. Cada
        chamada pede autorização ao motor antes de sair: orçamento
        da tarefa e rate-limit do canal são conferidos e a reserva
        cresce atomicamente; sem teto, BudgetExceeded/GatewayError
        e nada é consumido.
        """
        ts = self._now(now)
        lease_id = _nonempty(lease_id, field="lease_id")
        costs = {
            "rounds": 0,
            "requests": _nonnegative_int(cost_requests,
                                         field="cost_requests"),
            "tokens": _nonnegative_int(cost_tokens, field="cost_tokens"),
        }
        if costs["requests"] < 1:
            raise GatewayError("authorize_call consome pelo menos 1 request")
        with self._write():
            lease = self._conn.execute(
                "SELECT channel_id, probe, half_open,"
                " breaker_cooldown_until, breaker_epoch, expires_at"
                " FROM provider_leases"
                " WHERE lease_id = ?", (lease_id,)).fetchone()
            if lease is None or lease["probe"] != 0:
                raise GatewayError(f"lease inexistente/de probe: {lease_id!r}")
            if float(lease["expires_at"]) <= ts:
                raise GatewayError(f"lease expirada: {lease_id!r}")
            reservation = self._conn.execute(
                "SELECT * FROM budget_reservations WHERE lease_id = ?",
                (lease_id,)).fetchone()
            if reservation is None:
                raise GatewayError(
                    f"sem reserva de orçamento para a lease {lease_id!r}")
            if reservation["reconciled_at"] is not None:
                raise GatewayError(
                    f"lease {lease_id!r} já reconciliada; chamada nova"
                    " exige acquire novo")
            # B1 rodada 2: a reserva inicial do acquire JÁ é a
            # autorização da primeira chamada (1 request + tokens
            # estimados). Cobrar a 1ª chamada de novo duplicava a
            # reserva e orçamento de 1 request nunca chamava.
            # Primeira autorização só cobra o delta acima do pior
            # caso já reservado; seguintes cobram integral.
            first = int(reservation["authorized_calls"]) == 0
            delta = {
                "rounds": 0,
                "requests": 0 if first else costs["requests"],
                "tokens": (max(0, costs["tokens"]
                               - int(reservation["reserved_tokens"]))
                           if first else costs["tokens"]),
            }
            row = self._require_row(lease["channel_id"])
            # Época do breaker (#46 rodada 2): chamada nova não sai
            # sob lease cuja época já foi rearmada/substituída —
            # half-open só enquanto prova o cooldown do snapshot;
            # lease normal não chama com cooldown futuro vigente.
            status = ProviderStatus(row["status"])
            if status in (ProviderStatus.DISABLED,
                          ProviderStatus.DEGRADED_AUTH):
                raise GatewayError(
                    f"canal {status.value}; chamada nova recusada")
            if lease["half_open"]:
                if (status not in _PROBEABLE
                        or lease["breaker_epoch"] is None
                        or int(lease["breaker_epoch"])
                        != int(row["breaker_epoch"])
                        or row["cooldown_until"] is None
                        or row["cooldown_until"] > ts):
                    raise GatewayError(
                        "lease half-open de época vencida/rearmada;"
                        " chamada nova exige acquire novo")
            elif (lease["breaker_epoch"] is None
                    or int(lease["breaker_epoch"])
                    != int(row["breaker_epoch"])):
                # Época monotônica (#46 rodada 4): qualquer
                # transição/rearm do breaker invalida lease antiga,
                # mesmo com cooldown_until idêntico ao anterior.
                raise GatewayError(
                    "cooldown rearmado após o acquire; chamada nova"
                    " sob lease antiga recusada")
            blocked = self._rate_blocked_until(
                row, ts, delta["requests"], delta["tokens"])
            if blocked is not None:
                raise GatewayError(
                    "rate-limit do canal bloqueia a chamada"
                    f" (libera em {blocked})")
            budget = self._consume_budget_locked(
                reservation["task_id"], delta, ts)
            self._conn.execute(
                "UPDATE budget_reservations SET"
                " reserved_requests = reserved_requests + ?,"
                " reserved_tokens = reserved_tokens + ?,"
                " authorized_calls = authorized_calls + 1"
                " WHERE lease_id = ?",
                (delta["requests"], delta["tokens"], lease_id))
            self._record_usage_locked(
                lease["channel_id"], delta["requests"],
                delta["tokens"], ts)
            self._event(lease["channel_id"], "call_authorized", ts,
                        {"lease_id": lease_id, "costs": dict(costs),
                         "delta": dict(delta), "first_call": first})
            return {"lease_id": lease_id, "costs": dict(costs),
                    "delta": dict(delta), "first_call": first,
                    "remaining": budget.remaining}

    # -- circuit breaker ----------------------------------------------

    def record_outcome(
        self,
        channel_id: str,
        outcome: str,
        *,
        lease_id: str,
        retry_after_seconds: float | None = None,
        actual_rounds: int | None = None,
        actual_requests: int | None = None,
        actual_tokens: int | None = None,
        now: float | None = None,
    ) -> OutcomeResult:
        """Registra o resultado observado de uma chamada normal.

        ``success`` só reabilita canal HEALTHY (zera falhas de
        latência): canal em cooldown/degradado só volta por probe, e
        ``DEGRADED_AUTH`` só por recuperação explícita — sucesso
        avulso não fura o breaker. ``lease_id`` é obrigatório
        (issue #18): outcome sem lease não muda estado/cooldown —
        resultado só vale vinculado à chamada que o produziu. A
        lease é liberada na mesma transação; precisa ser do canal,
        normal (não de probe) e vigente — expirada descarta o
        resultado sem aplicar outcome. ``actual_*`` reportados pelo
        adaptador reconciliam a reserva de orçamento na mesma
        transação (omitido = reserva).
        """
        ts = self._now(now)
        if not isinstance(outcome, str) or outcome not in OUTCOMES:
            raise GatewayError(
                f"outcome deve ser um de {sorted(OUTCOMES)}: {outcome!r}"
            )
        retry_after = None
        if retry_after_seconds is not None:
            retry_after = _finite_number(
                retry_after_seconds, field="retry_after_seconds"
            )
            if retry_after < 0:
                raise GatewayError(
                    f"retry_after_seconds não pode ser negativo: {retry_after!r}"
                )
        actuals = {}
        for name, value in (("rounds", actual_rounds),
                            ("requests", actual_requests),
                            ("tokens", actual_tokens)):
            if value is not None:
                actuals[name] = _nonnegative_int(
                    value, field=f"actual_{name}")
        lease_id = _nonempty(lease_id, field="lease_id")
        with self._write():
            row = self._require_row(channel_id)
            lease = self._release_lease_locked(
                lease_id, row["channel_id"], ts)
            if actuals:
                self._reconcile_locked(lease_id, actuals, ts)
            result = self._apply_outcome(
                row, outcome, retry_after, ts, lease=lease)
            self._event(row["channel_id"], f"outcome_{outcome}", ts,
                        {"status": result.status.value,
                         "cooldown_until": result.cooldown_until})
            return result

    def _release_lease_locked(
        self, lease_id: str, channel_id: str, ts: float
    ):
        lease_id = _nonempty(lease_id, field="lease_id")
        row = self._conn.execute(
            "SELECT channel_id, probe, half_open,"
            " breaker_cooldown_until, breaker_epoch, acquired_at,"
            " expires_at"
            " FROM provider_leases WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        if row is None:
            raise GatewayError(f"lease inexistente: {lease_id!r}")
        if row["channel_id"] != channel_id:
            raise GatewayError(
                f"lease {lease_id!r} é do canal {row['channel_id']!r}, "
                f"não de {channel_id!r}"
            )
        if row["probe"] != 0:
            raise GatewayError(
                f"lease {lease_id!r} é de probe; feche com "
                "record_probe_result, não com record_outcome"
            )
        if row["expires_at"] <= ts:
            raise GatewayError(
                f"lease {lease_id!r} expirada; resultado descartado "
                "sem aplicar outcome"
            )
        self._conn.execute(
            "DELETE FROM provider_leases WHERE lease_id = ?", (lease_id,)
        )
        return row

    def _apply_outcome(
        self, row, outcome: str, retry_after: float | None, ts: float,
        *, lease=None,
    ) -> OutcomeResult:
        channel_id = row["channel_id"]
        status = ProviderStatus(row["status"])
        if status in (ProviderStatus.DISABLED, ProviderStatus.DEGRADED_AUTH):
            # Resultado de lease anterior ao disable/auth (#46
            # rodada 2): descartado sem crash e sem sobrescrever —
            # lease já consumida e orçamento reconciliado pelo
            # chamador. DISABLED só sai por enable manual e
            # DEGRADED_AUTH só por recover_auth explícito.
            return OutcomeResult(
                channel_id, status, row["cooldown_until"])
        if lease is not None and status in _PROBEABLE:
            # Época divergente = resultado velho: lease normal da
            # era HEALTHY (snapshot NULL) ou half-open de cooldown
            # já rearmado não reabilita, não rearma de novo, não
            # estende nem troca o estado — devolve o estado vigente.
            # Só a lease half-open exclusiva do snapshot vigente
            # (cooldown vencido) aplica outcome sobre canal degradado.
            if not (lease["half_open"]
                    and lease["breaker_epoch"] is not None
                    and int(lease["breaker_epoch"])
                    == int(row["breaker_epoch"])
                    and row["cooldown_until"] is not None
                    and row["cooldown_until"] <= ts):
                # Exceção fail-safe: auth/quota de lease velha são
                # sinal duro e só apertam o breaker (auth degrada,
                # quota nunca encurta cooldown) — aplicar é seguro.
                if outcome not in ("auth", "quota"):
                    return OutcomeResult(
                        channel_id, status, row["cooldown_until"])
        if (lease is not None and lease["half_open"]
                and status is ProviderStatus.HEALTHY
                and outcome != "success"):
            # Canal já reabilitado por outra via enquanto o
            # half-open voava: falha velha não degrada de novo.
            return OutcomeResult(channel_id, status, None)
        failures = int(row["consecutive_latency_failures"])
        cooldown_until = row["cooldown_until"]
        last_error = row["last_error_kind"]
        notify = False

        if outcome == "success":
            # Só chega aqui HEALTHY, probe (lease=None, guardado em
            # record_probe_result) ou half-open exclusivo do
            # snapshot vigente: sucesso reabilita na mesma transação.
            status = ProviderStatus.HEALTHY
            failures, cooldown_until, last_error = 0, None, None
        elif outcome == "quota":
            status = ProviderStatus.COOLDOWN_QUOTA
            # Cooldown nunca encurta por outcome novo: um 429 de
            # chamada antiga em voo não antecipa o probe.
            candidate = ts + (
                self._quota_cooldown if retry_after is None else retry_after
            )
            cooldown_until = (
                candidate
                if cooldown_until is None
                else max(cooldown_until, candidate)
            )
            last_error = "quota"
        elif outcome == "auth":
            status = ProviderStatus.DEGRADED_AUTH
            cooldown_until = None
            last_error = "auth"
            notify = True
        elif outcome == "timeout":
            failures += 1
            last_error = "timeout"
            # Rearm: limiar atingido ou falha de probe (lease=None
            # só vem de record_probe_result) — probe que deu timeout
            # não deixa o cooldown vencido p/ probe imediato em loop,
            # mesmo abaixo do limiar de latência (REV-011).
            if failures >= self._latency_threshold or lease is None:
                # Em COOLDOWN_QUOTA o status de quota manda (timeout
                # não encurta nem troca o cooldown de quota).
                if status is not ProviderStatus.COOLDOWN_QUOTA:
                    status = ProviderStatus.DEGRADED_LATENCY
                candidate = ts + self._latency_cooldown
                cooldown_until = (
                    candidate
                    if cooldown_until is None
                    else max(cooldown_until, candidate)
                )
        elif outcome == "transient":
            # 5xx transitório do provedor (#46): cooldown curto
            # (Retry-After se vier) + half-open na retomada; nunca
            # mata a missão nem encurta cooldown de quota vigente.
            failures += 1
            last_error = "transient"
            if status is not ProviderStatus.COOLDOWN_QUOTA:
                status = ProviderStatus.DEGRADED_LATENCY
            candidate = ts + (
                self._latency_cooldown if retry_after is None
                else retry_after
            )
            cooldown_until = (
                candidate
                if cooldown_until is None or cooldown_until <= ts
                else max(cooldown_until, candidate)
            )
        else:  # error genérico: registra sem degradar sozinho
            last_error = "error"

        # Época monotônica: transição de status/cooldown ou rearm
        # (quota/transient/auth, mesmo com cooldown_until idêntico)
        # invalida leases da época anterior. Outcome sem transição
        # (success/error/timeout abaixo do limiar em HEALTHY) não
        # invalida leases concorrentes vivas.
        bump = (
            status is not ProviderStatus(row["status"])
            or cooldown_until != row["cooldown_until"]
            or outcome in ("quota", "transient", "auth")
            # Timeout que rearma (limiar ou probe) incrementa a
            # época mesmo com status/cooldown idênticos — colisão
            # de timestamp não ressuscita lease da época anterior
            # (REV-011, simétrico a quota/transient/auth).
            or (outcome == "timeout"
                and (failures >= self._latency_threshold
                     or lease is None))
        )
        self._conn.execute(
            "UPDATE provider_state SET status = ?, cooldown_until = ?,"
            " consecutive_latency_failures = ?, last_error_kind = ?,"
            " breaker_epoch = breaker_epoch + ?,"
            " updated_at = ? WHERE channel_id = ?",
            (status.value, cooldown_until, failures, last_error,
             1 if bump else 0, ts, channel_id),
        )
        return OutcomeResult(channel_id, status, cooldown_until, notify)

    def probe_candidates(
        self, *, now: float | None = None
    ) -> list[ProviderChannel]:
        """Canais cujo cooldown venceu e aguardam probe (half-open)."""
        ts = self._now(now)
        rows = self._conn.execute(
            "SELECT * FROM provider_state WHERE status IN"
            " ('COOLDOWN_QUOTA', 'DEGRADED_LATENCY')"
            " AND cooldown_until IS NOT NULL AND cooldown_until <= ?"
            " ORDER BY cooldown_until, channel_id",
            (ts,),
        ).fetchall()
        return [self._to_channel(row, ts) for row in rows]

    def acquire_probe(
        self,
        channel_id: str,
        *,
        lease_ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> str:
        """Reserva o probe de um canal com cooldown vencido.

        Um probe por vez por canal; antes do vencimento, ou em
        ``DEGRADED_AUTH``/``DISABLED``/``HEALTHY``, recusa — probe não
        é atalho para furar cooldown nem loop contra CAPTCHA.
        """
        ts = self._now(now)
        ttl = (
            self._lease_ttl
            if lease_ttl_seconds is None
            else _positive_seconds(lease_ttl_seconds, field="lease_ttl_seconds")
        )
        with self._write():
            self._cleanup_expired_leases_locked(ts)
            row = self._require_row(channel_id)
            status = ProviderStatus(row["status"])
            if status not in _PROBEABLE:
                raise GatewayError(
                    f"probe só para COOLDOWN_QUOTA/DEGRADED_LATENCY; "
                    f"canal está {status.value}"
                )
            if row["cooldown_until"] is None or row["cooldown_until"] > ts:
                raise GatewayError(
                    f"cooldown de {row['channel_id']!r} ainda não venceu "
                    f"(cooldown_until={row['cooldown_until']!r}, now={ts!r})"
                )
            active_probe = self._conn.execute(
                "SELECT 1 FROM provider_leases WHERE channel_id = ?"
                " AND (probe = 1 OR half_open = 1) AND expires_at > ?",
                (row["channel_id"], ts),
            ).fetchone()
            if active_probe is not None:
                raise GatewayError(
                    f"já há probe/half-open em andamento para"
                    f" {row['channel_id']!r}"
                )
            if self._in_flight(row["channel_id"], ts) >= int(
                row["concurrency_limit"]
            ):
                raise GatewayError(
                    f"canal {row['channel_id']!r} sem vaga de concorrência "
                    "para probe"
                )
            lease_id = uuid.uuid4().hex
            self._conn.execute(
                "INSERT INTO provider_leases (lease_id, channel_id, probe,"
                " half_open, breaker_cooldown_until, breaker_epoch,"
                " acquired_at, expires_at)"
                " VALUES (?, ?, 1, 0, ?, ?, ?, ?)",
                (lease_id, row["channel_id"], row["cooldown_until"],
                 int(row["breaker_epoch"]), ts, ts + ttl),
            )
            self._event(row["channel_id"], "probe_acquired", ts, {})
            return lease_id

    def record_probe_result(
        self,
        lease_id: str,
        *,
        success: bool,
        failure_outcome: str = "error",
        retry_after_seconds: float | None = None,
        now: float | None = None,
    ) -> OutcomeResult:
        """Fecha um probe: sucesso reabilita; falha rearma o breaker.

        A lease do probe é consumida aqui (não chamar ``release``).
        Falha sem outcome específico mantém o estado degradado com
        novo cooldown do mesmo tipo. O resultado só vale se, no
        instante do registro, o canal ainda estiver em estado
        probeável com o mesmo cooldown vencido do época monotônica gravada
        no acquire (fencing token, schema v9): se outra chamada em voo
        desabilitou o canal, degradou auth ou rearmou um cooldown
        novo enquanto o probe voava — mesmo que o novo já tenha
        vencido —, o resultado do probe velho é descartado
        (lease removida) sem sobrescrever o estado mais novo.
        """
        ts = self._now(now)
        if not isinstance(success, bool):
            raise GatewayError(f"success deve ser booleano: {success!r}")
        if failure_outcome not in OUTCOMES - {"success"}:
            raise GatewayError(
                f"failure_outcome inválido: {failure_outcome!r}"
            )
        retry_after = None
        if retry_after_seconds is not None:
            retry_after = _finite_number(
                retry_after_seconds, field="retry_after_seconds"
            )
            if retry_after < 0:
                raise GatewayError(
                    f"retry_after_seconds não pode ser negativo: {retry_after!r}"
                )
        lease_id = _nonempty(lease_id, field="lease_id")
        # Erros de descarte são levantados só depois do commit: a
        # deleção da lease (e a limpeza das expiradas) precisa
        # persistir, e levantar dentro de _write faria rollback.
        discard_error: str | None = None
        result: OutcomeResult | None = None
        with self._write():
            lease = self._conn.execute(
                "SELECT channel_id, probe, breaker_cooldown_until,"
                " breaker_epoch, expires_at FROM provider_leases"
                " WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            self._cleanup_expired_leases_locked(ts)
            if lease is None:
                discard_error = f"lease inexistente: {lease_id!r}"
            elif lease["probe"] != 1:
                discard_error = f"lease {lease_id!r} não é de probe"
            elif lease["expires_at"] <= ts:
                # Resultado velho não sobrescreve probe mais novo que
                # já pode ter reabilitado/rearmado o canal. A limpeza
                # acima já removeu esta lease expirada.
                discard_error = (
                    f"lease de probe {lease_id!r} expirada; resultado "
                    "descartado, adquira um probe novo"
                )
            else:
                channel_id = lease["channel_id"]
                row = self._require_row(channel_id)
                status = ProviderStatus(row["status"])
                if (
                    status not in _PROBEABLE
                    or row["cooldown_until"] is None
                    or row["cooldown_until"] > ts
                    or lease["breaker_epoch"] is None
                    or int(lease["breaker_epoch"])
                    != int(row["breaker_epoch"])
                ):
                    # O estado mudou enquanto o probe estava em voo
                    # (disable/auth/cooldown novo): o resultado velho
                    # não pode sobrescrever o estado mais novo.
                    # Fencing por época monotônica (REV-009/rodada
                    # 4): cooldown novo já vencido — ou com o mesmo
                    # cooldown_until do anterior (colisão de
                    # timestamp) — é época nova; probe antigo não
                    # reabilita nem rearma sobre ele; época ausente
                    # (lease anterior ao schema v9) idem.
                    self._conn.execute(
                        "DELETE FROM provider_leases WHERE lease_id = ?",
                        (lease_id,),
                    )
                    discard_error = (
                        f"resultado de probe descartado: canal "
                        f"{channel_id!r} está {status.value} com "
                        f"cooldown_until={row['cooldown_until']!r} "
                        f"(now={ts!r}); estado atual preservado"
                    )
                else:
                    self._conn.execute(
                        "DELETE FROM provider_leases WHERE lease_id = ?",
                        (lease_id,),
                    )
                    if success:
                        self._conn.execute(
                            "UPDATE provider_state SET status = 'HEALTHY',"
                            " cooldown_until = NULL,"
                            " consecutive_latency_failures = 0,"
                            " breaker_epoch = breaker_epoch + 1,"
                            " last_error_kind = NULL, updated_at = ?"
                            " WHERE channel_id = ?",
                            (ts, channel_id),
                        )
                        result = OutcomeResult(
                            channel_id, ProviderStatus.HEALTHY, None
                        )
                    elif failure_outcome == "error":
                        # Falha genérica de probe: mantém o estado e
                        # rearma o cooldown correspondente, sem fingir
                        # recuperação.
                        cooldown = (
                            self._quota_cooldown
                            if status is ProviderStatus.COOLDOWN_QUOTA
                            else self._latency_cooldown
                        )
                        cooldown_until = ts + cooldown
                        self._conn.execute(
                            "UPDATE provider_state SET cooldown_until = ?,"
                            " breaker_epoch = breaker_epoch + 1,"
                            " last_error_kind = 'probe_failed',"
                            " updated_at = ? WHERE channel_id = ?",
                            (cooldown_until, ts, channel_id),
                        )
                        result = OutcomeResult(
                            channel_id, status, cooldown_until
                        )
                    else:
                        result = self._apply_outcome(
                            row, failure_outcome, retry_after, ts
                        )
                    self._event(
                        channel_id, "probe_result", ts,
                        {"success": success,
                         "status": result.status.value,
                         "cooldown_until": result.cooldown_until},
                    )
        if discard_error is not None:
            raise GatewayError(discard_error)
        assert result is not None  # discard_error cobre os demais caminhos
        return result

    def recover_auth(
        self, channel_id: str, *, now: float | None = None
    ) -> OutcomeResult:
        """Recuperação explícita de DEGRADED_AUTH (humano relogou)."""
        ts = self._now(now)
        with self._write():
            row = self._require_row(channel_id)
            if ProviderStatus(row["status"]) is not ProviderStatus.DEGRADED_AUTH:
                raise GatewayError(
                    f"recover_auth só para DEGRADED_AUTH; canal está "
                    f"{row['status']}"
                )
            self._conn.execute(
                "UPDATE provider_state SET status = 'HEALTHY',"
                " cooldown_until = NULL, consecutive_latency_failures = 0,"
                " breaker_epoch = breaker_epoch + 1,"
                " last_error_kind = NULL, updated_at = ? WHERE channel_id = ?",
                (ts, row["channel_id"]),
            )
            self._event(row["channel_id"], "auth_recovered", ts, {})
            return OutcomeResult(
                row["channel_id"], ProviderStatus.HEALTHY, None
            )

    def set_disabled(
        self, channel_id: str, disabled: bool, *, now: float | None = None
    ) -> OutcomeResult:
        """Desabilita/reabilita manualmente (kill-switch por canal).

        Desabilitar preserva status anterior, cooldown e falhas;
        reabilitar restaura exatamente esse estado — alternar o
        kill-switch não é bypass de cooldown nem de DEGRADED_AUTH.
        """
        ts = self._now(now)
        if not isinstance(disabled, bool):
            raise GatewayError(f"disabled deve ser booleano: {disabled!r}")
        with self._write():
            row = self._require_row(channel_id)
            current = ProviderStatus(row["status"])
            if disabled:
                if current is ProviderStatus.DISABLED:
                    return OutcomeResult(
                        row["channel_id"], current, row["cooldown_until"]
                    )
                self._conn.execute(
                    "UPDATE provider_state SET status = 'DISABLED',"
                    " breaker_epoch = breaker_epoch + 1,"
                    " disabled_from_status = ?, updated_at = ?"
                    " WHERE channel_id = ?",
                    (current.value, ts, row["channel_id"]),
                )
                self._event(row["channel_id"], "disabled", ts,
                            {"from_status": current.value})
                return OutcomeResult(
                    row["channel_id"], ProviderStatus.DISABLED,
                    row["cooldown_until"],
                )
            if current is not ProviderStatus.DISABLED:
                raise GatewayError(
                    f"enable só para canal DISABLED; canal está "
                    f"{current.value} (cooldown volta por probe, "
                    "DEGRADED_AUTH por recover_auth)"
                )
            restored = ProviderStatus(
                row["disabled_from_status"] or ProviderStatus.HEALTHY.value
            )
            self._conn.execute(
                "UPDATE provider_state SET status = ?,"
                " breaker_epoch = breaker_epoch + 1,"
                " disabled_from_status = NULL, updated_at = ?"
                " WHERE channel_id = ?",
                (restored.value, ts, row["channel_id"]),
            )
            self._event(row["channel_id"], "enabled", ts,
                        {"restored_status": restored.value})
            return OutcomeResult(
                row["channel_id"], restored, row["cooldown_until"]
            )

    # -- orçamento por tarefa -----------------------------------------

    def set_budget(
        self,
        task_id: str,
        *,
        max_rounds: int,
        max_requests: int,
        max_tokens: int,
        now: float | None = None,
    ) -> Budget:
        """Registra/atualiza tetos; nunca abaixo do já consumido."""
        ts = self._now(now)
        task_id = _nonempty(task_id, field="task_id")
        limits = {
            "rounds": _nonnegative_int(max_rounds, field="max_rounds"),
            "requests": _nonnegative_int(max_requests, field="max_requests"),
            "tokens": _nonnegative_int(max_tokens, field="max_tokens"),
        }
        with self._write():
            if self._store.get_task(task_id) is None:
                raise GatewayError(f"tarefa inexistente: {task_id!r}")
            existing = self._budget_row(task_id)
            if existing is not None:
                for key, column in (
                    ("rounds", "used_rounds"),
                    ("requests", "used_requests"),
                    ("tokens", "used_tokens"),
                ):
                    if limits[key] < int(existing[column]):
                        raise GatewayError(
                            f"max_{key}={limits[key]} abaixo do já "
                            f"consumido ({existing[column]})"
                        )
            self._conn.execute(
                "INSERT INTO task_budgets (task_id, max_rounds, max_requests,"
                " max_tokens, used_rounds, used_requests, used_tokens,"
                " updated_at) VALUES (?, ?, ?, ?, 0, 0, 0, ?)"
                " ON CONFLICT(task_id) DO UPDATE SET"
                " max_rounds = excluded.max_rounds,"
                " max_requests = excluded.max_requests,"
                " max_tokens = excluded.max_tokens,"
                " updated_at = excluded.updated_at",
                (task_id, limits["rounds"], limits["requests"],
                 limits["tokens"], ts),
            )
            self._task_event(task_id, "budget_set", ts, dict(limits))
            return self._to_budget(self._budget_row(task_id))

    def _task_event(self, task_id: str, kind: str, ts: float,
                    detail: dict[str, Any]) -> None:
        row = self._conn.execute(
            "SELECT state, head_sha FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if row is not None:
            self._store._event(
                task_id, None, kind, row["state"], row["state"],
                row["head_sha"], ts, detail=detail,
            )

    def _budget_row(self, task_id: str):
        return self._conn.execute(
            "SELECT * FROM task_budgets WHERE task_id = ?", (task_id,)
        ).fetchone()

    @staticmethod
    def _to_budget(row) -> Budget:
        return Budget(
            task_id=row["task_id"],
            max_rounds=int(row["max_rounds"]),
            max_requests=int(row["max_requests"]),
            max_tokens=int(row["max_tokens"]),
            used_rounds=int(row["used_rounds"]),
            used_requests=int(row["used_requests"]),
            used_tokens=int(row["used_tokens"]),
        )

    def get_budget(self, task_id: str) -> Budget | None:
        row = self._budget_row(_nonempty(task_id, field="task_id"))
        return self._to_budget(row) if row is not None else None

    def consume_budget(
        self,
        task_id: str,
        *,
        rounds: int = 0,
        requests: int = 0,
        tokens: int = 0,
        now: float | None = None,
    ) -> Budget:
        """Consome do orçamento, tudo-ou-nada, sem passar de teto algum."""
        ts = self._now(now)
        task_id = _nonempty(task_id, field="task_id")
        costs = {
            "rounds": _nonnegative_int(rounds, field="rounds"),
            "requests": _nonnegative_int(requests, field="requests"),
            "tokens": _nonnegative_int(tokens, field="tokens"),
        }
        with self._write():
            return self._consume_budget_locked(task_id, costs, ts)

    def _consume_budget_locked(
        self, task_id: str, costs: dict[str, int], ts: float
    ) -> Budget:
        row = self._budget_row(task_id)
        if row is None:
            raise GatewayError(
                f"tarefa {task_id!r} sem orçamento registrado; consumo "
                "recusado (fail-closed)"
            )
        budget = self._to_budget(row)
        for key in ("rounds", "requests", "tokens"):
            used = getattr(budget, f"used_{key}")
            limit = getattr(budget, f"max_{key}")
            if used + costs[key] > limit:
                raise BudgetExceeded(
                    f"teto de {key} da tarefa {task_id!r}: "
                    f"{used} + {costs[key]} > {limit}; nada consumido"
                )
        self._conn.execute(
            "UPDATE task_budgets SET used_rounds = used_rounds + ?,"
            " used_requests = used_requests + ?,"
            " used_tokens = used_tokens + ?, updated_at = ?"
            " WHERE task_id = ?",
            (costs["rounds"], costs["requests"], costs["tokens"], ts, task_id),
        )
        budget = self._to_budget(self._budget_row(task_id))
        self._task_event(
            task_id, "budget_consumed", ts,
            {"costs": dict(costs), "remaining": budget.remaining},
        )
        return budget

    # -- reconciliação reserva x efetivo (issue #18) ------------------

    def reconcile_budget(
        self,
        lease_id: str,
        *,
        actual_rounds: int | None = None,
        actual_requests: int | None = None,
        actual_tokens: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Ajusta a reserva ao consumo efetivo reportado pelo adaptador.

        Omitido = reserva (sem discrepância naquele eixo). Efetivo
        acima do teto não é escondido: o uso real é gravado, a
        discrepância fica registrada e o orçamento nasce esgotado
        para as próximas chamadas. Repetir com o mesmo efetivo é
        idempotente; com efetivo diferente, conflito.
        """
        ts = self._now(now)
        lease_id = _nonempty(lease_id, field="lease_id")
        actuals = {}
        for name, value in (("rounds", actual_rounds),
                            ("requests", actual_requests),
                            ("tokens", actual_tokens)):
            if value is not None:
                actuals[name] = _nonnegative_int(
                    value, field=f"actual_{name}")
        with self._write():
            return self._reconcile_locked(lease_id, actuals, ts)

    def _reconcile_locked(self, lease_id: str,
                          actuals: dict[str, int],
                          ts: float) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM budget_reservations WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        if row is None:
            raise GatewayError(
                f"sem reserva de orçamento para a lease {lease_id!r}; "
                "efetivo sem reserva não reconcilia"
            )
        reserved = {k: int(row[f"reserved_{k}"])
                    for k in ("rounds", "requests", "tokens")}
        actual = {k: actuals.get(k, reserved[k]) for k in reserved}
        if row["reconciled_at"] is not None:
            previous = {k: int(row[f"actual_{k}"]) for k in reserved}
            if previous != actual:
                raise GatewayError(
                    f"lease {lease_id!r} já reconciliada com efetivo "
                    f"{previous}; novo efetivo {actual} é conflito"
                )
            budget = self._to_budget(self._budget_row(row["task_id"]))
            return {
                "lease_id": lease_id, "task_id": row["task_id"],
                "reserved": reserved, "actual": actual,
                "discrepancy": json.loads(row["discrepancy"]),
                "remaining": budget.remaining, "recorded": False,
            }
        budget_row = self._budget_row(row["task_id"])
        if budget_row is None:
            raise GatewayError(
                f"tarefa {row['task_id']!r} sem orçamento; reserva órfã"
            )
        budget = self._to_budget(budget_row)
        discrepancy = {}
        new_used = {}
        for key in reserved:
            delta = actual[key] - reserved[key]
            used = getattr(budget, f"used_{key}") + delta
            if used < 0:
                raise GatewayError(
                    f"reconciliação deixaria used_{key} negativo "
                    f"({used}); estado inconsistente, nada gravado"
                )
            new_used[key] = used
            if delta != 0:
                discrepancy[key] = delta
            if used > getattr(budget, f"max_{key}"):
                discrepancy[f"{key}_over_max"] = (
                    used - getattr(budget, f"max_{key}"))
        self._conn.execute(
            "UPDATE task_budgets SET used_rounds = ?, used_requests = ?,"
            " used_tokens = ?, updated_at = ? WHERE task_id = ?",
            (new_used["rounds"], new_used["requests"],
             new_used["tokens"], ts, row["task_id"]),
        )
        self._conn.execute(
            "UPDATE budget_reservations SET actual_rounds = ?,"
            " actual_requests = ?, actual_tokens = ?, discrepancy = ?,"
            " reconciled_at = ? WHERE lease_id = ?",
            (actual["rounds"], actual["requests"], actual["tokens"],
             json.dumps(discrepancy, sort_keys=True), ts, lease_id),
        )
        # Contador do canal acompanha o efetivo, não só a reserva.
        # O delta entra no instante da reserva (created_at), não no
        # da reconciliação: a chamada consumiu cota quando foi feita.
        # Delta tardio no relógio atual poluiria a janela corrente
        # (negativo liberando cota que não existe, positivo contando
        # duas vezes) — REV-001 rodada 1 do PR #24.
        self._record_usage_locked(
            row["channel_id"],
            actual["requests"] - reserved["requests"],
            actual["tokens"] - reserved["tokens"],
            float(row["created_at"]))
        budget = self._to_budget(self._budget_row(row["task_id"]))
        self._task_event(
            row["task_id"], "budget_reconciled", ts,
            {"lease_id": lease_id, "reserved": reserved,
             "actual": actual, "discrepancy": discrepancy,
             "remaining": budget.remaining},
        )
        return {
            "lease_id": lease_id, "task_id": row["task_id"],
            "reserved": reserved, "actual": actual,
            "discrepancy": discrepancy,
            "remaining": budget.remaining, "recorded": True,
        }
