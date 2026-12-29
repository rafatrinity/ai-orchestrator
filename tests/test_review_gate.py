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
        "head_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "items": [
            {
                "id": "REV-001",
                "severity": "BLOCKER",
                "category": "correctness",
                "location": "orchestrator/states.py:1",
                "description": "transição indevida",
                "suggested_fix": "remover a transição do mapa",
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
        for bad in (0, 6, "1", True, None):
            review = valid_review()
            review["round"] = bad
            self.assertTrue(validate_review(review), bad)
        for good in (1, 4, 5):
            review = valid_review()
            review["round"] = good
            self.assertEqual(validate_review(review), [])

    def test_round_cap_exception_one_extra_registered(self):
        # Teto 5; rodada 6 só com exceção humana registrada
        # completa (PR #35, decisão de Rafael em 2026-12-29).
        review = valid_review()
        review["round"] = 6
        self.assertTrue(validate_review(review))
        review["round_cap_exception"] = {
            "authorized_by": "Rafael",
            "date": "2026-12-29",
            "reason": "REV-007 corrigível; residual TOCTOU é do App",
            "ref": "PR #35",
            "max_round": 6,
            "evidence": {
                "type": "github_issue_comment",
                "pr_number": 35,
                "comment_id": 8203338496,
            },
        }
        self.assertEqual(validate_review(review), [])
        # REV-008: sem evidence verificável a exceção é
        # autodeclaração e não concede a rodada extra.
        for mutate in (
            lambda e: e.pop("evidence"),
            lambda e: e.update(evidence=None),
            lambda e: e.update(evidence={"type": "chat",
                                         "pr_number": 35,
                                         "comment_id": 1}),
            lambda e: e["evidence"].update(pr_number=True),
            lambda e: e["evidence"].update(comment_id=0),
            lambda e: e["evidence"].pop("comment_id"),
        ):
            broken = copy.deepcopy(review)
            mutate(broken["round_cap_exception"])
            self.assertTrue(validate_review(broken), mutate)
        # Exceção não vira teto novo nem aceita registro parcial.
        review["round"] = 7
        self.assertTrue(validate_review(review))
        review["round"] = 6
        review["round_cap_exception"]["max_round"] = 7
        self.assertTrue(validate_review(review))
        review["round_cap_exception"]["max_round"] = 6
        del review["round_cap_exception"]["ref"]
        self.assertTrue(validate_review(review))

    def test_item_id_pattern_and_duplicates(self):
        review = valid_review()
        review["items"][0]["id"] = "REV-1"
        self.assertTrue(any("REV-XXX" in e for e in validate_review(review)))
        review = valid_review()
        review["items"].append(copy.deepcopy(review["items"][0]))
        self.assertTrue(any("duplicado" in e for e in validate_review(review)))

    def test_item_id_rejects_unicode_digits(self):
        # \d casaria dígitos Unicode; o padrão exige [0-9] ASCII.
        for bad in ("REV-٠١٢", "REV-01٢", "REV-００１"):
            review = valid_review()
            review["items"][0]["id"] = bad
            errors = validate_review(review)
            self.assertTrue(any("REV-XXX" in e for e in errors), bad)

    def test_rejected_evidence_types_validated_even_when_other_satisfies(self):
        def rejected_item():
            review = valid_review()
            item = review["items"][0]
            item["disposition"] = "REJECTED_WITH_RATIONALE"
            item["rationale"] = "critério X já atendido"
            return review, item

        # arbitration_ref válida não esconde reviewer_agreed malformado.
        for bad in ("true", 1, []):
            review, item = rejected_item()
            item["arbitration_ref"] = "ADR 0001, arbitragem rodada 2"
            item["reviewer_agreed"] = bad
            errors = validate_review(review)
            self.assertTrue(
                any("reviewer_agreed: deve ser booleano" in e for e in errors),
                bad,
            )
        # reviewer_agreed=True não esconde arbitration_ref malformada.
        for bad in (123, "", "  ", []):
            review, item = rejected_item()
            item["reviewer_agreed"] = True
            item["arbitration_ref"] = bad
            errors = validate_review(review)
            self.assertTrue(
                any("arbitration_ref: deve ser" in e for e in errors), bad
            )
        # None explícito é ausência, não erro de tipo.
        review, item = rejected_item()
        item["reviewer_agreed"] = None
        item["arbitration_ref"] = "ADR 0001, arbitragem rodada 2"
        self.assertEqual(validate_review(review), [])
        review, item = rejected_item()
        item["reviewer_agreed"] = True
        item["arbitration_ref"] = None
        self.assertEqual(validate_review(review), [])
        # False é booleano válido; quem fecha é a arbitragem.
        review, item = rejected_item()
        item["reviewer_agreed"] = False
        item["arbitration_ref"] = "ADR 0001, arbitragem rodada 2"
        self.assertEqual(validate_review(review), [])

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

    def test_rejected_requires_rationale_and_agreement_or_arbitration(self):
        review = valid_review()
        item = review["items"][0]
        item["disposition"] = "REJECTED_WITH_RATIONALE"
        self.assertTrue(validate_review(review))
        # Justificativa sozinha não fecha: falta concordância/arbitragem.
        item["rationale"] = "critério X já atendido"
        errors = validate_review(review)
        self.assertTrue(any("reviewer_agreed" in e for e in errors))
        item["reviewer_agreed"] = False
        self.assertTrue(validate_review(review))
        item["reviewer_agreed"] = "true"  # string não é True
        self.assertTrue(validate_review(review))
        item["arbitration_ref"] = "  "
        self.assertTrue(validate_review(review))
        item["arbitration_ref"] = "ADR 0001, arbitragem rodada 2"
        # reviewer_agreed="true" (string) segue inválido mesmo com
        # arbitragem válida; só fecha com o campo bem-formado.
        self.assertTrue(validate_review(review))
        item["reviewer_agreed"] = False
        self.assertEqual(validate_review(review), [])
        del item["arbitration_ref"]
        item["reviewer_agreed"] = True
        self.assertEqual(validate_review(review), [])

    def test_trailing_newline_does_not_bypass_id_or_sha(self):
        review = valid_review()
        review["items"][0]["id"] = "REV-001\n"
        self.assertTrue(any("REV-XXX" in e for e in validate_review(review)))
        review = valid_review()
        review["items"][0]["commit_sha"] = "abc1234\n"
        self.assertTrue(any("commit_sha" in e for e in validate_review(review)))
        # Duplicidade disfarçada com whitespace não passa como id novo.
        review = valid_review()
        twin = copy.deepcopy(review["items"][0])
        twin["id"] = "REV-001\n"
        review["items"].append(twin)
        self.assertTrue(validate_review(review))
        twin["id"] = " REV-001"
        self.assertTrue(validate_review(review))

    def test_unhashable_values_are_schema_errors_not_type_errors(self):
        for field, bad in (
            ("verdict", []),
            ("docs_sync", {}),
        ):
            review = valid_review()
            review[field] = bad
            self.assertTrue(validate_review(review), field)
            self.assertFalse(evaluate_gate(review, ci_green=True).allowed)
        for field, bad in (
            ("severity", []),
            ("disposition", {}),
        ):
            review = valid_review()
            review["items"][0][field] = bad
            self.assertTrue(validate_review(review), field)
            self.assertFalse(evaluate_gate(review, ci_green=True).allowed)

    def test_suggested_fix_is_required(self):
        for bad in (None, "", "  ", []):
            review = valid_review()
            review["items"][0]["suggested_fix"] = bad
            errors = validate_review(review)
            self.assertTrue(any("suggested_fix" in e for e in errors), bad)
        review = valid_review()
        del review["items"][0]["suggested_fix"]
        self.assertTrue(validate_review(review))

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

    def test_ci_must_be_explicitly_true_fail_closed(self):
        self.assertTrue(evaluate_gate(valid_review(), ci_green=True).allowed)
        # Omitido/None/0/"true"/"false"/False: nenhum libera o gate.
        for bad in (None, 0, "true", "false", False):
            result = evaluate_gate(valid_review(), ci_green=bad)
            self.assertFalse(result.allowed, bad)
            self.assertTrue(any("CI" in r for r in result.reasons), bad)
        self.assertFalse(evaluate_gate(valid_review()).allowed)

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


class HeadShaBindingTest(unittest.TestCase):
    def test_head_sha_required_and_well_formed(self):
        for bad in (None, "", "  ", "xyz", "ABC1234", "abc1234\n", 123, [],
                    "a" * 7, "a" * 39, "a" * 41, "A" * 40):
            review = valid_review()
            if bad is None:
                del review["head_sha"]
            else:
                review["head_sha"] = bad
            self.assertTrue(
                any("head_sha" in e for e in validate_review(review)), bad
            )


if __name__ == "__main__":
    unittest.main()
