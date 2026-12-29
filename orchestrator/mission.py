"""Walking skeleton de missão supervisionada (issue #16).

Espinha determinística issue -> autor -> PR -> CI -> revisor de
família distinta -> gate, **sem merge**: o fim é READY_TO_MERGE com
instrução para merge autorizado por humano. Adaptadores reais são a
issue #4; aqui o contrato é exercitado por fakes injetáveis.

Idempotência externa: branch/PR/comentário são ``ensure_*``/
``comment_once`` por chave determinística (branch da missão, marker
do passo); transições usam ``run_id`` determinístico por passo.
Interromper entre efeito externo e transição e retomar não duplica
PR nem comentário. Estado da missão persiste no store (schema v5).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from .profile import Profile, load_profile
from .providers import BudgetExceeded, GatewayError, ProviderGateway
from .review import evaluate_gate, validate_review
from .states import TaskState
from .store import Store, StoreError

_SHA = re.compile(r"[0-9a-f]{40}")


class MissionError(RuntimeError):
    """Missão inválida ou adaptador/cliente fora do contrato."""


@dataclass(frozen=True)
class AuthorResult:
    head_sha: str
    summary: str
    outcome: str = "success"  # success|quota|auth|timeout|error
    retry_after_seconds: float | None = None
    actual_requests: int = 1
    actual_tokens: int = 1000


@dataclass(frozen=True)
class ReviewResult:
    review: dict[str, Any]
    outcome: str = "success"
    retry_after_seconds: float | None = None
    actual_requests: int = 1
    actual_tokens: int = 1000


class GitHubClient(Protocol):
    def get_issue(self, repo: str, number: int) -> dict[str, Any]: ...
    def ensure_branch(self, repo: str, branch: str) -> str: ...
    def ensure_pr(self, repo: str, branch: str, base: str,
                  title: str, body: str) -> dict[str, Any]: ...
    def comment_once(self, repo: str, number: int, marker: str,
                     body: str) -> bool: ...
    def checks(self, repo: str, head_sha: str) -> dict[str, str]: ...


class AgentAdapter(Protocol):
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
        self.calls = {"ensure_pr": 0, "comment_once": 0}

    def get_issue(self, repo, number):
        issue = self.issues.get((repo, number))
        if issue is None:
            raise MissionError(f"issue inexistente no fake: {repo}#{number}")
        return dict(issue)

    def ensure_branch(self, repo, branch):
        self.branches.add((repo, branch))
        return branch

    def ensure_pr(self, repo, branch, base, title, body):
        self.calls["ensure_pr"] += 1
        key = (repo, branch)
        if key not in self.prs:
            number = 1000 + int(hashlib.sha256(
                f"{repo}:{branch}".encode()).hexdigest()[:6], 16) % 9000
            self.prs[key] = {"number": number, "branch": branch,
                             "base": base, "title": title, "body": body,
                             "state": "open"}
        return dict(self.prs[key])

    def comment_once(self, repo, number, marker, body):
        self.calls["comment_once"] += 1
        key = (repo, number, marker)
        if key in self.comments:
            return False
        self.comments[key] = body
        return True

    def checks(self, repo, head_sha):
        return dict(self.check_map.get(
            head_sha, {"verify": self.default_check}))

    def to_json(self) -> dict[str, Any]:
        return {
            "issues": [[r, n, v] for (r, n), v in self.issues.items()],
            "branches": sorted(self.branches),
            "prs": [[r, b, v] for (r, b), v in self.prs.items()],
            "comments": [[r, n, m, v] for (r, n, m), v in self.comments.items()],
            "check_map": self.check_map, "default_check": self.default_check,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "FakeGitHubClient":
        fake = cls(default_check=data.get("default_check", "success"))
        fake.issues = {(r, n): v for r, n, v in data.get("issues", [])}
        fake.branches = {tuple(x) for x in data.get("branches", [])}  # type: ignore
        fake.prs = {(r, b): v for r, b, v in data.get("prs", [])}
        fake.comments = {(r, n, m): v for r, n, m, v in data.get("comments", [])}
        fake.check_map = data.get("check_map", {})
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
    # Gancho de teste/interrupção: chamado após efeito externo,
    # antes da transição que o registra.
    after_external: Callable[[str], None] | None = None

    # -- criação/inspeção --------------------------------------------

    def create(self, task_id: str, repo: str, issue_number: int, *,
               max_requests: int = 20, max_tokens: int = 100_000,
               manual_seconds: float = 0.0) -> dict[str, Any]:
        if repo != self.profile.repository:
            raise MissionError(
                f"repo {repo!r} fora do perfil {self.profile.repository!r}")
        existing = self.store.get_mission(task_id)
        if existing is not None:
            if (existing["repo"], existing["issue_number"]) != (repo, issue_number):
                raise MissionError(f"missão {task_id!r} já existe para outra issue")
            return self.inspect(task_id)
        issue = self.github.get_issue(repo, issue_number)
        if issue.get("state", "open") != "open":
            raise MissionError(f"issue {repo}#{issue_number} não está aberta")
        now = self.clock()
        self.store.create_task(task_id, run_id=f"{task_id}:create", repo=repo)
        self.gateway.set_budget(
            task_id, max_rounds=self.profile.max_review_rounds,
            max_requests=max_requests, max_tokens=max_tokens)
        data = {
            "branch": f"mission/{task_id}", "pr_number": None,
            "author_family": None, "author_channel": None,
            "reviewer_family": None, "reviewer_channel": None,
            "round": 1, "head_sha": None, "review": None,
            "gate_reasons": [], "blocked_reason": None,
            "next_available_at": None, "notify_human": False,
            "manual_seconds": manual_seconds, "started_at": now,
            "steps": 0, "retryable": False,
        }
        self.store.save_mission(task_id, repo, issue_number, data, now=now)
        return self.inspect(task_id)

    def inspect(self, task_id: str) -> dict[str, Any]:
        mission = self.store.get_mission(task_id)
        task = self.store.get_task(task_id)
        if mission is None or task is None:
            raise MissionError(f"missão inexistente: {task_id!r}")
        budget = self.gateway.get_budget(task_id)
        data = mission["data"]
        cost = {
            "rounds": budget.used_rounds if budget else 0,
            "requests": budget.used_requests if budget else 0,
            "tokens": budget.used_tokens if budget else 0,
            "manual_seconds": data.get("manual_seconds", 0.0),
            "elapsed_seconds": max(0.0, self.clock() - data["started_at"]),
        }
        return {"task_id": task_id, "repo": mission["repo"],
                "issue_number": mission["issue_number"],
                "state": task["state"], "head_sha": task["head_sha"],
                **data, "cost": cost,
                "events": self.store.events(task_id)}

    # -- loop ----------------------------------------------------------

    def run(self, task_id: str, *, max_steps: int = 30) -> dict[str, Any]:
        for _ in range(max_steps):
            before = self.inspect(task_id)
            if before["state"] in ("READY_TO_MERGE", "MERGED",
                                   "POST_MERGE_CHECK", "CANCELLED",
                                   "ESCALATED"):
                break
            after = self.step(task_id)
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
                                now=self.clock())

    def _transition(self, task_id: str, target: TaskState,
                    head_sha: str | None = None) -> None:
        data = self.store.get_mission(task_id)["data"]
        run_id = (f"{task_id}:{target.value}:{data['round']}:"
                  f"{head_sha or data.get('head_sha') or 'none'}:"
                  f"{data.get('steps', 0)}")
        self.store.transition(task_id, target, run_id=run_id,
                              head_sha=head_sha)

    def _blocked(self, task_id, data, reason, next_at=None, notify=False,
                 retryable=False):
        data.update(blocked_reason=reason, next_available_at=next_at,
                    notify_human=notify, retryable=retryable)
        self._save(task_id, data)
        return self.inspect(task_id)

    def step(self, task_id: str) -> dict[str, Any]:
        info = self.inspect(task_id)
        state = TaskState(info["state"])
        data = {k: info[k] for k in (
            "branch", "pr_number", "author_family", "author_channel",
            "reviewer_family", "reviewer_channel", "round", "head_sha",
            "review", "gate_reasons", "blocked_reason",
            "next_available_at", "notify_human", "manual_seconds",
            "started_at", "steps", "retryable")}
        data["blocked_reason"] = None
        handler = {
            TaskState.PROPOSED: lambda: self._advance(task_id, data, TaskState.CONSENSUS),
            TaskState.CONSENSUS: lambda: self._advance(task_id, data, TaskState.READY),
            TaskState.READY: lambda: self._advance(task_id, data, TaskState.IN_PROGRESS),
            TaskState.IN_PROGRESS: lambda: self._author(task_id, data),
            TaskState.RETEST: lambda: self._author(task_id, data),
            TaskState.ACTION_REQUIRED: lambda: self._advance(task_id, data, TaskState.RETEST),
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
        try:
            return self.gateway.acquire(
                capability, for_review=for_review,
                author_family=data["author_family"] if for_review else None,
                task_id=task_id, cost_rounds=1 if for_review else 0,
                cost_requests=1, cost_tokens=1000)
        except BudgetExceeded as exc:
            state = TaskState(self.inspect(task_id)["state"])
            if state in (TaskState.IN_REVIEW, TaskState.WAITING_REVIEWER,
                         TaskState.ACTION_REQUIRED, TaskState.CONSENSUS):
                self._transition(task_id, TaskState.ESCALATED)
            return self._blocked(task_id, data,
                                 f"orçamento esgotado: {exc}", notify=True)

    def _author(self, task_id, data):
        selection = self._acquire(task_id, data, capability="code")
        if isinstance(selection, dict):
            return selection
        if not selection.available:
            return self._blocked(task_id, data, selection.reason,
                                 selection.next_available_at)
        channel = selection.channel
        adapter = self.adapters.get(channel.channel_id)
        if adapter is None:
            self.gateway.release(selection.lease_id)
            return self._blocked(
                task_id, data,
                f"sem adaptador para canal {channel.channel_id} (#4)")
        ctx = {"task_id": task_id, "round": data["round"],
               "issue_number": self.store.get_mission(task_id)["issue_number"],
               "review": data.get("review")}
        result = adapter.author(ctx)
        self.gateway.record_outcome(
            channel.channel_id, result.outcome, lease_id=selection.lease_id,
            retry_after_seconds=result.retry_after_seconds,
            actual_requests=result.actual_requests,
            actual_tokens=result.actual_tokens)
        if result.outcome == "auth":
            data.update(author_family=channel.family,
                        author_channel=channel.channel_id)
            self._save(task_id, data)
            self._transition(task_id, TaskState.WAITING_AUTH)
            return self._blocked(task_id, data,
                                 "canal do autor DEGRADED_AUTH", notify=True)
        if result.outcome != "success":
            return self._blocked(
                task_id, data,
                f"autor outcome={result.outcome}; reroteando/cooldown",
                retryable=True)
        if not _SHA.fullmatch(result.head_sha or ""):
            raise MissionError(f"autor devolveu head inválido: {result.head_sha!r}")
        repo = self.profile.repository
        issue_number = self.store.get_mission(task_id)["issue_number"]
        self.github.ensure_branch(repo, data["branch"])
        pr = self.github.ensure_pr(
            repo, data["branch"], self.profile.default_branch,
            f"Missão {task_id}: issue #{issue_number}",
            f"Refs #{issue_number}\n\n{result.summary}")
        self.github.comment_once(
            repo, pr["number"], f"mission:{task_id}:author:{data['round']}",
            f"Autor {channel.family} rodada {data['round']}: {result.summary}")
        if self.after_external:
            self.after_external("author_pr")
        data.update(author_family=channel.family,
                    author_channel=channel.channel_id,
                    pr_number=pr["number"], head_sha=result.head_sha)
        self._save(task_id, data)
        self._transition(task_id, TaskState.CI_PENDING,
                         head_sha=result.head_sha)
        return self.inspect(task_id)

    def _ci(self, task_id, data):
        checks = self.github.checks(self.profile.repository, data["head_sha"])
        required = self.profile.required_checks
        missing = [c for c in required if c not in checks]
        failed = [c for c in required
                  if checks.get(c) in ("failure", "cancelled", "timed_out")]
        pending = [c for c in required
                   if checks.get(c) in ("pending", "queued", "in_progress")]
        if missing or pending:
            return self._blocked(
                task_id, data,
                f"CI pendente/ausente no head: missing={missing} pending={pending}")
        if failed:
            self._transition(task_id, TaskState.IN_PROGRESS)
            return self._blocked(task_id, data, f"CI vermelho: {failed}", retryable=True)
        self._transition(task_id, TaskState.IN_REVIEW)
        self._save(task_id, data)
        return self.inspect(task_id)

    def _waiting_reviewer(self, task_id, data):
        selection = self.gateway.select_reviewer(data["author_family"])
        if not selection.available:
            return self._blocked(task_id, data, selection.reason,
                                 selection.next_available_at)
        self._transition(task_id, TaskState.IN_REVIEW)
        self._save(task_id, data)
        return self.inspect(task_id)

    def _review(self, task_id, data):
        if data["round"] > self.profile.max_review_rounds:
            self._transition(task_id, TaskState.ESCALATED)
            return self._blocked(task_id, data, "teto de rodadas atingido",
                                 notify=True)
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
            self.gateway.release(selection.lease_id)
            raise MissionError("gateway devolveu revisor da família do autor")
        adapter = self.adapters.get(channel.channel_id)
        if adapter is None:
            self.gateway.release(selection.lease_id)
            return self._blocked(
                task_id, data,
                f"sem adaptador para canal {channel.channel_id} (#4)")
        ctx = {"task_id": task_id, "round": data["round"],
               "head_sha": data["head_sha"],
               "author_family": data["author_family"],
               "reviewer_family": channel.family}
        result = adapter.review(ctx)
        self.gateway.record_outcome(
            channel.channel_id, result.outcome, lease_id=selection.lease_id,
            retry_after_seconds=result.retry_after_seconds,
            actual_requests=result.actual_requests,
            actual_tokens=result.actual_tokens)
        if result.outcome == "auth":
            self._transition(task_id, TaskState.WAITING_AUTH)
            return self._blocked(task_id, data,
                                 "canal do revisor DEGRADED_AUTH", notify=True)
        if result.outcome != "success":
            return self._blocked(
                task_id, data,
                f"revisor outcome={result.outcome}; reroteando/cooldown",
                retryable=True)
        review = result.review
        errors = validate_review(review)
        if errors or review.get("author_family") != data["author_family"] \
                or review.get("reviewer_family") != channel.family \
                or review.get("head_sha") != data["head_sha"] \
                or review.get("round") != data["round"]:
            self._transition(task_id, TaskState.ESCALATED)
            return self._blocked(
                task_id, data,
                f"review fora do contrato: {errors or review}", notify=True)
        gate = evaluate_gate(review, ci_green=True)
        self.store.record_gate(task_id, data["head_sha"], gate)
        self.store.record_review_round(
            self.profile.repository, data["pr_number"], data["round"],
            data["head_sha"])
        self.github.comment_once(
            self.profile.repository, data["pr_number"],
            f"mission:{task_id}:review:{data['round']}",
            f"Review rodada {data['round']}: {review['verdict']} "
            f"({channel.family}); gate allowed={gate.allowed}")
        if self.after_external:
            self.after_external("review_comment")
        data.update(reviewer_family=channel.family,
                    reviewer_channel=channel.channel_id, review=review,
                    gate_reasons=list(gate.reasons))
        self._save(task_id, data)
        if gate.allowed:
            self._transition(task_id, TaskState.READY_TO_MERGE)
            data["blocked_reason"] = (
                "gate fechado; merge exige autorização humana "
                "(sem merge autônomo nesta fatia)")
            self._save(task_id, data)
        else:
            self._transition(task_id, TaskState.ACTION_REQUIRED)
            data["round"] += 1
            self._save(task_id, data)
        return self.inspect(task_id)


def _fake_runner(db: Path, profile_path: str, issue_number: int,
                 repo: str) -> tuple[MissionRunner, FakeGitHubClient, Path]:
    store = Store(db)
    profile = load_profile(profile_path)
    gateway = ProviderGateway.from_profile(store, profile)
    for channel_id, provider, model, family in (
            ("fake-google", "fake", "gemini-fake", "google"),
            ("fake-anthropic", "fake", "claude-fake", "anthropic")):
        gateway.register_channel(
            channel_id, provider=provider, model=model, channel="api",
            family=family, capabilities=["code", "review"])
    fake_path = Path(str(db) + ".fake-github.json")
    if fake_path.exists():
        github = FakeGitHubClient.from_json(
            json.loads(fake_path.read_text()))
    else:
        github = FakeGitHubClient()
    github.issues.setdefault((repo, issue_number),
                             {"number": issue_number, "state": "open",
                              "title": "missão fake"})
    adapters = {"fake-google": FakeAgentAdapter(),
                "fake-anthropic": FakeAgentAdapter()}
    return MissionRunner(store, gateway, github, adapters, profile), github, fake_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Walking skeleton de missão (fatia fake supervisionada)")
    parser.add_argument("command", choices=["create", "run", "resume", "inspect"])
    parser.add_argument("task_id")
    parser.add_argument("--db", default=None)
    parser.add_argument("--profile", default="orchestrator.yml")
    parser.add_argument("--issue", type=int, default=16)
    parser.add_argument("--fake", action="store_true",
                        help="obrigatório nesta fatia; adaptador real é #4")
    args = parser.parse_args(argv)
    if not args.fake:
        parser.error("só --fake nesta fatia; adaptador real é a issue #4")
    profile = load_profile(args.profile)
    db = Path(args.db) if args.db else Path(
        "~/.local/state/ai-orchestrator/state.sqlite3").expanduser()
    runner, github, fake_path = _fake_runner(
        db, args.profile, args.issue, profile.repository)
    try:
        if args.command == "create":
            result = runner.create(args.task_id, profile.repository, args.issue)
        elif args.command in ("run", "resume"):
            if runner.store.get_mission(args.task_id) is None:
                runner.create(args.task_id, profile.repository, args.issue)
            result = runner.run(args.task_id)
        else:
            result = runner.inspect(args.task_id)
        fake_path.write_text(json.dumps(github.to_json()))
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        return 0
    finally:
        runner.store.close()


if __name__ == "__main__":
    raise SystemExit(main())
