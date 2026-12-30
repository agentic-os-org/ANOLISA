"""Regression tests for clawhub wrapper control-character validation."""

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
VALID_DIR = "/tmp/\u6280\u80fd"


def make_fake_bin(root: Path) -> tuple[Path, Path]:
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    log = root / "clawhub.log"
    log.unlink(missing_ok=True)
    fake = bindir / "clawhub"
    fake.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$CLAWHUB_LOG"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bindir, log


def wrapper_env(
    root: Path,
    bindir: Path,
    log: Path,
    env_overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    env = {
        "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
        "HOME": str(root),
        "CLAWHUB_LOG": str(log),
        "LC_ALL": "C",
        "TERM": "dumb",
    }
    if env_overrides:
        env.update(env_overrides)
    return env


def run_wrapper(
    root: Path,
    bash: str,
    *args: str,
    env_overrides: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bindir, log = make_fake_bin(root)
    proc = subprocess.run(
        [bash, str(SCRIPT), *args],
        cwd=str(root),
        env=wrapper_env(root, bindir, log, env_overrides),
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


class ClawhubControlCharacterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not SCRIPT.is_file():
            raise unittest.SkipTest("missing script: %s" % SCRIPT)
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def test_c1_control_in_option_values_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for option in ("--dir", "--registry", "--workdir", "--site"):
                with self.subTest(option=option):
                    proc, calls = run_wrapper(
                        root,
                        self.bash,
                        "search",
                        "demo",
                        f"{option}=/tmp/{C1_NEL}",
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn(
                        "must not contain control characters", proc.stderr
                    )
                    self.assertEqual(calls, [])

    def test_c1_control_in_separate_option_value_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(
                root, self.bash, "search", "demo", "--dir", f"/tmp/{C1_NEL}"
            )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("must not contain control characters", proc.stderr)
        self.assertEqual(calls, [])

    def test_c1_control_in_environment_defaults_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for env_overrides in (
                {"CLAWHUB_DIR": f"/tmp/{C1_NEL}"},
                {"CLAWHUB_REGISTRY": f"https://example.test/{C1_NEL}"},
            ):
                with self.subTest(env=env_overrides):
                    proc, calls = run_wrapper(
                        root, self.bash, "list", env_overrides=env_overrides
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn(
                        "must not contain control characters", proc.stderr
                    )
                    self.assertEqual(calls, [])

    def test_c1_control_in_home_default_dir_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(
                root,
                self.bash,
                "list",
                env_overrides={"HOME": f"/tmp/{C1_NEL}"},
            )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("must not contain control characters", proc.stderr)
        self.assertEqual(calls, [])

    def test_explicit_dir_overrides_invalid_environment_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(
                root,
                self.bash,
                "--dir",
                "/custom/skills",
                "list",
                env_overrides={"CLAWHUB_DIR": f"/tmp/{C1_NEL}"},
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            ["--dir /custom/skills list --registry https://cn.clawhub-mirror.com"],
        )

    def test_valid_utf8_values_are_forwarded_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            proc, calls = run_wrapper(
                root, self.bash, "search", "demo", f"--dir={VALID_DIR}"
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            calls,
            [f"search demo --dir={VALID_DIR} --registry https://cn.clawhub-mirror.com"],
        )

    @unittest.skipIf(
        os.name == "nt",
        "raw non-UTF-8 bytes cannot be passed through Windows process environment",
    )
    def test_raw_c1_and_invalid_utf8_bytes_are_rejected(self) -> None:
        raw_values = (
            b"/tmp/\x85",
            b"/tmp/\xff",
            b"/tmp/\xc2",
            b"/tmp/\xe0\x80\x80",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for raw in raw_values:
                with self.subTest(raw=raw):
                    bindir, log = make_fake_bin(root)
                    env = wrapper_env(root, bindir, log)
                    printf_format = "".join("\\x%02x" % byte for byte in raw)
                    command = (
                        'export CLAWHUB_DIR=$(printf "$2"); '
                        'exec bash "$1" list'
                    )
                    proc = subprocess.run(
                        [
                            self.bash,
                            "-c",
                            command,
                            "_",
                            str(SCRIPT),
                            printf_format,
                        ],
                        cwd=str(root),
                        env={**env, "LC_ALL": "C"},
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=30,
                    )
                    self.assertEqual(proc.returncode, 2, proc.stderr)
                    self.assertIn(
                        b"must not contain control characters", proc.stderr
                    )
                    self.assertFalse(log.exists())


if __name__ == "__main__":
    unittest.main()
