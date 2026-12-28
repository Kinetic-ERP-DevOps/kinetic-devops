"""Every Forgejo job takes its runner label from a variable, so a repo can choose its own runners."""
import json
import re
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".forgejo" / "workflows"
FROM_VARIABLE = re.compile(r"\$\{\{ vars\.(RUNNER_[A-Z]+) \|\| '([a-z-]+)' \}\}")
MATRIX = re.compile(r"^\s+distro: \$\{\{ fromJSON\(vars\.RUNNER_TESTS \|\| '(\[.*\])'\) \}\}$", re.MULTILINE)


class TestForgejoRunnerLabels(unittest.TestCase):
    def setUp(self):
        self.files = {p.name: p.read_text(encoding="utf-8") for p in sorted(WORKFLOWS.glob("*.yml"))}

    def test_no_job_has_a_fixed_label(self):
        defaults = {}
        for name, text in self.files.items():
            labels = re.findall(r"^\s+runs-on: (.+?)(?:\s+#.*)?$", text, re.MULTILINE)
            self.assertTrue(labels, name)
            for label in labels:
                if name == "ci-tests.yml" and label == "${{ matrix.distro }}":
                    continue
                match = FROM_VARIABLE.fullmatch(label)
                self.assertIsNotNone(match, f"{name}: runs-on: {label}")
                defaults.setdefault(match.group(1), set()).add(match.group(2))
        self.assertEqual(
            defaults,
            {"RUNNER_DEFAULT": {"alpine"}, "RUNNER_WHEEL": {"fedora-coreos"}, "RUNNER_DOTNET": {"arch"}},
        )

    def test_test_matrix_defaults_to_every_distro(self):
        match = MATRIX.search(self.files["ci-tests.yml"])
        self.assertIsNotNone(match)
        self.assertEqual(json.loads(match.group(1)), ["alpine", "fedora-coreos", "arch"])

    def test_single_runner_jobs_can_be_skipped(self):
        for variable in ("RUNNER_WHEEL", "RUNNER_DOTNET"):
            self.assertRegex(
                self.files["ci-tests.yml"],
                rf"    if: vars\.{variable} != 'none'\n    runs-on: \$\{{\{{ vars\.{variable} \|\|",
            )


if __name__ == "__main__":
    unittest.main()
