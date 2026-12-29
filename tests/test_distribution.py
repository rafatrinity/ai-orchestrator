"""Distribuição (issue #20): pyproject/entrypoints/pins coerentes.

Estes testes travam o contrato de distribuição sem rede: versão do
pacote == ``orchestrator.__version__``, entrypoints apontam para
callables reais, dependência pinada exata e CI sem action por tag
móvel nem ``pip install`` solto. A instalação limpa de verdade é
``scripts/test-clean-install.sh`` (venv novo), rodado no CI.
"""

import io
import re
import shlex
import sys
import tomllib
import unittest
from contextlib import redirect_stdout
from importlib import import_module
from pathlib import Path
from unittest import mock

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
            {"ai-orchestrator-review-gate", "ai-orchestrator-profile",
             "ai-orchestrator-mission"})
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

    def test_license_is_gpl3_as_decided(self):
        # Issue #20: Rafael decidiu GPL-3.0 em 2026-12-29. Arquivo,
        # pyproject e README precisam concordar; sem declaração
        # "or later", o identificador preciso é GPL-3.0-only.
        project = _pyproject()["project"]
        self.assertEqual(project["license"], {"text": "GPL-3.0-only"})
        self.assertIn(
            "License :: OSI Approved :: "
            "GNU General Public License v3 (GPLv3)",
            project["classifiers"])
        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("GNU GENERAL PUBLIC LICENSE", license_text)
        self.assertIn("Version 3, 29 June 2007", license_text)
        # Texto oficial completo, não um resumo: preamble, termos e
        # o apêndice de como aplicar estão todos presentes.
        self.assertIn("END OF TERMS AND CONDITIONS", license_text)
        self.assertIn("How to Apply These Terms to Your New Programs",
                      license_text)
        self.assertGreater(len(license_text), 30000)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Licença: GPL-3.0", readme)
        self.assertNotIn("decisão pendente", readme)

    def test_ci_actions_pinned_by_sha_and_no_loose_pip(self):
        ci = (ROOT / ".github/workflows/ci.yml").read_text(
            encoding="utf-8")
        uses = re.findall(r"uses:\s*(\S+)", ci)
        self.assertTrue(uses)
        for use in uses:
            self.assertRegex(use, r"^[^@]+@[0-9a-f]{40}$", use)
        # Todo `pip install` do CI, por regex, só instala o pacote
        # local (`.`/`.[dev]`, deps pinadas no pyproject) — nenhum
        # nome de pacote solto, com ou sem flag/quotes no meio.
        installs = re.findall(r"pip\s+install\s+([^\n]+)", ci)
        self.assertGreaterEqual(len(installs), 2)
        for args in installs:
            targets = [tok for tok in shlex.split(args)
                       if not tok.startswith("-")]
            self.assertEqual(len(targets), 1, args)
            self.assertIn(targets[0], {".", ".[dev]"}, args)
        self.assertIn("test-clean-install.sh", ci)

    def test_profile_usage_reflects_invocation_not_fixed_prog(self):
        # Sem prog= fixo: via entrypoint o usage mostra o nome do
        # entrypoint, não "orchestrator.profile".
        from orchestrator.profile import main
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["ai-orchestrator-profile"]), \
                redirect_stdout(out), \
                self.assertRaises(SystemExit) as ctx:
            main(["--help"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertIn("usage: ai-orchestrator-profile", out.getvalue())

    def test_clean_install_honors_python_env_and_ci_passes_it(self):
        script = (ROOT / "scripts/test-clean-install.sh").read_text(
            encoding="utf-8")
        self.assertIn('PYTHON="${PYTHON:-python3}"', script)
        self.assertIn('"$PYTHON" -m venv', script)
        self.assertNotRegex(script, r"(?m)^python3 -m venv")
        ci = (ROOT / ".github/workflows/ci.yml").read_text(
            encoding="utf-8")
        self.assertRegex(
            ci, r"Clean install[^\n]*\n\s+env:\n(?:\s+#.*\n)*"
                r"\s+PYTHON: python\n\s+run: \./scripts/test-clean-install\.sh")

    def test_coverage_is_report_not_gate(self):
        report = _pyproject()["tool"]["coverage"]["report"]
        self.assertNotIn("fail_under", report)


if __name__ == "__main__":
    unittest.main()
