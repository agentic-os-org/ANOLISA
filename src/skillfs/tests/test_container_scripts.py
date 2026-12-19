"""Regression tests for the SkillFS sidecar container scripts."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

CONTAINER = Path(__file__).resolve().parents[1] / "container"
PROBE = CONTAINER / "mount-probe.sh"
ENTRYPOINT = CONTAINER / "entrypoint.sh"


def run(script: Path, env: dict[str, str] | None = None, arguments: list[str] | None = None):
    return subprocess.run(
        ["bash", str(script), *(arguments or [])],
        capture_output=True,
        text=True,
        timeout=10,
        env={**os.environ, **(env or {})},
    )


class ProbeArguments(unittest.TestCase):
    def test_value_option_without_a_value_is_a_configuration_error(self) -> None:
        for option in ("--mode", "--timeout", "--mountpoint", "--file"):
            result = run(PROBE, arguments=[option])
            self.assertEqual(result.returncode, 1, f"{option}: {result.stderr}")
            self.assertIn(f"option '{option}' requires a value", result.stderr)
            self.assertIn("FAIL(1)", result.stderr)

    def test_zero_padded_timeout_is_accepted(self) -> None:
        result = run(
            PROBE,
            arguments=[
                "--timeout",
                "08",
                "--mountpoint",
                "/nonexistent-skillfs-probe-mount",
                "--file",
                "README.md",
            ],
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("not present in /proc/self/mountinfo", result.stderr)

    def test_non_positive_timeout_is_rejected(self) -> None:
        for value in ("0", "-1", "abc"):
            result = run(
                PROBE,
                arguments=["--timeout", value, "--mountpoint", "/mnt/skillfs", "--file", "f"],
            )
            self.assertEqual(result.returncode, 1, f"{value}: {result.stderr}")
            self.assertIn("invalid timeout", result.stderr)


class EntrypointArguments(unittest.TestCase):
    @staticmethod
    def _script(root: Path, name: str, body: str) -> Path:
        path = root / name
        path.write_text(f"#!/usr/bin/env bash\n{body}", encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_extra_args_split_on_every_kind_of_whitespace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skillfs = self._script(
                root,
                "skillfs",
                'if [[ "${1:-}" == "--version" ]]; then echo "skillfs test"; fi\n',
            )
            supervisor = self._script(root, "supervisor", 'printf "ARG:%s\\n" "$@"\n')
            result = run(
                ENTRYPOINT,
                env={
                    "SKILLFS_BIN": str(skillfs),
                    "SKILLFS_SUPERVISOR_BIN": str(supervisor),
                    "SKILLFS_SOURCE": str(root / "skills"),
                    "SKILLFS_MOUNTPOINT": str(root / "mnt"),
                    # A Kubernetes block scalar keeps the newline of every line.
                    "SKILLFS_EXTRA_ARGS": "--pid-file /tmp/skillfs.pid\n--log-file /tmp/skillfs.log",
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for expected in (
                "ARG:--pid-file",
                "ARG:/tmp/skillfs.pid",
                "ARG:--log-file",
                "ARG:/tmp/skillfs.log",
            ):
                self.assertIn(expected, result.stdout.splitlines())


if __name__ == "__main__":
    unittest.main()
