# SPDX-License-Identifier: Apache-2.0
"""Regression tests for whitespace-only option values, env defaults, and command tokens in clawhub.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parents[1] / "others" / "clawhub-skill-mng"
SCRIPT = SKILL_DIR / "scripts" / "clawhub.sh"


def _run_wrapper(
    root: Path,
    bash: str,
    *args: str,
    env_overrides: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    log = root / "clawhub.log"
    log.unlink(missing_ok=True)
    fake = bindir / "clawhub"
    fake.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do printf "<%s>" "$a" >> "$CLAWHUB_LOG"; done\n'
        'printf "\\n" >> "$CLAWHUB_LOG"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = {
        "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
        "HOME": str(root),
        "CLAWHUB_LOG": str(log),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    if env_overrides:
        env.update(env_overrides)
    proc = subprocess.run(
        [bash, str(SCRIPT), *args],
        cwd=str(root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return proc, calls


class ClawhubBlankInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_whitespace_only_option_values_are_rejected_in_both_forms(self) -> None:
        for option in ("--dir", "--registry", "--workdir", "--site"):
            for args in (
                ("search", "demo", option, "   "),
                ("search", "demo", f"{option}=   "),
                (option, " ", "list"),
                (f"{option}= ", "list"),
            ):
                with self.subTest(option=option, args=args), tempfile.TemporaryDirectory() as tmp:
                    proc, calls = _run_wrapper(Path(tmp).resolve(), self.bash, *args)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertEqual(proc.stderr.strip(), f"missing value for {option}")
                    self.assertEqual(calls, [])

    def test_whitespace_only_env_defaults_are_rejected_unless_overridden(self) -> None:
        cases = (
            ({"CLAWHUB_DIR": "   "}, "--dir"),
            ({"CLAWHUB_REGISTRY": "   "}, "--registry"),
        )
        for env_overrides, expected_opt in cases:
            with self.subTest(env=env_overrides), tempfile.TemporaryDirectory() as tmp:
                proc, calls = _run_wrapper(
                    Path(tmp).resolve(), self.bash, "list", env_overrides=env_overrides
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(proc.stderr.strip(), f"missing value for {expected_opt}")
                self.assertEqual(calls, [])

        # Explicit CLI flags override blank environment defaults.
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = _run_wrapper(
                Path(tmp).resolve(),
                self.bash,
                "--dir",
                "/custom/skills",
                "--registry",
                "https://example.test",
                "list",
                env_overrides={"CLAWHUB_DIR": "   ", "CLAWHUB_REGISTRY": "   "},
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            ["<--dir></custom/skills><--registry><https://example.test><list>"],
        )

    def test_whitespace_only_command_token_is_rejected_while_post_cmd_spaces_stay(self) -> None:
        for args in (("   ",), ("--dir", "/custom/skills", "   "), ("   ", "search")):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = _run_wrapper(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("Usage:", proc.stderr)
                self.assertEqual(calls, [])

        # Whitespace argument AFTER a valid subcommand must still be forwarded.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = _run_wrapper(
                root,
                self.bash,
                "search",
                "   ",
                "--dir",
                "/tmp/my skills",
                "--registry",
                "https://example.test",
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            ["<search><   ><--dir></tmp/my skills><--registry><https://example.test>"],
        )

    def test_control_char_diagnostic_takes_precedence_over_blank_check(self) -> None:
        for env_overrides in (
            {"CLAWHUB_DIR": " \n "},
            {"CLAWHUB_REGISTRY": "\t"},
        ):
            with self.subTest(env=env_overrides), tempfile.TemporaryDirectory() as tmp:
                proc, calls = _run_wrapper(
                    Path(tmp).resolve(), self.bash, "list", env_overrides=env_overrides
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("must not contain control characters", proc.stderr)
                self.assertEqual(calls, [])

    def test_blank_env_defaults_ignored_for_auth_and_help_but_explicit_flags_checked(
        self,
    ) -> None:
        blank_env = {"CLAWHUB_DIR": "   ", "CLAWHUB_REGISTRY": "   "}
        for args, expected in (
            (("--help",), ["<--help>"]),
            (("login", "--token", "clh_x"), ["<login><--token><clh_x>"]),
        ):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = _run_wrapper(
                    Path(tmp).resolve(), self.bash, *args, env_overrides=blank_env
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(calls, expected)

        for args, expected_opt in (
            (("--dir=   ", "login"), "--dir"),
            (("--registry", "   ", "--help"), "--registry"),
        ):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                proc, calls = _run_wrapper(Path(tmp).resolve(), self.bash, *args)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertEqual(proc.stderr.strip(), f"missing value for {expected_opt}")
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
