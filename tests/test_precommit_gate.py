"""Regression tests for pre-commit hook gate wiring and dry-run behavior."""

import os
import subprocess
import sys
import unittest
from pathlib import Path


class TestPreCommitGate(unittest.TestCase):
    """Validate pre-commit gate can be verified via dry-run in tests."""

    @classmethod
    def setUpClass(cls):
        cls.repo_root = Path(__file__).resolve().parents[1]

    def test_precommit_script_supports_dry_run(self):
        script_path = self.repo_root / "scripts" / "hooks" / "pre-commit"
        result = subprocess.run(
            [sys.executable, str(script_path), "--dry-run"],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            timeout=60,
        )

        self.assertEqual(
            result.returncode,
            0,
            msg=(
                "pre-commit --dry-run failed\n"
                f"stdout:\n{result.stdout}\n"
                f"stderr:\n{result.stderr}"
            ),
        )
        self.assertIn("PRE-COMMIT DRY RUN", result.stdout)
        self.assertIn("email privacy guard", result.stdout.lower())
        self.assertIn("sensitive data gate", result.stdout.lower())
        self.assertIn("DRY RUN RESULT: PASS", result.stdout)

    def test_git_hook_runner_can_execute_repo_precommit_in_dry_run(self):
        env = os.environ.copy()
        env["PRE_COMMIT_DRY_RUN"] = "1"

        # Force Git to use the repository hook path so this test is independent
        # from local/global hook installation state.
        result = subprocess.run(
            ["git", "-c", "core.hooksPath=scripts/hooks", "hook", "run", "pre-commit"],
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )

        self.assertEqual(
            result.returncode,
            0,
            msg=(
                "git hook run pre-commit dry-run failed\n"
                f"stdout:\n{result.stdout}\n"
                f"stderr:\n{result.stderr}"
            ),
        )
        output = f"{result.stdout}\n{result.stderr}"
        self.assertIn("PRE-COMMIT DRY RUN", output)
        self.assertIn("email privacy guard", output.lower())
        self.assertIn("sensitive data gate", output.lower())
        self.assertIn("DRY RUN RESULT: PASS", output)


def _load_hook():
    import importlib.machinery
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "scripts" / "hooks" / "pre-commit"
    loader = importlib.machinery.SourceFileLoader("kd_precommit_hook", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class TestPreCommitSandbox(unittest.TestCase):
    """kinetic.precommitSandbox: run the suite in Windows Sandbox on exactly the staged content."""

    def setUp(self):
        import tempfile
        self.hook = _load_hook()
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _in_repo(self, func, extra_env=None):
        from unittest.mock import patch
        old = os.getcwd()
        os.chdir(self.repo)
        try:
            with patch.dict(os.environ, {**self.env, **(extra_env or {})}, clear=True):
                return func()
        finally:
            os.chdir(old)

    def _git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def test_enabled_by_config_and_env_overrides(self):
        enabled = self.hook.precommit_sandbox_enabled
        self.assertFalse(self._in_repo(enabled))
        self._git("config", "kinetic.precommitSandbox", "true")
        self.assertTrue(self._in_repo(enabled))
        self.assertFalse(self._in_repo(enabled, {"KINETIC_PRECOMMIT_SANDBOX": "0"}))
        self._git("config", "kinetic.precommitSandbox", "false")
        self.assertTrue(self._in_repo(enabled, {"KINETIC_PRECOMMIT_SANDBOX": "1"}))

    def test_snapshot_is_the_staged_content_not_the_working_tree(self):
        (self.repo / "a.txt").write_text("one\n")
        self._git("add", "a.txt")
        self._git("commit", "-q", "-m", "first")                  # snapshot has HEAD as parent
        (self.repo / "a.txt").write_text("staged\n")
        self._git("add", "a.txt")
        (self.repo / "a.txt").write_text("unstaged edit\n")       # must not be in the snapshot
        (self.repo / "untracked.txt").write_text("x\n")           # must not be in the snapshot
        sha = self._in_repo(self.hook.staged_snapshot)
        self.assertEqual(self._git("rev-parse", f"{sha}^{{tree}}"), self._git("write-tree"))
        self.assertEqual(self._git("show", f"{sha}:a.txt"), "staged")
        self.assertEqual(self._git("rev-parse", f"{sha}^"), self._git("rev-parse", "HEAD"))
        self.assertEqual(self._git("status", "--porcelain"), "MM a.txt\n?? untracked.txt".strip())

    def test_snapshot_in_a_repository_without_commits(self):
        (self.repo / "a.txt").write_text("one\n")
        self._git("add", "a.txt")
        sha = self._in_repo(self.hook.staged_snapshot)
        self.assertEqual(self._git("show", f"{sha}:a.txt"), "one")


if __name__ == "__main__":
    unittest.main()
