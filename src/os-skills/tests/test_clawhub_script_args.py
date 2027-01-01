"""Regression tests for an empty command token in the clawhub wrapper."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_clawhub_skill_mng import SCRIPT, run_wrapper  # noqa: E402


class ClawhubEmptyCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    @staticmethod
    def _env(root: Path) -> dict[str, str]:
        return {
            "CLAWHUB_DIR": str(root / "skills"),
            "CLAWHUB_REGISTRY": "https://registry.example",
        }

    def test_empty_command_token_is_rejected(self) -> None:
        cases = (
            ("leading option and trailing empty operand", lambda root: ("--dir", str(root), "")),
            ("empty token before subcommand", lambda root: ("", "search")),
            ("leading option and empty token before subcommand", lambda root: ("--no-input", "", "search")),
        )
        for label, make_args in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                proc, calls = run_wrapper(
                    root, self.bash, *make_args(root), env_overrides=self._env(root)
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertTrue(proc.stderr.startswith("Usage: clawhub.sh "), proc.stderr)
                self.assertEqual(calls, [])

    def test_empty_argument_after_command_is_forwarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(root, self.bash, "search", "", env_overrides=self._env(root))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            [
                "search  --dir %s --registry https://registry.example"
                % (root / "skills")
            ],
        )


if __name__ == "__main__":
    unittest.main()
