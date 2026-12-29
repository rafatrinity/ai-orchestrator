"""Distribuição (issue #20): pyproject/entrypoints/pins coerentes.

Estes testes travam o contrato de distribuição sem rede: versão do
pacote == ``orchestrator.__version__``, entrypoints apontam para
callables reais, dependência pinada exata e CI sem action por tag
móvel nem ``pip install`` solto. A instalação limpa de verdade é
``scripts/test-clean-install.sh`` (venv novo), rodado no CI.
"""

import re
import tomllib
import unittest
from importlib import import_module
from pathlib import Path

import orchestrator

ROOT = Path(__file__).resolve().parent.parent


def _pyproject() -> dict:
    with open(ROOT / "pyproject.toml", "rb") as fh:
        return tomllib.load(fh)


class DistributionTest(unittest.TestCase):
    def test_version_matches_package(self):
        project = _pyproject()["project"]
        self.assertIn("version", project["dynamic"])
        self.assertNotIn("version", project)
        self.assertEqual(
            _pyproject()["tool"]["setuptools"]["dynamic"]["version"],
            {"attr": "orchestrator.__version__"})
        self.assertRegex(orchestrator.__version__, r"^\d+\.\d+\.\d+$")

    def test_entrypoints_are_real_callables(self):
        scripts = _pyproject()["project"]["scripts"]
        self.assertEqual(
            set(scripts),
            {"ai-orchestrator-review-gate", "ai-orchestrator-profile"})
        for target in scripts.values():
            module_name, _, attr = target.partition(":")
            self.assertTrue(callable(getattr(import_module(module_name),
                                             attr)), target)

    def test_dependencies_pinned_exactly(self):
        project = _pyproject()["project"]
        for dep in project["dependencies"]:
            self.assertRegex(dep, r"^[A-Za-z0-9_.-]+==[0-9][^;]*$", dep)
        for dep in project["optional-dependencies"]["dev"]:
            self.assertRegex(dep, r"^[A-Za-z0-9_.-]+==[0-9][^;]*$", dep)
        build = _pyproject()["build-system"]["requires"]
        for dep in build:
            self.assertIn("==", dep)

    def test_no_license_invented_while_decision_pending(self):
        # Issue #20: LICENSE é decisão de Rafael. Enquanto pendente,
        # nem arquivo nem campo `license` podem fingir uma escolha;
        # o README declara a pendência explicitamente.
        self.assertNotIn("license", _pyproject()["project"])
        self.assertFalse((ROOT / "LICENSE").exists())
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("LICENSE: decisão pendente", readme)

    def test_ci_actions_pinned_by_sha_and_no_loose_pip(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text(
            encoding="utf-8")
        uses = re.findall(r"uses:\s*(\S+)", ci)
        self.assertTrue(uses)
        for use in uses:
            self.assertRegex(use, r"^[^@]+@[0-9a-f]{40}$", use)
        self.assertNotIn("pip install --disable-pip-version-check pyyaml",
                         ci)
        self.assertIn("test-clean-install.sh", ci)

    def test_coverage_is_report_not_gate(self):
        report = _pyproject()["tool"]["coverage"]["report"]
        self.assertNotIn("fail_under", report)


if __name__ == "__main__":
    unittest.main()
