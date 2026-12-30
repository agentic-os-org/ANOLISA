"""Regression tests for clawhub wrapper HOME and option value handling."""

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


def run_wrapper_env(
    root: Path,
    bash: str,
    *args: str,
    env_overrides: dict[str, str] | None = None,
    remove_home: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    log = root / "clawhub.log"
    log.unlink(missing_ok=True)
    clawhub = bindir / "clawhub"
    clawhub.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$CLAWHUB_LOG"\n',
        encoding="utf-8",
    )
    clawhub.chmod(0o755)
    env = {
        "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
        "HOME": str(root),
        "CLAWHUB_LOG": str(log),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    if env_overrides:
        env.update(env_overrides)
    if remove_home:
        env.pop("HOME", None)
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


class ClawhubHomeAndValueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_help_and_auth_commands_work_without_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for args in (("--help",), ("-V",), ("login", "--token", "clh_x")):
                with self.subTest(args=args):
                    proc, calls = run_wrapper_env(
                        root, self.bash, *args, remove_home=True
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(calls, [" ".join(args)])

    @unittest.skipIf(os.name == "nt", "MSYS may synthesize HOME for a Windows process")
    def test_skill_command_without_home_reports_configuration_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper_env(root, self.bash, "list", remove_home=True)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("HOME is not set", proc.stderr)
        self.assertNotIn("unbound variable", proc.stderr)
        self.assertEqual(calls, [])

    def test_skill_command_without_home_uses_explicit_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper_env(
                root,
                self.bash,
                "list",
                remove_home=True,
                env_overrides={"CLAWHUB_DIR": "/custom/skills"},
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            ["list --dir /custom/skills --registry https://cn.clawhub-mirror.com"],
        )

    @unittest.skipIf(os.name == "nt", "MSYS rewrites a blank HOME for a Windows process")
    def test_blank_home_is_rejected(self) -> None:
        for home in ("", "   "):
            with self.subTest(home=repr(home)), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                proc, calls = run_wrapper_env(
                    root, self.bash, "list", env_overrides={"HOME": home}
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("HOME is not set", proc.stderr)
                self.assertEqual(calls, [])

    def test_equals_form_rejects_dash_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for option in ("--dir", "--registry", "--workdir", "--site"):
                with self.subTest(option=option):
                    proc, calls = run_wrapper_env(
                        root, self.bash, "search", "demo", f"{option}=-bad"
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertEqual(
                        proc.stderr.strip(), f"missing value for {option}"
                    )
                    self.assertEqual(calls, [])

    @unittest.skipIf(os.name == "nt", "MSYS strips control characters from argv")
    def test_control_characters_in_values_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cases = (
                ("search", "demo", "--dir=/tmp/a\nb"),
                ("search", "demo", "--registry=https://example\n.test"),
                ("search", "demo", "--workdir", "/tmp/a\tb"),
                ("search", "demo", "--site", "https://example.test\n"),
            )
            for args in cases:
                with self.subTest(args=args):
                    proc, calls = run_wrapper_env(root, self.bash, *args)
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn("must not contain control characters", proc.stderr)
                    self.assertEqual(calls, [])

    def test_control_characters_in_environment_values_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for env_overrides in (
                {"CLAWHUB_DIR": "/tmp/a\nb"},
                {"CLAWHUB_REGISTRY": "https://example.test\n"},
            ):
                with self.subTest(env=env_overrides):
                    proc, calls = run_wrapper_env(
                        root, self.bash, "list", env_overrides=env_overrides
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn("must not contain control characters", proc.stderr)
                    self.assertEqual(calls, [])

    @unittest.skipIf(os.name == "nt", "MSYS may synthesize HOME for a Windows process")
    def test_explicit_dir_without_home_is_forwarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper_env(
                root,
                self.bash,
                "--dir",
                "/custom/skills",
                "list",
                remove_home=True,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            ["--dir /custom/skills list --registry https://cn.clawhub-mirror.com"],
        )

    def test_plain_values_are_forwarded_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper_env(
                root,
                self.bash,
                "search",
                "demo",
                "--dir=/custom/skills",
                "--registry=https://example.test",
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            [
                "search demo --dir=/custom/skills "
                "--registry=https://example.test"
            ],
        )


if __name__ == "__main__":
    unittest.main()
