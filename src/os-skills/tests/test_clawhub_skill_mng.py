#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the clawhub wrapper and documented flags."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_DIR = Path(__file__).resolve().parents[1] / "others" / "clawhub-skill-mng"
SCRIPT = SKILL_DIR / "scripts" / "clawhub.sh"
SKILL = SKILL_DIR / "SKILL.md"
REFERENCE = SKILL_DIR / "references" / "command-reference.md"


def wrapper_command(bash: str, *args: str) -> list[str]:
    if os.name == "posix":
        return [str(SCRIPT), *args]
    return [bash, str(SCRIPT), *args]


def run_wrapper(
    root: Path,
    bash: str,
    *args: str,
    env_overrides: dict[str, str] | None = None,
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
    proc = subprocess.run(
        wrapper_command(bash, *args),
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


class TestClawhubSkillMng(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest(f"missing script: {SCRIPT}")
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_script_is_executable(self) -> None:
        if os.name == "posix":
            mode = SCRIPT.stat().st_mode
            self.assertTrue(
                mode & stat.S_IXUSR,
                f"script is not executable: {oct(mode)}",
            )
        git = shutil.which("git")
        if git and (REPO_ROOT / ".git").exists():
            proc = subprocess.run(
                [
                    git,
                    "ls-files",
                    "-s",
                    "--",
                    str(SCRIPT.relative_to(REPO_ROOT)),
                ],
                cwd=str(REPO_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                self.assertTrue(
                    proc.stdout.startswith("100755 "),
                    f"script must be committed as 100755: {proc.stdout.strip()}",
                )

    def test_skill_commands_get_dir_and_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for args in (
                ("search", "demo"),
                ("uninstall", "demo", "--yes"),
                ("list",),
                ("update", "--force"),
            ):
                proc, calls = run_wrapper(root, self.bash, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(calls), 1)
                self.assertIn("--dir", calls[0])
                self.assertIn("--registry", calls[0])
                self.assertIn("https://cn.clawhub-mirror.com", calls[0])

    def test_auth_and_version_commands_do_not_get_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for args in (
                ("login", "--token", "clh_x"),
                ("logout",),
                ("whoami",),
                ("-V",),
                ("--version",),
                ("--cli-version",),
                ("-h",),
                ("--help",),
                ("help",),
            ):
                proc, calls = run_wrapper(root, self.bash, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(len(calls), 1)
                self.assertNotIn("--dir", calls[0])
                self.assertNotIn("--registry", calls[0])

    def test_commands_without_trailing_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for args, expect_flags in ((("list",), True), (("whoami",), False)):
                proc, calls = run_wrapper(root, self.bash, *args)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertNotIn("unbound variable", proc.stderr)
                self.assertEqual(len(calls), 1)
                if expect_flags:
                    self.assertIn("--dir", calls[0])
                    self.assertIn("--registry", calls[0])
                else:
                    self.assertNotIn("--dir", calls[0])
                    self.assertNotIn("--registry", calls[0])

    def test_empty_array_expansions_are_guarded(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        for match in re.finditer(r"\$\{args\[@\][^}]*\}", text):
            self.assertIn(
                "+",
                match.group(0),
                f"unguarded empty-array expansion: {match.group(0)}",
            )

    def test_env_overrides_are_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(
                root,
                self.bash,
                "list",
                env_overrides={
                    "CLAWHUB_DIR": "/custom/skills",
                    "CLAWHUB_REGISTRY": "https://registry.example.test",
                },
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(calls), 1)
        self.assertIn("--dir /custom/skills", calls[0])
        self.assertIn("--registry https://registry.example.test", calls[0])
        self.assertNotIn("cn.clawhub-mirror.com", calls[0])

    def test_existing_flags_are_not_duplicated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = run_wrapper(
                Path(tmp).resolve(),
                self.bash,
                "search",
                "demo",
                "--dir",
                "/tmp/skills",
                "--registry=https://example.test",
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(calls[0].count("--dir"), 1)
        self.assertEqual(calls[0].count("--registry"), 1)
        self.assertIn("/tmp/skills", calls[0])
        self.assertIn("https://example.test", calls[0])

    def test_missing_command_returns_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = run_wrapper(Path(tmp).resolve(), self.bash)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("Usage:", proc.stderr)
        self.assertEqual(calls, [])

    def test_docs_include_required_flags(self) -> None:
        skill = SKILL.read_text(encoding="utf-8")
        reference = REFERENCE.read_text(encoding="utf-8")
        self.assertIn(
            "clawhub uninstall <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com --yes",
            skill,
        )
        self.assertIn(
            "clawhub list --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com",
            skill,
        )
        self.assertIn("./scripts/clawhub.sh search", skill)
        self.assertIn(
            "clawhub uninstall <slug> --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com --yes",
            reference,
        )
        self.assertIn(
            "clawhub list --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com",
            reference,
        )
        self.assertIn(
            "clawhub update --force --dir ~/.copilot-shell/skills --registry https://cn.clawhub-mirror.com",
            reference,
        )
        self.assertIn("clawhub logout", reference)
        self.assertIn("clawhub --cli-version", reference)
        self.assertIn("./scripts/clawhub.sh", reference)


if __name__ == "__main__":
    unittest.main()
