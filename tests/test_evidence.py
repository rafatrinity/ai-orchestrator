import tempfile
import unittest
from pathlib import Path

from orchestrator.evidence import (
    EvidenceError,
    GitHubEvidenceVerifier,
    docs_sync_reasons,
    evidence_reasons,
    normalize_issue_comment,
    normalize_repo_path,
    parse_nul_paths,
    round_cap_exception_reasons,
)
from orchestrator.store import Store, StoreError

HEAD = "b" * 40
FIXED = "a" * 40


def review(items, docs_sync="SYNCED"):
    return {
        "verdict": "APPROVED", "author_family": "anthropic",
        "reviewer_family": "google", "round": 1,
        "docs_sync": docs_sync, "head_sha": HEAD, "items": items,
    }


def item(disposition, **extra):
    base = {
        "id": "REV-001", "severity": "BLOCKER", "category": "gate",
        "location": "x", "description": "d", "suggested_fix": "f",
        "disposition": disposition,
    }
    base.update(extra)
    return base


class FakeVerifier:
    def __init__(self, commits=None, ancestors=None, issues=None, checks=None,
                 comments=None):
        self.commits = commits or {}
        self.ancestors = ancestors or set()
        self.issues = issues or set()
        self.checks = checks or {}
        self.comments = comments or {}

    def round_cap_exception_comment(self, comment_id):
        return self.comments.get(comment_id)

    def resolve_commit(self, sha):
        return self.commits.get(sha)

    def is_ancestor(self, ancestor, descendant):
        return (ancestor, descendant) in self.ancestors

    def issue_exists(self, number):
        return number in self.issues

    def check_conclusions(self, sha):
        return self.checks.get(sha, {})


class EvidenceTest(unittest.TestCase):
    def test_fixed_existing_ancestor_green_passes(self):
        v = FakeVerifier(
            commits={FIXED[:7]: FIXED}, ancestors={(FIXED, HEAD)},
            checks={FIXED: {"verify": "success"}})
        r = review([item("FIXED_IN_PR", commit_sha=FIXED[:7])])
        self.assertEqual(
            evidence_reasons(r, v, head_sha=HEAD, required_checks=["verify"]),
            [])

    def test_fixed_nonexistent_commit_blocks(self):
        r = review([item("FIXED_IN_PR", commit_sha="deadbee")])
        reasons = evidence_reasons(
            r, FakeVerifier(), head_sha=HEAD, required_checks=["verify"])
        self.assertTrue(any("inexistente" in x for x in reasons), reasons)

    def test_fixed_not_ancestor_blocks(self):
        v = FakeVerifier(commits={FIXED: FIXED},
                         checks={FIXED: {"verify": "success"}})
        r = review([item("FIXED_IN_PR", commit_sha=FIXED)])
        reasons = evidence_reasons(r, v, head_sha=HEAD,
                                   required_checks=["verify"])
        self.assertTrue(any("ancestral" in x for x in reasons), reasons)

    def test_fixed_without_green_checks_blocks(self):
        for checks in ({}, {FIXED: {"verify": "failure"}},
                       {FIXED: {"verify": None}},
                       {FIXED: {"outro": "success"}}):
            v = FakeVerifier(commits={FIXED: FIXED},
                             ancestors={(FIXED, HEAD)}, checks=checks)
            r = review([item("FIXED_IN_PR", commit_sha=FIXED)])
            reasons = evidence_reasons(r, v, head_sha=HEAD,
                                       required_checks=["verify"])
            self.assertTrue(reasons, checks)

    def test_deferred_nonexistent_issue_blocks_existing_passes(self):
        r = review([item("DEFERRED_TO_ISSUE", issue_number=999,
                         rationale="fora")])
        reasons = evidence_reasons(
            r, FakeVerifier(issues={15}), head_sha=HEAD,
            required_checks=["verify"])
        self.assertTrue(any("inexistente" in x for x in reasons), reasons)
        r2 = review([item("DEFERRED_TO_ISSUE", issue_number=15,
                          rationale="fora")])
        self.assertEqual(evidence_reasons(
            r2, FakeVerifier(issues={15}), head_sha=HEAD,
            required_checks=["verify"]), [])

    def test_verifier_error_fails_closed(self):
        class Boom(FakeVerifier):
            def resolve_commit(self, sha):
                raise EvidenceError("api fora")
        r = review([item("FIXED_IN_PR", commit_sha=FIXED)])
        reasons = evidence_reasons(r, Boom(), head_sha=HEAD,
                                   required_checks=["verify"])
        self.assertTrue(any("fail-closed" in x for x in reasons), reasons)


def cap_review():
    r = review([])
    r["round"] = 6
    r["round_cap_exception"] = {
        "authorized_by": "Rafael", "date": "2026-12-29",
        "reason": "rodada extra", "ref": "PR #35", "max_round": 6,
        "evidence": {"type": "github_issue_comment",
                     "pr_number": 35, "comment_id": 8203338496},
    }
    return r


def owner_comment(**over):
    comment = {
        "login": "rafatrinity", "author_association": "OWNER",
        "issue_number": 35, "repo_owner": "rafatrinity",
        "body": "autorizo <!-- round-cap-exception: max_round=6 -->",
    }
    comment.update(over)
    return comment


class RoundCapExceptionEvidenceTest(unittest.TestCase):
    """REV-008: exceção autodeclarada não concede rodada extra."""

    def test_owner_comment_in_pr_with_marker_passes(self):
        v = FakeVerifier(comments={8203338496: owner_comment()})
        self.assertEqual(round_cap_exception_reasons(
            cap_review(), v, pr_number=35), [])
        self.assertEqual(evidence_reasons(
            cap_review(), v, head_sha=HEAD,
            required_checks=["verify"], pr_number=35), [])

    def test_no_exception_nothing_to_verify(self):
        self.assertEqual(round_cap_exception_reasons(
            review([]), FakeVerifier(), pr_number=None), [])

    def test_missing_or_unverifiable_evidence_blocks(self):
        # Comentário inexistente.
        self.assertTrue(round_cap_exception_reasons(
            cap_review(), FakeVerifier(), pr_number=35))
        # Sem PR informado / evidência de outro PR.
        v = FakeVerifier(comments={8203338496: owner_comment()})
        self.assertTrue(round_cap_exception_reasons(
            cap_review(), v, pr_number=None))
        self.assertTrue(round_cap_exception_reasons(
            cap_review(), v, pr_number=36))
        # Evidence ausente/malformada no review.
        r = cap_review()
        del r["round_cap_exception"]["evidence"]
        self.assertTrue(round_cap_exception_reasons(
            r, v, pr_number=35))
        # Verificador sem o método / erro de consulta: fail-closed.
        class NoMethod:
            pass
        self.assertTrue(round_cap_exception_reasons(
            cap_review(), NoMethod(), pr_number=35))

        class Boom(FakeVerifier):
            def round_cap_exception_comment(self, comment_id):
                raise EvidenceError("api fora")
        reasons = round_cap_exception_reasons(
            cap_review(), Boom(), pr_number=35)
        self.assertTrue(any("fail-closed" in x for x in reasons), reasons)

    def test_wrong_author_association_pr_or_marker_blocks(self):
        for over in (
            {"login": "outra-pessoa"},
            {"author_association": "MEMBER"},
            {"author_association": "COLLABORATOR"},
            {"issue_number": 34},
            {"issue_number": None},
            {"body": "comentário qualquer do owner"},
            {"body": "round-cap-exception: max_round=7"},
        ):
            v = FakeVerifier(
                comments={8203338496: owner_comment(**over)})
            self.assertTrue(round_cap_exception_reasons(
                cap_review(), v, pr_number=35), over)


class DocsSyncTest(unittest.TestCase):
    def test_code_without_docs_blocks(self):
        reasons = docs_sync_reasons(
            review([]), ["orchestrator/review.py", "tests/test_x.py"])
        self.assertTrue(any("SYNCED" in x for x in reasons), reasons)

    def test_code_with_docs_passes(self):
        self.assertEqual(docs_sync_reasons(
            review([]), ["orchestrator/review.py", "README.md"]), [])
        self.assertEqual(docs_sync_reasons(
            review([]), [".github/workflows/ci.yml", "docs/adr/x.md"]), [])

    def test_tests_only_and_no_diff(self):
        self.assertEqual(
            docs_sync_reasons(review([]), ["tests/test_x.py"]), [])
        # SYNCED sem diff para conferir: autodeclaração não basta.
        self.assertTrue(docs_sync_reasons(review([]), None))
        # STALE já bloqueia no gate de forma; aqui não duplica.
        self.assertEqual(
            docs_sync_reasons(review([], docs_sync="STALE"), None), [])


class PathParsingTest(unittest.TestCase):
    def test_nul_paths_with_comma_and_space(self):
        data = b"dir/a,b c.py\x00.orchestrator/review.json\x00"
        self.assertEqual(parse_nul_paths(data),
                         ["dir/a,b c.py", ".orchestrator/review.json"])

    def test_dotdot_normalized_and_escape_rejected(self):
        self.assertEqual(
            normalize_repo_path("custom/../custom/r.json"), "custom/r.json")
        self.assertEqual(
            normalize_repo_path("./.orchestrator/review.json"),
            ".orchestrator/review.json")
        for bad in ("../fora", "/abs", "", "a/../../fora", ".."):
            self.assertIsNone(normalize_repo_path(bad), bad)
        self.assertEqual(parse_nul_paths(b"../fora\x00"),
                         ["__path_invalido__"])

    def test_literal_edge_spaces_are_part_of_filename(self):
        # REV-006: strip faria " .orchestrator/review.json" passar
        # pelo arquivo de review; espaço literal não casa.
        self.assertEqual(
            normalize_repo_path(" .orchestrator/review.json"),
            " .orchestrator/review.json")
        self.assertEqual(
            parse_nul_paths(b" .orchestrator/review.json\x00"),
            [" .orchestrator/review.json"])


class GitHubVerifierTest(unittest.TestCase):
    def _verifier(self, responses):
        def opener(url, headers):
            self.assertIn("Authorization", headers)
            for suffix, response in responses.items():
                if url.endswith(suffix) or suffix in url:
                    return response
            return 404, None
        return GitHubEvidenceVerifier("o/r", "tok", opener=opener)

    def test_issue_pr_is_not_issue(self):
        v = self._verifier({"/issues/5": (200, {"number": 5,
                                                "pull_request": {}})})
        self.assertFalse(v.issue_exists(5))
        v2 = self._verifier({"/issues/5": (200, {"number": 5})})
        self.assertTrue(v2.issue_exists(5))
        self.assertFalse(self._verifier({}).issue_exists(5))

    def test_ancestor_statuses(self):
        for status, expected in (("ahead", True), ("identical", True),
                                 ("behind", False), ("diverged", False)):
            v = self._verifier({"/compare/": (200, {"status": status})})
            self.assertEqual(v.is_ancestor(FIXED, HEAD), expected, status)

    def test_check_conclusions_latest_wins(self):
        body = {"check_runs": [
            {"id": 1, "name": "verify", "conclusion": "failure"},
            {"id": 2, "name": "verify", "conclusion": "success"},
            {"id": 3, "name": "lint", "conclusion": None},
        ]}
        v = self._verifier({"/check-runs": (200, body)})
        self.assertEqual(v.check_conclusions(HEAD),
                         {"verify": "success", "lint": None})

    def test_check_conclusions_paginates_and_uses_timestamp(self):
        # REV-002: rerun na página 2 e timestamp manda sobre id.
        page1 = {"total_count": 102, "check_runs": [
            {"id": 999, "name": "verify", "conclusion": "failure",
             "completed_at": "2026-12-29T01:00:00Z"},
        ] + [{"id": i, "name": f"c{i}", "conclusion": "success"}
             for i in range(99)]}
        page2 = {"total_count": 102, "check_runs": [
            {"id": 5, "name": "verify", "conclusion": "success",
             "completed_at": "2026-12-29T02:00:00Z"},
            {"id": 6, "name": "lint", "conclusion": "success"},
        ]}

        def opener(url, headers):
            return 200, page2 if "page=2" in url else page1

        v = GitHubEvidenceVerifier("o/r", "tok", opener=opener)
        conclusions = v.check_conclusions(HEAD)
        self.assertEqual(conclusions["verify"], "success")
        self.assertEqual(conclusions["lint"], "success")

    def test_queued_rerun_hides_old_success(self):
        # REV-003 idem no verificador de evidência.
        success = {"id": 1, "name": "verify",
                   "conclusion": "success",
                   "completed_at": "2026-12-29T10:00:00Z"}
        queued = {"id": 2, "name": "verify", "conclusion": None,
                  "status": "queued", "started_at": None,
                  "completed_at": None}
        for runs in ([success, queued], [queued, success]):
            v = self._verifier(
                {"/check-runs": (200, {"check_runs": runs})})
            self.assertEqual(v.check_conclusions(HEAD),
                             {"verify": None})

    def test_resolve_commit_rejects_non_hex_without_calling_api(self):
        calls = []

        def opener(url, headers):
            calls.append(url)
            return 200, {"sha": HEAD}

        v = GitHubEvidenceVerifier("o/r", "tok", opener=opener)
        for bad in ("../issues/1", "zzzzzzz", "abc", "", HEAD + "a"):
            self.assertIsNone(v.resolve_commit(bad), bad)
        self.assertEqual(calls, [])
        self.assertEqual(v.resolve_commit(FIXED[:7]), HEAD)

    def test_round_cap_exception_comment_parsing(self):
        payload = {
            "user": {"login": "rafatrinity"},
            "author_association": "OWNER",
            "body": "round-cap-exception: max_round=6",
            "issue_url": "https://api.github.com/repos/"
                         "rafatrinity/ai-orchestrator/issues/35",
        }
        v = GitHubEvidenceVerifier(
            "rafatrinity/ai-orchestrator", "tok",
            opener=lambda url, headers: (200, payload))
        comment = v.round_cap_exception_comment(8203338496)
        self.assertEqual(comment["login"], "rafatrinity")
        self.assertEqual(comment["author_association"], "OWNER")
        self.assertEqual(comment["issue_number"], 35)
        self.assertEqual(comment["repo_owner"], "rafatrinity")
        # 404 = inexistente; id inválido nem consulta.
        v404 = GitHubEvidenceVerifier(
            "rafatrinity/ai-orchestrator", "tok",
            opener=lambda url, headers: (404, None))
        self.assertIsNone(v404.round_cap_exception_comment(1))
        self.assertIsNone(v404.round_cap_exception_comment(True))
        # issue_url de outro repo não vira número deste PR.
        foreign = dict(payload, issue_url=(
            "https://api.github.com/repos/outro/repo/issues/35"))
        self.assertIsNone(normalize_issue_comment(
            foreign, "rafatrinity/ai-orchestrator")["issue_number"])
        # Payload sem autor/associação: fail-closed.
        with self.assertRaises(EvidenceError):
            normalize_issue_comment(
                {"body": "x"}, "rafatrinity/ai-orchestrator")

    def test_no_token_or_repo_rejected(self):
        with self.assertRaises(EvidenceError):
            GitHubEvidenceVerifier("o/r", "")
        with self.assertRaises(EvidenceError):
            GitHubEvidenceVerifier("sem-barra", "tok")


class ReviewRoundStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "state.sqlite3")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_monotonic_round_and_idempotent_rerecord(self):
        self.store.record_review_round("o/r", 13, 1, FIXED)
        again = self.store.record_review_round("o/r", 13, 1, FIXED)
        self.assertFalse(again["recorded"])
        self.store.record_review_round("o/r", 13, 2, HEAD)
        # Reset declarado: rodada menor que a registrada bloqueia.
        with self.assertRaises(StoreError):
            self.store.record_review_round("o/r", 13, 1, HEAD)
        # Mesma rodada, outro SHA: conflito.
        with self.assertRaises(StoreError):
            self.store.record_review_round("o/r", 13, 2, FIXED)

    def test_round_cap_and_validation(self):
        for bad in (0, 6, True, "1"):
            with self.assertRaises(StoreError, msg=repr(bad)):
                self.store.record_review_round("o/r", 13, bad, FIXED)
        with self.assertRaises(StoreError):
            self.store.record_review_round("o/r", 13, 1, "curto")
        with self.assertRaises(StoreError):
            self.store.record_review_round("", 13, 1, FIXED)
        with self.assertRaises(StoreError):
            self.store.record_review_round("o/r", 0, 1, FIXED)

    def test_rounds_4_and_5_within_cap(self):
        # Teto 3 -> 5 (decisão 2026-12-29): 4 e 5 registram, 6 não.
        self.store.record_review_round("o/r", 13, 4, FIXED)
        self.store.record_review_round("o/r", 13, 5, HEAD)
        with self.assertRaises(StoreError):
            self.store.record_review_round("o/r", 13, 6, HEAD)

    def test_rounds_append_only_and_persist(self):
        self.store.record_review_round("o/r", 13, 1, FIXED)
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            with self.store._conn:
                self.store._conn.execute(
                    "DELETE FROM review_rounds WHERE pr_number = 13")
        self.store.close()
        self.store = Store(Path(self.tmp.name) / "state.sqlite3")
        rounds = self.store.review_rounds("o/r", 13)
        self.assertEqual([(r["round"], r["head_sha"]) for r in rounds],
                         [(1, FIXED)])
        self.assertEqual(self.store.schema_version, 8)


if __name__ == "__main__":
    unittest.main()
