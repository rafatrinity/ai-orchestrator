"""Walking skeleton fake ponta a ponta (issue #16)."""

import contextlib
import json
import os
import sys
import types
import urllib.request
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator.harness import GeminiAdapter
from orchestrator.mission import (
    AuthorResult, FakeAgentAdapter, FakeGitHubClient, MissionError,
    MissionRunner, ReviewResult, _is_simulated_execution, main,
)
from orchestrator.profile import load_profile
from orchestrator.providers import ProviderGateway
from orchestrator.store import Store

ROOT = Path(__file__).resolve().parent.parent
REPO = "rafatrinity/ai-orchestrator"


class MissionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "state.sqlite3"
        self.store = Store(self.db)
        self.profile = load_profile(ROOT / "orchestrator.yml")
        self.gateway = ProviderGateway.from_profile(
            self.store, self.profile, clock=lambda: 1000.0)
        self.github = FakeGitHubClient(
            {(REPO, 16): {"number": 16, "state": "open", "title": "x", "body": "escopo"}})
        self.adapters = {
            "fake-google": FakeAgentAdapter(),
            "fake-anthropic": FakeAgentAdapter(),
        }
        for cid, model, family in (
                ("fake-google", "gemini-fake", "google"),
                ("fake-anthropic", "claude-fake", "anthropic")):
            self.gateway.register_channel(
                cid, provider="fake", model=model, channel="api",
                family=family, capabilities=["code", "review"], now=1000.0)
        self.runner = MissionRunner(
            self.store, self.gateway, self.github, self.adapters,
            self.profile, clock=lambda: 1000.0)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_fake_mission_never_ready_to_merge_escalates(self):
        self.runner.create("m1", REPO, 16)
        result = self.runner.run("m1")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        self.assertNotEqual(result["author_family"], result["reviewer_family"])
        self.assertEqual(result["cost"]["fake_requests"], 2)
        self.assertEqual(result["cost"]["fake_rounds"], 1)
        self.assertEqual(len(self.github.prs), 1)
        self.assertIn("simulada", result["blocked_reason"])
        self.assertTrue(result["cost"]["simulated"])
        self.assertEqual(result["cost"]["requests"], 0)
        # Retomar não duplica PR/comentário nem mergeia.
        again = self.runner.resume("m1")
        self.assertEqual(again["state"], "ESCALATED")
        self.assertEqual(len(self.github.prs), 1)
        self.assertEqual(len(self.github.comments), 2)

    def test_waiting_reviewer_when_no_distinct_family(self):
        self.gateway.set_disabled("fake-anthropic", True, now=1000.0)
        self.runner.create("m2", REPO, 16)
        result = self.runner.run("m2")
        self.assertEqual(result["state"], "WAITING_REVIEWER")
        self.assertIn("família distinta", result["blocked_reason"])

    def test_quota_cooldown_reroutes_author(self):
        self.adapters["fake-anthropic"] = FakeAgentAdapter(
            author_script=[AuthorResult(
                head_sha="a" * 40, summary="quota", outcome="quota",
                retry_after_seconds=3600, actual_requests=0,
                actual_tokens=0)])
        self.gateway.register_channel(
            "fake-openai", provider="fake", model="gpt-fake",
            channel="api", family="openai",
            capabilities=["code", "review"], now=1000.0)
        self.adapters["fake-openai"] = FakeAgentAdapter()
        self.runner.create("m3", REPO, 16)
        result = self.runner.run("m3")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        channel = self.gateway.get_channel("fake-anthropic", now=1000.0)
        self.assertEqual(channel.status.value, "COOLDOWN_QUOTA")

    def test_transient_503_cooldown_resume_same_mission(self):
        # #46: canal único de código leva 503, missão estaciona com
        # status/cooldown registrados e retoma na MESMA task após
        # vencer (half-open), sem marcar canal como failed.
        now = [1000.0]
        store = Store(Path(self.tmp.name) / "t46.sqlite3")
        gateway = ProviderGateway.from_profile(
            store, self.profile, clock=lambda: now[0])
        gateway.register_channel(
            "fake-google", provider="fake", model="gemini-fake",
            channel="api", family="google",
            capabilities=["code", "review"], now=1000.0)
        gateway.register_channel(
            "fake-anthropic", provider="fake", model="claude-fake",
            channel="api", family="anthropic",
            capabilities=["review"], now=1000.0)
        adapters = {
            "fake-google": FakeAgentAdapter(author_script=[AuthorResult(
                head_sha="a" * 40, summary="503", outcome="transient",
                retry_after_seconds=60, http_status=503)]),
            "fake-anthropic": FakeAgentAdapter(),
        }
        runner = MissionRunner(store, gateway, self.github, adapters,
                               self.profile, clock=lambda: now[0])
        runner.create("m46", REPO, 16)
        result = runner.run("m46")
        self.assertEqual(result["state"], "IN_PROGRESS")
        self.assertIn("http_status=503", result["blocked_reason"])
        self.assertEqual(result["next_available_at"], 1060.0)
        self.assertEqual(len(self.github.prs), 0)
        now[0] = 1061.0
        result = runner.resume("m46")
        self.assertEqual(len(self.github.prs), 1)  # retomou e abriu PR
        self.assertEqual(
            gateway.get_channel("fake-google", now=now[0]).status.value,
            "HEALTHY")
        store.close()

    def test_budget_ceiling_escalates_in_review(self):
        self.runner.create("m4", REPO, 16, max_requests=1)
        result = self.runner.run("m4")
        self.assertEqual(result["state"], "ESCALATED")
        self.assertIn("orçamento", result["blocked_reason"])

    def test_changes_requested_correction_round(self):
        for adapter in self.adapters.values():
            adapter.verdict = "CHANGES_REQUESTED"
        self.runner.create("m5", REPO, 16)
        result = self.runner.run("m5", max_steps=6)
        self.assertEqual(result["state"], "ACTION_REQUIRED")
        self.assertEqual(result["round"], 2)
        for adapter in self.adapters.values():
            adapter.verdict = "APPROVED"
        result = self.runner.resume("m5")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        self.assertEqual(len(self.github.prs), 1)

    def test_interruption_after_pr_resume_no_duplicate(self):
        calls = {"n": 0}

        def boom(step):
            calls["n"] += 1
            if step == "author_pr" and calls["n"] == 1:
                raise RuntimeError("interrompido")

        self.runner.after_external = boom
        self.runner.create("m6", REPO, 16)
        with self.assertRaises(RuntimeError):
            self.runner.run("m6")
        self.assertEqual(len(self.github.prs), 1)
        self.runner.after_external = None
        result = self.runner.resume("m6")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        self.assertEqual(len(self.github.prs), 1)
        # REV-003: checkpoint antes do efeito — retomada não
        # rechama autor nem recobra orçamento.
        total_author = sum(a.author_calls for a in self.adapters.values())
        self.assertEqual(total_author, 1)
        self.assertEqual(result["cost"]["fake_requests"], 2)
        author_comments = [k for k in self.github.comments
                           if ":author:" in k[2]]
        self.assertEqual(len(author_comments), 1)

    def test_auth_parks_waiting_auth_and_notifies(self):
        for adapter in self.adapters.values():
            adapter.author_script = [AuthorResult(
                head_sha="b" * 40, summary="auth", outcome="auth",
                actual_requests=0, actual_tokens=0)]
        self.runner.create("m7", REPO, 16)
        result = self.runner.run("m7")
        self.assertEqual(result["state"], "WAITING_AUTH")
        self.assertTrue(result["notify_human"])

    def test_review_contract_mismatch_escalates(self):
        bad = ReviewResult(review={
            "verdict": "APPROVED", "author_family": "google",
            "reviewer_family": "google", "round": 1,
            "docs_sync": "SYNCED", "head_sha": "c" * 40, "items": []})
        for adapter in self.adapters.values():
            adapter.review_script = [bad]
        self.runner.create("m8", REPO, 16)
        result = self.runner.run("m8")
        self.assertEqual(result["state"], "ESCALATED")

    def test_create_idempotent_and_repo_guard(self):
        first = self.runner.create("m9", REPO, 16)
        second = self.runner.create("m9", REPO, 16)
        self.assertEqual(first["state"], second["state"])
        with self.assertRaises(MissionError):
            self.runner.create("m10", "outro/repo", 16)

    def test_cli_fake_create_run_inspect(self):
        db = str(Path(self.tmp.name) / "cli.sqlite3")
        profile = str(ROOT / "orchestrator.yml")
        self.assertEqual(main(["create", "cli1", "--fake", "--db", db,
                               "--profile", profile]), 0)
        self.assertEqual(main(["run", "cli1", "--fake", "--db", db,
                               "--profile", profile]), 0)
        self.assertEqual(main(["inspect", "cli1", "--fake", "--db", db,
                               "--profile", profile]), 0)

    def _add_openai(self):
        self.gateway.register_channel(
            "fake-openai", provider="fake", model="gpt-fake",
            channel="api", family="openai",
            capabilities=["code", "review"], now=1000.0)
        self.adapters["fake-openai"] = FakeAgentAdapter()
        return self.adapters["fake-openai"]

    def test_failed_review_does_not_consume_round(self):
        # REV-001: quota no review reconcilia actual_rounds=0.
        self._add_openai()
        self.adapters["fake-google"].review_script = [ReviewResult(
            review={}, outcome="quota", retry_after_seconds=3600,
            actual_requests=0, actual_tokens=0)]
        self.runner.create("r1", REPO, 16)
        result = self.runner.run("r1")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        self.assertEqual(result["cost"]["fake_rounds"], 1)

    def test_missing_adapter_reconciles_zero(self):
        # REV-002: sem adaptador, reserva volta a zero.
        saved = self.adapters.pop("fake-anthropic")
        self.runner.create("r2", REPO, 16)
        result = self.runner.run("r2")
        self.assertIn("sem adaptador", result["blocked_reason"])
        self.assertEqual(result["cost"]["requests"], 0)
        self.assertEqual(result["cost"]["tokens"], 0)
        self.adapters["fake-anthropic"] = saved
        result = self.runner.resume("r2")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        self.assertEqual(result["cost"]["fake_requests"], 2)

    def test_interruption_after_review_resume_no_recall(self):
        # REV-004: checkpoint atômico review/gate/rodada.
        def boom(step):
            if step == "review_comment":
                raise RuntimeError("interrompido")
        self.runner.after_external = boom
        self.runner.create("r4", REPO, 16)
        with self.assertRaises(RuntimeError):
            self.runner.run("r4")
        self.runner.after_external = None
        result = self.runner.resume("r4")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        total_review = sum(a.review_calls for a in self.adapters.values())
        self.assertEqual(total_review, 1)
        self.assertEqual(result["cost"]["fake_requests"], 2)
        self.assertEqual(result["cost"]["fake_rounds"], 1)
        review_comments = [k for k in self.github.comments
                           if ":review:" in k[2]]
        self.assertEqual(len(review_comments), 1)
        rounds = self.store.review_rounds(REPO, result["pr_number"])
        self.assertEqual(len(rounds), 1)

    def test_ci_rechecked_before_review_and_gate(self):
        # REV-005: CI que fica vermelho depois do CI_PENDING bloqueia
        # antes de chamar revisor; verde de novo retoma.
        self.runner.create("r5", REPO, 16)
        result = self.runner.run("r5", max_steps=5)
        self.assertEqual(result["state"], "IN_REVIEW")
        head = result["head_sha"]
        self.github.check_map[head] = {"verify": "failure"}
        result = self.runner.resume("r5")
        self.assertEqual(result["state"], "IN_REVIEW")
        self.assertIn("CI", result["blocked_reason"])
        self.assertEqual(
            sum(a.review_calls for a in self.adapters.values()), 0)
        self.github.check_map[head] = {"verify": "success"}
        result = self.runner.resume("r5")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY

    def test_checkpoint_gate_waits_ci_green_again(self):
        def boom(step):
            if step == "review_comment":
                raise RuntimeError("interrompido")
        self.runner.after_external = boom
        self.runner.create("r5b", REPO, 16)
        with self.assertRaises(RuntimeError):
            self.runner.run("r5b")
        self.runner.after_external = None
        head = self.runner.inspect("r5b")["head_sha"]
        self.github.check_map[head] = {"verify": "failure"}
        result = self.runner.resume("r5b")
        self.assertEqual(result["state"], "IN_REVIEW")
        self.github.check_map[head] = {"verify": "success"}
        result = self.runner.resume("r5b")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        self.assertEqual(
            sum(a.review_calls for a in self.adapters.values()), 1)

    def test_inspect_head_single_source_task(self):
        # REV-006: head do inspect é o da tarefa, não o espelho.
        self.runner.create("r6", REPO, 16)
        result = self.runner.run("r6", max_steps=5)
        mission = self.store.get_mission("r6")
        data = mission["data"]; data["head_sha"] = "f" * 40
        self.store.save_mission("r6", REPO, 16, data, now=1000.0)
        info = self.runner.inspect("r6")
        self.assertEqual(info["head_sha"], result["head_sha"])
        self.assertNotEqual(info["head_sha"], "f" * 40)

    def test_budget_escalates_from_in_progress(self):
        # REV-007: orçamento no autor escala (não fica preso).
        self.runner.create("r7", REPO, 16, max_requests=0)
        result = self.runner.run("r7")
        self.assertEqual(result["state"], "ESCALATED")
        self.assertIn("orçamento", result["blocked_reason"])

    def test_adapter_exception_is_error_outcome_and_reroutes(self):
        # REV-008: exceção vira outcome=error, loop reroteia.
        class Raising(FakeAgentAdapter):
            def author(self, ctx):
                self.author_calls += 1
                raise RuntimeError("boom do adaptador")
        self.adapters["fake-anthropic"] = Raising()
        self.runner.create("r8", REPO, 16)
        result = self.runner.run("r8")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        self.assertEqual(result["author_family"], "google")

    def test_cli_fake_persisted_on_exception(self):
        # REV-009: finally grava o fake mesmo com exceção.
        db = str(Path(self.tmp.name) / "cli2.sqlite3")
        profile = str(ROOT / "orchestrator.yml")
        with self.assertRaises(MissionError):
            main(["inspect", "nada", "--fake", "--db", db,
                  "--profile", profile])
        fake_file = Path(db + ".fake-github.json")
        self.assertTrue(fake_file.exists())
        json.loads(fake_file.read_text())

    def test_fake_pr_numbers_never_collide(self):
        # REV-010: números sequenciais únicos entre branches.
        numbers = set()
        for i in range(50):
            pr = self.github.ensure_pr(REPO, f"mission/x{i}", "main",
                                       "t", "b")
            numbers.add(pr["number"])
        self.assertEqual(len(numbers), 50)

    def test_ci_red_clears_pending_author_and_reauthors(self):
        # REV-011: CI vermelho limpa pending_author; autor é
        # rechamado com head novo em vez de reaplicar o reprovado.
        self.runner.create("r11", REPO, 16)
        result = self.runner.run("r11", max_steps=4)
        self.assertEqual(result["state"], "CI_PENDING")
        # Interrupção entre a transição CI_PENDING e a limpeza do
        # checkpoint: pending_author sobrevive no store.
        mission = self.store.get_mission("r11")
        data = mission["data"]
        data["pending_author"] = {
            "round": 1, "head_sha": result["head_sha"],
            "summary": "x", "author_family": result["author_family"],
            "author_channel": result["author_channel"]}
        self.store.save_mission("r11", REPO, 16, data, now=1000.0)
        self.github.check_map[result["head_sha"]] = {"verify": "failure"}
        result = self.runner.resume("r11")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        self.assertIsNone(result["pending_author"])
        total_author = sum(a.author_calls for a in self.adapters.values())
        self.assertEqual(total_author, 2)

    def test_interruption_after_raw_review_checkpoint_no_recall(self):
        # REV-012: checkpoint bruto antes de record_outcome/CI.
        for step_name in ("review_raw_checkpoint",
                          "review_outcome_recorded"):
            with self.subTest(step=step_name):
                def boom(step, _name=step_name):
                    if step == _name:
                        raise RuntimeError("interrompido")
                self.runner.after_external = boom
                task = f"r12-{step_name}"
                self.runner.create(task, REPO, 16)
                with self.assertRaises(RuntimeError):
                    self.runner.run(task)
                self.runner.after_external = None
                result = self.runner.resume(task)
                self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
                self.assertIsNone(result["pending_review_raw"])
        total_review = sum(a.review_calls for a in self.adapters.values())
        self.assertEqual(total_review, 2)  # 1 por missão, sem rechamada

    def test_ci_turns_red_during_review_waits_without_burning_round(self):
        # REV-013: CI cai durante a chamada do revisor: aguarda com
        # checkpoint bruto, rodada não incrementa, sem rechamar.
        github = self.github

        class CiFlips(FakeAgentAdapter):
            def review(self, ctx):
                github.check_map[ctx["head_sha"]] = {"verify": "failure"}
                return super().review(ctx)

        for cid in self.adapters:
            self.adapters[cid] = CiFlips()
        self.runner.create("r13", REPO, 16)
        result = self.runner.run("r13")
        self.assertEqual(result["state"], "IN_REVIEW")
        self.assertEqual(result["round"], 1)
        self.assertIsNotNone(result["pending_review_raw"])
        self.assertIn("CI", result["blocked_reason"])
        self.github.check_map[result["head_sha"]] = {"verify": "success"}
        result = self.runner.resume("r13")
        self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
        self.assertEqual(result["round"], 1)
        self.assertEqual(result["cost"]["fake_rounds"], 1)
        total_review = sum(a.review_calls for a in self.adapters.values())
        self.assertEqual(total_review, 1)

    def test_waiting_reviewer_excludes_failed_channel(self):
        # REV-014: peek do WAITING_REVIEWER exclui canal falho da
        # rodada; não oscila para IN_REVIEW sem revisor utilizável.
        for adapter in self.adapters.values():
            adapter.review_script = [ReviewResult(
                review={}, outcome="error",
                actual_requests=1, actual_tokens=1000)]
        self.runner.create("r14", REPO, 16)
        result = self.runner.run("r14")
        self.assertEqual(result["state"], "WAITING_REVIEWER")
        steps = result["steps"]
        result = self.runner.resume("r14")
        self.assertEqual(result["state"], "WAITING_REVIEWER")
        total_review = sum(a.review_calls for a in self.adapters.values())
        self.assertEqual(total_review, 1)

    def test_expired_review_lease_resume_reconciles_without_recall(self):
        # REV-016: lease do revisor vence entre o checkpoint bruto
        # e a retomada — presente expirada ou já removida pelo
        # cleanup, o orçamento reconcilia ao efetivo (idempotente)
        # e o revisor não é rechamado.
        now = [1000.0]
        self.runner.clock = lambda: now[0]
        self.gateway._clock = lambda: now[0]
        for cleanup in (False, True):
            with self.subTest(cleanup=cleanup):
                # Fake padrão (casa autor/head reais) ajustando só
                # o efetivo reportado.
                for adapter in self.adapters.values():
                    original = adapter.review

                    def review(ctx, _orig=original):
                        result = _orig(ctx)
                        return ReviewResult(
                            review=result.review,
                            outcome=result.outcome,
                            actual_requests=1, actual_tokens=250)
                    adapter.review = review
                def boom(step):
                    if step == "review_raw_checkpoint":
                        raise RuntimeError("interrompido")
                self.runner.after_external = boom
                task = f"r16-{cleanup}"
                now[0] = 1000.0
                self.runner.create(task, REPO, 16)
                with self.assertRaises(RuntimeError):
                    self.runner.run(task)
                self.runner.after_external = None
                # Lease (TTL 3600) vence antes da retomada.
                now[0] = 1000.0 + 3601.0
                if cleanup:
                    # Cleanup de expiradas remove a lease: na
                    # retomada ela é "inexistente", não "expirada".
                    sel = self.gateway.acquire("code", now=now[0])
                    self.assertTrue(sel.available)
                    self.gateway.release(sel.lease_id)
                result = self.runner.resume(task)
                self.assertEqual(result["state"], "ESCALATED")  # #30 fake nunca READY
                # Efetivo: autor 1000 + revisor 250 (reserva era
                # 1000); rodada consumida uma vez.
                self.assertEqual(result["cost"]["fake_tokens"], 1250)
                self.assertEqual(result["cost"]["fake_requests"], 2)
                self.assertEqual(result["cost"]["fake_rounds"], 1)
                for adapter in self.adapters.values():
                    del adapter.review
        total_review = sum(a.review_calls for a in self.adapters.values())
        self.assertEqual(total_review, 2)  # 1 por missão, sem rechamada

    def test_same_family_reviewer_reconciles_zero(self):
        # REV-015: gateway devolvendo família do autor reconcilia a
        # reserva a zero antes de liberar (nada foi chamado).
        original = self.gateway.acquire

        def broken_acquire(capability, **kwargs):
            if kwargs.get("for_review"):
                kwargs.pop("author_family", None)
                kwargs["for_review"] = False
                # Força canal da família do autor.
                author = self.store.get_mission("r15")["data"]["author_family"]
                kwargs["exclude_family"] = (
                    "google" if author == "anthropic" else "anthropic")
            return original(capability, **kwargs)

        self.gateway.acquire = broken_acquire
        self.runner.create("r15", REPO, 16)
        with self.assertRaises(MissionError):
            self.runner.run("r15")
        self.gateway.acquire = original
        result = self.runner.inspect("r15")
        self.assertEqual(result["cost"]["rounds"], 0)
        self.assertEqual(result["cost"]["fake_requests"], 1)  # só o autor
        self.assertEqual(result["cost"]["fake_tokens"], 1000)


class _FakeDeclaringReal(FakeAgentAdapter):
    """REV-001 rodada 2: subclasse do fake autodeclarando "real"."""

    execution_identity = "real"


class _GeminiSubclass(GeminiAdapter):
    """Subclasse de adaptador real também não é o tipo concreto."""

    execution_identity = "real"


def _payload(text):
    return {"candidates": [{"content": {"parts": [{"text": text}]}}],
            "usageMetadata": {"totalTokenCount": 42}}


class PreMissionGateTest(unittest.TestCase):
    """#30/#31: fake nunca fecha, evidência no gate, CI allowlist."""

    setUp = MissionTest.setUp
    tearDown = MissionTest.tearDown

    def _repo(self):
        repo = Path(self.tmp.name) / "repo"
        if not repo.exists():
            (repo / "scripts").mkdir(parents=True)
            (repo / "hello.py").write_text("VALUE = 1\n")
            verify = repo / "scripts" / "verify.sh"
            verify.write_text("#!/usr/bin/env bash\necho ok\n")
            verify.chmod(0o755)
            env = {**os.environ, "GIT_AUTHOR_NAME": "t",
                   "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                   "GIT_COMMITTER_EMAIL": "t@t"}
            subprocess.run(["git", "-C", str(repo), "init", "-q"],
                           check=True)
            subprocess.run(["git", "-C", str(repo), "add", "-A"],
                           check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm",
                            "base"], check=True, env=env)
        return repo

    def _real_adapter(self, review_items=None):
        # Rodada 3: real só via factory de produção do núcleo.
        # Rede é stubada ABAIXO do transporte confiável
        # (_stub_gemini_network), nunca injetando transporte.
        self._review_items = review_items
        return GeminiAdapter.production(
            repo_path=self._repo(), profile=self.profile)

    @contextlib.contextmanager
    def _stub_gemini_network(self):
        items = getattr(self, "_review_items", None)

        class _Resp:
            status = 200
            headers = {}
            def __init__(self, payload): self._payload = payload
            def __enter__(self): return self
            def __exit__(self, *a): return False

        class _Opener:
            def open(self, request, timeout=None):
                prompt = json.loads(request.data)["contents"][0][
                    "parts"][0]["text"]
                if "revisor adversarial" in prompt:
                    text = json.dumps({
                        "verdict": "APPROVED", "docs_sync": "SYNCED",
                        "items": items or []})
                else:
                    text = json.dumps({
                        "summary": "real",
                        "files": {"hello.py": "VALUE = 2\n"},
                        "risks": []})
                return _Resp(_payload(text))

        fake_creds = types.SimpleNamespace(
            add_surrogate_to_request=lambda *a, **k: None,
            read_json_response=lambda r: r._payload)
        old_mod = sys.modules.get("dynamic_credentials")
        old_build = urllib.request.build_opener
        sys.modules["dynamic_credentials"] = fake_creds
        urllib.request.build_opener = lambda *a, **k: _Opener()
        try:
            yield
        finally:
            urllib.request.build_opener = old_build
            if old_mod is None:
                sys.modules.pop("dynamic_credentials", None)
            else:
                sys.modules["dynamic_credentials"] = old_mod

    def _real_runner(self, *, verifier=None, changed=None,
                     fake_under_real=False, review_items=None):
        self.gateway.register_channel(
            "gemini-api", provider="gemini", model="gemini-4-hydrogen",
            channel="api", family="google",
            capabilities=["code", "review"], now=1000.0)
        self.gateway.register_channel(
            "groq-gpt-oss", provider="groq",
            model="groq/openai/gpt-oss-120b", channel="api",
            family="openai", capabilities=["code", "review"],
            now=1000.0)
        self.gateway.set_disabled("fake-google", True, now=1000.0)
        self.gateway.set_disabled("fake-anthropic", True, now=1000.0)
        if fake_under_real:
            # REV-001: subclasse do fake autodeclarando "real" sob
            # canal gemini/groq — atributo não basta.
            self.adapters["gemini-api"] = _FakeDeclaringReal()
            self.adapters["groq-gpt-oss"] = _FakeDeclaringReal()
        else:
            self.adapters["gemini-api"] = self._real_adapter()
            self.adapters["groq-gpt-oss"] = self._real_adapter(
                review_items=review_items)
        self.github.changed = changed if changed is not None else []
        # #33: base remota fixada = HEAD do repo local do adaptador.
        self.github.branch_shas[(REPO, "main")] = subprocess.run(
            ["git", "-C", str(self._repo()), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True).stdout.strip()
        return MissionRunner(
            self.store, self.gateway, self.github, self.adapters,
            self.profile, clock=lambda: 1000.0,
            evidence_verifier=verifier)

    def test_real_adapter_registry_exact_type_only(self):
        channel = self.gateway.get_channel("fake-google", now=1000.0)
        real_channel = type("C", (), {
            "provider": "gemini", "model": "gemini-4-hydrogen",
            "channel_id": "gemini-api"})()
        self.assertFalse(_is_simulated_execution(
            real_channel, self._real_adapter()))
        # Subclasse do fake declarando "real": simulada.
        self.assertTrue(_is_simulated_execution(
            real_channel, _FakeDeclaringReal()))
        # Subclasse do adaptador real: sem factory do núcleo nem
        # constrói; e tipo não é o concreto do registro.
        with self.assertRaises(Exception):
            _GeminiSubclass(repo_path=self._repo(),
                            profile=self.profile)
        # Transporte injetado na classe real = simulado (rodada 3).
        injected = GeminiAdapter.simulated(
            repo_path=self._repo(), profile=self.profile,
            transport=lambda m, p, o: (200, _payload("{}"), {}))
        self.assertTrue(_is_simulated_execution(
            real_channel, injected))
        # Construção direta sem factory: recusada.
        with self.assertRaises(Exception):
            GeminiAdapter(repo_path=self._repo(),
                          profile=self.profile)
        # Troca de transporte pós-factory simula a execução e
        # trocar de volta não apaga a marca da chamada.
        swapped = self._real_adapter()
        trusted = swapped.transport
        swapped.transport = lambda m, p, o: (
            200, _payload(json.dumps({
                "verdict": "APPROVED", "docs_sync": "SYNCED",
                "items": []})), {})
        swapped.review({"author_family": "google",
                        "reviewer_family": "openai", "round": 1,
                        "head_sha": "a" * 40,
                        "authorize_call": lambda cost_tokens: None})
        swapped.transport = trusted
        self.assertTrue(_is_simulated_execution(
            real_channel, swapped))
        # Canal fake simula até adaptador real concreto.
        self.assertTrue(_is_simulated_execution(
            channel, self._real_adapter()))

    def test_real_channels_can_reach_ready_to_merge(self):
        runner = self._real_runner()
        runner.create("real1", REPO, 16)
        with self._stub_gemini_network():
            result = runner.run("real1")
        self.assertEqual(result["state"], "READY_TO_MERGE", result)
        self.assertFalse(result["cost"]["simulated"])
        self.assertEqual(result["cost"]["requests"], 2)
        self.assertEqual(result["cost"]["fake_requests"], 0)

    def test_ready_bound_to_base_move_after_recheck_no_merge(self):
        # Rodada 4 PR #35: janela residual — base move DEPOIS do
        # recheck pré-transição/READY. Estado segue READY, mas a
        # autorização é vinculada à base avaliada e o consumo
        # revalida: base nova não autoriza merge.
        runner = self._real_runner()
        created = runner.create("bound1", REPO, 16)
        with self._stub_gemini_network():
            result = runner.run("bound1")
        self.assertEqual(result["state"], "READY_TO_MERGE", result)
        self.assertEqual(result["gate_base_sha"], created["base_sha"])
        self.assertEqual(result["ready_base_sha"], created["base_sha"])
        self.assertEqual(result["ready_to_merge_base_sha"],
                         created["base_sha"])
        self.assertTrue(result["merge_requires_base_revalidation"])
        self.assertFalse(
            result["merge_authorization"]["authorized"])
        ok = runner.revalidate_ready_to_merge("bound1")
        self.assertTrue(ok["valid_for_merge"], ok)
        self.assertEqual(ok["current_base_sha"], created["base_sha"])
        # Base move após a transição (janela que nenhum recheck
        # pré-transição fecha): consumo não autoriza.
        self.github.branch_shas[(REPO, "main")] = "f" * 40
        stale = runner.revalidate_ready_to_merge("bound1")
        self.assertFalse(stale["valid_for_merge"], stale)
        self.assertEqual(stale["bound_base_sha"], created["base_sha"])
        self.assertEqual(stale["current_base_sha"], "f" * 40)
        self.assertIn("não vale", stale["reason"])
        # Inspect continua mostrando o vínculo, nunca autorização
        # em branco pelo estado.
        info = runner.inspect("bound1")
        self.assertEqual(info["state"], "READY_TO_MERGE")
        self.assertFalse(info["merge_authorization"]["authorized"])

    def test_checkpoint_without_base_sha_fail_closed(self):
        # REV-007 rodada 5: checkpoint legado sem base_sha
        # (None/ausente/inválida) não recebe a base da missão
        # retroativamente — bloqueia sem comentário/transição.
        for variant in ("none", "missing", "invalid"):
            with self.subTest(variant=variant):
                task = f"nobase-{variant}"
                self.runner.create(task, REPO, 16)
                result = self.runner.run(task, max_steps=5)
                self.assertEqual(result["state"], "IN_REVIEW")
                # CI pendente só na reconsulta do checkpoint
                # estaciona o pending p/ adulterar a base antes
                # da aplicação (checkpoint legado).
                original_checks = self.github.checks

                def queued_at_checkpoint(repo, head_sha):
                    data_now = self.store.get_mission(task)["data"]
                    if data_now.get("pending_review"):
                        return {"verify": "queued"}
                    return original_checks(repo, head_sha)

                self.github.checks = queued_at_checkpoint
                result = self.runner.resume(task)
                self.assertEqual(result["state"], "IN_REVIEW")
                self.github.checks = original_checks
                mission = self.store.get_mission(task)
                data = mission["data"]
                self.assertIsNotNone(data.get("pending_review"))
                if variant == "none":
                    data["pending_review"]["base_sha"] = None
                elif variant == "missing":
                    data["pending_review"].pop("base_sha", None)
                else:
                    data["pending_review"]["base_sha"] = "curto"
                self.store.save_mission(
                    task, mission["repo"], mission["issue_number"],
                    data)
                comments_before = len(self.github.comments)
                result = self.runner.resume(task)
                self.assertEqual(result["state"], "IN_REVIEW", result)
                self.assertIn("sem base_sha vinculada",
                              result["blocked_reason"])
                self.assertTrue(result["notify_human"])
                self.assertEqual(len(self.github.comments),
                                 comments_before)
                self.assertFalse(any(
                    f"mission:{task}:review:" in marker
                    for (_repo, _number, marker)
                    in self.github.comments))

    def test_fake_under_real_identity_never_ready(self):
        runner = self._real_runner(fake_under_real=True)
        runner.create("fake-real", REPO, 16)
        result = runner.run("fake-real")
        self.assertEqual(result["state"], "ESCALATED", result)
        self.assertTrue(result["cost"]["simulated"])
        self.assertEqual(result["cost"]["requests"], 0)
        self.assertEqual(result["cost"]["fake_requests"], 2)

    def test_ci_allowlist_only_success_is_green(self):
        for conclusion in ("neutral", "skipped", "action_required",
                           "stale", "startup_failure", "failure",
                           "cancelled", "timed_out", "desconhecido",
                           None):
            with self.subTest(conclusion=conclusion):
                self.github.check_map = {"a" * 40: {"verify": conclusion}}
                green, _ = self.runner._ci_status({"head_sha": "a" * 40})
                self.assertFalse(green)
        for conclusion in ("pending", "queued", "in_progress",
                           "waiting", "requested"):
            with self.subTest(conclusion=conclusion):
                self.github.check_map = {"a" * 40: {"verify": conclusion}}
                green, reason = self.runner._ci_status(
                    {"head_sha": "a" * 40})
                self.assertFalse(green)
                self.assertIn("pendente", reason)
        self.github.check_map = {"a" * 40: {"verify": "success"}}
        green, _ = self.runner._ci_status({"head_sha": "a" * 40})
        self.assertTrue(green)
        self.github.check_map = {"a" * 40: {}}
        green, _ = self.runner._ci_status({"head_sha": "a" * 40})
        self.assertFalse(green)

    def test_evidence_false_blocks_real_mission_gate(self):
        # Review APPROVED com FIXED_IN_PR inexistente + docs_sync
        # SYNCED sem docs no diff: evidência bloqueia igual ao CLI.
        runner = self._real_runner(
            changed=["orchestrator/mission.py"],
            review_items=[{
                "id": "REV-001", "severity": "BLOCKER",
                "category": "x", "location": "x",
                "description": "x", "suggested_fix": "x",
                "disposition": "FIXED_IN_PR",
                "commit_sha": "c" * 40,
            }])
        runner.create("ev1", REPO, 16)
        with self._stub_gemini_network():
            result = runner.run("ev1", max_steps=6)
        self.assertNotEqual(result["state"], "READY_TO_MERGE", result)
        reasons = " ".join(result["gate_reasons"])
        self.assertIn("commit inexistente", reasons)
        self.assertIn("docs_sync", reasons)

    def test_evidence_true_allows_real_mission_gate(self):
        runner = self._real_runner(
            changed=["orchestrator/mission.py", "README.md"])
        runner.create("ev2", REPO, 16)
        with self._stub_gemini_network():
            result = runner.run("ev2")
        self.assertEqual(result["state"], "READY_TO_MERGE", result)


if __name__ == "__main__":
    unittest.main()


class MissionIntegrityTest(unittest.TestCase):
    """#33: get_issue fail-closed, base_sha, lock/fencing."""

    setUp = MissionTest.setUp
    tearDown = MissionTest.tearDown

    def test_create_incomplete_issue_fails_no_task(self):
        self.github.issues[(REPO, 16)] = {"number": 16, "title": "x"}
        with self.assertRaises(MissionError):
            self.runner.create("bad1", REPO, 16)
        self.assertIsNone(self.store.get_task("bad1"))

    def test_get_issue_failure_author_never_called_no_budget(self):
        self.runner.create("g1", REPO, 16)
        original = self.github.get_issue
        self.github.get_issue = lambda repo, number: (_ for _ in ()).throw(
            RuntimeError("rede caiu"))
        try:
            result = self.runner.run("g1")
        finally:
            self.github.get_issue = original
        self.assertEqual(result["state"], "IN_PROGRESS")
        self.assertIn("get_issue", result["blocked_reason"])
        self.assertEqual(
            sum(a.author_calls for a in self.adapters.values()), 0)
        self.assertEqual(result["cost"]["requests"], 0)
        self.assertEqual(result["cost"]["fake_requests"], 0)

    def test_base_moved_before_author_blocks_no_pr(self):
        created = self.runner.create("b1", REPO, 16)
        self.assertEqual(len(created["base_sha"]), 40)
        self.github.branch_shas[(REPO, "main")] = "f" * 40
        result = self.runner.run("b1")
        self.assertIn("base main moveu", result["blocked_reason"])
        self.assertTrue(result["notify_human"])
        self.assertEqual(
            sum(a.author_calls for a in self.adapters.values()), 0)
        self.assertEqual(len(self.github.prs), 0)

    def test_base_moved_before_review_blocks_reviewer(self):
        self.runner.create("b2", REPO, 16)
        result = self.runner.run("b2", max_steps=5)
        self.assertEqual(result["state"], "IN_REVIEW")
        self.github.branch_shas[(REPO, "main")] = "e" * 40
        result = self.runner.resume("b2")
        self.assertEqual(result["state"], "IN_REVIEW")
        self.assertIn("base main moveu", result["blocked_reason"])
        self.assertEqual(
            sum(a.review_calls for a in self.adapters.values()), 0)

    def test_lock_other_executor_does_not_execute(self):
        self.runner.create("l1", REPO, 16)
        token = self.store.acquire_fenced_lock(
            "mission:l1", "outro-executor", ttl_seconds=60, now=1000.0)
        self.assertIsNotNone(token)
        result = self.runner.run("l1")
        self.assertTrue(result["lock_blocked"])
        self.assertEqual(result["state"], "PROPOSED")
        self.assertEqual(
            sum(a.author_calls for a in self.adapters.values()), 0)
        self.store.release_fenced_lock("mission:l1", "outro-executor",
                                       token)
        result = self.runner.resume("l1")
        self.assertEqual(result["state"], "ESCALATED")  # fake

    def test_stale_executor_write_refused_after_takeover(self):
        from orchestrator.store import FencingError
        self.runner.create("l2", REPO, 16)
        with self.runner._mission_lock("l2") as acquired:
            self.assertTrue(acquired)
            # Lock expira e outro executor assume com token maior.
            token = self.store.acquire_fenced_lock(
                "mission:l2", "novo-executor", ttl_seconds=60,
                now=1000.0 + self.runner.lock_ttl_seconds + 1)
            self.assertIsNotNone(token)
            data = self.runner.inspect("l2")
            with self.assertRaises(FencingError):
                self.runner._save("l2", dict(data))
            with self.assertRaises(FencingError):
                self.runner._transition(
                    "l2", __import__("orchestrator.states",
                                     fromlist=["TaskState"]).TaskState.CONSENSUS)


class MissionLeaseBaseRaceTest(unittest.TestCase):
    """Rodada 2 PR #35: heartbeat/takeover e TOCTOU da base."""

    setUp = MissionTest.setUp
    tearDown = MissionTest.tearDown

    def test_heartbeat_renews_lock_during_long_author(self):
        import time as _time
        self.runner.clock = _time.time
        self.runner.lock_ttl_seconds = 0.3
        seen = {}

        def make_slow(adapter):
            original = adapter.author

            def slow_author(ctx):
                _time.sleep(0.9)  # > TTL: sem heartbeat, takeover
                seen["takeover"] = self.store.acquire_fenced_lock(
                    "mission:hb1", "outro-executor", ttl_seconds=60)
                return original(ctx)
            return slow_author

        for adapter in self.adapters.values():
            adapter.author = make_slow(adapter)
        self.runner.create("hb1", REPO, 16)
        result = self.runner.run("hb1", max_steps=4)
        self.assertIsNone(seen["takeover"])
        self.assertEqual(result["state"], "CI_PENDING")

    def test_takeover_during_author_no_external_effects(self):
        from orchestrator.store import FencingError
        def make_hostile(adapter):
            original = adapter.author

            def hostile_author(ctx):
                # Lock expira e outro executor assume no meio da
                # chamada; ao voltar, fence recusa antes de PR.
                self.store.acquire_fenced_lock(
                    "mission:tk1", "novo-executor", ttl_seconds=60,
                    now=1000.0 + self.runner.lock_ttl_seconds + 1)
                return original(ctx)
            return hostile_author

        for adapter in self.adapters.values():
            adapter.author = make_hostile(adapter)
        self.runner.create("tk1", REPO, 16)
        with self.assertRaises(FencingError):
            self.runner.run("tk1", max_steps=4)
        self.assertEqual(len(self.github.prs), 0)
        self.assertEqual(len(self.github.comments), 0)

    def test_base_moves_during_pr_creation_blocks(self):
        original = self.github.ensure_pr

        def moving_pr(repo, branch, base, title, body):
            self.github.branch_shas[(repo, base)] = "f" * 40
            return original(repo, branch, base, title, body)

        self.github.ensure_pr = moving_pr
        self.runner.create("bc1", REPO, 16)
        result = self.runner.run("bc1", max_steps=4)
        self.assertNotEqual(result["state"], "CI_PENDING")
        self.assertIn("base main moveu", result["blocked_reason"])
        self.assertEqual(len(self.github.comments), 0)

    def test_base_moves_during_review_comment_no_transition(self):
        created = self.runner.create("bc2", REPO, 16)
        result = self.runner.run("bc2", max_steps=5)
        self.assertEqual(result["state"], "IN_REVIEW")
        original = self.github.comment_once
        bodies = []

        def moving_comment(repo, number, marker, body):
            out = original(repo, number, marker, body)
            if ":review:" in marker:
                bodies.append(body)
                self.github.branch_shas[(repo, "main")] = "e" * 40
            return out

        self.github.comment_once = moving_comment
        result = self.runner.resume("bc2")
        self.assertEqual(result["state"], "IN_REVIEW")
        self.assertIn("base main moveu", result["blocked_reason"])
        self.assertIn("apagado", result["blocked_reason"])
        self.assertTrue(result["notify_human"])
        # Comentário carregava base/head e foi apagado: nada
        # obsoleto fica no PR como se valesse p/ a base nova.
        self.assertIn(f"base_sha: {created['base_sha']}", bodies[0])
        self.assertIn(f"head_sha: {result['head_sha']}", bodies[0])
        self.assertFalse(any(
            ":review:" in marker
            for (_repo, _number, marker) in self.github.comments))

    def test_base_moves_after_review_comment_hook_deletes(self):
        self.runner.create("bc4", REPO, 16)
        result = self.runner.run("bc4", max_steps=5)
        self.assertEqual(result["state"], "IN_REVIEW")

        def move_after(step):
            if step == "review_comment":
                self.github.branch_shas[(REPO, "main")] = "e" * 40

        self.runner.after_external = move_after
        result = self.runner.resume("bc4")
        self.assertEqual(result["state"], "IN_REVIEW")
        self.assertIn("apagado", result["blocked_reason"])
        self.assertTrue(result["notify_human"])
        self.assertFalse(any(
            ":review:" in marker
            for (_repo, _number, marker) in self.github.comments))

    def test_base_moves_during_author_comment_deletes(self):
        self.runner.create("bc5", REPO, 16)
        original = self.github.comment_once

        def moving_comment(repo, number, marker, body):
            out = original(repo, number, marker, body)
            if ":author:" in marker:
                self.assertIn("base_sha: ", body)
                self.assertIn("head_sha: ", body)
                self.github.branch_shas[(repo, "main")] = "e" * 40
            return out

        self.github.comment_once = moving_comment
        result = self.runner.run("bc5", max_steps=4)
        self.assertNotEqual(result["state"], "CI_PENDING")
        self.assertIn("apagado", result["blocked_reason"])
        self.assertTrue(result["notify_human"])
        self.assertEqual(len(self.github.comments), 0)

    def test_stale_comment_delete_failure_blocks_notifies(self):
        self.runner.create("bc6", REPO, 16)
        result = self.runner.run("bc6", max_steps=5)
        self.assertEqual(result["state"], "IN_REVIEW")
        original = self.github.comment_once

        def moving_comment(repo, number, marker, body):
            out = original(repo, number, marker, body)
            if ":review:" in marker:
                self.github.branch_shas[(repo, "main")] = "e" * 40
            return out

        self.github.comment_once = moving_comment
        self.github.delete_comment = lambda *a: (_ for _ in ()).throw(
            RuntimeError("delete caiu"))
        result = self.runner.resume("bc6")
        self.assertEqual(result["state"], "IN_REVIEW")
        self.assertIn("não pôde ser apagado", result["blocked_reason"])
        self.assertIn("correção manual", result["blocked_reason"])
        self.assertTrue(result["notify_human"])
        self.assertTrue(any(
            ":review:" in marker
            for (_repo, _number, marker) in self.github.comments))

    def test_base_moves_during_ci_check_no_review_comment(self):
        # REV-004 rodada 3: base move DURANTE o _ci_status do
        # checkpoint (depois da conferência inicial, antes do
        # comment_once). Determinístico: só move quando já existe
        # pending_review gravado — ou seja, na reconsulta de CI
        # do _apply_review_checkpoint, a última antes do efeito.
        self.runner.create("bc3", REPO, 16)
        result = self.runner.run("bc3", max_steps=5)
        self.assertEqual(result["state"], "IN_REVIEW")
        original = self.github.checks
        moved = {"done": False}

        def moving_checks(repo, head_sha):
            out = original(repo, head_sha)
            data = self.store.get_mission("bc3")["data"]
            if data.get("pending_review") and not moved["done"]:
                moved["done"] = True
                self.github.branch_shas[(repo, "main")] = "d" * 40
            return out

        self.github.checks = moving_checks
        result = self.runner.resume("bc3")
        self.assertTrue(moved["done"])
        self.assertEqual(result["state"], "IN_REVIEW")
        self.assertIn("base main moveu", result["blocked_reason"])
        self.assertTrue(result["notify_human"])
        # Nenhum comentário de review sobre base movida.
        self.assertFalse(any(
            ":review:" in marker
            for (_repo, _number, marker) in self.github.comments))
