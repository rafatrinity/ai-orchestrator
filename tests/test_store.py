import sqlite3
import tempfile
import unittest
from pathlib import Path

from orchestrator.review import GateResult
from orchestrator.states import InvalidTransition, TaskState
from orchestrator.store import GuardRejected, RunIdConflict, Store, StoreError


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "state.sqlite3"
        self.store = Store(self.db)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _task_in_review(self, task_id="t1", head="abc1234"):
        self.store.create_task(task_id, run_id=f"{task_id}-create",
                               repo="rafatrinity/ai-orchestrator", head_sha=head)
        for i, target in enumerate(
            ["CONSENSUS", "READY", "IN_PROGRESS", "CI_PENDING", "IN_REVIEW"]
        ):
            self.store.transition(task_id, target, run_id=f"{task_id}-{i}",
                                  head_sha=head)

    def test_migration_idempotent_and_reopen(self):
        self.assertEqual(self.store.schema_version, 1)
        self.store.migrate()
        self.store.migrate()
        self.store.close()
        self.store = Store(self.db)
        self.assertEqual(self.store.schema_version, 1)

    def test_future_schema_refused(self):
        conn = sqlite3.connect(self.db)
        conn.execute(
            "UPDATE schema_meta SET value = '99' WHERE key = 'schema_version'"
        )
        conn.commit()
        conn.close()
        self.store.close()
        with self.assertRaises(StoreError):
            Store(self.db)
        # tearDown fecha de novo; reabre um store válido para isso.
        conn = sqlite3.connect(self.db)
        conn.execute(
            "UPDATE schema_meta SET value = '1' WHERE key = 'schema_version'"
        )
        conn.commit()
        conn.close()
        self.store = Store(self.db)

    def test_create_and_transition_happy_path_events(self):
        self._task_in_review()
        task = self.store.get_task("t1")
        self.assertEqual(task["state"], "IN_REVIEW")
        kinds = [e["kind"] for e in self.store.events("t1")]
        self.assertEqual(kinds, ["created"] + ["transition"] * 5)

    def test_run_id_idempotent_no_duplicate_effect(self):
        first = self.store.create_task("t1", run_id="r1", head_sha="abc1234")
        again = self.store.create_task("t1", run_id="r1", head_sha="abc1234")
        self.assertEqual(first, again)
        self.assertEqual(len(self.store.events("t1")), 1)

        self.store.transition("t1", "CONSENSUS", run_id="r2")
        replay = self.store.transition("t1", "CONSENSUS", run_id="r2")
        self.assertEqual(replay["to_state"], "CONSENSUS")
        # Replay não avança de novo nem grava evento duplicado.
        self.assertEqual(self.store.get_task("t1")["state"], "CONSENSUS")
        self.assertEqual(len(self.store.events("t1")), 2)

    def test_run_id_conflict_different_payload(self):
        self.store.create_task("t1", run_id="r1")
        with self.assertRaises(RunIdConflict):
            self.store.create_task("t2", run_id="r1")
        self.assertIsNone(self.store.get_task("t2"))

    def test_invalid_transition_writes_nothing(self):
        self.store.create_task("t1", run_id="r1")
        with self.assertRaises(InvalidTransition):
            self.store.transition("t1", "MERGED", run_id="r2")
        self.assertEqual(self.store.get_task("t1")["state"], "PROPOSED")
        self.assertEqual(len(self.store.events("t1")), 1)
        # O run_id da tentativa inválida não foi consumido.
        ok = self.store.transition("t1", "CONSENSUS", run_id="r2")
        self.assertEqual(ok["to_state"], "CONSENSUS")

    def test_transition_unknown_task_and_duplicate_task(self):
        with self.assertRaises(StoreError):
            self.store.transition("nope", "CONSENSUS", run_id="r1")
        self.store.create_task("t1", run_id="r2")
        with self.assertRaises(StoreError):
            self.store.create_task("t1", run_id="r3")

    def test_guard_ready_to_merge_without_gate_record(self):
        self._task_in_review()
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "READY_TO_MERGE", run_id="g1")
        self.assertEqual(self.store.get_task("t1")["state"], "IN_REVIEW")

    def test_guard_gate_open_reasons_named(self):
        self._task_in_review()
        self.store.record_gate(
            "t1", "abc1234", GateResult(False, ["itens REV pendentes: REV-001"])
        )
        with self.assertRaises(GuardRejected) as ctx:
            self.store.transition("t1", "READY_TO_MERGE", run_id="g1")
        self.assertIn("REV-001", str(ctx.exception))

    def test_guard_gate_for_other_sha_does_not_count(self):
        self._task_in_review()
        self.store.record_gate("t1", "def5678", GateResult(True, []))
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "READY_TO_MERGE", run_id="g1")

    def test_guard_latest_gate_record_wins(self):
        self._task_in_review()
        self.store.record_gate("t1", "abc1234", GateResult(True, []))
        self.store.record_gate(
            "t1", "abc1234", GateResult(False, ["CI não verde no SHA do head"])
        )
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "READY_TO_MERGE", run_id="g1")
        self.store.record_gate("t1", "abc1234", GateResult(True, []))
        ok = self.store.transition("t1", "READY_TO_MERGE", run_id="g2")
        self.assertEqual(ok["to_state"], "READY_TO_MERGE")
        merged = self.store.transition("t1", "MERGED", run_id="g3")
        self.assertEqual(merged["to_state"], "MERGED")

    def test_retest_to_in_review_only_without_new_commit(self):
        self._task_in_review()
        self.store.transition("t1", "ACTION_REQUIRED", run_id="a1")
        self.store.transition("t1", "RETEST", run_id="a2", head_sha="abc1234")
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "IN_REVIEW", run_id="a3",
                                  head_sha="fff9999")
        ok = self.store.transition("t1", "IN_REVIEW", run_id="a4",
                                   head_sha="abc1234")
        self.assertEqual(ok["to_state"], "IN_REVIEW")

    def test_retest_unknown_head_must_go_through_ci(self):
        self.store.create_task("t2", run_id="c1")  # sem head
        for i, target in enumerate(
            ["CONSENSUS", "READY", "IN_PROGRESS", "CI_PENDING", "IN_REVIEW",
             "ACTION_REQUIRED", "RETEST"]
        ):
            self.store.transition("t2", target, run_id=f"c{i + 2}")
        with self.assertRaises(GuardRejected):
            self.store.transition("t2", "IN_REVIEW", run_id="c9")

    def test_events_append_only(self):
        self.store.create_task("t1", run_id="r1")
        conn = sqlite3.connect(self.db)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE events SET kind = 'x'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM events")
        conn.close()

    def test_lock_concurrent_expired_and_release_owner_only(self):
        self.assertTrue(
            self.store.acquire_lock("branch:main", "run-a",
                                    ttl_seconds=60, now=1000.0)
        )
        # Outro dono não toma lock vigente.
        self.assertFalse(
            self.store.acquire_lock("branch:main", "run-b",
                                    ttl_seconds=60, now=1030.0)
        )
        self.assertEqual(
            self.store.lock_owner("branch:main", now=1030.0), "run-a"
        )
        # Dono renova; não-dono não libera.
        self.assertTrue(
            self.store.acquire_lock("branch:main", "run-a",
                                    ttl_seconds=60, now=1050.0)
        )
        self.assertFalse(self.store.release_lock("branch:main", "run-b"))
        # Expirado pode ser tomado por outro.
        self.assertIsNone(self.store.lock_owner("branch:main", now=2000.0))
        self.assertTrue(
            self.store.acquire_lock("branch:main", "run-b",
                                    ttl_seconds=60, now=2000.0)
        )
        self.assertTrue(self.store.release_lock("branch:main", "run-b"))
        self.assertFalse(self.store.release_lock("branch:main", "run-b"))

    def test_lock_ttl_must_be_positive(self):
        with self.assertRaises(StoreError):
            self.store.acquire_lock("x", "a", ttl_seconds=0)
        with self.assertRaises(StoreError):
            self.store.acquire_lock("x", "a", ttl_seconds=-5)


if __name__ == "__main__":
    unittest.main()
