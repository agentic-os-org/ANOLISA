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
                ("update", "demo", "--force"),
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
        matches = list(
            re.finditer(r"\$\{#?[A-Za-z_][A-Za-z0-9_]*\[@\][^}]*\}", text)
        )
        self.assertTrue(matches, "expected at least one array expansion")
        for match in matches:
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

    def test_explicit_global_flags_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            expected_dir = f"{root}/.copilot-shell/skills"
            cases = (
                (
                    ("--dir", "/custom", "search", "demo"),
                    "--dir /custom search demo --registry https://cn.clawhub-mirror.com",
                ),
                (
                    ("--dir=/custom", "search", "demo"),
                    "--dir=/custom search demo --registry https://cn.clawhub-mirror.com",
                ),
                (
                    ("--registry", "https://custom.test", "install", "demo"),
                    f"--registry https://custom.test install demo --dir {expected_dir}",
                ),
                (
                    ("--registry=https://custom.test", "install", "demo"),
                    f"--registry=https://custom.test install demo --dir {expected_dir}",
                ),
                (
                    ("list", "--workdir", "/tmp/skill-state"),
                    f"list --workdir /tmp/skill-state --dir {expected_dir} "
                    "--registry https://cn.clawhub-mirror.com",
                ),
            )
            for args, expected in cases:
                with self.subTest(args=args):
                    proc, calls = run_wrapper(root, self.bash, *args)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(calls, [expected])

    def test_leading_global_flags_and_help_skip_injection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            cases = (
                ("--no-input", "login", "--token", "clh_x"),
                ("--workdir", "/tmp", "whoami"),
                ("--site", "https://clawhub.ai", "logout"),
                ("search", "--help"),
                ("install", "-h"),
                ("--no-input",),
                ("--no-input", "--version"),
            )
            for args in cases:
                with self.subTest(args=args):
                    proc, calls = run_wrapper(root, self.bash, *args)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(calls, [" ".join(args)])

    def test_double_dash_inserts_defaults_before_operands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            expected_dir = f"{root}/.copilot-shell/skills"
            cases = (
                (
                    ("search", "--", "--dir"),
                    f"search --dir {expected_dir} --registry https://cn.clawhub-mirror.com -- --dir",
                ),
                (
                    ("search", "--", "-foo"),
                    f"search --dir {expected_dir} --registry https://cn.clawhub-mirror.com -- -foo",
                ),
                (
                    ("--dir", "/custom", "search", "--", "--registry"),
                    "--dir /custom search --registry https://cn.clawhub-mirror.com -- --registry",
                ),
            )
            for args, expected in cases:
                with self.subTest(args=args):
                    proc, calls = run_wrapper(root, self.bash, *args)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(calls, [expected])

    def test_subcommand_version_flag_still_injects_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            expected_dir = f"{root}/.copilot-shell/skills"
            proc, calls = run_wrapper(
                root, self.bash, "inspect", "demo", "--version", "1.2.0"
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            [
                f"inspect demo --version 1.2.0 --dir {expected_dir} "
                "--registry https://cn.clawhub-mirror.com"
            ],
        )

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
        self.assertIn("clawhub logout", reference)
        self.assertIn("clawhub --cli-version", reference)
        self.assertIn("./scripts/clawhub.sh", reference)

    def test_management_examples_share_the_install_workdir(self) -> None:
        commands = {"install", "list", "update", "uninstall"}
        for doc in (SKILL, REFERENCE):
            found = set()
            for line in doc.read_text(encoding="utf-8").splitlines():
                args = line.partition("#")[0].split()
                if len(args) < 2 or args[0] not in {"clawhub", "./scripts/clawhub.sh"}:
                    continue
                if args[1] in commands:
                    found.add(args[1])
                    with self.subTest(doc=doc.name, example=line):
                        self.assertEqual(args.count("--workdir"), 1)
                        self.assertEqual(
                            args[args.index("--workdir") + 1], "~/.copilot-shell"
                        )
            self.assertEqual(found, commands)

    def test_force_update_examples_target_one_skill(self) -> None:
        for doc in (SKILL, REFERENCE):
            with self.subTest(doc=doc.name):
                text = doc.read_text(encoding="utf-8")
                self.assertIn(
                    "clawhub update <slug> --force --dir ~/.copilot-shell/skills "
                    "--registry https://cn.clawhub-mirror.com",
                    text,
                )
                self.assertNotIn("clawhub update --force --dir", text)


if __name__ == "__main__":
    unittest.main()
