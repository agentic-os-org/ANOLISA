"""setup_env.py must reject --check together with --force."""

import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "others"
    / "anolisa-guide"
    / "scripts"
    / "setup_env.py"
)


class SetupEnvCheckForceTest(unittest.TestCase):
    def run_setup(self, args):
        import os
        import tempfile

        env = dict(os.environ)
        with tempfile.TemporaryDirectory() as home:
            env["HOME"] = home
            return subprocess.run(
                [sys.executable, "-I", "-B", str(SCRIPT), *args],
                env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )

    def test_check_and_force_together_are_rejected(self):
        for args in (["--check", "--force"], ["--force", "--check"]):
            with self.subTest(args=args):
                result = self.run_setup(args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("--check and --force cannot be used together", result.stderr)
                self.assertNotIn("NOT_READY", result.stdout)
                self.assertNotIn(".venv", result.stdout)

    def test_check_alone_still_reports_status(self):
        result = self.run_setup(["--check"])
        self.assertIn(result.returncode, (0, 1), result.stderr)
        self.assertTrue(
            result.stdout.strip() == "NOT_READY" or result.stdout.strip().endswith("python"),
            result.stdout,
        )

    def test_unknown_option_still_rejected(self):
        result = self.run_setup(["--definitely-not-a-flag"])
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments", result.stderr)

    def test_help_still_lists_both_flags(self):
        result = self.run_setup(["--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--check", result.stdout)
        self.assertIn("--force", result.stdout)

    def test_combined_flags_do_not_print_a_venv_path(self):
        result = self.run_setup(["--check", "--force"])
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("cannot be used together", result.stderr)

    def test_force_alone_is_not_rejected_as_a_flag_conflict(self):
        result = self.run_setup(["--force"])
        self.assertNotIn("cannot be used together", result.stderr)
        self.assertNotEqual(result.returncode, 2)

    def test_repeated_check_flag_is_still_only_a_check(self):
        result = self.run_setup(["--check", "--check"])
        self.assertIn(result.returncode, (0, 1), result.stderr)
        self.assertNotIn("cannot be used together", result.stderr)

    def test_conflict_message_names_both_flags(self):
        result = self.run_setup(["--force", "--check"])
        self.assertIn("--check", result.stderr)
        self.assertIn("--force", result.stderr)

    def test_conflict_exit_is_usage_error_not_not_ready(self):
        result = self.run_setup(["--check", "--force"])
        self.assertEqual(result.returncode, 2)
        self.assertNotEqual(result.stdout.strip(), "NOT_READY")

    def test_check_alone_does_not_mention_force_conflict(self):
        result = self.run_setup(["--check"])
        self.assertNotIn("cannot be used together", result.stderr)
        self.assertNotIn("cannot be used together", result.stdout)

    def test_help_does_not_treat_flags_as_conflicting(self):
        result = self.run_setup(["--help"])
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("cannot be used together", result.stdout)

    def test_unknown_option_message_is_not_the_conflict_message(self):
        result = self.run_setup(["--check", "--definitely-not-a-flag"])
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments", result.stderr)
        self.assertNotIn("cannot be used together", result.stderr)

    def test_conflict_is_reported_on_stderr_only(self):
        result = self.run_setup(["--check", "--force"])
        self.assertEqual(result.stdout, "")
        self.assertIn("setup_env.py: error:", result.stderr)

    def test_force_then_check_matches_check_then_force(self):
        first = self.run_setup(["--check", "--force"])
        second = self.run_setup(["--force", "--check"])
        self.assertEqual(first.returncode, second.returncode)
        self.assertEqual(first.stderr, second.stderr)

    def test_check_status_is_unchanged_when_force_is_absent(self):
        alone = self.run_setup(["--check"])
        repeated = self.run_setup(["--check", "--check"])
        self.assertEqual(alone.returncode, repeated.returncode)
        self.assertEqual(alone.stdout, repeated.stdout)

    def test_short_help_lists_check_and_force(self):
        result = self.run_setup(["-h"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--check", result.stdout)
        self.assertIn("--force", result.stdout)

    def test_conflict_does_not_claim_the_environment_is_ready(self):
        result = self.run_setup(["--force", "--check"])
        self.assertNotIn("虚拟环境已就绪", result.stdout)
        self.assertNotIn("NOT_READY", result.stdout)

    def test_conflict_with_equals_style_is_not_accepted(self):
        result = self.run_setup(["--check=1", "--force"])
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("cannot be used together", result.stderr)

    def test_help_mentions_force_rebuild(self):
        result = self.run_setup(["--help"])
        self.assertIn("强制重建", result.stdout)
        self.assertIn("仅检查状态", result.stdout)

    def test_conflict_message_is_stable_across_repeated_runs(self):
        first = self.run_setup(["--check", "--force"])
        second = self.run_setup(["--check", "--force"])
        self.assertEqual(first.returncode, 2)
        self.assertEqual(first.stderr, second.stderr)
        self.assertEqual(first.stdout, second.stdout)

    def test_conflict_does_not_print_a_python_traceback(self):
        result = self.run_setup(["--check", "--force"])
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Traceback", result.stdout)


if __name__ == "__main__":
    unittest.main()
