import copy
import unittest

from orchestrator.review import evaluate_gate, validate_review


def valid_review():
    return {
        "verdict": "APPROVED",
        "author_family": "anthropic",
        "reviewer_family": "google",
        "round": 1,
        "docs_sync": "SYNCED",
        "items": [
            {
                "id": "REV-001",
                "severity": "BLOCKER",
                "category": "correctness",
                "location": "orchestrator/states.py:1",
                "description": "transição indevida",
                "disposition": "FIXED_IN_PR",
                "commit_sha": "abc1234",
            }
        ],
    }


class ValidateReviewTest(unittest.TestCase):
    def test_valid_review_has_no_errors(self):
        self.assertEqual(validate_review(valid_review()), [])

    def test_empty_items_is_valid(self):
        review = valid_review()
        review["items"] = []
        self.assertEqual(validate_review(review), [])

    def test_non_object_review(self):
        self.assertTrue(validate_review("APPROVED"))
        self.assertTrue(validate_review(None))

    def test_bad_verdict_and_families(self):
        review = valid_review()
        review["verdict"] = "LGTM"
        review["author_family"] = "  "
        del review["reviewer_family"]
        errors = validate_review(review)
        self.assertEqual(len(errors), 3)

    def test_round_bounds(self):
        for bad in (0, 4, "1", True, None):
            review = valid_review()
            review["round"] = bad
            self.assertTrue(validate_review(review), bad)
        for good in (1, 3):
            review = valid_review()
            review["round"] = good
            self.assertEqual(validate_review(review), [])

    def test_item_id_pattern_and_duplicates(self):
        review = valid_review()
        review["items"][0]["id"] = "REV-1"
        self.assertTrue(any("REV-XXX" in e for e in validate_review(review)))
        review = valid_review()
        review["items"].append(copy.deepcopy(review["items"][0]))
        self.assertTrue(any("duplicado" in e for e in validate_review(review)))

    def test_fixed_requires_real_sha(self):
        for bad in (None, "", "xyz", "ABC1234", "a" * 41):
            review = valid_review()
            review["items"][0]["commit_sha"] = bad
            self.assertTrue(validate_review(review), bad)

    def test_deferred_requires_issue_and_rationale(self):
        review = valid_review()
        item = review["items"][0]
        item["disposition"] = "DEFERRED_TO_ISSUE"
        errors = validate_review(review)
        self.assertEqual(len(errors), 2)
        item["issue_number"] = 0
        item["rationale"] = "fora de escopo"
        self.assertEqual(len(validate_review(review)), 1)
        item["issue_number"] = True
        self.assertEqual(len(validate_review(review)), 1)
        item["issue_number"] = 42
        self.assertEqual(validate_review(review), [])

    def test_rejected_requires_rationale(self):
        review = valid_review()
        review["items"][0]["disposition"] = "REJECTED_WITH_RATIONALE"
        self.assertTrue(validate_review(review))
        review["items"][0]["rationale"] = "arbitragem: critério X atendido"
        self.assertEqual(validate_review(review), [])

    def test_unknown_disposition_and_severity(self):
        review = valid_review()
        review["items"][0]["disposition"] = "WONTFIX"
        review["items"][0]["severity"] = "MEH"
        self.assertEqual(len(validate_review(review)), 2)


class GateTest(unittest.TestCase):
    def test_complete_review_is_allowed(self):
        result = evaluate_gate(valid_review(), ci_green=True)
        self.assertTrue(result.allowed)
        self.assertEqual(result.reasons, [])

    def test_pending_item_blocks_and_is_named(self):
        review = valid_review()
        review["items"][0]["disposition"] = "PENDING"
        result = evaluate_gate(review, ci_green=True)
        self.assertFalse(result.allowed)
        self.assertTrue(any("REV-001" in r for r in result.reasons))

    def test_same_family_blocks_case_insensitively(self):
        review = valid_review()
        review["reviewer_family"] = " Anthropic "
        result = evaluate_gate(review, ci_green=True)
        self.assertFalse(result.allowed)
        self.assertTrue(any("mesma família" in r for r in result.reasons))

    def test_stale_docs_block(self):
        review = valid_review()
        review["docs_sync"] = "STALE"
        self.assertFalse(evaluate_gate(review, ci_green=True).allowed)

    def test_non_approved_verdict_blocks(self):
        for verdict in ("REJECTED", "CHANGES_REQUESTED"):
            review = valid_review()
            review["verdict"] = verdict
            self.assertFalse(evaluate_gate(review, ci_green=True).allowed)

    def test_red_ci_blocks_unknown_ci_does_not(self):
        self.assertFalse(evaluate_gate(valid_review(), ci_green=False).allowed)
        self.assertTrue(evaluate_gate(valid_review()).allowed)

    def test_invalid_review_blocks_with_schema_errors(self):
        result = evaluate_gate({"verdict": "APPROVED"}, ci_green=True)
        self.assertFalse(result.allowed)
        self.assertTrue(all(r.startswith("review inválido") for r in result.reasons))

    def test_multiple_reasons_accumulate(self):
        review = valid_review()
        review["verdict"] = "REJECTED"
        review["docs_sync"] = "STALE"
        review["items"][0]["disposition"] = "PENDING"
        result = evaluate_gate(review, ci_green=False)
        self.assertFalse(result.allowed)
        self.assertEqual(len(result.reasons), 4)


if __name__ == "__main__":
    unittest.main()
