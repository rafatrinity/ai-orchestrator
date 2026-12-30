"""Walking skeleton de missão supervisionada (issue #16).

Espinha determinística issue -> autor -> PR -> CI -> revisor de
família distinta -> gate, **sem merge**: o fim é READY_TO_MERGE com
instrução para merge autorizado por humano. Adaptador Gemini real é a issue #4 e o cliente GitHub real
(``orchestrator/github_client.py``) entra pela CLI ``--github``
supervisionada; fakes seguem injetáveis p/ teste/CLI fake.

Idempotência externa: branch/PR/comentário são ``ensure_*``/
``comment_once`` por chave determinística (branch da missão, marker
do passo); transições usam ``run_id`` determinístico por passo.
Interromper entre efeito externo e transição e retomar não duplica
PR nem comentário. Estado da missão persiste no store (schema v8).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from .evidence import (
    EvidenceError, docs_sync_reasons, evidence_reasons,
)
from .profile import Profile, load_profile
from .providers import BudgetExceeded, GatewayError, ProviderGateway
from .review import GateResult, evaluate_gate, validate_review
from .states import TaskState
from .store import FencingError, Store, StoreError

_SHA = re.compile(r"[0-9a-f]{40}")

# #31: CI verde é allowlist, não blocklist — só "success" fecha.
# Pendente é só status de execução conhecido; qualquer outra
# conclusão (neutral/skipped/action_required/stale/startup_failure/
# failure/cancelled/timed_out/desconhecida/None) é não-verde.
_CI_PENDING = frozenset({"pending", "queued", "in_progress",
                         "waiting", "requested"})


def _is_fake_channel(channel: Any) -> bool:
    """Canal fake pela identidade registrada no gateway (#30)."""
    provider = str(getattr(channel, "provider", "") or "").casefold()
    model = str(getattr(channel, "model", "") or "").casefold()
    channel_id = str(getattr(channel, "channel_id", "") or "").casefold()
    return (provider == "fake" or channel_id.startswith("fake-")
            or model.endswith("-fake"))


def _real_adapter_types() -> tuple[type, ...]:
    """Registro confiável do núcleo: implementações reais concretas.

    REV-001 rodada 2: atributo autodeclarado
    (``execution_identity="real"``) não prova nada — subclasse do
    fake declarava e fechava o gate. Real é só a classe concreta
    listada aqui, por tipo exato: subclasse (do fake ou até de um
    adaptador real), duck-typing e desconhecido são simulados,
    fail-closed. Adaptador real novo entra nesta lista em PR
    revisável do núcleo, nunca por declaração do próprio objeto.
    Import tardio: harness importa mission (AuthorResult).
    """
    from .harness import GeminiAdapter
    return (GeminiAdapter,)


def _is_simulated_execution(channel: Any, adapter: Any) -> bool:
    """Identidade de execução: quem executou, não o nome do canal.

    Simulado se o canal é fake OU o adaptador que executou não é
    implementação real concreta do registro do núcleo
    (``_real_adapter_types``, tipo exato) OU a proveniência do
    transporte não é a factory de produção do núcleo (rodada 3:
    GeminiAdapter com transporte injetado/trocado é simulado,
    mesmo sendo a classe real).
    """
    if _is_fake_channel(channel) or \
            type(adapter) not in _real_adapter_types():
        return True
    return getattr(adapter, "trusted_production", False) is not True


class _ClientEvidenceVerifier:
    """EvidenceVerifier sobre os métodos de leitura do cliente.

    O cliente real consulta via surrogate (sem token na mão do
    motor); cliente sem os métodos levanta EvidenceError e o gate
    bloqueia fail-closed.
    """

    def __init__(self, github: Any, repo: str) -> None:
        self._github = github
        self._repo = repo

    def _call(self, name: str, *args: Any) -> Any:
        method = getattr(self._github, name, None)
        if method is None:
            raise EvidenceError(
                f"cliente sem {name} p/ verificar evidência")
        try:
            return method(self._repo, *args)
        except EvidenceError:
            raise
        except Exception as exc:
            raise EvidenceError(
                f"{name} falhou: {type(exc).__name__}") from None

    def resolve_commit(self, sha: str) -> str | None:
        return self._call("resolve_commit", sha)

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        return bool(self._call("is_ancestor", ancestor, descendant))

    def issue_exists(self, number: int) -> bool:
        return bool(self._call("issue_exists", number))

    def check_conclusions(self, sha: str) -> dict[str, str | None]:
        return self._call("checks", sha)

    def round_cap_exception_comment(
            self, comment_id: int) -> dict[str, Any] | None:
        return self._call("round_cap_exception_comment", comment_id)


class MissionError(RuntimeError):
    """Missão inválida ou adaptador/cliente fora do contrato."""


@dataclass(frozen=True)
class AuthorResult:
    head_sha: str
    summary: str
    outcome: str = "success"  # success|quota|auth|timeout|error|transient
    retry_after_seconds: float | None = None
    actual_requests: int = 1
    actual_tokens: int | None = 1000  # None = usage desconhecido; reserva vale
    http_status: int | None = None  # status do provedor (#46)
    # Evidência do harness (#4): auto-verificação separada da revisão
    # cruzada, diff, verificado/não verificado, riscos, sandbox.
    evidence: dict[str, Any] | None = None


@dataclass(frozen=True)
class ReviewResult:
    review: dict[str, Any]
    outcome: str = "success"
    retry_after_seconds: float | None = None
    http_status: int | None = None
    actual_requests: int = 1
    actual_tokens: int | None = 1000  # None = usage desconhecido


class GitHubClient(Protocol):
    def get_issue(self, repo: str, number: int) -> dict[str, Any]: ...
    def branch_sha(self, repo: str, branch: str) -> str: ...
    def ensure_branch(self, repo: str, branch: str,
                      head_sha: str | None = None) -> str: ...
    def ensure_pr(self, repo: str, branch: str, base: str,
                  title: str, body: str) -> dict[str, Any]: ...
    def comment_once(self, repo: str, number: int, marker: str,
                     body: str) -> bool: ...
    def delete_comment(self, repo: str, number: int,
                       marker: str) -> bool: ...
    def checks(self, repo: str, head_sha: str) -> dict[str, str]: ...


class AgentAdapter(Protocol):
    # Sem atributo de identidade: real/simulated vem do registro
    # confiável do núcleo (_real_adapter_types), nunca do objeto.
    def author(self, ctx: dict[str, Any]) -> AuthorResult: ...
    def review(self, ctx: dict[str, Any]) -> ReviewResult: ...


class FakeGitHubClient:
    """GitHub em memória, idempotente por branch/marker (testes/CLI fake)."""

    def __init__(self, issues: dict[tuple[str, int], dict] | None = None,
                 *, default_check: str = "success") -> None:
        self.issues = dict(issues or {})
        self.default_check = default_check
        self.branches: set[tuple[str, str]] = set()
        self.prs: dict[tuple[str, str], dict[str, Any]] = {}
        self.comments: dict[tuple[str, int, str], str] = {}
        self.check_map: dict[str, dict[str, str]] = {}
        self.branch_shas: dict[tuple[str, str], str] = {}
        self.branch_heads: dict[tuple[str, str], str] = {}
        self.calls = {"ensure_pr": 0, "comment_once": 0}

    def get_issue(self, repo, number):
        issue = self.issues.get((repo, number))
        if issue is None:
            raise MissionError(f"issue inexistente no fake: {repo}#{number}")
        return dict(issue)

    def branch_sha(self, repo, branch):
        if (repo, branch) in self.branch_shas:
            return self.branch_shas[(repo, branch)]
        return hashlib.sha256(f"{repo}:{branch}".encode()).hexdigest()[:40]

    def ensure_branch(self, repo, branch, head_sha=None):
        self.branches.add((repo, branch))
        if head_sha:
            self.branch_heads[(repo, branch)] = head_sha
        return branch

    def ensure_pr(self, repo, branch, base, title, body):
        self.calls["ensure_pr"] += 1
        key = (repo, branch)
        if key not in self.prs:
            # Sequencial a partir do maior existente: hash truncado
            # colidia entre branches (REV-010 rodada 1).
            number = max([1000] + [pr["number"]
                                    for pr in self.prs.values()]) + 1
            self.prs[key] = {"number": number, "branch": branch,
                             "base": base, "title": title, "body": body,
                             "state": "open",
                             "base_sha": self.branch_sha(repo, base)}
        # Como o GitHub: base_sha do PR acompanha a branch base.
        self.prs[key]["base_sha"] = self.branch_sha(repo, base)
        return dict(self.prs[key])

    def comment_once(self, repo, number, marker, body):
        self.calls["comment_once"] += 1
        key = (repo, number, marker)
        if key in self.comments:
            return False
        self.comments[key] = body
        return True

    def delete_comment(self, repo, number, marker):
        return self.comments.pop((repo, number, marker), None) is not None

    def checks(self, repo, head_sha):
        return dict(self.check_map.get(
            head_sha, {"verify": self.default_check}))

    # Evidência fake (#30): só o que o fake conhece; commit de
    # correção precisa ter checks próprios no check_map.
    def resolve_commit(self, repo, sha):
        return sha if isinstance(sha, str) and _SHA.fullmatch(sha) \
            and sha in self.check_map else None

    def is_ancestor(self, repo, ancestor, descendant):
        return (ancestor == descendant or ancestor in self.check_map
                or descendant in self.branch_heads.values())

    def issue_exists(self, repo, number):
        return (repo, number) in self.issues

    def changed_paths(self, repo, pr_number):
        return list(getattr(self, "changed", []))

    def to_json(self) -> dict[str, Any]:
        return {
            "issues": [[r, n, v] for (r, n), v in self.issues.items()],
            "branches": sorted(self.branches),
            "prs": [[r, b, v] for (r, b), v in self.prs.items()],
            "comments": [[r, n, m, v] for (r, n, m), v in self.comments.items()],
            "check_map": self.check_map, "default_check": self.default_check,
            "branch_shas": [[r, b, v] for (r, b), v in self.branch_shas.items()],
            "branch_heads": [[r, b, v] for (r, b), v in self.branch_heads.items()],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "FakeGitHubClient":
        fake = cls(default_check=data.get("default_check", "success"))
        fake.issues = {(r, n): v for r, n, v in data.get("issues", [])}
        fake.branches = {tuple(x) for x in data.get("branches", [])}  # type: ignore
        fake.prs = {(r, b): v for r, b, v in data.get("prs", [])}
        fake.comments = {(r, n, m): v for r, n, m, v in data.get("comments", [])}
        fake.check_map = data.get("check_map", {})
        fake.branch_shas = {(r, b): v for r, b, v in data.get("branch_shas", [])}
        fake.branch_heads = {(r, b): v for r, b, v in data.get("branch_heads", [])}
        return fake


class FakeAgentAdapter:
    """Autor/revisor determinísticos; roteiro opcional por papel."""

    def __init__(self, *, author_script: list[AuthorResult] | None = None,
                 review_script: list[ReviewResult] | None = None,
                 verdict: str = "APPROVED") -> None:
        self.author_script = list(author_script or [])
        self.review_script = list(review_script or [])
        self.verdict = verdict
        self.author_calls = 0
        self.review_calls = 0

    def author(self, ctx):
        self.author_calls += 1
        if self.author_script:
            return self.author_script.pop(0)
        seed = f"{ctx['task_id']}:{ctx['round']}:{self.author_calls}"
        return AuthorResult(
            head_sha=hashlib.sha256(seed.encode()).hexdigest()[:40],
            summary=f"fake: implementação rodada {ctx['round']}")

    def review(self, ctx):
        self.review_calls += 1
        if self.review_script:
            return self.review_script.pop(0)
        items = []
        if self.verdict != "APPROVED":
            items = [{
                "id": "REV-001", "severity": "IMPROVEMENT",
                "category": "fake", "location": "fake",
                "description": "correção pedida pelo revisor fake",
                "suggested_fix": "corrigir e retestar",
                "disposition": "PENDING",
            }]
        return ReviewResult(review={
            "verdict": self.verdict,
            "author_family": ctx["author_family"],
            "reviewer_family": ctx["reviewer_family"],
            "round": ctx["round"], "docs_sync": "SYNCED",
            "head_sha": ctx["head_sha"], "items": items,
        })


@dataclass
class MissionRunner:
    store: Store
    gateway: ProviderGateway
    github: GitHubClient
    adapters: dict[str, AgentAdapter]
    profile: Profile
    clock: Callable[[], float] = time.time
    # #30 REV-002: evidência verificada (evidence.py) é obrigatória
    # no gate, sem opt-in — cliente real ou fake, sem verificador/
    # diff bloqueia fail-closed. evidence_verifier só injeta fonte.
    evidence_verifier: Any = None
    # #41 modo real (--gemini/--github): autor simulado é recusado
    # ANTES de chamar — fake nunca escreve código em missão real,
    # nem como fallback quando o canal real falha.
    require_real_author: bool = False
    # Gancho de teste/interrupção: chamado após efeito externo,
    # antes da transição que o registra.
    after_external: Callable[[str], None] | None = None
    # #33 lock/fencing por missão: identidade deste executor e
    # token vigente por tarefa enquanto run/step/create executa.
    executor_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    lock_ttl_seconds: float = 1800.0
    _held_locks: dict[str, int] = field(default_factory=dict, repr=False)
    _lock_depth: dict[str, int] = field(default_factory=dict, repr=False)
    # REV-002 rodada 2: heartbeat renova o lock durante chamada
    # longa do adaptador/efeito externo; sem ele o TTL vencia no
    # meio, outro executor assumia (takeover) e os dois produziam
    # efeitos. _lock_lost marca takeover detectado: escrita e
    # efeito externo seguintes são recusados pelo fence.
    _lock_heartbeats: dict[str, tuple] = field(
        default_factory=dict, repr=False)
    _lock_lost: set[str] = field(default_factory=set, repr=False)

    # -- criação/inspeção --------------------------------------------


    # -- lock/fencing + issue/base fail-closed (#33) ------------------

    @contextmanager
    def _mission_lock(self, task_id: str):
        """Lock por missão com fencing; rende False se outro executor.

        Reentrante no mesmo runner (run -> step). Token fica em
        ``_held_locks`` e toda escrita da missão o confere no store
        na mesma transação: takeover após expiração emite token
        maior e a escrita do executor obsoleto é recusada.
        """
        if task_id in self._held_locks:
            self._lock_depth[task_id] = self._lock_depth.get(task_id, 1) + 1
            try:
                yield True
            finally:
                self._lock_depth[task_id] -= 1
            return
        token = self.store.acquire_fenced_lock(
            f"mission:{task_id}", self.executor_id,
            ttl_seconds=self.lock_ttl_seconds, now=self.clock())
        if token is None:
            yield False
            return
        self._held_locks[task_id] = token
        self._lock_depth[task_id] = 1
        self._lock_lost.discard(task_id)
        self._start_heartbeat(task_id, token)
        try:
            yield True
        finally:
            self._stop_heartbeat(task_id)
            self._held_locks.pop(task_id, None)
            self._lock_depth.pop(task_id, None)
            self._lock_lost.discard(task_id)
            self.store.release_fenced_lock(
                f"mission:{task_id}", self.executor_id, token)

    def _start_heartbeat(self, task_id: str, token: int) -> None:
        if str(self.store.path) == ":memory:":
            return  # conexão separada não enxergaria o lock
        stop = threading.Event()
        interval = max(0.01, min(self.lock_ttl_seconds / 3.0, 30.0))

        def beat() -> None:
            # Store próprio na thread: conexão SQLite não é
            # compartilhada entre threads; o DB é o mesmo arquivo
            # e BEGIN IMMEDIATE serializa com o executor.
            try:
                store = Store(self.store.path)
            except Exception:
                self._lock_lost.add(task_id)
                return
            try:
                while not stop.wait(interval):
                    try:
                        renewed = store.acquire_fenced_lock(
                            f"mission:{task_id}", self.executor_id,
                            ttl_seconds=self.lock_ttl_seconds,
                            now=self.clock())
                    except Exception:
                        continue  # transitório: próximo beat tenta
                    if renewed != token:
                        self._lock_lost.add(task_id)
                        return
            finally:
                store.close()

        thread = threading.Thread(
            target=beat, daemon=True,
            name=f"mission-lock-{task_id}")
        self._lock_heartbeats[task_id] = (stop, thread)
        thread.start()

    def _stop_heartbeat(self, task_id: str) -> None:
        entry = self._lock_heartbeats.pop(task_id, None)
        if entry is not None:
            stop, thread = entry
            stop.set()
            thread.join(timeout=5.0)

    def _fence(self, task_id: str) -> tuple[str, str, int]:
        if task_id in self._lock_lost:
            raise FencingError(
                f"fencing obsoleto p/ mission:{task_id}: takeover "
                "detectado pelo heartbeat; escrita/efeito recusado")
        token = self._held_locks.get(task_id)
        if token is None:
            raise MissionError(
                f"escrita na missão {task_id} sem lock/fencing vigente")
        # Renova o dono vigente (mesmo token) p/ passo longo não
        # expirar no meio; se já perdeu, acquire devolve None/outro
        # token e o assert abaixo recusa.
        renewed = self.store.acquire_fenced_lock(
            f"mission:{task_id}", self.executor_id,
            ttl_seconds=self.lock_ttl_seconds, now=self.clock())
        if renewed != token:
            raise FencingError(
                f"fencing obsoleto p/ mission:{task_id}; escrita recusada")
        return (f"mission:{task_id}", self.executor_id, token)

    def _assert_fence(self, task_id: str) -> None:
        self.store.assert_fence(self._fence(task_id), now=self.clock())

    def _lock_blocked(self, task_id: str) -> dict[str, Any]:
        info = self.inspect(task_id)
        return {**info, "lock_blocked": True, "retryable": True,
                "blocked_reason": (
                    "missão com lock de outro executor; "
                    "não executou (fencing #33)")}

    def _fetch_issue(self, issue_number: int) -> dict[str, Any]:
        """Issue completa ou MissionError — nunca escopo degradado."""
        try:
            issue = self.github.get_issue(
                self.profile.repository, issue_number)
        except Exception as exc:
            raise MissionError(
                f"get_issue falhou ({type(exc).__name__}); "
                "missão não avança com escopo degradado") from None
        if not isinstance(issue, dict) \
                or issue.get("number") != issue_number \
                or issue.get("state") != "open" \
                or not isinstance(issue.get("title"), str) \
                or not issue["title"].strip() \
                or not isinstance(issue.get("body"), str):
            raise MissionError(
                "issue incompleta/não confiável (number/state/title/"
                "body); missão não avança com escopo degradado")
        return issue

    def _fetch_base_sha(self) -> str:
        try:
            base = self.github.branch_sha(
                self.profile.repository, self.profile.default_branch)
        except Exception as exc:
            raise MissionError(
                f"base_sha remota indisponível ({type(exc).__name__}); "
                "fail-closed") from None
        if not isinstance(base, str) or not _SHA.fullmatch(base):
            raise MissionError(f"base_sha remota inválida: {base!r}")
        return base

    def _base_moved_reason(self, data: dict[str, Any]) -> str | None:
        """None se base segue a registrada; motivo se moveu/sumiu."""
        recorded = data.get("base_sha")
        if not isinstance(recorded, str) or not _SHA.fullmatch(recorded):
            return "missão sem base_sha registrada; fail-closed (#33)"
        try:
            current = self._fetch_base_sha()
        except MissionError as exc:
            return str(exc)
        if current != recorded:
            return (f"base {self.profile.default_branch} moveu "
                    f"({recorded[:12]} -> {current[:12]}); diff/CI/"
                    "review velhos não fecham gate — exige rebase+"
                    "reteste ou escalação humana")
        return None

    def _stale_comment_reason(self, task_id, data, repo, number,
                              marker, label, moved):
        """Base moveu com comentário postado: apaga o obsoleto.

        O comentário carrega base/head, mas texto sobre diff velho
        não fica no PR como se valesse p/ a base nova. Apagar (em
        vez de editar) libera o marker p/ repostar após decisão
        humana/rebase; falha ao apagar bloqueia do mesmo jeito,
        com o motivo explícito p/ correção manual. Quem chama
        bloqueia com notify_human=True e não transiciona.
        """
        self._assert_fence(task_id)
        delete = getattr(self.github, "delete_comment", None)
        if not callable(delete):
            return (f"{moved}; comentário de {label} obsoleto não "
                    "pôde ser apagado (cliente sem delete_comment); "
                    "exige correção manual")
        try:
            deleted = delete(repo, number, marker)
        except Exception as exc:
            return (f"{moved}; comentário de {label} obsoleto não "
                    f"pôde ser apagado ({type(exc).__name__}); "
                    "exige correção manual")
        if deleted:
            return (f"{moved}; comentário de {label} obsoleto "
                    "apagado do PR e humano notificado")
        return (f"{moved}; comentário de {label} obsoleto já não "
                "estava no PR; humano notificado")

    def _comment_with_base_guard(self, task_id, data, repo, number,
                                 marker, body, label, *,
                                 after_step: str | None = None):
        """comment_once + reconferência da base depois do efeito.

        None = base segue a fixada. Motivo = base moveu durante/
        depois do comment_once (inclusive exceção ambígua do POST
        ou hook pós-efeito): comentário obsoleto apagado/corrigido
        e quem chama bloqueia sem transicionar.
        """
        self._assert_fence(task_id)
        failure = None
        try:
            self.github.comment_once(repo, number, marker, body)
        except Exception as exc:
            failure = type(exc).__name__
            moved = self._base_moved_reason(data)
            if not moved:
                raise
            return self._stale_comment_reason(
                task_id, data, repo, number, marker, label,
                f"{moved}; comment_once falhou ({failure})")
        if after_step and self.after_external:
            self.after_external(after_step)
        self._assert_fence(task_id)
        moved = self._base_moved_reason(data)
        if moved:
            return self._stale_comment_reason(
                task_id, data, repo, number, marker, label, moved)
        return None

    def _recheck_comment_base(self, task_id, data, repo, number,
                              marker, label):
        """Última reconferência antes de transicionar.

        Fecha a janela entre o guard do comentário e a transição
        (save/hook no meio): base movida aqui também apaga o
        comentário obsoleto e bloqueia sem transicionar.
        """
        self._assert_fence(task_id)
        moved = self._base_moved_reason(data)
        if moved:
            return self._stale_comment_reason(
                task_id, data, repo, number, marker, label, moved)
        return None

    def create(self, task_id: str, repo: str, issue_number: int, *,
               max_requests: int = 20, max_tokens: int = 100_000,
               manual_seconds: float = 0.0) -> dict[str, Any]:
        if repo != self.profile.repository:
            raise MissionError(
                f"repo {repo!r} fora do perfil {self.profile.repository!r}")
        with self._mission_lock(task_id) as acquired:
            if not acquired:
                raise MissionError(
                    f"missão {task_id!r} com lock de outro executor")
            existing = self.store.get_mission(task_id)
            if existing is not None:
                if (existing["repo"], existing["issue_number"]) != (repo, issue_number):
                    raise MissionError(f"missão {task_id!r} já existe para outra issue")
                return self.inspect(task_id)
            # #33 fail-closed antes de criar tarefa/orçamento:
            # issue completa + base_sha remota fixada na criação.
            self._fetch_issue(issue_number)
            base_sha = self._fetch_base_sha()
            now = self.clock()
            self.store.create_task(task_id, run_id=f"{task_id}:create", repo=repo)
            self.gateway.set_budget(
                task_id, max_rounds=self.profile.max_review_rounds,
                max_requests=max_requests, max_tokens=max_tokens)
            data = {
                "branch": f"mission/{task_id}", "pr_number": None,
                "base_sha": base_sha,
                "base_branch": self.profile.default_branch,
                "author_family": None, "author_channel": None,
                "reviewer_family": None, "reviewer_channel": None,
                "round": 1, "head_sha": None, "review": None,
                "gate_reasons": [], "blocked_reason": None,
                "next_available_at": None, "notify_human": False,
                "manual_seconds": manual_seconds, "started_at": now,
                "steps": 0, "retryable": False,
                "gate_base_sha": None, "ready_base_sha": None,
                "pending_author": None, "pending_review": None,
                "pending_review_raw": None,
                "failed_channels": {},
                "author_fake": False, "reviewer_fake": False,
                "fake_cost": {"requests": 0, "tokens": 0, "rounds": 0},
            }
            self.store.save_mission(task_id, repo, issue_number, data,
                                    now=now, fence=self._fence(task_id))
            return self.inspect(task_id)

    def inspect(self, task_id: str) -> dict[str, Any]:
        mission = self.store.get_mission(task_id)
        task = self.store.get_task(task_id)
        if mission is None or task is None:
            raise MissionError(f"missão inexistente: {task_id!r}")
        budget = self.gateway.get_budget(task_id)
        data = mission["data"]
        fake_cost = data.get("fake_cost") or {}
        # #30: custo fake nunca somado como real no inspect (o
        # orçamento interno segue contando, conservador).
        cost = {
            "rounds": max(0, (budget.used_rounds if budget else 0)
                          - fake_cost.get("rounds", 0)),
            "requests": max(0, (budget.used_requests if budget else 0)
                            - fake_cost.get("requests", 0)),
            "tokens": max(0, (budget.used_tokens if budget else 0)
                          - fake_cost.get("tokens", 0)),
            "fake_rounds": fake_cost.get("rounds", 0),
            "fake_requests": fake_cost.get("requests", 0),
            "fake_tokens": fake_cost.get("tokens", 0),
            "simulated": bool(data.get("author_fake")
                              or data.get("reviewer_fake")),
            "manual_seconds": data.get("manual_seconds", 0.0),
            "elapsed_seconds": max(0.0, self.clock() - data["started_at"]),
        }
        # head_sha tem fonte única: a tarefa no store. O head do
        # checkpoint do autor vive em pending_author até a transição
        # CI_PENDING registrá-lo; data["head_sha"] é só espelho.
        ready = task["state"] == TaskState.READY_TO_MERGE.value
        bound_base = data.get("ready_base_sha") if ready else None
        return {"task_id": task_id, "repo": mission["repo"],
                "issue_number": mission["issue_number"],
                **data, "state": task["state"],
                "head_sha": task["head_sha"], "cost": cost,
                # READY_TO_MERGE é autorização vinculada à base
                # avaliada, não cheque em branco: base pode mover
                # depois do recheck/transição, então consumo/merge
                # exige revalidate_ready_to_merge() no ato.
                "ready_to_merge_base_sha": bound_base,
                "merge_requires_base_revalidation": ready,
                "merge_authorization": ({
                    "bound_base_sha": bound_base,
                    "head_sha": task["head_sha"],
                    "requires_base_revalidation": True,
                    "authorized": False,
                    "reason": ("revalidar base atual contra "
                               "bound_base_sha no consumo/merge; "
                               "estado READY_TO_MERGE sozinho não "
                               "autoriza merge"),
                } if ready else None),
                "events": self.store.events(task_id)}

    def revalidate_ready_to_merge(self, task_id: str) -> dict[str, Any]:
        """Revalida READY_TO_MERGE no consumo (antes de mergear).

        Janela residual inevitável: base pode mover depois do
        último recheck pré-transição — ou a qualquer momento
        depois dela. Por isso READY_TO_MERGE vale só vinculado
        ao ``ready_base_sha`` avaliado (gate+head idem); quem
        consome (humano hoje, App #5 amanhã) chama isto no ato
        do merge e só prossegue com ``valid_for_merge`` True.
        Base movida/indisponível, head/gate divergente ou estado
        outro = não autoriza (fail-closed, exige rebase+reteste
        ou escalação). Autorização humana/App segue separada.
        """
        info = self.inspect(task_id)
        bound = info.get("ready_to_merge_base_sha")
        result: dict[str, Any] = {
            "task_id": task_id, "state": info["state"],
            "head_sha": info["head_sha"],
            "bound_base_sha": bound, "current_base_sha": None,
            "requires_base_revalidation": True,
            "valid_for_merge": False, "reason": "",
        }
        if info["state"] != TaskState.READY_TO_MERGE.value:
            result["reason"] = "missão não está READY_TO_MERGE"
            return result
        if not isinstance(bound, str) or not _SHA.fullmatch(bound):
            result["reason"] = ("READY_TO_MERGE sem base_sha "
                                "vinculada; fail-closed")
            return result
        gate = self.store.latest_gate(task_id, info["head_sha"])
        if not gate or gate["allowed"] is not True:
            result["reason"] = "gate não consta allowed p/ o head exato"
            return result
        if info.get("gate_base_sha") != bound:
            result["reason"] = "gate avaliado sobre base divergente"
            return result
        try:
            current = self._fetch_base_sha()
        except MissionError as exc:
            result["reason"] = f"{exc}; merge não autorizado"
            return result
        result["current_base_sha"] = current
        if current != bound:
            result["reason"] = (
                f"base {self.profile.default_branch} moveu depois "
                f"do READY_TO_MERGE ({bound[:12]} -> "
                f"{current[:12]}); autorização vinculada não vale "
                "p/ a base nova — exige rebase+reteste/escalação")
            return result
        result["valid_for_merge"] = True
        result["reason"] = ("base atual == base vinculada do gate; "
                            "merge ainda exige autorização "
                            "humana/App (#5)")
        return result

    # -- loop ----------------------------------------------------------

    def run(self, task_id: str, *, max_steps: int = 30) -> dict[str, Any]:
        with self._mission_lock(task_id) as acquired:
            if not acquired:
                return self._lock_blocked(task_id)
            for _ in range(max_steps):
                before = self.inspect(task_id)
                if before["state"] in ("READY_TO_MERGE", "MERGED",
                                       "POST_MERGE_CHECK", "CANCELLED",
                                       "ESCALATED"):
                    break
                after = self._step_locked(task_id)
                if after.get("next_available_at") and \
                        after["next_available_at"] > self.clock() and \
                        "transient" in (after.get("blocked_reason") or ""):
                    break  # cooldown (#46): retomar depois, sem girar
                if after["state"] == before["state"] and \
                        after.get("blocked_reason") and \
                        not after.get("retryable"):
                    break
            return self.inspect(task_id)

    resume = run

    def _save(self, task_id: str, data: dict[str, Any]) -> None:
        mission = self.store.get_mission(task_id)
        data["steps"] = data.get("steps", 0) + 1
        self.store.save_mission(task_id, mission["repo"],
                                mission["issue_number"], data,
                                now=self.clock(),
                                fence=self._fence(task_id))

    def _transition(self, task_id: str, target: TaskState,
                    head_sha: str | None = None) -> None:
        data = self.store.get_mission(task_id)["data"]
        run_id = (f"{task_id}:{target.value}:{data['round']}:"
                  f"{head_sha or data.get('head_sha') or 'none'}:"
                  f"{data.get('steps', 0)}")
        self.store.transition(task_id, target, run_id=run_id,
                              head_sha=head_sha, now=self.clock(),
                              fence=self._fence(task_id))

    def _blocked(self, task_id, data, reason, next_at=None, notify=False,
                 retryable=False):
        data.update(blocked_reason=reason, next_available_at=next_at,
                    notify_human=notify, retryable=retryable)
        self._save(task_id, data)
        return self.inspect(task_id)

    def step(self, task_id: str) -> dict[str, Any]:
        with self._mission_lock(task_id) as acquired:
            if not acquired:
                return self._lock_blocked(task_id)
            return self._step_locked(task_id)

    def _step_locked(self, task_id: str) -> dict[str, Any]:
        info = self.inspect(task_id)
        state = TaskState(info["state"])
        data = {k: info.get(k) for k in (
            "branch", "pr_number", "base_sha", "base_branch",
            "author_family", "author_channel",
            "reviewer_family", "reviewer_channel", "round", "head_sha",
            "review", "gate_reasons", "blocked_reason",
            "next_available_at", "notify_human", "manual_seconds",
            "started_at", "steps", "retryable",
            "pending_author", "pending_review", "pending_review_raw",
            "failed_channels", "evidence", "author_fake",
            "reviewer_fake", "fake_cost")}
        data["blocked_reason"] = None
        handler = {
            TaskState.PROPOSED: lambda: self._advance(task_id, data, TaskState.CONSENSUS),
            TaskState.CONSENSUS: lambda: self._advance(task_id, data, TaskState.READY),
            TaskState.READY: lambda: self._advance(task_id, data, TaskState.IN_PROGRESS),
            TaskState.IN_PROGRESS: lambda: self._author(task_id, data),
            TaskState.RETEST: lambda: self._author(task_id, data),
            TaskState.ACTION_REQUIRED: lambda: self._action_required(task_id, data),
            TaskState.CI_PENDING: lambda: self._ci(task_id, data),
            TaskState.IN_REVIEW: lambda: self._review(task_id, data),
            TaskState.WAITING_REVIEWER: lambda: self._waiting_reviewer(task_id, data),
            TaskState.WAITING_AUTH: lambda: self._blocked(
                task_id, data, "aguardando reauth do canal (humano)",
                notify=True),
        }.get(state)
        if handler is None:
            return self._blocked(task_id, data, f"sem passo para {state.value}")
        return handler()

    def _advance(self, task_id, data, target):
        self._transition(task_id, target)
        self._save(task_id, data)
        return self.inspect(task_id)

    def _acquire(self, task_id, data, *, capability, for_review=False):
        role = "review" if for_review else "author"
        failed = (data.get("failed_channels") or {}).get(
            f"{role}:{data['round']}", [])
        try:
            return self.gateway.acquire(
                capability, for_review=for_review,
                exclude_channel_ids=set(failed),
                author_family=data["author_family"] if for_review else None,
                task_id=task_id, cost_rounds=1 if for_review else 0,
                cost_requests=1, cost_tokens=1000)
        except BudgetExceeded as exc:
            state = TaskState(self.inspect(task_id)["state"])
            if state in (TaskState.IN_PROGRESS, TaskState.RETEST,
                         TaskState.IN_REVIEW, TaskState.WAITING_REVIEWER,
                         TaskState.ACTION_REQUIRED, TaskState.CONSENSUS):
                self._transition(task_id, TaskState.ESCALATED)
            return self._blocked(task_id, data,
                                 f"orçamento esgotado: {exc}", notify=True)

    def _authorize_call(self, selection):
        """Callback p/ adaptador pedir reserva por chamada (REV-003)."""
        def authorize(*, cost_tokens: int) -> None:
            self.gateway.authorize_call(
                selection.lease_id, cost_requests=1,
                cost_tokens=cost_tokens)
        return authorize

    def _no_adapter(self, task_id, data, selection, channel):
        # REV-002: sem adaptador, nada foi chamado — reconcilia a
        # reserva a zero antes de liberar, senão o orçamento fica
        # cobrado por uma chamada que nunca existiu.
        self.gateway.reconcile_budget(
            selection.lease_id, actual_rounds=0, actual_requests=0,
            actual_tokens=0)
        self.gateway.release(selection.lease_id)
        return self._blocked(
            task_id, data,
            f"sem adaptador para canal {channel.channel_id} (#4)")

    def _adapter_error(self, task_id, data, selection, channel, role, exc):
        # REV-008: exceção do adaptador é outcome=error registrado
        # (breaker/orçamento coerentes), não crash do loop. A
        # chamada pode ter consumido: requests/tokens da reserva
        # ficam; rodada de review não consumida (REV-001).
        try:
            self.gateway.record_outcome(
                channel.channel_id, "error",
                lease_id=selection.lease_id, actual_rounds=0,
                actual_requests=None, actual_tokens=None)
        except GatewayError:
            self.gateway.release(selection.lease_id)
        self._mark_failed(data, "review" if role == "revisor" else "author", channel.channel_id)
        return self._blocked(
            task_id, data,
            f"{role} levantou {type(exc).__name__}: {exc}; "
            "outcome=error, reroteando", retryable=True)

    @staticmethod
    def _add_fake_cost(data, *, requests, tokens, rounds=0):
        fake = dict(data.get("fake_cost")
                    or {"requests": 0, "tokens": 0, "rounds": 0})
        fake["requests"] += requests or 0
        fake["tokens"] += tokens if isinstance(tokens, int) else 1000
        fake["rounds"] += rounds
        data["fake_cost"] = fake

    def _mark_failed(self, data, role, channel_id):
        # Canal que falhou (error/timeout/exceção) não é reselecionado
        # no mesmo papel+rodada: error não degrada o canal sozinho e
        # o loop queimaria orçamento no mesmo canal.
        failed = dict(data.get("failed_channels") or {})
        key = f"{role}:{data['round']}"
        failed[key] = sorted(set(failed.get(key, [])) | {channel_id})
        data["failed_channels"] = failed

    def _author(self, task_id, data):
        pending = data.get("pending_author")
        if pending and pending.get("round") != data["round"]:
            data["pending_author"] = None
            pending = None
        if pending and pending.get("round") == data["round"]:
            # Checkpoint de autor já pago/chamado: retomar só reaplica
            # efeitos externos idempotentes, sem recobrar/rechamar.
            return self._author_effects(task_id, data, pending)
        mission = self.store.get_mission(task_id)
        try:
            issue = self._fetch_issue(mission["issue_number"])
        except MissionError as exc:
            return self._blocked(task_id, data, str(exc),
                                 notify=True, retryable=True)
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        selection = self._acquire(task_id, data, capability="code")
        if isinstance(selection, dict):
            return selection
        if not selection.available:
            return self._blocked(task_id, data, selection.reason,
                                 selection.next_available_at)
        channel = selection.channel
        adapter = self.adapters.get(channel.channel_id)
        if adapter is None:
            return self._no_adapter(task_id, data, selection, channel)
        if self.require_real_author and _is_simulated_execution(
                channel, adapter):
            self.gateway.reconcile_budget(
                selection.lease_id, actual_rounds=0,
                actual_requests=0, actual_tokens=0)
            self.gateway.release(selection.lease_id)
            self._mark_failed(data, "author", channel.channel_id)
            self._save(task_id, data)
            return self._blocked(
                task_id, data,
                f"autor simulado recusado em modo real: "
                f"{channel.channel_id} (#41); sem autor real, "
                "missão não escreve código fake", notify=True)
        ctx = {"task_id": task_id, "round": data["round"],
               "base_sha": data.get("base_sha"),
               "issue_number": mission["issue_number"], "issue": issue,
               "branch": data.get("branch"),
               "review": data.get("review"),
               "evidence": data.get("evidence"),
               "authorize_call": self._authorize_call(selection)}
        self._assert_fence(task_id)
        try:
            result = adapter.author(ctx)
        except Exception as exc:  # adaptador fora do contrato
            return self._adapter_error(
                task_id, data, selection, channel, "autor", exc)
        self._assert_fence(task_id)
        outcome_result = self.gateway.record_outcome(
            channel.channel_id,
            # verify_failed/budget_exceeded são outcomes da missão;
            # p/ breaker a chamada em si foi success/error.
            {"verify_failed": "success",
             "budget_exceeded": "error"}.get(result.outcome,
                                             result.outcome),
            lease_id=selection.lease_id,
            retry_after_seconds=result.retry_after_seconds,
            actual_rounds=0,
            actual_requests=result.actual_requests,
            actual_tokens=result.actual_tokens)
        if _is_simulated_execution(channel, adapter):
            data["author_fake"] = True
            self._add_fake_cost(
                data, requests=result.actual_requests,
                tokens=result.actual_tokens)
        if result.outcome == "auth":
            data.update(author_family=channel.family,
                        author_channel=channel.channel_id)
            self._save(task_id, data)
            self._transition(task_id, TaskState.WAITING_AUTH)
            return self._blocked(task_id, data,
                                 "canal do autor DEGRADED_AUTH", notify=True)
        if result.outcome == "verify_failed":
            # REV-005: verify falho não é sucesso nem PR: evidência
            # (auto-verificação/diff/log) fica na missão p/ revisor/
            # humano, canal não é reselecionado nesta rodada.
            data.update(author_family=channel.family,
                        author_channel=channel.channel_id,
                        evidence=result.evidence)
            self._mark_failed(data, "author", channel.channel_id)
            self._save(task_id, data)
            return self._blocked(
                task_id, data,
                "autor verify_failed: auto-verificação não ficou verde; "
                "evidência registrada, sem PR/review",
                retryable=True)
        if result.outcome != "success":
            if result.outcome in ("error", "timeout"):
                self._mark_failed(data, "author", channel.channel_id)
            # transient (#46): NÃO marca failed — mesmo canal volta
            # por half-open após o cooldown, na mesma missão.
            status_note = (f" http_status={result.http_status}"
                           if result.http_status else "")
            return self._blocked(
                task_id, data,
                f"autor outcome={result.outcome}{status_note}; "
                "reroteando/cooldown",
                next_at=outcome_result.cooldown_until,
                retryable=True)
        if not _SHA.fullmatch(result.head_sha or ""):
            raise MissionError(f"autor devolveu head inválido: {result.head_sha!r}")
        # REV-003: checkpoint ANTES de qualquer efeito externo.
        pending = {"round": data["round"], "head_sha": result.head_sha,
                   "summary": result.summary,
                   "evidence": result.evidence,
                   "author_family": channel.family,
                   "author_channel": channel.channel_id}
        data.update(author_family=channel.family,
                    author_channel=channel.channel_id,
                    pending_author=pending)
        self._save(task_id, data)
        return self._author_effects(task_id, data, pending)

    def _author_effects(self, task_id, data, pending):
        # REV-002/003: fence + base conferidos antes de CADA
        # efeito externo e de novo depois — takeover/base movida
        # no meio não produz efeito seguinte nem transição.
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        repo = self.profile.repository
        issue_number = self.store.get_mission(task_id)["issue_number"]
        self._assert_fence(task_id)
        self.github.ensure_branch(repo, data["branch"],
                                  pending["head_sha"])
        self._assert_fence(task_id)
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        pr = self.github.ensure_pr(
            repo, data["branch"], self.profile.default_branch,
            f"Missão {task_id}: issue #{issue_number}",
            f"Refs #{issue_number}\n\n{pending['summary']}")
        self._assert_fence(task_id)
        if pr.get("base_sha") != data.get("base_sha"):
            # Base moveu entre a conferência e a abertura do PR:
            # o SHA capturado pelo GitHub no PR é a prova.
            return self._blocked(
                task_id, data,
                f"base {self.profile.default_branch} moveu durante "
                f"a abertura do PR (fixada "
                f"{str(data.get('base_sha'))[:12]}, PR em "
                f"{str(pr.get('base_sha'))[:12]}); exige rebase+"
                "reteste ou escalação humana", notify=True)
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        marker = f"mission:{task_id}:author:{pending['round']}"
        # Comentário carrega base/head: se a base mover durante/
        # depois do comment_once, o guard apaga o obsoleto e
        # bloqueia com notificação, sem transicionar.
        moved = self._comment_with_base_guard(
            task_id, data, repo, pr["number"], marker,
            f"Autor {pending['author_family']} rodada "
            f"{pending['round']}: {pending['summary']}\n"
            f"base_sha: {data['base_sha']}\n"
            f"head_sha: {pending['head_sha']}",
            "autor", after_step="author_pr")
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        data.update(pr_number=pr["number"], head_sha=pending["head_sha"],
                    evidence=pending.get("evidence"))
        self._save(task_id, data)
        moved = self._recheck_comment_base(
            task_id, data, repo, pr["number"], marker, "autor")
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        self._transition(task_id, TaskState.CI_PENDING,
                         head_sha=pending["head_sha"])
        data["pending_author"] = None
        self._save(task_id, data)
        return self.inspect(task_id)

    def _ci_status(self, data) -> tuple[bool, str]:
        checks = self.github.checks(self.profile.repository, data["head_sha"])
        required = self.profile.required_checks
        missing = [c for c in required if c not in checks]
        # #31 allowlist: verde só "success"; pendente só status de
        # execução conhecido; resto (neutral/skipped/...) é vermelho.
        pending = [c for c in required
                   if checks.get(c) in _CI_PENDING]
        failed = [c for c in required
                  if c in checks and checks.get(c) != "success"
                  and checks.get(c) not in _CI_PENDING]
        if failed:
            return False, f"CI vermelho: {failed}"
        if missing or pending:
            return False, (f"CI pendente/ausente no head: "
                           f"missing={missing} pending={pending}")
        return True, "CI verde no head"

    def _ci(self, task_id, data):
        green, reason = self._ci_status(data)
        if not green:
            if reason.startswith("CI vermelho"):
                # REV-011: head reprovado não é checkpoint reaplicável.
                # Limpar pending_author antes da transição: voltar a
                # IN_PROGRESS com ele reaplicaria o mesmo head em loop.
                data["pending_author"] = None
                self._save(task_id, data)
                self._transition(task_id, TaskState.IN_PROGRESS)
                return self._blocked(task_id, data, reason, retryable=True)
            return self._blocked(task_id, data, reason)
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        # Transição CI_PENDING consumiu o checkpoint do autor; se a
        # limpeza pós-transição foi interrompida, limpa aqui.
        data["pending_author"] = None
        self._save(task_id, data)
        self._transition(task_id, TaskState.IN_REVIEW)
        self._save(task_id, data)
        return self.inspect(task_id)

    def _waiting_reviewer(self, task_id, data):
        # REV-014: peek exclui os mesmos canais falhos do acquire,
        # senão WAITING_REVIEWER <-> IN_REVIEW oscila sem progresso.
        failed = (data.get("failed_channels") or {}).get(
            f"review:{data['round']}", [])
        selection = self.gateway.select_reviewer(
            data["author_family"], exclude_channel_ids=set(failed))
        if not selection.available:
            return self._blocked(task_id, data, selection.reason,
                                 selection.next_available_at)
        self._transition(task_id, TaskState.IN_REVIEW)
        self._save(task_id, data)
        return self.inspect(task_id)

    def _action_required(self, task_id, data):
        pending = data.get("pending_review")
        if pending and not pending.get("gate_allowed") \
                and pending.get("round") == data["round"]:
            # Transição já feita, incremento da rodada não gravado
            # (interrupção entre os dois): fecha sem rechamar.
            data["round"] += 1
            data["pending_review"] = None
            self._save(task_id, data)
            return self.inspect(task_id)
        return self._advance(task_id, data, TaskState.RETEST)

    def _review(self, task_id, data):
        pending = data.get("pending_review")
        if pending and pending.get("round") == data["round"]:
            return self._apply_review_checkpoint(task_id, data, pending)
        raw = data.get("pending_review_raw")
        if raw and raw.get("round") == data["round"]:
            return self._process_review_raw(task_id, data, raw)
        if raw:
            data["pending_review_raw"] = None
        if data["round"] > self.profile.max_review_rounds:
            self._transition(task_id, TaskState.ESCALATED)
            return self._blocked(task_id, data, "teto de rodadas atingido",
                                 notify=True)
        # REV-005: CI reconsultado no head antes de chamar revisor
        # e de novo antes do gate — verde antigo não vale.
        green, reason = self._ci_status(data)
        if not green:
            return self._blocked(
                task_id, data, f"gate sem CI verde atual: {reason}")
        mission = self.store.get_mission(task_id)
        try:
            issue = self._fetch_issue(mission["issue_number"])
        except MissionError as exc:
            return self._blocked(task_id, data, str(exc),
                                 notify=True, retryable=True)
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        selection = self._acquire(task_id, data, capability="review",
                                  for_review=True)
        if isinstance(selection, dict):
            return selection
        if not selection.available:
            self._transition(task_id, TaskState.WAITING_REVIEWER)
            return self._blocked(task_id, data, selection.reason,
                                 selection.next_available_at)
        channel = selection.channel
        if channel.family == data["author_family"]:
            # REV-015: ramo impossível do gateway não pode cobrar a
            # reserva — reconcilia a zero antes de liberar, como
            # no ramo sem adaptador (REV-002).
            self.gateway.reconcile_budget(
                selection.lease_id, actual_rounds=0, actual_requests=0,
                actual_tokens=0)
            self.gateway.release(selection.lease_id)
            raise MissionError("gateway devolveu revisor da família do autor")
        adapter = self.adapters.get(channel.channel_id)
        if adapter is None:
            return self._no_adapter(task_id, data, selection, channel)
        ctx = {"task_id": task_id, "round": data["round"],
               "base_sha": data.get("base_sha"),
               "head_sha": data["head_sha"], "issue": issue,
               "diff": (data.get("evidence") or {}).get("diff", ""),
               "evidence": data.get("evidence"),
               "author_family": data["author_family"],
               "reviewer_family": channel.family,
               "authorize_call": self._authorize_call(selection)}
        self._assert_fence(task_id)
        try:
            result = adapter.review(ctx)
        except Exception as exc:  # adaptador fora do contrato
            return self._adapter_error(
                task_id, data, selection, channel, "revisor", exc)
        self._assert_fence(task_id)
        # REV-012: checkpoint bruto ANTES de record_outcome e da
        # reconsulta de CI. Interromper depois da chamada paga e
        # retomar reaplica o resultado sem rechamar/recobrar.
        raw = {"round": data["round"], "head_sha": data["head_sha"],
               "channel_id": channel.channel_id,
               "reviewer_family": channel.family,
               "lease_id": selection.lease_id,
               "outcome": result.outcome,
               "retry_after_seconds": result.retry_after_seconds,
               "http_status": result.http_status,
               "actual_requests": result.actual_requests,
               "actual_tokens": result.actual_tokens,
               "review": result.review, "outcome_recorded": False,
               "reviewer_fake": _is_simulated_execution(channel, adapter)}
        data["pending_review_raw"] = raw
        self._save(task_id, data)
        if self.after_external:
            self.after_external("review_raw_checkpoint")
        return self._process_review_raw(task_id, data, raw)

    def _record_review_outcome(self, task_id, data, raw):
        if raw.get("outcome_recorded"):
            return
        actual_rounds = 1 if raw["outcome"] == "success" else 0
        try:
            # REV-001: rodada só consumida em review concluído;
            # falha reconcilia actual_rounds=0.
            self.gateway.record_outcome(
                raw["channel_id"],
                {"budget_exceeded": "error"}.get(raw["outcome"],
                                                 raw["outcome"]),
                lease_id=raw["lease_id"],
                retry_after_seconds=raw.get("retry_after_seconds"),
                actual_rounds=actual_rounds,
                actual_requests=raw["actual_requests"],
                actual_tokens=raw["actual_tokens"])
        except GatewayError as exc:
            msg = str(exc)
            if "lease inexistente" in msg or "expirada" in msg:
                # REV-016: lease vencida esperando CI/retomada — ou
                # já removida pelo cleanup de expiradas, ou já
                # registrada antes de uma interrupção entre o
                # record_outcome e a marca no checkpoint bruto. Nos
                # dois casos reconciliar é idempotente (mesmo
                # efetivo não recobra; efetivo diferente é
                # conflito) e release de expirada/inexistente é
                # no-op seguro. Assumir "inexistente = já
                # reconciliada" deixava a reserva cobrada quando o
                # cleanup removia a lease antes da retomada. O
                # resultado bruto continua válido sem rechamar.
                self.gateway.reconcile_budget(
                    raw["lease_id"], actual_rounds=actual_rounds,
                    actual_requests=raw["actual_requests"],
                    actual_tokens=raw["actual_tokens"])
                self.gateway.release(raw["lease_id"])
            else:
                raise
        raw["outcome_recorded"] = True
        if raw.get("reviewer_fake"):
            data["reviewer_fake"] = True
            self._add_fake_cost(
                data, requests=raw["actual_requests"],
                tokens=raw["actual_tokens"], rounds=actual_rounds)
        data["pending_review_raw"] = raw
        self._save(task_id, data)
        if self.after_external:
            self.after_external("review_outcome_recorded")

    def _process_review_raw(self, task_id, data, raw):
        if raw["outcome"] != "success":
            self._record_review_outcome(task_id, data, raw)
            data["pending_review_raw"] = None
            if raw["outcome"] == "auth":
                self._save(task_id, data)
                self._transition(task_id, TaskState.WAITING_AUTH)
                return self._blocked(
                    task_id, data, "canal do revisor DEGRADED_AUTH",
                    notify=True)
            if raw["outcome"] in ("error", "timeout"):
                self._mark_failed(data, "review", raw["channel_id"])
            status_note = (f" http_status={raw.get('http_status')}"
                           if raw.get("http_status") else "")
            return self._blocked(
                task_id, data,
                f"revisor outcome={raw['outcome']}{status_note}; "
                "reroteando/cooldown",
                retryable=True)
        review = raw["review"]
        errors = validate_review(review)
        if errors or review.get("author_family") != data["author_family"] \
                or review.get("reviewer_family") != raw["reviewer_family"] \
                or review.get("head_sha") != data["head_sha"] \
                or review.get("round") != data["round"]:
            self._record_review_outcome(task_id, data, raw)
            data["pending_review_raw"] = None
            self._save(task_id, data)
            self._transition(task_id, TaskState.ESCALATED)
            return self._blocked(
                task_id, data,
                f"review fora do contrato: {errors or review}", notify=True)
        # REV-013: CI não verde aguarda com o checkpoint bruto —
        # sem record_outcome, sem gate e sem queimar a rodada.
        green, reason = self._ci_status(data)
        if not green:
            return self._blocked(
                task_id, data,
                f"review aguardando CI verde atual: {reason}")
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        self._record_review_outcome(task_id, data, raw)
        green, reason = self._ci_status(data)
        if not green:
            return self._blocked(
                task_id, data,
                f"review aguardando CI verde atual: {reason}")
        gate = evaluate_gate(review, ci_green=green)
        reasons = list(gate.reasons)
        # #30 trava fake: autor ou revisor fake nunca fecha gate,
        # nem com APPROVED — review fabricado não é evidência.
        if data.get("author_fake"):
            reasons.append(
                "autor fake (simulado): gate não fecha; "
                "READY_TO_MERGE exige autor real")
        if raw.get("reviewer_fake"):
            reasons.append(
                "revisor fake (simulado): gate não fecha; "
                "READY_TO_MERGE exige revisor real de outra família")
        # #30 evidência igual ao CLI do review-gate, sempre
        # (REV-002: opcional era bypass com cliente real direto).
        verifier = self.evidence_verifier or _ClientEvidenceVerifier(
            self.github, self.profile.repository)
        reasons.extend(evidence_reasons(
            review, verifier, head_sha=data["head_sha"],
            required_checks=list(self.profile.required_checks),
            pr_number=data.get("pr_number")))
        changed = None
        changed_fn = getattr(self.github, "changed_paths", None)
        if changed_fn is not None:
            try:
                changed = changed_fn(
                    self.profile.repository, data["pr_number"])
            except Exception as exc:
                reasons.append(
                    "diff do PR indisponível p/ conferir "
                    f"docs_sync: {type(exc).__name__}; fail-closed")
        reasons.extend(docs_sync_reasons(review, changed))
        # REV-003: evidência/diff são chamadas de rede; base que
        # moveu durante elas não grava checkpoint de gate.
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        self._assert_fence(task_id)
        gate = GateResult(allowed=gate.allowed and not reasons,
                          reasons=reasons)
        pending = {"round": data["round"], "head_sha": data["head_sha"],
                   "base_sha": data["base_sha"],
                   "review": review, "gate_allowed": gate.allowed,
                   "gate_reasons": list(gate.reasons),
                   "reviewer_family": raw["reviewer_family"],
                   "reviewer_channel": raw["channel_id"],
                   "simulated": bool(data.get("author_fake")
                                     or raw.get("reviewer_fake"))}
        data.update(gate_base_sha=data["base_sha"],
                    reviewer_family=raw["reviewer_family"],
                    reviewer_channel=raw["channel_id"], review=review,
                    gate_reasons=list(gate.reasons),
                    pending_review=pending, pending_review_raw=None)
        data["steps"] = data.get("steps", 0) + 1
        # REV-004: checkpoint + gate + rodada numa transação só,
        # antes do comentário externo e da transição.
        mission = self.store.get_mission(task_id)
        self.store.record_review_checkpoint(
            task_id, mission["repo"], mission["issue_number"], data,
            head_sha=data["head_sha"], gate=gate,
            pr_number=data["pr_number"], round_no=data["round"],
            now=self.clock(), fence=self._fence(task_id))
        return self._apply_review_checkpoint(task_id, data, pending)

    def _apply_review_checkpoint(self, task_id, data, pending):
        # REV-007: vínculo de base é obrigatório e explícito.
        # Checkpoint legado sem base_sha (ausente/None/inválido)
        # não ganha a base da missão retroativamente — sem
        # proveniência verificável do gate, bloqueia fail-closed
        # antes de qualquer efeito externo/transição.
        pending_base = pending.get("base_sha")
        if not isinstance(pending_base, str) \
                or not _SHA.fullmatch(pending_base) \
                or pending_base != data.get("base_sha"):
            return self._blocked(
                task_id, data,
                "checkpoint de gate sem base_sha vinculada "
                "explícita e igual à da missão (ausente/None/"
                "inválida/divergente); fail-closed, sem atribuir "
                "base retroativamente", notify=True)
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        # REV-005: mesmo com checkpoint, gate só fecha com CI verde
        # reconsultado agora no head exato.
        green, reason = self._ci_status(data)
        if not green:
            # REV-013: CI não verde aguarda — não comenta, não
            # transiciona e não incrementa/queima a rodada.
            return self._blocked(
                task_id, data,
                f"checkpoint aguardando CI verde atual: {reason}")
        # REV-004: _ci_status é chamada de rede; base que moveu
        # durante ela não recebe comentário de review sobre diff
        # velho — reconferir depois do CI, antes do comment_once.
        moved = self._base_moved_reason(data)
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        review = pending["review"]
        marker = f"mission:{task_id}:review:{pending['round']}"
        # REV-003/005: comentário carrega base/head; base movida
        # durante/depois do comment_once apaga o comentário
        # obsoleto, notifica e não transiciona p/ READY/ACTION —
        # pending fica p/ retomada após rebase/decisão humana.
        moved = self._comment_with_base_guard(
            task_id, data, self.profile.repository,
            data["pr_number"], marker,
            f"Review rodada {pending['round']}: {review['verdict']} "
            f"({pending['reviewer_family']}); "
            f"gate allowed={pending['gate_allowed']}\n"
            f"base_sha: {data['base_sha']}\n"
            f"head_sha: {pending['head_sha']}",
            "review", after_step="review_comment")
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        moved = self._recheck_comment_base(
            task_id, data, self.profile.repository,
            data["pr_number"], marker, "review")
        if moved:
            return self._blocked(task_id, data, moved, notify=True)
        if pending.get("simulated") and not pending["gate_allowed"] \
                and review.get("verdict") == "APPROVED":
            # #30: fim honesto da simulação — escala p/ humano em
            # vez de ACTION_REQUIRED (não é correção do autor) e
            # nunca READY_TO_MERGE com review fabricado.
            self._transition(task_id, TaskState.ESCALATED)
            data["pending_review"] = None
            data["pending_review_raw"] = None
            self._save(task_id, data)
            return self._blocked(
                task_id, data,
                "missão simulada (canal fake): gate não fecha; "
                "READY_TO_MERGE exige autor e revisor reais",
                notify=True)
        if pending["gate_allowed"]:
            # Último recheck imediatamente antes da transição.
            # Mesmo assim resta janela (base move entre recheck e
            # consumo): READY_TO_MERGE nasce vinculado a esta
            # base e merge exige revalidate_ready_to_merge().
            moved = self._recheck_comment_base(
                task_id, data, self.profile.repository,
                data["pr_number"], marker, "review")
            if moved:
                return self._blocked(task_id, data, moved, notify=True)
            self._transition(task_id, TaskState.READY_TO_MERGE)
            data["ready_base_sha"] = pending["base_sha"]
            data["gate_base_sha"] = data["ready_base_sha"]
            data["pending_review"] = None
            data["pending_review_raw"] = None
            data["blocked_reason"] = (
                "gate fechado vinculado à base "
                f"{data['ready_base_sha']}; merge exige revalidar "
                "a base atual no consumo "
                "(revalidate_ready_to_merge) + autorização humana "
                "(sem merge autônomo nesta fatia)")
            self._save(task_id, data)
        else:
            self._transition(task_id, TaskState.ACTION_REQUIRED)
            data["ready_base_sha"] = None
            data["round"] += 1
            data["pending_review"] = None
            data["pending_review_raw"] = None
            self._save(task_id, data)
        return self.inspect(task_id)


def _cli_runner(db: Path, profile_path: str, issue_number: int,
                repo: str, *, real_github: bool,
                repo_path: str) -> tuple[MissionRunner, Path | None]:
    """Runner da CLI; ``real_github`` troca só o cliente GitHub.

    Sem ``real_github`` o estado fake persiste ao lado do DB
    (retomada idempotente); com ele, efeitos são reais e o estado
    retomável é o próprio GitHub + store — nada de arquivo fake.
    """
    store = Store(db)
    profile = load_profile(profile_path)
    gateway = ProviderGateway.from_profile(store, profile)
    for channel_id, provider, model, family in (
            ("fake-google", "fake", "gemini-fake", "google"),
            ("fake-anthropic", "fake", "claude-fake", "anthropic")):
        gateway.register_channel(
            channel_id, provider=provider, model=model, channel="api",
            family=family, capabilities=["code", "review"])
    fake_path: Path | None = None
    if real_github:
        from .github_client import GitHubRealClient
        github: GitHubClient = GitHubRealClient(repo_path=Path(repo_path))
    else:
        fake_path = Path(str(db) + ".fake-github.json")
        fake = FakeGitHubClient.from_json(
            json.loads(fake_path.read_text())) if fake_path.exists() \
            else FakeGitHubClient()
        fake.issues.setdefault((repo, issue_number),
                               {"number": issue_number, "state": "open",
                                "title": "missão fake",
                                "body": "escopo fake"})
        github = fake
    adapters = {"fake-google": FakeAgentAdapter(),
                "fake-anthropic": FakeAgentAdapter()}
    return MissionRunner(store, gateway, github, adapters,
                         profile), fake_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Missão supervisionada (sem merge; gate para em "
                    "READY_TO_MERGE)")
    parser.add_argument("command", choices=["create", "run", "resume", "inspect"])
    parser.add_argument("task_id")
    parser.add_argument("--db", default=None)
    parser.add_argument("--profile", default="orchestrator.yml")
    parser.add_argument("--issue", type=int, default=16)
    parser.add_argument("--fake", action="store_true",
                        help="adaptadores e GitHub fake (skeleton #16)")
    parser.add_argument("--gemini", action="store_true",
                        help="autor Gemini API real (#4); GitHub segue "
                             "fake supervisionado, sem push/merge")
    parser.add_argument("--github", action="store_true",
                        help="cliente GitHub real supervisionado "
                             "(push branch mission/*, PR/checks/"
                             "comentários reais, sem merge); implica "
                             "autor Gemini real")
    parser.add_argument("--repo-path", default=".",
                        help="checkout local p/ worktree do harness e "
                             "push da branch da missão")
    args = parser.parse_args(argv)
    if args.fake and (args.gemini or args.github):
        parser.error("--fake não combina com --gemini/--github")
    if not (args.fake or args.gemini or args.github):
        parser.error("escolha um modo: --fake, --gemini ou --github")
    profile = load_profile(args.profile)
    db = Path(args.db) if args.db else Path(
        "~/.local/state/ai-orchestrator/state.sqlite3").expanduser()
    runner, fake_path = _cli_runner(
        db, args.profile, args.issue, profile.repository,
        real_github=args.github, repo_path=args.repo_path)
    if args.gemini or args.github:
        from .harness import GeminiAdapter
        runner.gateway.register_channel(
            "gemini-api", provider="gemini", model="gemini-4-hydrogen",
            channel="api", family="google",
            capabilities=["code", "review"])
        # Autor real: fake-google fora; revisor fake-anthropic fica
        # como família distinta supervisionada até outro adaptador
        # real — mas só review: capability code removida p/ nunca
        # ser selecionado autor se o gemini-api falhar (#41).
        runner.gateway.set_disabled("fake-google", True)
        runner.gateway.register_channel(
            "fake-anthropic", provider="fake", model="claude-fake",
            channel="api", family="anthropic",
            capabilities=["review"])
        runner.require_real_author = True
        runner.adapters["gemini-api"] = GeminiAdapter.production(
            repo_path=Path(args.repo_path), profile=profile)
    try:
        if args.command == "create":
            result = runner.create(args.task_id, profile.repository, args.issue)
        elif args.command in ("run", "resume"):
            if runner.store.get_mission(args.task_id) is None:
                runner.create(args.task_id, profile.repository, args.issue)
            result = runner.run(args.task_id)
        else:
            result = runner.inspect(args.task_id)
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        return 0
    finally:
        # REV-009: persiste o fake mesmo em exceção/interrupção —
        # efeito externo já feito não some do estado retomável.
        try:
            if fake_path is not None:
                assert isinstance(runner.github, FakeGitHubClient)
                fake_path.write_text(json.dumps(runner.github.to_json()))
        finally:
            runner.store.close()


if __name__ == "__main__":
    raise SystemExit(main())
