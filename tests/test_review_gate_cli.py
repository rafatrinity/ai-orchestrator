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
        self._write(dict(VALID, verdict="CHANGES_REQUESTED"))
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


if __name__ == "__main__":
    unittest.main()
