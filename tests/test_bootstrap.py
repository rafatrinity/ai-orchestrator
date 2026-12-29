import unittest

import yaml

import orchestrator


class BootstrapTest(unittest.TestCase):
    def test_package_imports(self):
        self.assertTrue(orchestrator.__version__)

    def test_profile_is_valid_yaml_with_expected_repo(self):
        with open("orchestrator.yml", encoding="utf-8") as fh:
            profile = yaml.safe_load(fh)
        self.assertEqual(profile["repository"], "rafatrinity/ai-orchestrator")
        self.assertEqual(profile["default_branch"], "main")
        self.assertTrue(profile["cron"]["general_review_on_milestone_resolved"])


if __name__ == "__main__":
    unittest.main()
