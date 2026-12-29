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

    def _task_in_review(self, task_id="t1", head="a"*40):
        self.store.create_task(task_id, run_id=f"{task_id}-create",
                               repo="rafatrinity/ai-orchestrator", head_sha=head)
        for i, target in enumerate(
            ["CONSENSUS", "READY", "IN_PROGRESS", "CI_PENDING", "IN_REVIEW"]
        ):
            self.store.transition(task_id, target, run_id=f"{task_id}-{i}",
                                  head_sha=head)

    def test_migration_idempotent_and_reopen(self):
        self.assertEqual(self.store.schema_version, 7)
        self.store.migrate()
        self.store.migrate()
        self.store.close()
        self.store = Store(self.db)
        self.assertEqual(self.store.schema_version, 7)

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
            "UPDATE schema_meta SET value = '2' WHERE key = 'schema_version'"
        )
        conn.commit()
        conn.close()
        self.store = Store(self.db)

    def test_nonpositive_schema_refused(self):
        for value in ("0", "-1"):
            with self.subTest(value=value):
                conn = sqlite3.connect(self.db)
                conn.execute(
                    "UPDATE schema_meta SET value = ?"
                    " WHERE key = 'schema_version'",
                    (value,),
                )
                conn.commit()
                conn.close()
                with self.assertRaises(StoreError):
                    self.store.migrate()
                conn = sqlite3.connect(self.db)
                conn.execute(
                    "UPDATE schema_meta SET value = '2'"
                    " WHERE key = 'schema_version'"
                )
                conn.commit()
                conn.close()
        self.store.migrate()
        self.assertEqual(self.store.schema_version, 7)

    def test_create_and_transition_happy_path_events(self):
        self._task_in_review()
        task = self.store.get_task("t1")
        self.assertEqual(task["state"], "IN_REVIEW")
        kinds = [e["kind"] for e in self.store.events("t1")]
        self.assertEqual(kinds, ["created"] + ["transition"] * 5)

    def test_run_id_idempotent_no_duplicate_effect(self):
        first = self.store.create_task("t1", run_id="r1", head_sha="a"*40)
        again = self.store.create_task("t1", run_id="r1", head_sha="a"*40)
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
            "t1", "a"*40, GateResult(False, ["itens REV pendentes: REV-001"])
        )
        with self.assertRaises(GuardRejected) as ctx:
            self.store.transition("t1", "READY_TO_MERGE", run_id="g1")
        self.assertIn("REV-001", str(ctx.exception))

    def test_guard_gate_for_other_sha_does_not_count(self):
        self._task_in_review()
        self.store.record_gate("t1", "b"*40, GateResult(True, []))
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "READY_TO_MERGE", run_id="g1")

    def test_guard_latest_gate_record_wins(self):
        self._task_in_review()
        self.store.record_gate("t1", "a"*40, GateResult(True, []))
        self.store.record_gate(
            "t1", "a"*40, GateResult(False, ["CI não verde no SHA do head"])
        )
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "READY_TO_MERGE", run_id="g1")
        self.store.record_gate("t1", "a"*40, GateResult(True, []))
        ok = self.store.transition("t1", "READY_TO_MERGE", run_id="g2")
        self.assertEqual(ok["to_state"], "READY_TO_MERGE")
        merged = self.store.transition("t1", "MERGED", run_id="g3")
        self.assertEqual(merged["to_state"], "MERGED")

    def test_retest_to_in_review_only_without_new_commit(self):
        self._task_in_review()
        self.store.transition("t1", "ACTION_REQUIRED", run_id="a1")
        self.store.transition("t1", "RETEST", run_id="a2", head_sha="a"*40)
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "IN_REVIEW", run_id="a3",
                                  head_sha="c"*40)
        ok = self.store.transition("t1", "IN_REVIEW", run_id="a4",
                                   head_sha="a"*40)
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

    def test_guard_old_gate_does_not_authorize_new_head(self):
        # Cenário exato do bloqueante: gate True no SHA conhecido,
        # transition informando SHA novo não pode reusar nem sobrescrever.
        self._task_in_review()
        self.store.record_gate("t1", "a"*40, GateResult(True, []))
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "READY_TO_MERGE", run_id="g1",
                                  head_sha="b"*40)
        task = self.store.get_task("t1")
        self.assertEqual(task["state"], "IN_REVIEW")
        self.assertEqual(task["head_sha"], "a"*40)

    def test_empty_head_sha_rejected_everywhere(self):
        for bad in ("", "   ", 123, []):
            with self.assertRaises(StoreError, msg=repr(bad)):
                self.store.create_task("tx", run_id=f"c-{bad!r}", head_sha=bad)
        self._task_in_review()
        for bad in ("", "  "):
            with self.assertRaises(StoreError):
                self.store.transition("t1", "ACTION_REQUIRED",
                                      run_id=f"a-{bad!r}", head_sha=bad)
        # Head conhecido não foi apagado.
        self.assertEqual(self.store.get_task("t1")["head_sha"], "a"*40)
        self.assertEqual(self.store.get_task("t1")["state"], "IN_REVIEW")

    def test_empty_head_does_not_bypass_retest_guard(self):
        self._task_in_review()
        self.store.transition("t1", "ACTION_REQUIRED", run_id="a1")
        self.store.transition("t1", "RETEST", run_id="a2", head_sha="a"*40)
        with self.assertRaises(StoreError):
            self.store.transition("t1", "IN_REVIEW", run_id="a3", head_sha="")
        self.assertEqual(self.store.get_task("t1")["state"], "RETEST")

    def test_record_gate_validates_sha_format_and_appends_event(self):
        self._task_in_review()
        for bad in ("xyz", "ABC1234", "abc123", "abc1234\n", "", None):
            with self.assertRaises(StoreError, msg=repr(bad)):
                self.store.record_gate("t1", bad, GateResult(True, []))
        before = len(self.store.events("t1"))
        self.store.record_gate("t1", "a"*40, GateResult(True, []))
        events = self.store.events("t1")
        self.assertEqual(len(events), before + 1)
        self.assertEqual(events[-1]["kind"], "gate_recorded")
        self.assertEqual(events[-1]["head_sha"], "a"*40)

    def test_gate_records_append_only(self):
        self._task_in_review()
        self.store.record_gate("t1", "a"*40, GateResult(True, []))
        conn = sqlite3.connect(self.db)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE gate_records SET allowed = 0")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM gate_records")
        conn.close()

    def test_lock_rejects_empty_resource_or_owner(self):
        for resource, owner in (("", "a"), ("  ", "a"), ("x", ""), ("x", " "),
                                (None, "a"), ("x", None)):
            with self.assertRaises(StoreError, msg=f"{resource!r}/{owner!r}"):
                self.store.acquire_lock(resource, owner, ttl_seconds=60)

    def test_lock_ttl_must_be_positive(self):
        with self.assertRaises(StoreError):
            self.store.acquire_lock("x", "a", ttl_seconds=0)
        with self.assertRaises(StoreError):
            self.store.acquire_lock("x", "a", ttl_seconds=-5)

    def test_lock_ttl_must_be_finite_number(self):
        import math
        for bad in (math.nan, math.inf, -math.inf, "60", True, None):
            with self.assertRaises(StoreError, msg=repr(bad)):
                self.store.acquire_lock("x", "a", ttl_seconds=bad)


class ResumeGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "state.sqlite3")
        self.n = 0

    def tearDown(self):
        self.store.close(); self.tmp.cleanup()

    def go(self, target, task="t1"):
        self.n += 1
        return self.store.transition(task, target, run_id=f"r{self.n}")

    def test_waiting_auth_resumes_only_to_origin(self):
        self.store.create_task("t1", run_id="c")
        for t in ("CONSENSUS", "READY", "IN_PROGRESS", "WAITING_AUTH"):
            self.go(t)
        # Origem IN_PROGRESS: pular para IN_REVIEW (sem CI) é recusado
        # e nada grava.
        with self.assertRaises(GuardRejected):
            self.go("IN_REVIEW")
        self.assertEqual(self.store.get_task("t1")["state"], "WAITING_AUTH")
        self.go("IN_PROGRESS")
        self.assertEqual(self.store.get_task("t1")["state"], "IN_PROGRESS")

    def test_escalated_resume_restricted_by_origin(self):
        self.store.create_task("t1", run_id="c")
        self.go("CONSENSUS"); self.go("ESCALATED")
        with self.assertRaises(GuardRejected):
            self.go("IN_REVIEW")
        self.go("READY")  # decisão humana fecha o consenso

    def test_park_and_resume_cannot_change_head(self):
        # REV-001 (PR #23): ACTION_REQUIRED -> ESCALATED -> IN_REVIEW
        # com head novo pularia RETEST/CI; trocar head ao estacionar
        # ou ao retomar é recusado e nada grava.
        self.store.create_task("t1", run_id="c", head_sha="a"*40)
        for t in ("CONSENSUS", "READY", "IN_PROGRESS", "CI_PENDING",
                  "IN_REVIEW", "ACTION_REQUIRED"):
            self.go(t)
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "ESCALATED", run_id="e1",
                                  head_sha="c"*40)
        self.go("ESCALATED")
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "IN_REVIEW", run_id="e2",
                                  head_sha="c"*40)
        task = self.store.get_task("t1")
        self.assertEqual(task["state"], "ESCALATED")
        self.assertEqual(task["head_sha"], "a"*40)
        # Mesmo head retoma normalmente.
        self.store.transition("t1", "IN_REVIEW", run_id="e3",
                              head_sha="a"*40)

    def test_waiting_auth_resume_cannot_introduce_head(self):
        self.store.create_task("t1", run_id="c")  # head desconhecido
        for t in ("CONSENSUS", "READY", "IN_PROGRESS", "WAITING_AUTH"):
            self.go(t)
        with self.assertRaises(GuardRejected):
            self.store.transition("t1", "IN_PROGRESS", run_id="w1",
                                  head_sha="a"*40)
        self.assertIsNone(self.store.get_task("t1")["head_sha"])

    def test_cancelled_terminal_in_store(self):
        self.store.create_task("t1", run_id="c")
        self.go("CANCELLED")
        with self.assertRaises(InvalidTransition):
            self.go("CONSENSUS")


if __name__ == "__main__":
    unittest.main()


class FencedLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "state.sqlite3")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_fencing_token_monotonic_across_release_and_takeover(self):
        from orchestrator.store import FencingError
        t1 = self.store.acquire_fenced_lock(
            "mission:m", "a", ttl_seconds=10, now=100.0)
        self.assertEqual(t1, 1)
        self.assertIsNone(self.store.acquire_fenced_lock(
            "mission:m", "b", ttl_seconds=10, now=101.0))
        # Renovação do dono vigente mantém token.
        self.assertEqual(self.store.acquire_fenced_lock(
            "mission:m", "a", ttl_seconds=10, now=102.0), 1)
        self.assertTrue(self.store.release_fenced_lock(
            "mission:m", "a", 1))
        t2 = self.store.acquire_fenced_lock(
            "mission:m", "b", ttl_seconds=10, now=103.0)
        self.assertEqual(t2, 2)  # tombstone: sem reset
        with self.assertRaises(FencingError):
            self.store.assert_fence(("mission:m", "a", 1), now=104.0)
        self.store.assert_fence(("mission:m", "b", 2), now=104.0)

    def test_migration_v6_to_v7_adds_fencing_token(self):
        import sqlite3
        path = Path(self.tmp.name) / "v6.sqlite3"
        store = Store(path)
        store.acquire_lock("branch:main", "run-a", ttl_seconds=60,
                           now=100.0)
        store.close()
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE locks DROP COLUMN fencing_token")
        conn.execute("UPDATE schema_meta SET value='6'"
                     " WHERE key='schema_version'")
        conn.commit(); conn.close()
        migrated = Store(path)
        self.assertEqual(migrated.schema_version, 7)
        token = migrated.acquire_fenced_lock(
            "branch:main", "run-b", ttl_seconds=60, now=1000.0)
        self.assertEqual(token, 1)
        migrated.close()
