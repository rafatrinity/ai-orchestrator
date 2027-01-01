import math
import sqlite3
import tempfile
import unittest
from pathlib import Path

from orchestrator.families import normalize_family
from orchestrator.providers import (
    BudgetExceeded,
    GatewayError,
    ProviderGateway,
    ProviderStatus,
)
from orchestrator.review import validate_review
from orchestrator.states import TaskState
from orchestrator.store import Store


class ProviderGatewayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "state.sqlite3"
        self.store = Store(self.db)
        self.now = 1000.0
        self.gateway = ProviderGateway(
            self.store,
            clock=lambda: self.now,
            default_quota_cooldown_seconds=3600.0,
            latency_failure_threshold=3,
            latency_cooldown_seconds=300.0,
        )

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _register(self, channel_id="gemini-api", family="google",
                  capabilities=("review", "code"), **kwargs):
        return self.gateway.register_channel(
            channel_id,
            provider=kwargs.pop("provider", "google"),
            model=kwargs.pop("model", "gemini"),
            channel=kwargs.pop("channel", "api"),
            family=family,
            capabilities=capabilities,
            **kwargs,
        )

    def _two_families(self):
        self._register("claude-web", family="anthropic", provider="anthropic",
                       model="claude", channel="web",
                       capabilities=("review",))
        self._register("gemini-api", family="google")

    def _record(self, channel_id, outcome, **kwargs):
        # lease_id é obrigatório (issue #18): testes de outcome
        # inserem a lease da chamada quando não informam uma.
        if "lease_id" not in kwargs:
            import uuid
            lease_id = uuid.uuid4().hex
            conn = sqlite3.connect(self.db)
            try:
                exists = conn.execute(
                    "SELECT breaker_epoch FROM provider_state"
                    " WHERE channel_id = ?",
                    (channel_id,)).fetchone()
                if exists:
                    conn.execute(
                        "INSERT INTO provider_leases (lease_id, channel_id,"
                        " probe, breaker_epoch, acquired_at, expires_at)"
                        " VALUES (?, ?, 0, ?, ?, ?)",
                        (lease_id, channel_id, exists[0],
                         self.now, self.now + 3600))
                    conn.commit()
            finally:
                conn.close()
            kwargs["lease_id"] = lease_id
            self._last_lease = lease_id
        return self.gateway.record_outcome(channel_id, outcome, **kwargs)

    def _lease_exists(self, lease_id):
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute(
                "SELECT 1 FROM provider_leases WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
        finally:
            conn.close()
        return row is not None

    # -- famílias (issue #9) ------------------------------------------

    def test_family_allowlist_normalizes_and_rejects_typos(self):
        self.assertEqual(normalize_family(" Anthropic "), "anthropic")
        self.assertEqual(normalize_family("GOOGLE"), "google")
        for bad in ("anthorpic", "inventada", "", "  ", None, 42, ["google"]):
            self.assertIsNone(normalize_family(bad), msg=repr(bad))
        with self.assertRaises(GatewayError):
            self._register(family="anthorpic")
        with self.assertRaises(GatewayError):
            self.gateway.select_reviewer("anthorpic")

    def test_review_validator_rejects_unknown_family(self):
        review = {
            "verdict": "APPROVED",
            "author_family": "anthorpic",
            "reviewer_family": "google",
            "round": 1,
            "docs_sync": "SYNCED",
            "head_sha": "a" * 40,
            "items": [],
        }
        errors = validate_review(review)
        self.assertTrue(any("author_family" in e for e in errors), errors)
        review["author_family"] = " Anthropic "
        self.assertEqual(validate_review(review), [])
        review["reviewer_family"] = "ANTHROPIC"
        # Mesma família com caixa/espaço: schema válido, gate bloqueia
        # (coberto em test_review_gate); aqui só o schema.
        self.assertEqual(validate_review(review), [])

    def test_register_validation_and_family_immutable(self):
        channel = self._register(family=" Google ",
                                 capabilities=["Review", " code "])
        self.assertEqual(channel.family, "google")
        self.assertEqual(channel.capabilities, ("code", "review"))
        with self.assertRaises(GatewayError):
            self._register(family="anthropic")  # mesmo id, outra família
        for kwargs in (
            {"channel": "carrier-pigeon"},
            {"capabilities": []},
            {"capabilities": "review"},
            {"capabilities": ["code review"]},
            {"concurrency_limit": 0},
            {"concurrency_limit": True},
            {"provider": "  "},
        ):
            with self.assertRaises(GatewayError, msg=repr(kwargs)):
                self._register("outro", **kwargs)

    def test_reregister_preserves_breaker_state(self):
        self._register()
        self._record("gemini-api", "quota",
                                    retry_after_seconds=600)
        again = self._register(model="gemini-novo")
        self.assertEqual(again.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(again.cooldown_until, 1600.0)
        self.assertEqual(again.model, "gemini-novo")

    # -- seleção / revisão cruzada ------------------------------------

    def test_reviewer_never_same_family(self):
        self._two_families()
        selection = self.gateway.select_reviewer("anthropic")
        self.assertEqual(selection.channel.channel_id, "gemini-api")
        selection = self.gateway.select_reviewer(" Google ")
        self.assertEqual(selection.channel.channel_id, "claude-web")

    def test_no_distinct_family_parks_waiting_reviewer(self):
        self._register("claude-web", family="anthropic", provider="anthropic",
                       model="claude", channel="web",
                       capabilities=("review",))
        selection = self.gateway.select_reviewer("anthropic")
        self.assertIsNone(selection.channel)
        self.assertEqual(selection.waiting_state, TaskState.WAITING_REVIEWER)
        acquired = self.gateway.acquire(
            "review", for_review=True, author_family="anthropic"
        )
        self.assertIsNone(acquired.channel)
        self.assertIsNone(acquired.lease_id)
        self.assertEqual(acquired.waiting_state, TaskState.WAITING_REVIEWER)

    def test_capability_filters_channels(self):
        self._two_families()
        selection = self.gateway.select("code")
        self.assertEqual(selection.channel.channel_id, "gemini-api")
        self.assertIsNone(self.gateway.select("research").channel)
        with self.assertRaises(GatewayError):
            self.gateway.select("code review")

    def test_concurrency_lease_and_expiry(self):
        self._register(concurrency_limit=1)
        first = self.gateway.acquire("review", lease_ttl_seconds=60)
        self.assertTrue(first.available)
        second = self.gateway.acquire("review")
        self.assertIsNone(second.channel)
        self.assertEqual(second.next_available_at, 1060.0)
        # Peek também respeita a vaga.
        self.assertIsNone(self.gateway.select("review").channel)
        # Lease expirado não trava o canal (crash do chamador).
        self.now = 1060.0
        third = self.gateway.acquire("review")
        self.assertTrue(third.available)
        self.assertTrue(self.gateway.release(third.lease_id))
        self.assertFalse(self.gateway.release(third.lease_id))

    def test_selection_order_deterministic_by_load(self):
        self._register("a-api", concurrency_limit=2)
        self._register("b-api", provider="openai", model="gpt-oss",
                       family="openai")
        first = self.gateway.acquire("review")
        self.assertEqual(first.channel.channel_id, "a-api")
        second = self.gateway.acquire("review")
        # a-api com 1/2 de carga, b-api livre: b-api primeiro.
        self.assertEqual(second.channel.channel_id, "b-api")

    # -- circuit breaker: quota ---------------------------------------

    def test_quota_cooldown_exact_and_probe_cycle(self):
        self._two_families()
        result = self._record(
            "gemini-api", "quota", retry_after_seconds=600
        )
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(result.cooldown_until, 1600.0)
        # Em cooldown não seleciona; revisor de anthropic estaciona.
        selection = self.gateway.select_reviewer("anthropic")
        self.assertIsNone(selection.channel)
        self.assertEqual(selection.next_available_at, 1600.0)
        # Probe antes do vencimento é recusado.
        self.now = 1599.0
        with self.assertRaises(GatewayError):
            self.gateway.acquire_probe("gemini-api")
        self.assertEqual(self.gateway.probe_candidates(), [])
        # Vencido: continua sem selecionar até probe com sucesso.
        self.now = 1600.0
        self.assertIsNone(self.gateway.select_reviewer("anthropic").channel)
        candidates = self.gateway.probe_candidates()
        self.assertEqual([c.channel_id for c in candidates], ["gemini-api"])
        lease = self.gateway.acquire_probe("gemini-api")
        with self.assertRaises(GatewayError):
            self.gateway.acquire_probe("gemini-api")  # um probe por vez
        result = self.gateway.record_probe_result(lease, success=True)
        self.assertEqual(result.status, ProviderStatus.HEALTHY)
        selection = self.gateway.select_reviewer("anthropic")
        self.assertEqual(selection.channel.channel_id, "gemini-api")

    def test_quota_default_cooldown_and_never_shortens(self):
        self._register()
        result = self._record("gemini-api", "quota")
        self.assertEqual(result.cooldown_until, 4600.0)
        # 429 novo com Retry-After curto não antecipa o probe.
        self.now = 2000.0
        result = self._record(
            "gemini-api", "quota", retry_after_seconds=10
        )
        self.assertEqual(result.cooldown_until, 4600.0)

    def test_probe_failure_rearms_cooldown(self):
        self._register()
        self._record("gemini-api", "quota",
                                    retry_after_seconds=60)
        self.now = 1060.0
        lease = self.gateway.acquire_probe("gemini-api")
        result = self.gateway.record_probe_result(
            lease, success=False, failure_outcome="quota",
            retry_after_seconds=120,
        )
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(result.cooldown_until, 1180.0)
        self.assertIsNone(self.gateway.select("review").channel)

    def test_expired_probe_result_is_discarded(self):
        self._register()
        self._record("gemini-api", "quota",
                                    retry_after_seconds=60)
        self.now = 1060.0
        stale = self.gateway.acquire_probe("gemini-api", lease_ttl_seconds=30)
        self.now = 1091.0  # lease do probe expirou
        fresh = self.gateway.acquire_probe("gemini-api")
        self.gateway.record_probe_result(fresh, success=True)
        with self.assertRaises(GatewayError):
            self.gateway.record_probe_result(
                stale, success=False, failure_outcome="quota"
            )
        self.assertEqual(
            self.gateway.get_channel("gemini-api").status,
            ProviderStatus.HEALTHY,
        )
        self.assertFalse(self._lease_exists(stale))

    def test_probe_result_discarded_when_state_changed_in_flight(self):
        # REV-001: probe em voo não sobrescreve estado mais novo.
        def probe_in_flight(channel_id):
            self.now = 1000.0
            self._register(channel_id)
            self._record(channel_id, "quota",
                                        retry_after_seconds=60)
            self.now = 1060.0
            return self.gateway.acquire_probe(channel_id)

        # Disable durante o probe: sucesso não reabilita por cima.
        lease = probe_in_flight("disabled-api")
        self.gateway.set_disabled("disabled-api", True)
        with self.assertRaises(GatewayError):
            self.gateway.record_probe_result(lease, success=True)
        channel = self.gateway.get_channel("disabled-api")
        self.assertEqual(channel.status, ProviderStatus.DISABLED)
        self.assertEqual(channel.cooldown_until, 1060.0)
        self.assertFalse(self._lease_exists(lease))
        result = self.gateway.set_disabled("disabled-api", False)
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(result.cooldown_until, 1060.0)

        # Auth durante o probe: sucesso não limpa DEGRADED_AUTH.
        lease = probe_in_flight("auth-api")
        self._record("auth-api", "auth")
        with self.assertRaises(GatewayError):
            self.gateway.record_probe_result(lease, success=True)
        channel = self.gateway.get_channel("auth-api")
        self.assertEqual(channel.status, ProviderStatus.DEGRADED_AUTH)
        self.assertIsNone(channel.cooldown_until)
        self.assertFalse(self._lease_exists(lease))

        # Quota nova durante o probe: sucesso não fura o cooldown novo.
        lease = probe_in_flight("quota-success-api")
        self._record("quota-success-api", "quota",
                                    retry_after_seconds=7200)
        with self.assertRaises(GatewayError):
            self.gateway.record_probe_result(lease, success=True)
        channel = self.gateway.get_channel("quota-success-api")
        self.assertEqual(channel.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(channel.cooldown_until, 8260.0)
        self.assertFalse(self._lease_exists(lease))

        # Falha genérica idem: não encurta o cooldown novo (rearmar
        # daria 1060 + 3600 = 4660 < 8260).
        lease = probe_in_flight("quota-failure-api")
        self._record("quota-failure-api", "quota",
                                    retry_after_seconds=7200)
        with self.assertRaises(GatewayError):
            self.gateway.record_probe_result(lease, success=False)
        channel = self.gateway.get_channel("quota-failure-api")
        self.assertEqual(channel.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(channel.cooldown_until, 8260.0)
        self.assertFalse(self._lease_exists(lease))

    def test_stale_probe_snapshot_discarded_after_new_cooldown_expires(self):
        # REV-009: fencing por snapshot — probe adquirido sobre o
        # cooldown A não vale sobre o cooldown B rearmado em voo,
        # mesmo depois de B vencer (probe ainda dentro do TTL).
        for channel_id, success in (
                ("stale-probe-success-api", True),
                ("stale-probe-failure-api", False)):
            self.now = 1000.0
            self._register(channel_id)
            self._record(channel_id, "quota", retry_after_seconds=60)
            self.now = 1060.0  # cooldown A vencido
            lease = self.gateway.acquire_probe(channel_id)
            # Chamada em voo rearma: cooldown B vence em 1120.
            self._record(channel_id, "quota", retry_after_seconds=60)
            self.now = 1120.0  # B vencido, probe velho ainda vivo
            with self.assertRaises(GatewayError):
                self.gateway.record_probe_result(lease, success=success)
            channel = self.gateway.get_channel(channel_id)
            self.assertEqual(channel.status, ProviderStatus.COOLDOWN_QUOTA)
            self.assertEqual(channel.cooldown_until, 1120.0)
            self.assertFalse(self._lease_exists(lease))
            # Probe novo sobre B fecha normalmente.
            fresh = self.gateway.acquire_probe(channel_id)
            result = self.gateway.record_probe_result(fresh, success=True)
            self.assertEqual(result.status, ProviderStatus.HEALTHY)

    def test_epoch_fencing_survives_cooldown_timestamp_collision(self):
        # Rodada 4: rearm com o MESMO cooldown_until colidia no
        # snapshot por timestamp — época monotônica distingue.
        for channel_id, success in (
                ("collide-probe-success-api", True),
                ("collide-probe-failure-api", False)):
            self.now = 1000.0
            self._register(channel_id)
            self._record(channel_id, "quota", retry_after_seconds=60)
            epoch_a = self.gateway.get_channel(channel_id).breaker_epoch
            self.now = 1060.0
            lease = self.gateway.acquire_probe(channel_id)
            # Rearm em voo com retry_after=0: cooldown_until idêntico.
            self._record(channel_id, "quota", retry_after_seconds=0)
            channel = self.gateway.get_channel(channel_id)
            self.assertEqual(channel.cooldown_until, 1060.0)
            self.assertGreater(channel.breaker_epoch, epoch_a)
            with self.assertRaises(GatewayError):
                self.gateway.record_probe_result(lease, success=success)
            channel = self.gateway.get_channel(channel_id)
            self.assertEqual(channel.status, ProviderStatus.COOLDOWN_QUOTA)
            self.assertEqual(channel.cooldown_until, 1060.0)
            self.assertFalse(self._lease_exists(lease))
            fresh = self.gateway.acquire_probe(channel_id)
            result = self.gateway.record_probe_result(fresh, success=True)
            self.assertEqual(result.status, ProviderStatus.HEALTHY)
        # Half-open idem: lease da época A não fecha sobre a época B
        # com o mesmo timestamp, nem autoriza chamada nova.
        self.now = 1000.0
        self._register("collide-half-open-api", capabilities=("research",))
        self._record("collide-half-open-api", "transient",
                     retry_after_seconds=60)
        self.now = 1060.0
        sel = self.gateway.acquire("research")
        self.assertTrue(sel.available)
        self._record("collide-half-open-api", "quota",
                     retry_after_seconds=0)
        self.assertEqual(
            self.gateway.get_channel(
                "collide-half-open-api").cooldown_until, 1060.0)
        result = self.gateway.record_outcome(
            "collide-half-open-api", "success", lease_id=sel.lease_id)
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)

    def test_timeout_rearm_bumps_epoch_on_timestamp_collision(self):
        # REV-011: timeout que rearma incrementa a época mesmo com
        # status/cooldown_until idênticos (colisão de timestamp),
        # simétrico a quota/transient/auth.
        # Sequência pública reproduzível (rodada 6): leases normais
        # em HEALTHY, falhas de latência preparando o limiar, quota
        # de lease concorrente rearmando, timeout/sucesso de leases
        # da época anterior descartados sem reabilitar, e probe
        # timeout rearmando com colisão exata de timestamp. A
        # colisão usa arredondamento de float (now + 1.0 == now em
        # 1e16) com cooldown de latência de 1s: o candidate do
        # rearm é idêntico ao cooldown_until vigente e o status
        # segue COOLDOWN_QUOTA — só a época distingue.
        self.now = 1e16
        self.assertEqual(self.now + 1.0, self.now)
        gateway = ProviderGateway(
            self.store,
            clock=lambda: self.now,
            latency_failure_threshold=3,
            latency_cooldown_seconds=1.0,
        )
        gateway.register_channel(
            "timeout-collide-api", provider="google", model="gemini",
            channel="api", family="google",
            capabilities=("code", "review"), concurrency_limit=6)
        leases = [gateway.acquire("code") for _ in range(5)]
        for sel in leases:
            self.assertTrue(sel.available)
            self.assertEqual(sel.channel.channel_id,
                             "timeout-collide-api")
            self.assertEqual(sel.channel.status,
                             ProviderStatus.HEALTHY)
        epoch_healthy = gateway.get_channel(
            "timeout-collide-api").breaker_epoch
        # Duas falhas de latência: abaixo do limiar (3), HEALTHY e
        # época intacta — leases concorrentes seguem válidas.
        for sel in leases[:2]:
            result = gateway.record_outcome(
                "timeout-collide-api", "timeout", lease_id=sel.lease_id)
            self.assertEqual(result.status, ProviderStatus.HEALTHY)
        channel = gateway.get_channel("timeout-collide-api")
        self.assertEqual(channel.consecutive_latency_failures, 2)
        self.assertEqual(channel.breaker_epoch, epoch_healthy)
        # Quota de lease concorrente rearma: cooldown vence em now.
        result = gateway.record_outcome(
            "timeout-collide-api", "quota",
            retry_after_seconds=0, lease_id=leases[2].lease_id)
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(result.cooldown_until, self.now)
        epoch_quota = gateway.get_channel(
            "timeout-collide-api").breaker_epoch
        self.assertGreater(epoch_quota, epoch_healthy)
        # Timeout e sucesso de leases da época anterior: descartados
        # sem mudar status/cooldown/falhas/época — sucesso velho não
        # reabilita o canal.
        for sel, outcome in ((leases[3], "timeout"),
                             (leases[4], "success")):
            result = gateway.record_outcome(
                "timeout-collide-api", outcome, lease_id=sel.lease_id)
            self.assertEqual(result.status,
                             ProviderStatus.COOLDOWN_QUOTA)
            self.assertEqual(result.cooldown_until, self.now)
            channel = gateway.get_channel("timeout-collide-api")
            self.assertEqual(channel.consecutive_latency_failures, 2)
            self.assertEqual(channel.breaker_epoch, epoch_quota)
        # Probe timeout atinge o limiar e rearma com candidate
        # now + 1.0 == now: status/cooldown idênticos, época sobe.
        lease = gateway.acquire_probe("timeout-collide-api")
        result = gateway.record_probe_result(
            lease, success=False, failure_outcome="timeout")
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(result.cooldown_until, self.now)
        channel = gateway.get_channel("timeout-collide-api")
        self.assertEqual(channel.consecutive_latency_failures, 3)
        self.assertGreater(channel.breaker_epoch, epoch_quota)
        # Probe novo sobre a época nova fecha normalmente.
        fresh = gateway.acquire_probe("timeout-collide-api")
        result = gateway.record_probe_result(fresh, success=True)
        self.assertEqual(result.status, ProviderStatus.HEALTHY)

        # Probe timeout abaixo do limiar de latência também rearma:
        # cooldown vencido não fica aberto p/ probe imediato em loop.
        self.now = 1000.0
        self._register("timeout-probe-rearm-api")
        self._record("timeout-probe-rearm-api", "quota",
                     retry_after_seconds=60)
        epoch_a = self.gateway.get_channel(
            "timeout-probe-rearm-api").breaker_epoch
        self.now = 1060.0
        lease = self.gateway.acquire_probe("timeout-probe-rearm-api")
        result = self.gateway.record_probe_result(
            lease, success=False, failure_outcome="timeout")
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(result.cooldown_until, 1360.0)
        channel = self.gateway.get_channel("timeout-probe-rearm-api")
        self.assertGreater(channel.breaker_epoch, epoch_a)
        self.assertEqual(channel.consecutive_latency_failures, 1)
        with self.assertRaises(GatewayError):
            self.gateway.acquire_probe("timeout-probe-rearm-api")

    def test_record_outcome_rejects_expired_lease(self):
        # REV-002: resultado de lease expirada não aplica outcome.
        self._register()
        acquired = self.gateway.acquire("review", lease_ttl_seconds=30)
        self.now = 1030.0  # expires_at <= now: expirada na borda
        with self.assertRaises(GatewayError):
            self._record(
                "gemini-api", "quota", lease_id=acquired.lease_id
            )
        channel = self.gateway.get_channel("gemini-api")
        self.assertEqual(channel.status, ProviderStatus.HEALTHY)
        self.assertIsNone(channel.cooldown_until)
        self.assertEqual(channel.in_flight, 0)

    def test_record_outcome_rejects_probe_lease(self):
        # REV-002: lease de probe só fecha via record_probe_result.
        self._register()
        self._record("gemini-api", "quota",
                                    retry_after_seconds=60)
        self.now = 1060.0
        lease = self.gateway.acquire_probe("gemini-api")
        with self.assertRaises(GatewayError):
            self._record(
                "gemini-api", "quota", retry_after_seconds=7200,
                lease_id=lease,
            )
        channel = self.gateway.get_channel("gemini-api")
        self.assertEqual(channel.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(channel.cooldown_until, 1060.0)
        # A lease do probe não foi consumida pela tentativa recusada.
        self.assertTrue(self._lease_exists(lease))
        result = self.gateway.record_probe_result(lease, success=True)
        self.assertEqual(result.status, ProviderStatus.HEALTHY)

    def test_expired_leases_cleaned_up_on_acquire_paths(self):
        # acquire limpa a lease vencida do canal lotado.
        self._register("a-api", capabilities=("review",),
                       concurrency_limit=1)
        first = self.gateway.acquire("review", lease_ttl_seconds=30)
        self.now = 1030.0
        second = self.gateway.acquire("review")
        self.assertTrue(second.available)
        self.assertFalse(self._lease_exists(first.lease_id))
        self.assertTrue(self._lease_exists(second.lease_id))
        self.gateway.release(second.lease_id)

        # acquire_probe limpa o probe vencido ao reservar o novo.
        self._register("b-api", capabilities=("code",))
        self._record("b-api", "quota",
                                    retry_after_seconds=60)
        self.now = 1090.0
        stale = self.gateway.acquire_probe("b-api", lease_ttl_seconds=30)
        self.now = 1120.0
        fresh = self.gateway.acquire_probe("b-api")
        self.assertFalse(self._lease_exists(stale))
        self.assertTrue(self._lease_exists(fresh))

        # record_probe_result limpa leases vencidas ao fechar o probe.
        self._register("c-api", capabilities=("research",))
        normal = self.gateway.acquire("research", lease_ttl_seconds=30)
        self._record("c-api", "quota",
                                    retry_after_seconds=60)
        self.now = 1180.0
        lease = self.gateway.acquire_probe("c-api")
        result = self.gateway.record_probe_result(lease, success=True)
        self.assertEqual(result.status, ProviderStatus.HEALTHY)
        self.assertFalse(self._lease_exists(normal.lease_id))

    def test_cooldown_without_previous_value_uses_candidate_exactly(self):
        # Sem cooldown anterior, o candidato vale como está — sem
        # piso artificial em 0.0 (relógio pode estar antes da época).
        self._register("quota-api")
        self.now = -1000.0
        result = self._record(
            "quota-api", "quota", retry_after_seconds=10
        )
        self.assertEqual(result.cooldown_until, -990.0)
        self._register("latency-api")
        for _ in range(3):
            result = self._record("latency-api", "timeout")
        self.assertEqual(result.status, ProviderStatus.DEGRADED_LATENCY)
        self.assertEqual(result.cooldown_until, -700.0)

    def test_success_avulso_does_not_bypass_breaker(self):
        # #46: sucesso de lease que não é o half-open exclusivo é
        # descartado (sem crash, sem reabilitar) antes e depois do
        # cooldown vencer; só o half-open do acquire reabilita.
        self._register()
        self._record("gemini-api", "quota",
                                    retry_after_seconds=60)
        result = self._record("gemini-api", "success")
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(result.cooldown_until, 1060.0)
        self.now = 2000.0  # cooldown vencido
        result = self._record("gemini-api", "success")
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        sel = self.gateway.acquire("code")
        self.assertTrue(sel.available)
        result = self.gateway.record_outcome(
            "gemini-api", "success", lease_id=sel.lease_id)
        self.assertEqual(result.status, ProviderStatus.HEALTHY)
        self.assertIsNone(result.cooldown_until)

    def test_transient_cooldown_half_open_rearms_and_recovers(self):
        # #46: transient degrada com cooldown; vencido, acquire é
        # half-open; transient de novo rearma; sucesso reabilita.
        self._register()
        result = self._record("gemini-api", "transient",
                              retry_after_seconds=60)
        self.assertEqual(result.status, ProviderStatus.DEGRADED_LATENCY)
        self.assertEqual(result.cooldown_until, 1060.0)
        self.assertFalse(self.gateway.acquire("code").available)
        self.now = 1061.0
        sel = self.gateway.acquire("code")
        self.assertTrue(sel.available)
        result = self.gateway.record_outcome(
            "gemini-api", "transient", lease_id=sel.lease_id,
            retry_after_seconds=60)
        self.assertEqual(result.cooldown_until, 1121.0)
        self.now = 1122.0
        sel = self.gateway.acquire("code")
        result = self.gateway.record_outcome(
            "gemini-api", "success", lease_id=sel.lease_id)
        self.assertEqual(result.status, ProviderStatus.HEALTHY)

    def test_half_open_exclusive_no_concurrent_leases(self):
        # Rodada 2: concurrency_limit=4 não autoriza stampede
        # pós-cooldown — um único half-open, atômico entre
        # conexões/processos (BEGIN IMMEDIATE), probe idem.
        import threading
        self._register(concurrency_limit=4)
        self._record("gemini-api", "transient", retry_after_seconds=60)
        self.now = 1061.0
        results, errors = [], []
        barrier = threading.Barrier(8)
        def worker():
            store = Store(self.db)
            try:
                gw = ProviderGateway(store, clock=lambda: self.now)
                barrier.wait(timeout=10)
                results.append(gw.acquire("code"))
            except Exception as exc:  # noqa: BLE001 - coletado p/ assert
                errors.append(exc)
            finally:
                store.close()
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for th in threads: th.start()
        for th in threads: th.join(timeout=30)
        self.assertEqual(errors, [])
        winners = [r for r in results if r.available]
        self.assertEqual(len(winners), 1)
        self.assertEqual(
            self.gateway.get_channel("gemini-api").in_flight, 1)
        # Probe não concorre com half-open em voo.
        with self.assertRaises(GatewayError):
            self.gateway.acquire_probe("gemini-api")
        # Transient do vencedor rearma; próximo half-open só após
        # vencer de novo, e probe em voo bloqueia acquire.
        self.gateway.record_outcome(
            "gemini-api", "transient", lease_id=winners[0].lease_id,
            retry_after_seconds=60)
        self.assertFalse(self.gateway.acquire("code").available)
        self.now = 1122.0
        probe = self.gateway.acquire_probe("gemini-api")
        self.assertFalse(self.gateway.acquire("code").available)
        self.gateway.record_probe_result(probe, success=True)
        self.assertTrue(self.gateway.acquire("code").available)

    def test_stale_results_after_rearm_are_safe(self):
        # Rodada 2: leases da era HEALTHY reportando depois do
        # rearm não reabilitam, não estendem, não crasham; lease é
        # consumida. Auth/quota velhos só apertam (fail-safe).
        self._register(concurrency_limit=4)
        leases = [self.gateway.acquire("code").lease_id
                  for _ in range(4)]
        result = self.gateway.record_outcome(
            "gemini-api", "transient", lease_id=leases[0],
            retry_after_seconds=600)
        self.assertEqual(result.cooldown_until, 1600.0)
        for lease_id, outcome in ((leases[1], "success"),
                                  (leases[2], "transient"),
                                  (leases[3], "timeout")):
            result = self.gateway.record_outcome(
                "gemini-api", outcome, lease_id=lease_id,
                retry_after_seconds=9999)
            self.assertEqual(
                result.status, ProviderStatus.DEGRADED_LATENCY)
            self.assertEqual(result.cooldown_until, 1600.0)
            self.assertFalse(self._lease_exists(lease_id))
        # Chamada nova sob lease antiga após rearm: recusada.
        import uuid as _uuid
        old = _uuid.uuid4().hex
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO provider_leases (lease_id, channel_id, probe,"
            " half_open, breaker_cooldown_until, acquired_at,"
            " expires_at) VALUES (?, 'gemini-api', 0, 0, NULL, ?, ?)",
            (old, self.now, self.now + 3600))
        conn.execute(
            "INSERT INTO budget_reservations (lease_id, task_id,"
            " channel_id, reserved_rounds, reserved_requests,"
            " reserved_tokens, created_at)"
            " VALUES (?, 't-stale', 'gemini-api', 0, 1, 0, ?)",
            (old, self.now))
        conn.commit(); conn.close()
        with self.assertRaises(GatewayError):
            self.gateway.authorize_call(old)

    # -- circuit breaker: auth ----------------------------------------

    def test_auth_degrades_without_loop_and_recovers_explicitly(self):
        self._register(channel="web")
        result = self._record("gemini-api", "auth")
        self.assertEqual(result.status, ProviderStatus.DEGRADED_AUTH)
        self.assertTrue(result.notify)
        self.assertIsNone(result.cooldown_until)
        # Sem expiração automática nem probe, por mais que o tempo passe.
        self.now = 10**9
        self.assertIsNone(self.gateway.select("review").channel)
        self.assertEqual(self.gateway.probe_candidates(), [])
        with self.assertRaises(GatewayError):
            self.gateway.acquire_probe("gemini-api")
        # Sucesso velho descartado sem crash: estado preservado e
        # lease consumida (não fica pendurada até expirar).
        result = self._record("gemini-api", "success")
        self.assertEqual(result.status, ProviderStatus.DEGRADED_AUTH)
        self.assertFalse(self._lease_exists(self._last_lease))
        result = self.gateway.recover_auth("gemini-api")
        self.assertEqual(result.status, ProviderStatus.HEALTHY)
        self.assertTrue(self.gateway.select("review").available)

    # -- circuit breaker: latência ------------------------------------

    def test_latency_threshold_degrades_and_probe_recovers(self):
        self._register()
        for _ in range(2):
            result = self._record("gemini-api", "timeout")
            self.assertEqual(result.status, ProviderStatus.HEALTHY)
        self.assertTrue(self.gateway.select("review").available)
        result = self._record("gemini-api", "timeout")
        self.assertEqual(result.status, ProviderStatus.DEGRADED_LATENCY)
        self.assertEqual(result.cooldown_until, 1300.0)
        self.assertIsNone(self.gateway.select("review").channel)
        self.now = 1300.0
        lease = self.gateway.acquire_probe("gemini-api")
        result = self.gateway.record_probe_result(lease, success=True)
        self.assertEqual(result.status, ProviderStatus.HEALTHY)
        channel = self.gateway.get_channel("gemini-api")
        self.assertEqual(channel.consecutive_latency_failures, 0)

    def test_success_resets_latency_failures(self):
        self._register()
        self._record("gemini-api", "timeout")
        self._record("gemini-api", "timeout")
        self._record("gemini-api", "success")
        channel = self.gateway.get_channel("gemini-api")
        self.assertEqual(channel.consecutive_latency_failures, 0)
        self.assertEqual(channel.status, ProviderStatus.HEALTHY)

    def test_timeout_does_not_shorten_quota_cooldown(self):
        self._register()
        self._record("gemini-api", "quota",
                                    retry_after_seconds=3600)
        for _ in range(3):
            result = self._record("gemini-api", "timeout")
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(result.cooldown_until, 4600.0)

    # -- disable/enable ------------------------------------------------

    def test_disable_enable_restores_previous_state(self):
        self._register()
        self._record("gemini-api", "quota",
                                    retry_after_seconds=600)
        result = self.gateway.set_disabled("gemini-api", True)
        self.assertEqual(result.status, ProviderStatus.DISABLED)
        result = self._record("gemini-api", "success")
        self.assertEqual(result.status, ProviderStatus.DISABLED)
        result = self.gateway.set_disabled("gemini-api", False)
        # Alternar o kill-switch não fura o cooldown.
        self.assertEqual(result.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(result.cooldown_until, 1600.0)
        with self.assertRaises(GatewayError):
            self.gateway.set_disabled("gemini-api", False)

    # -- validação numérica -------------------------------------------

    def test_nan_inf_and_bad_numbers_rejected(self):
        self._register()
        for bad in (math.nan, math.inf, -math.inf, -1, "60", True):
            with self.assertRaises(GatewayError, msg=repr(bad)):
                self._record(
                    "gemini-api", "quota", retry_after_seconds=bad
                )
        with self.assertRaises(GatewayError):
            self.gateway.acquire("review", lease_ttl_seconds=math.nan)
        with self.assertRaises(GatewayError):
            ProviderGateway(self.store, default_quota_cooldown_seconds=math.inf)
        with self.assertRaises(GatewayError):
            self.gateway.select("review", now=math.nan)
        # Nada mudou com as tentativas inválidas.
        self.assertEqual(
            self.gateway.get_channel("gemini-api").status,
            ProviderStatus.HEALTHY,
        )

    def test_unknown_channel_and_outcome_rejected(self):
        with self.assertRaises(GatewayError):
            self._record("nope", "success")
        self._register()
        with self.assertRaises(GatewayError):
            self._record("gemini-api", "explodiu")
        with self.assertRaises(GatewayError):
            self.gateway.record_probe_result("lease-x", success=True)

    def test_record_outcome_releases_lease_atomically(self):
        self._register()
        acquired = self.gateway.acquire("review")
        self._record(
            "gemini-api", "success", lease_id=acquired.lease_id
        )
        self.assertEqual(self.gateway.get_channel("gemini-api").in_flight, 0)
        with self.assertRaises(GatewayError):
            self._record(
                "gemini-api", "success", lease_id=acquired.lease_id
            )

    # -- orçamento por tarefa -----------------------------------------

    def _task(self, task_id="t1"):
        self.store.create_task(task_id, run_id=f"{task_id}-create")

    def test_budget_ceilings_all_or_nothing(self):
        self._task()
        budget = self.gateway.set_budget(
            "t1", max_rounds=3, max_requests=10, max_tokens=1000
        )
        self.assertEqual(budget.remaining["requests"], 10)
        self.gateway.consume_budget("t1", rounds=1, requests=4, tokens=400)
        with self.assertRaises(BudgetExceeded):
            self.gateway.consume_budget("t1", requests=7)
        # Nada do consumo recusado entrou.
        budget = self.gateway.get_budget("t1")
        self.assertEqual(budget.used_requests, 4)
        with self.assertRaises(BudgetExceeded):
            self.gateway.consume_budget("t1", tokens=601)
        budget = self.gateway.consume_budget("t1", tokens=600)
        self.assertEqual(budget.remaining["tokens"], 0)

    def test_budget_fail_closed_without_budget_or_task(self):
        self._task()
        with self.assertRaises(GatewayError):
            self.gateway.consume_budget("t1", requests=1)
        with self.assertRaises(GatewayError):
            self.gateway.set_budget(
                "nope", max_rounds=1, max_requests=1, max_tokens=1
            )
        for bad in (-1, 1.5, True, "3", math.nan):
            with self.assertRaises(GatewayError, msg=repr(bad)):
                self.gateway.set_budget(
                    "t1", max_rounds=bad, max_requests=1, max_tokens=1
                )

    def test_budget_cannot_shrink_below_used(self):
        self._task()
        self.gateway.set_budget("t1", max_rounds=3, max_requests=10,
                                max_tokens=100)
        self.gateway.consume_budget("t1", requests=8)
        with self.assertRaises(GatewayError):
            self.gateway.set_budget("t1", max_rounds=3, max_requests=5,
                                    max_tokens=100)
        budget = self.gateway.set_budget("t1", max_rounds=3, max_requests=8,
                                         max_tokens=100)
        self.assertEqual(budget.remaining["requests"], 0)

    def test_acquire_consumes_budget_atomically(self):
        self._two_families()
        self._task()
        self.gateway.set_budget("t1", max_rounds=3, max_requests=1,
                                max_tokens=100)
        acquired = self.gateway.acquire(
            "review", for_review=True, author_family="anthropic",
            task_id="t1", cost_tokens=50,
        )
        self.assertTrue(acquired.available)
        self.assertEqual(self.gateway.get_budget("t1").used_requests, 1)
        self.gateway.release(acquired.lease_id)
        # Sem orçamento restante: recusa sem reservar lease.
        with self.assertRaises(BudgetExceeded):
            self.gateway.acquire(
                "review", for_review=True, author_family="anthropic",
                task_id="t1",
            )
        self.assertEqual(
            self.gateway.get_channel("gemini-api").in_flight, 0
        )

    def test_acquire_with_task_requires_request_cost(self):
        self._register()
        self._task()
        self.gateway.set_budget("t1", max_rounds=3, max_requests=10,
                                max_tokens=100)
        with self.assertRaises(GatewayError):
            self.gateway.acquire("review", task_id="t1", cost_requests=0)
        self.assertEqual(self.gateway.get_budget("t1").used_requests, 0)
        kinds = [e["kind"] for e in self.store.events("t1")]
        self.assertIn("budget_set", kinds)

    def test_acquire_without_channel_consumes_nothing(self):
        self._register("claude-web", family="anthropic", provider="anthropic",
                       model="claude", channel="web",
                       capabilities=("review",))
        self._task()
        self.gateway.set_budget("t1", max_rounds=3, max_requests=10,
                                max_tokens=100)
        acquired = self.gateway.acquire(
            "review", for_review=True, author_family="anthropic",
            task_id="t1",
        )
        self.assertEqual(acquired.waiting_state, TaskState.WAITING_REVIEWER)
        self.assertEqual(self.gateway.get_budget("t1").used_requests, 0)

    # -- persistência / migração --------------------------------------

    def test_state_persists_across_reopen(self):
        self._two_families()
        self._task()
        self.gateway.set_budget("t1", max_rounds=3, max_requests=10,
                                max_tokens=100)
        self.gateway.consume_budget("t1", requests=3)
        self._record("gemini-api", "quota",
                                    retry_after_seconds=600)
        self.store.close()
        self.store = Store(self.db)
        self.gateway = ProviderGateway(self.store, clock=lambda: self.now)
        channel = self.gateway.get_channel("gemini-api")
        self.assertEqual(channel.status, ProviderStatus.COOLDOWN_QUOTA)
        self.assertEqual(channel.cooldown_until, 1600.0)
        self.assertEqual(self.gateway.get_budget("t1").used_requests, 3)
        kinds = [e["kind"] for e in self.gateway.events("gemini-api")]
        self.assertIn("outcome_quota", kinds)

    def test_provider_events_append_only(self):
        self._register()
        conn = sqlite3.connect(self.db)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("UPDATE provider_events SET kind = 'x'")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM provider_events")
        conn.close()

    def test_migration_v1_to_v2_preserves_tasks(self):
        self._task()
        self.store.close()
        conn = sqlite3.connect(self.db)
        for table in ("provider_leases", "provider_events",
                      "provider_state", "task_budgets"):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute(
            "UPDATE schema_meta SET value = '1' WHERE key = 'schema_version'"
        )
        conn.commit()
        conn.close()
        self.store = Store(self.db)
        self.assertEqual(self.store.schema_version, 9)
        self.assertIsNotNone(self.store.get_task("t1"))
        self.gateway = ProviderGateway(self.store, clock=lambda: self.now)
        self._register()
        self.assertTrue(self.gateway.select("review").available)


if __name__ == "__main__":
    unittest.main()
