"""Issue #18: dívidas baratas do núcleo, testes adversariais."""

import multiprocessing as mp
import sqlite3
import tempfile
import unittest
from pathlib import Path

from orchestrator.providers import GatewayError, ProviderGateway
from orchestrator.review import GateResult
from orchestrator.store import Store, StoreError

HEAD = "a" * 40


def _mp_acquire(db, barrier, queue, index):
    try:
        store = Store(db)
        gateway = ProviderGateway(store)
        barrier.wait(timeout=15)
        selection = gateway.acquire(
            "review", task_id="t1", cost_tokens=10)
        queue.put((index, selection.available, None))
        store.close()
    except Exception as exc:  # noqa: BLE001 - reportado ao pai
        queue.put((index, False, repr(exc)))


def _mp_probe(db, barrier, queue, index):
    try:
        store = Store(db)
        gateway = ProviderGateway(store)
        barrier.wait(timeout=15)
        try:
            gateway.acquire_probe("gemini-api")
            queue.put((index, True, None))
        except GatewayError:
            queue.put((index, False, None))
        store.close()
    except Exception as exc:  # noqa: BLE001
        queue.put((index, False, repr(exc)))


def _mp_lock(db, barrier, queue, index):
    try:
        store = Store(db)
        barrier.wait(timeout=15)
        queue.put((index, store.acquire_lock(
            "recurso", f"owner-{index}", ttl_seconds=60), None))
        store.close()
    except Exception as exc:  # noqa: BLE001
        queue.put((index, False, repr(exc)))


class DividasTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "state.sqlite3"
        self.store = Store(self.db)
        self.now = 1000.0
        self.gateway = ProviderGateway(
            self.store, clock=lambda: self.now)
        self.store.create_task("t1", run_id="c1", head_sha=HEAD)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _register(self, channel_id="gemini-api", **kwargs):
        defaults = dict(provider="google", model="gemini-3.8-flash",
                        channel="api", family="google",
                        capabilities=["review", "code"])
        defaults.update(kwargs)
        return self.gateway.register_channel(channel_id, **defaults)

    # -- head 40 hex ---------------------------------------------------

    def test_short_head_rejected_everywhere(self):
        for bad in ("abc1234", "a" * 39, "a" * 41, "A" * 40,
                    " " + HEAD, HEAD + " ", "main", "", 123):
            with self.subTest(bad=bad):
                with self.assertRaises(StoreError):
                    self.store.create_task(
                        "tx", run_id=f"c-{bad!r}", head_sha=bad)
                with self.assertRaises(StoreError):
                    self.store.transition(
                        "t1", "CONSENSUS", run_id=f"t-{bad!r}",
                        head_sha=bad)
                with self.assertRaises(StoreError):
                    self.store.record_gate(
                        "t1", bad, GateResult(True, []))
        self.store.record_gate("t1", HEAD, GateResult(True, []))

    # -- lease obrigatório / probe --------------------------------------

    def test_record_outcome_requires_lease(self):
        self._register()
        with self.assertRaises(TypeError):
            self.gateway.record_outcome("gemini-api", "quota")
        with self.assertRaises(GatewayError):
            self.gateway.record_outcome(
                "gemini-api", "quota", lease_id="")
        with self.assertRaises(GatewayError):
            self.gateway.record_outcome(
                "gemini-api", "quota", lease_id="inexistente")
        # Nada mudou sem lease válida.
        self.assertEqual(
            self.gateway.get_channel("gemini-api").status.value, "HEALTHY")

    def test_release_never_removes_probe_lease(self):
        self._register()
        selection = self.gateway.acquire("review")
        self.gateway.record_outcome(
            "gemini-api", "quota", lease_id=selection.lease_id,
            retry_after_seconds=10)
        self.now += 11
        probe = self.gateway.acquire_probe("gemini-api")
        self.assertFalse(self.gateway.release(probe))
        # Probe continua fechável pelo caminho certo.
        result = self.gateway.record_probe_result(probe, success=True)
        self.assertEqual(result.status.value, "HEALTHY")

    # -- model↔family / capability ---------------------------------------

    def test_model_family_registry(self):
        with self.assertRaises(GatewayError):
            self._register(model="claude-sonnet")  # anthropic, não google
        with self.assertRaises(GatewayError):
            self._register(model="modelo-inventado")
        channel = self._register(
            "groq-gpt", provider="groq", model="openai/gpt-oss-120b",
            family="openai")
        self.assertEqual(channel.family, "openai")
        with self.assertRaises(GatewayError):
            self._register("x", capabilities=["reveiw"])
        with self.assertRaises(GatewayError):
            self.gateway.select("reveiw")

    # -- reserva / reconciliação / taxas ---------------------------------

    def test_reservation_reconciles_to_actual_with_discrepancy(self):
        self._register()
        self.gateway.set_budget(
            "t1", max_rounds=3, max_requests=10, max_tokens=1000)
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=500)
        self.assertEqual(self.gateway.get_budget("t1").used_tokens, 500)
        # Adaptador fake reporta o efetivo no outcome.
        self.gateway.record_outcome(
            "gemini-api", "success", lease_id=selection.lease_id,
            actual_tokens=320)
        budget = self.gateway.get_budget("t1")
        self.assertEqual(budget.used_tokens, 320)
        self.assertEqual(budget.used_requests, 1)
        # Idempotente com mesmo efetivo; conflito com outro.
        again = self.gateway.reconcile_budget(
            selection.lease_id, actual_tokens=320)
        self.assertFalse(again["recorded"])
        self.assertEqual(again["discrepancy"], {"tokens": -180})
        with self.assertRaises(GatewayError):
            self.gateway.reconcile_budget(
                selection.lease_id, actual_tokens=321)

    def test_actual_over_max_is_recorded_not_hidden(self):
        self._register()
        self.gateway.set_budget(
            "t1", max_rounds=3, max_requests=10, max_tokens=100)
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=90)
        result = self.gateway.reconcile_budget(
            selection.lease_id, actual_tokens=150)
        self.assertEqual(result["discrepancy"]["tokens_over_max"], 50)
        self.assertEqual(self.gateway.get_budget("t1").used_tokens, 150)
        with self.assertRaises(GatewayError):
            self.gateway.consume_budget("t1", tokens=1)

    def test_rate_limits_block_before_429(self):
        self._register(rpm_limit=2, tpm_limit=100, rpd_limit=3)
        self.gateway.set_budget(
            "t1", max_rounds=9, max_requests=99, max_tokens=9999)
        for _ in range(2):
            selection = self.gateway.acquire(
                "code", task_id="t1", cost_tokens=40)
            self.assertTrue(selection.available)
            self.gateway.release(selection.lease_id)
        # RPM=2 cheio: terceira não seleciona, com próximo instante.
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=1)
        self.assertFalse(selection.available)
        self.assertEqual(selection.next_available_at, self.now + 60)
        # Janela de 60s passa; TPM também libera.
        self.now += 61
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=40)
        self.assertTrue(selection.available)
        self.gateway.release(selection.lease_id)
        # RPD=3 atingido mesmo após outra janela de minuto.
        self.now += 61
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=1)
        self.assertFalse(selection.available)
        self.assertEqual(selection.next_available_at, 1000.0 + 86400)

    # -- multi-processo / backup ------------------------------------------

    def _run_mp(self, worker, n=8):
        ctx = mp.get_context("fork")
        barrier = ctx.Barrier(n)
        queue = ctx.Queue()
        procs = [ctx.Process(target=worker,
                             args=(str(self.db), barrier, queue, i))
                 for i in range(n)]
        for proc in procs:
            proc.start()
        results = [queue.get(timeout=30) for _ in procs]
        for proc in procs:
            proc.join(timeout=30)
            self.assertEqual(proc.exitcode, 0)
        return results

    def test_multiprocess_contention_leases_budget_and_lock(self):
        self._register(concurrency_limit=3)
        self.gateway.set_budget(
            "t1", max_rounds=10, max_requests=10, max_tokens=100)
        self.store.close()
        results = self._run_mp(_mp_acquire)
        self.assertEqual([r[2] for r in results], [None] * 8)
        self.assertEqual(sum(1 for r in results if r[1]), 3)
        results = self._run_mp(_mp_lock)
        self.assertEqual(sum(1 for r in results if r[1]), 1)
        self.store = Store(self.db)
        self.gateway = ProviderGateway(self.store)
        budget = self.gateway.get_budget("t1")
        self.assertEqual(
            (budget.used_requests, budget.used_tokens), (3, 30))
        # Decisão registrada: busy_timeout explícito, sem WAL.
        self.assertEqual(self.store._conn.execute(
            "PRAGMA busy_timeout").fetchone()[0], 5000)
        self.assertEqual(self.store._conn.execute(
            "PRAGMA journal_mode").fetchone()[0], "delete")

    def test_backup_restore_roundtrip(self):
        self._register()
        dest = Path(self.tmp.name) / "backup.sqlite3"
        self.store.backup(dest)
        with self.assertRaises(StoreError):
            self.store.backup(self.db)
        restored = Store(dest)
        try:
            self.assertEqual(restored.schema_version, 5)
            self.assertIsNotNone(restored.get_task("t1"))
            self.assertEqual(restored._conn.execute(
                "PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            restored.close()

    def test_rate_delta_lands_at_reservation_time(self):
        # REV-001: reconciliar tarde não injeta delta negativo na
        # janela corrente (liberaria cota inexistente).
        self._register(tpm_limit=100)
        self.gateway.set_budget(
            "t1", max_rounds=9, max_requests=99, max_tokens=9999)
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=100)
        self.gateway.release(selection.lease_id)
        self.now += 3600  # janela de minuto da reserva já passou
        self.gateway.reconcile_budget(
            selection.lease_id, actual_tokens=0)
        # Se o delta -100 caísse em now, caberiam 200 tokens agora.
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=100)
        self.assertTrue(selection.available)
        self.gateway.release(selection.lease_id)
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=1)
        self.assertFalse(selection.available)

    def test_model_namespace_cannot_spoof_family(self):
        # REV-002: prefixo do último segmento não basta.
        for bad in ("evil/claude-sonnet", "anthropic/gemini-flash",
                    "a/b/claude", "/claude", "claude/"):
            with self.subTest(model=bad):
                with self.assertRaises(GatewayError):
                    self._register("spoof", model=bad, family="anthropic")
        channel = self._register(
            "or-qwen", provider="openrouter", model="qwen/qwen3-27b",
            family="qwen")
        self.assertEqual(channel.family, "qwen")

    def test_rate_next_available_is_exact(self):
        self._register(rpm_limit=2)
        self.gateway.set_budget(
            "t1", max_rounds=9, max_requests=99, max_tokens=9999)
        for advance in (0, 30):
            self.now += advance
            selection = self.gateway.acquire("code", task_id="t1")
            self.gateway.release(selection.lease_id)
        self.now += 10  # t=1040; uso em 1000 e 1030
        selection = self.gateway.acquire("code", task_id="t1")
        self.assertFalse(selection.available)
        self.assertEqual(selection.next_available_at, 1060.0)

    def test_cost_above_limit_never_promises_availability(self):
        # REV-005 rodada 2: custo sozinho > teto nunca cabe.
        self._register(tpm_limit=100)
        self.gateway.set_budget(
            "t1", max_rounds=9, max_requests=99, max_tokens=9999)
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=101)
        self.assertFalse(selection.available)
        self.assertIsNone(selection.next_available_at)
        self.now += 3600
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=101)
        self.assertFalse(selection.available)
        self.assertIsNone(selection.next_available_at)
        # Custo que cabe continua selecionando.
        selection = self.gateway.acquire(
            "code", task_id="t1", cost_tokens=100)
        self.assertTrue(selection.available)

    def test_rate_groups_same_created_at(self):
        # REV-007 rodada 2: uso no mesmo instante agrupa; expiração
        # do grupo inteiro é o instante exato.
        self._register(rpm_limit=3)
        self.gateway.set_budget(
            "t1", max_rounds=9, max_requests=99, max_tokens=9999)
        for _ in range(3):
            selection = self.gateway.acquire("code", task_id="t1")
            self.gateway.release(selection.lease_id)
        selection = self.gateway.acquire("code", task_id="t1")
        self.assertFalse(selection.available)
        self.assertEqual(selection.next_available_at, self.now + 60)

    def test_model_three_segments_host_author_model(self):
        channel = self._register(
            "groq-oss", provider="groq",
            model="groq/openai/gpt-oss-120b", family="openai")
        self.assertEqual(channel.family, "openai")
        for bad, family in (
                ("evil/openai/gpt-oss", "openai"),
                ("groq/evil/gpt-oss", "openai"),
                ("groq/anthropic/gpt-oss", "openai"),
                ("groq/openai/claude-sonnet", "anthropic"),
                ("a/b/c/claude", "anthropic")):
            with self.subTest(model=bad):
                with self.assertRaises(GatewayError):
                    self._register("spoof3", model=bad, family=family)

    def test_record_gate_missing_task_writes_nothing(self):
        # REV-006 rodada 2: leitura+inserts na mesma transação.
        with self.assertRaises(StoreError):
            self.store.record_gate("fantasma", HEAD, GateResult(True, []))
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) FROM gate_records").fetchone()[0], 0)
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) FROM events"
            " WHERE kind='gate_recorded'").fetchone()[0], 0)
        self.store.record_gate("t1", HEAD, GateResult(True, []))
        self.assertEqual(self.store._conn.execute(
            "SELECT COUNT(*) FROM gate_records").fetchone()[0], 1)

    def test_multiprocess_probe_only_one_wins(self):
        self._register()
        selection = self.gateway.acquire("review")
        self.gateway.record_outcome(
            "gemini-api", "quota", lease_id=selection.lease_id,
            retry_after_seconds=0)
        self.store.close()
        results = self._run_mp(_mp_probe)
        self.assertEqual([r[2] for r in results], [None] * 8)
        self.assertEqual(sum(1 for r in results if r[1]), 1)
        self.store = Store(self.db)
        self.gateway = ProviderGateway(self.store)

    def test_migration_from_real_v3_schema(self):
        # REV-003: banco v3 de verdade (sem colunas de taxa, sem
        # tabelas v4), com dados, migra preservando o conteúdo.
        self.store.close()
        db3 = Path(self.tmp.name) / "v3.sqlite3"
        conn = sqlite3.connect(db3)
        conn.executescript("""
            CREATE TABLE schema_meta (key TEXT PRIMARY KEY,
                value TEXT NOT NULL);
            INSERT INTO schema_meta VALUES ('schema_version', '3');
            CREATE TABLE tasks (id TEXT PRIMARY KEY, repo TEXT,
                state TEXT NOT NULL, head_sha TEXT,
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            INSERT INTO tasks VALUES
                ('t1', NULL, 'PROPOSED', NULL, 1.0, 1.0);
            CREATE TABLE provider_state (
                channel_id TEXT PRIMARY KEY, provider TEXT NOT NULL,
                model TEXT NOT NULL, channel TEXT NOT NULL,
                family TEXT NOT NULL, status TEXT NOT NULL,
                cooldown_until REAL,
                capabilities TEXT NOT NULL DEFAULT '[]',
                concurrency_limit INTEGER NOT NULL,
                consecutive_latency_failures INTEGER NOT NULL DEFAULT 0,
                last_error_kind TEXT, disabled_from_status TEXT,
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            INSERT INTO provider_state VALUES
                ('gemini-api', 'google', 'gemini', 'api', 'google',
                 'HEALTHY', NULL, '["review"]', 1, 0, NULL, NULL,
                 1.0, 1.0);
        """)
        conn.commit()
        conn.close()
        self.store = Store(db3)
        self.gateway = ProviderGateway(
            self.store, clock=lambda: self.now)
        self.assertEqual(self.store.schema_version, 5)
        self.assertIsNotNone(self.store.get_task("t1"))
        channel = self.gateway.get_channel("gemini-api")
        self.assertIsNotNone(channel)
        self.assertIsNone(channel.rpm_limit)
        self._register(rpm_limit=5)
        self.assertEqual(
            self.gateway.get_channel("gemini-api").rpm_limit, 5)
        # Tabelas v4 existem e funcionam após a migração.
        self.gateway.set_budget(
            "t1", max_rounds=1, max_requests=1, max_tokens=10)

if __name__ == "__main__":
    unittest.main()
