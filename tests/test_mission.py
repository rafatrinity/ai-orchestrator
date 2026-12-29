"""Walking skeleton fake ponta a ponta (issue #16)."""

import tempfile
import unittest
from pathlib import Path

from orchestrator.mission import (
    AuthorResult, FakeAgentAdapter, FakeGitHubClient, MissionError,
    MissionRunner, ReviewResult, main,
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
            {(REPO, 16): {"number": 16, "state": "open", "title": "x"}})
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

    def test_fake_mission_completes_to_ready_to_merge_without_merge(self):
        self.runner.create("m1", REPO, 16)
        result = self.runner.run("m1")
        self.assertEqual(result["state"], "READY_TO_MERGE")
        self.assertNotEqual(result["author_family"], result["reviewer_family"])
        self.assertEqual(result["cost"]["requests"], 2)
        self.assertEqual(result["cost"]["rounds"], 1)
        self.assertEqual(len(self.github.prs), 1)
        self.assertIn("autorização humana", result["blocked_reason"])
        # Retomar não duplica PR/comentário nem mergeia.
        again = self.runner.resume("m1")
        self.assertEqual(again["state"], "READY_TO_MERGE")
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
        self.assertEqual(result["state"], "READY_TO_MERGE")
        channel = self.gateway.get_channel("fake-anthropic", now=1000.0)
        self.assertEqual(channel.status.value, "COOLDOWN_QUOTA")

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
        self.assertEqual(result["state"], "READY_TO_MERGE")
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
        self.assertEqual(result["state"], "READY_TO_MERGE")
        self.assertEqual(len(self.github.prs), 1)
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


if __name__ == "__main__":
    unittest.main()
