import copy
import sqlite3
import tempfile
import unittest
from pathlib import Path

import yaml

from orchestrator.profile import ProfileError, load_profile, main, parse_profile
from orchestrator.providers import ProviderGateway
from orchestrator.store import Store


def base():
    with open("orchestrator.yml", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


class ProfileTest(unittest.TestCase):
    def test_repo_profile_loads(self):
        p = load_profile("orchestrator.yml")
        self.assertEqual(p.repository, "rafatrinity/ai-orchestrator")
        self.assertEqual(p.required_checks, ("verify",))
        self.assertEqual(p.autonomy_current, "human_merge_authorization")
        self.assertEqual(p.escalate_categories, ())
        self.assertEqual(p.max_review_rounds, 5)

    def test_invalid_profiles_fail_closed_naming_field(self):
        cases = []
        def mut(fn):
            d = copy.deepcopy(base()); fn(d); cases.append(d)
        mut(lambda d: d.pop("verify"))
        mut(lambda d: d.update(schema_version=2))
        mut(lambda d: d.update(schema_version=True))
        mut(lambda d: d.update(unknown_key=1))
        mut(lambda d: d["verify"].update(required_check=["verify"]))  # typo
        mut(lambda d: d["verify"].update(required_checks=[]))
        mut(lambda d: d["verify"].update(required_checks=["verify", "verify"]))
        mut(lambda d: d["verify"].update(required_checks="verify"))
        mut(lambda d: d["process"].update(max_review_rounds=6))
        mut(lambda d: d["process"].update(max_review_rounds=True))
        mut(lambda d: d["process"].update(cross_family_review="optional"))
        mut(lambda d: d["process"].update(family_allowlist=["inventada"]))
        mut(lambda d: d["providers"].update(default_quota_cooldown_seconds=-1))
        mut(lambda d: d["providers"].update(latency_cooldown_seconds=float("nan")))
        mut(lambda d: d["providers"].update(latency_failure_threshold=0))
        mut(lambda d: d["autonomy"].update(
            current="autonomous_merge_via_gatekeeper_app"))  # sem App
        mut(lambda d: d["autonomy"].update(escalate_categories=["Pagamento"]))
        mut(lambda d: d["autonomy"].update(
            escalate_categories=["pagamento", "pagamento"]))
        mut(lambda d: d["cron"].update(invents_work=True))
        mut(lambda d: d["cron"].update(round_table_triggers=["diario"]))
        mut(lambda d: d["stack"].update(runtime=3.12))
        mut(lambda d: d.update(repository="sem-barra"))
        mut(lambda d: d["tools"].update(allowed=["shell livre"]))
        # REV-002: tipo errado é ProfileError nomeado, nunca TypeError.
        mut(lambda d: d.update(schema_version=1.0))
        mut(lambda d: d["autonomy"].update(target=[]))
        mut(lambda d: d["cron"].update(mode={}))
        mut(lambda d: d["verify"].update({1: "x", "z": "y"}))
        mut(lambda d: d["providers"].update(
            default_quota_cooldown_seconds=10 ** 400))
        # REV-003: vírgula/quebra em check quebraria o transporte.
        mut(lambda d: d["verify"].update(required_checks=["a,b"]))
        mut(lambda d: d["verify"].update(required_checks=["a\nb"]))
        # REV-006: repository fora do formato owner/repo do GitHub.
        for repo in ("../..", "./repo", "owner/..", "owner/repo.",
                     "owner/repo.git", "-owner/repo", "owner-/repo",
                     "owner//repo", "owner/repo/extra"):
            mut(lambda d, r=repo: d.update(repository=r))
        for data in cases:
            with self.assertRaises(ProfileError, msg=str(data)[:80]):
                parse_profile(data)

    def test_error_names_field_and_value(self):
        d = base(); d["verify"]["required_checks"] = []
        with self.assertRaises(ProfileError) as ctx:
            parse_profile(d)
        self.assertIn("verify.required_checks", str(ctx.exception))

    def test_escalate_categories_validated_and_kept(self):
        d = base(); d["autonomy"]["escalate_categories"] = ["pagamento", "auth"]
        self.assertEqual(parse_profile(d).escalate_categories,
                         ("pagamento", "auth"))

    def test_cli_rejects_invalid_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "orchestrator.yml"
            path.write_text("schema_version: 1\n", encoding="utf-8")
            self.assertEqual(main([str(path)]), 1)
            self.assertEqual(main([str(Path(tmp) / "nada.yml")]), 1)

    def test_gateway_defaults_come_from_profile(self):
        d = base()
        d["providers"].update(default_quota_cooldown_seconds=60,
                              default_lease_ttl_seconds=30)
        profile = parse_profile(d)
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "s.sqlite3")
            gw = ProviderGateway.from_profile(store, profile,
                                              clock=lambda: 1000.0)
            gw.register_channel("a-api", provider="a", model="gemini",
                                channel="api", family="google",
                                capabilities=["review"])
            selection = gw.acquire("review")
            conn = sqlite3.connect(Path(tmp) / "s.sqlite3")
            expiry = conn.execute(
                "SELECT expires_at FROM provider_leases WHERE lease_id = ?",
                (selection.lease_id,)).fetchone()[0]
            conn.close()
            self.assertEqual(expiry, 1030.0)
            gw.record_outcome("a-api", "quota", lease_id=selection.lease_id)
            self.assertEqual(gw.get_channel("a-api").cooldown_until, 1060.0)
            store.close()


if __name__ == "__main__":
    unittest.main()
