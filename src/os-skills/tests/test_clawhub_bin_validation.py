"""Regression tests for clawhub wrapper binary override validation."""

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
C1_NEL = "\u0085"


def write_fake(path: Path, prefix: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\n"
        f'printf "{prefix}%s\\n" "$*" >> "$CLAWHUB_LOG"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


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
    write_fake(bindir / "clawhub")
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
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return proc, calls


class ClawhubBinaryOverrideTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_blank_bin_reports_configuration_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(
                root,
                self.bash,
                "list",
                env_overrides={"CLAWHUB_BIN": "   "},
            )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("CLAWHUB_BIN must not be blank", proc.stderr)
        self.assertEqual(calls, [])

    def test_blank_bin_blocks_help_and_auth_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for args in (("--help",), ("login",), ("-V",)):
                with self.subTest(args=args):
                    proc, calls = run_wrapper(
                        root,
                        self.bash,
                        *args,
                        env_overrides={"CLAWHUB_BIN": "   "},
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn("CLAWHUB_BIN must not be blank", proc.stderr)
                    self.assertEqual(calls, [])

    def test_control_characters_in_bin_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for value in ("bad\nbin", "/tmp/\tbin", f"/tmp/{C1_NEL}/bin"):
                with self.subTest(value=value):
                    proc, calls = run_wrapper(
                        root,
                        self.bash,
                        "list",
                        env_overrides={"CLAWHUB_BIN": value},
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn(
                        "CLAWHUB_BIN must not contain control characters",
                        proc.stderr,
                    )
                    self.assertEqual(calls, [])

    def test_empty_bin_uses_default_clawhub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(
                root,
                self.bash,
                "list",
                env_overrides={"CLAWHUB_BIN": ""},
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith("list --dir "), calls)
        self.assertTrue(
            calls[0].endswith(
                "/.copilot-shell/skills --registry https://cn.clawhub-mirror.com"
            ),
            calls,
        )

    def test_valid_bin_with_spaces_is_invoked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            custom = root / "bin with space" / "clawhub-cli"
            write_fake(custom, prefix="CUSTOM:")
            proc, calls = run_wrapper(
                root,
                self.bash,
                "list",
                env_overrides={"CLAWHUB_BIN": custom.as_posix()},
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith("CUSTOM:list --dir "), calls)
        self.assertTrue(
            calls[0].endswith(
                "/.copilot-shell/skills --registry https://cn.clawhub-mirror.com"
            ),
            calls,
        )


if __name__ == "__main__":
    unittest.main()
