"""The OpenClaw wrapper must report a missing option value without a bash trace."""

import os
import subprocess
import unittest
from pathlib import Path

WRAPPER = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install-openclaw.sh"
)


class WrapperMissingValueTest(unittest.TestCase):
    def run_wrapper(self, args):
        return subprocess.run(
            ["bash", str(WRAPPER), *args],
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )

    def test_missing_apikey_value_is_a_clean_error(self):
        for args in (["--apikey"], ["--apikey", ""]):
            with self.subTest(args=args):
                result = self.run_wrapper(args)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr.strip(), "missing value for --apikey")
                self.assertNotIn("parameter null", result.stderr)
                self.assertNotIn("install-openclaw.sh: line", result.stderr)

    def test_missing_provider_value_is_a_clean_error(self):
        for args in (["--provider"], ["--provider", ""]):
            with self.subTest(args=args):
                result = self.run_wrapper(args)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr.strip(), "missing value for --provider")
                self.assertNotIn("install-openclaw.sh: line", result.stderr)

    def test_equals_form_still_rejects_empty_value(self):
        result = self.run_wrapper(["--apikey="])
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing value for --apikey", result.stderr)
        result = self.run_wrapper(["--provider="])
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing value for --provider", result.stderr)

    def test_present_values_are_still_forwarded(self):
        result = self.run_wrapper(["--apikey", "sk-test", "--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout.lower())

    def test_missing_value_does_not_print_installer_usage(self):
        result = self.run_wrapper(["--provider"])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("usage:", result.stderr.lower())

    def test_apikey_missing_after_other_flags(self):
        result = self.run_wrapper(["--provider", "payg", "--apikey"])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.strip(), "missing value for --apikey")

    def test_provider_missing_after_apikey(self):
        result = self.run_wrapper(["--apikey", "sk-test", "--provider"])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.strip(), "missing value for --provider")

    def test_whitespace_only_separate_value_is_still_forwarded_for_provider(self):
        # A separate whitespace value is trimmed later by append_provider.
        result = self.run_wrapper(["--provider", "   "])
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing value for --provider", result.stderr)
        self.assertNotIn("install-openclaw.sh: line", result.stderr)

    def test_empty_equals_provider_keeps_the_clean_message(self):
        result = self.run_wrapper(["--provider="])
        self.assertEqual(result.stderr.strip(), "missing value for --provider")
        self.assertEqual(result.stdout, "")

    def test_empty_equals_apikey_keeps_the_clean_message(self):
        result = self.run_wrapper(["--apikey="])
        self.assertEqual(result.stderr.strip(), "missing value for --apikey")
        self.assertEqual(result.stdout, "")

    def test_missing_apikey_does_not_start_python_help(self):
        result = self.run_wrapper(["--apikey"])
        self.assertNotIn("usage:", result.stdout.lower())
        self.assertNotIn("Install and configure OpenClaw", result.stdout)

    def test_missing_provider_does_not_start_python_help(self):
        result = self.run_wrapper(["--provider"])
        self.assertNotIn("usage:", result.stdout.lower())
        self.assertEqual(result.stdout, "")

    def test_empty_separate_apikey_matches_missing_apikey(self):
        missing = self.run_wrapper(["--apikey"])
        empty = self.run_wrapper(["--apikey", ""])
        self.assertEqual(missing.returncode, empty.returncode)
        self.assertEqual(missing.stderr, empty.stderr)

    def test_empty_separate_provider_matches_missing_provider(self):
        missing = self.run_wrapper(["--provider"])
        empty = self.run_wrapper(["--provider", ""])
        self.assertEqual(missing.returncode, empty.returncode)
        self.assertEqual(missing.stderr, empty.stderr)

    def test_help_still_reaches_the_python_installer(self):
        result = self.run_wrapper(["--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout.lower())
        self.assertNotIn("missing value", result.stderr)

    def test_missing_apikey_exit_code_is_one(self):
        result = self.run_wrapper(["--apikey"])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")

    def test_missing_provider_exit_code_is_one(self):
        result = self.run_wrapper(["--provider"])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")

    def test_equals_syntax_with_a_value_still_reaches_help(self):
        result = self.run_wrapper(["--apikey=sk-test", "--help"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout.lower())


if __name__ == "__main__":
    unittest.main()
