import unittest

from orchestrator.states import (
    InvalidTransition,
    TaskState,
    can_transition,
    is_terminal,
    transition,
)


class HappyPathTest(unittest.TestCase):
    def test_full_lifecycle(self):
        path = [
            "PROPOSED", "CONSENSUS", "READY", "IN_PROGRESS", "CI_PENDING",
            "IN_REVIEW", "READY_TO_MERGE", "MERGED", "POST_MERGE_CHECK",
        ]
        state = path[0]
        for target in path[1:]:
            state = transition(state, target)
        self.assertEqual(state, TaskState.POST_MERGE_CHECK)
        self.assertTrue(is_terminal(state))

    def test_correction_loop(self):
        state = transition("IN_REVIEW", "ACTION_REQUIRED")
        state = transition(state, "RETEST")
        state = transition(state, "CI_PENDING")
        state = transition(state, "IN_REVIEW")
        self.assertEqual(state, TaskState.IN_REVIEW)

    def test_ci_failure_returns_to_implementation(self):
        self.assertTrue(can_transition("CI_PENDING", "IN_PROGRESS"))

    def test_waiting_reviewer_round_trip(self):
        state = transition("IN_REVIEW", "WAITING_REVIEWER")
        self.assertFalse(is_terminal(state))
        self.assertEqual(transition(state, "IN_REVIEW"), TaskState.IN_REVIEW)

    def test_gate_reopens_before_merge(self):
        self.assertTrue(can_transition("READY_TO_MERGE", "ACTION_REQUIRED"))


class InvalidTransitionTest(unittest.TestCase):
    def test_skipping_states_is_rejected_with_names(self):
        with self.assertRaises(InvalidTransition) as ctx:
            transition("PROPOSED", "MERGED")
        self.assertIn("PROPOSED -> MERGED", str(ctx.exception))

    def test_self_transition_is_rejected(self):
        for state in TaskState:
            self.assertFalse(can_transition(state, state), state)

    def test_terminal_state_has_no_exit(self):
        for target in TaskState:
            self.assertFalse(can_transition("POST_MERGE_CHECK", target))

    def test_merged_cannot_go_back(self):
        self.assertFalse(can_transition("MERGED", "IN_PROGRESS"))
        self.assertFalse(can_transition("MERGED", "READY_TO_MERGE"))

    def test_unknown_state_is_rejected(self):
        with self.assertRaises(ValueError):
            transition("PROPOSED", "DONE")
        with self.assertRaises(ValueError):
            can_transition("nope", "READY")

    def test_every_state_is_in_the_map(self):
        from orchestrator.states import TRANSITIONS

        self.assertEqual(set(TRANSITIONS), set(TaskState))


if __name__ == "__main__":
    unittest.main()


class EscalationCancelAuthTest(unittest.TestCase):
    def test_escalated_reachable_and_resumable(self):
        self.assertTrue(can_transition("CONSENSUS", "ESCALATED"))
        self.assertTrue(can_transition("IN_REVIEW", "ESCALATED"))
        self.assertTrue(can_transition("ESCALATED", "READY"))
        self.assertTrue(can_transition("ESCALATED", "IN_REVIEW"))
        self.assertFalse(can_transition("ESCALATED", "READY_TO_MERGE"))
        self.assertFalse(can_transition("ESCALATED", "MERGED"))

    def test_cancelled_terminal_from_non_terminal_not_merged(self):
        for state in TaskState:
            expected = state not in (
                TaskState.MERGED, TaskState.POST_MERGE_CHECK,
                TaskState.CANCELLED)
            self.assertEqual(can_transition(state, "CANCELLED"), expected,
                             state)
        self.assertTrue(is_terminal("CANCELLED"))
        for target in TaskState:
            self.assertFalse(can_transition("CANCELLED", target))

    def test_waiting_auth_parks_and_resumes_without_gate_shortcut(self):
        for origin in ("CONSENSUS", "IN_PROGRESS", "IN_REVIEW",
                       "WAITING_REVIEWER", "ACTION_REQUIRED"):
            self.assertTrue(can_transition(origin, "WAITING_AUTH"), origin)
            self.assertTrue(can_transition("WAITING_AUTH", origin), origin)
        self.assertFalse(can_transition("WAITING_AUTH", "READY_TO_MERGE"))
        self.assertFalse(can_transition("WAITING_AUTH", "CI_PENDING"))
        self.assertFalse(is_terminal("WAITING_AUTH"))
