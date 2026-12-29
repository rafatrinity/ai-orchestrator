import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

VALID = {
    "verdict": "APPROVED",
    "author_family": "anthropic",
    "reviewer_family": "google",
    "round": 1,
    "docs_sync": "SYNCED",
    "head_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "items": [],
}


def run_cli(review_path, ci_green="true", head_sha="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", changed=""):
    return subprocess.run(
        [sys.executable, "-m", "orchestrator.review_gate",
         "--review", str(review_path), "--ci-green", ci_green,
         "--head-sha", head_sha, "--changed-since-review", changed],
        cwd=ROOT, capture_output=True, text=True,
    )


class ReviewGateCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "review.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, payload):
        self.path.write_text(
            payload if isinstance(payload, str) else json.dumps(payload),
            encoding="utf-8",
        )

    def test_valid_approved_ci_green_passes(self):
        self._write(VALID)
        result = run_cli(self.path)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_missing_file_fails_closed(self):
        result = run_cli(Path(self.tmp.name) / "nope.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("ausente", result.stderr)

    def test_invalid_json_fails_closed(self):
        self._write("{not json")
        result = run_cli(self.path)
        self.assertEqual(result.returncode, 1)
        self.assertIn("ilegível", result.stderr)

    def test_pending_item_blocks(self):
        review = dict(VALID, items=[{
            "id": "REV-001", "severity": "BLOCKER", "category": "gate",
            "location": "orchestrator/review.py", "description": "furo",
            "suggested_fix": "fechar", "disposition": "PENDING",
        }])
        self._write(review)
        result = run_cli(self.path)
        self.assertEqual(result.returncode, 1)
        self.assertIn("REV-001", result.stderr)

    def test_unapproved_verdict_blocks(self):
        self.path.write_text(json.dumps(dict(VALID, verdict="CHANGES_REQUESTED")), encoding="utf-8")
        result = run_cli(self.path)
        self.assertEqual(result.returncode, 1)

    def test_stale_approval_on_new_head_blocks(self):
        self._write(VALID)
        # Head novo com código: aprovação antiga não passa.
        result = run_cli(self.path, head_sha="def5678",
                         changed="orchestrator/store.py")
        self.assertEqual(result.returncode, 1)
        self.assertIn("aprovação antiga não vale", result.stderr)
        # Sem diff informado também bloqueia (fail-closed).
        result = run_cli(self.path, head_sha="def5678")
        self.assertEqual(result.returncode, 1)
        # Sucessor que só atualiza o review.json: vínculo ok
        # (caminho relativo, como no workflow).
        rel_dir = Path(self.tmp.name) / ".orchestrator"
        rel_dir.mkdir()
        (rel_dir / "review.json").write_text(
            json.dumps(VALID), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "orchestrator.review_gate",
             "--review", ".orchestrator/review.json",
             "--ci-green", "true", "--head-sha", "b" * 40,
             "--changed-since-review", ".orchestrator/review.json"],
            cwd=self.tmp.name, capture_output=True, text=True,
            env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_custom_review_path_successor(self):
        # --review customizado: sucessor só pode tocar esse caminho,
        # não o default .orchestrator/review.json.
        custom = Path(self.tmp.name) / "custom" / "meu-review.json"
        custom.parent.mkdir()
        custom.write_text(json.dumps(VALID), encoding="utf-8")
        rel = "custom/meu-review.json"
        result = subprocess.run(
            [sys.executable, "-m", "orchestrator.review_gate",
             "--review", rel, "--ci-green", "true",
             "--head-sha", "b" * 40, "--changed-since-review", rel],
            cwd=self.tmp.name, capture_output=True, text=True,
            env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # diff só no default, com --review customizado: bloqueia
        result = subprocess.run(
            [sys.executable, "-m", "orchestrator.review_gate",
             "--review", rel, "--ci-green", "true",
             "--head-sha", "b" * 40,
             "--changed-since-review", ".orchestrator/review.json"],
            cwd=self.tmp.name, capture_output=True, text=True,
            env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)},
        )
        self.assertEqual(result.returncode, 1)

    def test_missing_head_sha_blocks(self):
        self._write(VALID)
        result = run_cli(self.path, head_sha="")
        self.assertEqual(result.returncode, 1)
        self.assertIn("head real", result.stderr)

    def test_ci_not_confirmed_blocks_even_if_approved(self):
        self._write(VALID)
        for value in ("unknown", "false", "yes", "True", ""):
            result = run_cli(self.path, ci_green=value)
            self.assertEqual(result.returncode, 1, value)


class ReviewGateEvidenceCliTest(unittest.TestCase):
    """Fatia 1 da #15 no CLI: fail-closed sem verificador/diff."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "review.json"
        self.path.write_text(json.dumps(VALID), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *extra, env_extra=None):
        import os
        env = dict(os.environ)
        env.pop("GITHUB_TOKEN", None); env.pop("GH_TOKEN", None)
        env.pop("GITHUB_REPOSITORY", None)
        env.update(env_extra or {})
        return subprocess.run(
            [sys.executable, "-m", "orchestrator.review_gate",
             "--review", str(self.path),
             "--head-sha", VALID["head_sha"], *extra],
            cwd=ROOT, capture_output=True, text=True, env=env)

    def test_verify_evidence_without_token_blocks(self):
        result = self._run("--ci-green", "true", "--verify-evidence")
        self.assertEqual(result.returncode, 1)
        self.assertIn("fail-closed", result.stderr)

    def test_required_checks_without_token_blocks_not_declared(self):
        # --ci-green true declarado não substitui check consultado.
        result = self._run("--ci-green", "true",
                           "--required-checks", "verify,lint")
        self.assertEqual(result.returncode, 1)

    def test_docs_sync_against_nul_diff(self):
        diff = Path(self.tmp.name) / "changed.nul"
        diff.write_bytes(b"orchestrator/review.py\x00tests/t.py\x00")
        result = self._run("--ci-green", "true",
                           "--changed-paths-file", str(diff))
        self.assertEqual(result.returncode, 1)
        self.assertIn("docs_sync", result.stderr)
        diff.write_bytes(b"orchestrator/review.py\x00README.md\x00")
        result = self._run("--ci-green", "true",
                           "--changed-paths-file", str(diff))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_successor_nul_path_with_comma_and_dotdot(self):
        # Sucessor só-review com .. normalizado casa; com código de
        # nome com vírgula (NUL) não é fatiado em dois paths falsos.
        rel_dir = Path(self.tmp.name) / ".orchestrator"
        rel_dir.mkdir()
        (rel_dir / "review.json").write_text(json.dumps(VALID),
                                             encoding="utf-8")
        diff = Path(self.tmp.name) / "since.nul"
        diff.write_bytes(b"x/../.orchestrator/review.json\x00")
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)}
        result = subprocess.run(
            [sys.executable, "-m", "orchestrator.review_gate",
             "--review", ".orchestrator/review.json", "--ci-green", "true",
             "--head-sha", "b" * 40,
             "--changed-since-review-file", str(diff)],
            cwd=self.tmp.name, capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        diff.write_bytes(
            b".orchestrator/review.json\x00dir/a,b.py\x00")
        result = subprocess.run(
            [sys.executable, "-m", "orchestrator.review_gate",
             "--review", ".orchestrator/review.json", "--ci-green", "true",
             "--head-sha", "b" * 40,
             "--changed-since-review-file", str(diff)],
            cwd=self.tmp.name, capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 1)

    def test_failed_gate_does_not_consume_round(self):
        # REV-001 (PR #22): execução reprovada não grava rodada
        # append-only; a correção no mesmo round/outro SHA passa.
        db = str(Path(self.tmp.name) / "state.sqlite3")
        args = ("--ci-green", "true", "--state-db", db,
                "--github-repo", "o/r", "--pr-number", "13")
        self.path.write_text(json.dumps(dict(VALID, verdict="CHANGES_REQUESTED")), encoding="utf-8")
        self.assertEqual(self._run(*args).returncode, 1)
        self.path.write_text(json.dumps(dict(VALID, head_sha="b" * 40)), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "orchestrator.review_gate",
             "--review", str(self.path), "--head-sha", "b" * 40,
             *args],
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_state_db_round_reset_blocks(self):
        db = str(Path(self.tmp.name) / "state.sqlite3")
        args = ("--ci-green", "true", "--state-db", db,
                "--github-repo", "o/r", "--pr-number", "13")
        self.assertEqual(self._run(*args).returncode, 0)
        # Mesmo round+SHA: idempotente. Round menor depois de maior: não.
        self.path.write_text(json.dumps(dict(VALID, round=2)),
                             encoding="utf-8")
        self.assertEqual(self._run(*args).returncode, 0)
        self.path.write_text(json.dumps(VALID), encoding="utf-8")
        result = self._run(*args)
        self.assertEqual(result.returncode, 1)
        self.assertIn("round", result.stderr)


if __name__ == "__main__":
    unittest.main()
