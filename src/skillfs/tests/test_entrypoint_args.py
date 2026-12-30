"""Regression tests for skillfs sidecar entrypoint argument validation."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

COMPONENT = Path(__file__).resolve().parents[1]
ENTRYPOINT = COMPONENT / "container" / "entrypoint.sh"
BASH = shutil.which("bash") or "bash"


def _bash_path(path: Path) -> str:
    if os.name == "nt":
        cygpath = shutil.which("cygpath")
        if cygpath:
            result = subprocess.run(
                [cygpath, "-u", str(path)],
                capture_output=True,
                text=True,
                check=True,
            )
            return result.stdout.strip()
    return str(path)


class EntrypointArgTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="skillfs-entrypoint-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.args_file = self.root / "args"
        self.skillfs = self._stub(
            "skillfs",
            "#!/usr/bin/env bash\n"
            'if [[ "${1:-}" == "--version" ]]; then\n'
            "    printf 'skillfs test\\n'\n"
            "    exit 0\n"
            "fi\n"
            "printf 'unexpected skillfs invocation\\n' >&2\n"
            "exit 91\n",
        )
        self.supervisor = self._stub(
            "supervisor",
            "#!/usr/bin/env bash\n"
            'printf "%s\\0" "$@" > "$TEST_ARGS_FILE"\n',
        )

    def _stub(self, name: str, body: str) -> Path:
        path = self.root / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def _env(self, extra: str, discover: str = "/discover") -> dict[str, str]:
        return {
            **os.environ,
            "TEST_ARGS_FILE": _bash_path(self.args_file),
            "SKILLFS_BIN": _bash_path(self.skillfs),
            "SKILLFS_SUPERVISOR_BIN": _bash_path(self.supervisor),
            "SKILLFS_SOURCE": "/source",
            "SKILLFS_MOUNTPOINT": "/mount",
            "SKILLFS_DISCOVER_ROOT": discover,
            "SKILLFS_EXTRA_ARGS": extra,
        }

    def _run(
        self, extra: str, discover: str = "/discover"
    ) -> subprocess.CompletedProcess[str]:
        if self.args_file.exists():
            self.args_file.unlink()
        return subprocess.run(
            [BASH, str(ENTRYPOINT)],
            env=self._env(extra, discover),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _assert_argv(self, expected: list[str]) -> None:
        self.assertTrue(self.args_file.exists(), "supervisor did not receive argv")
        raw = self.args_file.read_bytes()
        actual = [value.decode("utf-8") for value in raw.split(b"\0") if value]
        self.assertEqual(actual, expected)

    def _assert_rejected(self, extra: str) -> None:
        result = self._run(extra)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("must not set fixed mount option", result.stderr)
        self.assertFalse(self.args_file.exists(), "supervisor was invoked")

    def test_allowed_extra_args_preserve_order_and_whitespace(self) -> None:
        result = self._run(
            "\n--read-only --security --decision-command \thelper\r\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_argv(
            [
                _bash_path(self.skillfs),
                "mount",
                "/source",
                "/mount",
                "--foreground",
                "--allow-other",
                "--skill-discover-root",
                "/discover",
                "--read-only",
                "--security",
                "--decision-command",
                "helper",
            ]
        )

    def test_empty_extra_args_and_empty_discover_root(self) -> None:
        result = self._run("", discover="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_argv(
            [
                _bash_path(self.skillfs),
                "mount",
                "/source",
                "/mount",
                "--foreground",
                "--allow-other",
            ]
        )

    def test_discover_root_precedes_extra_args(self) -> None:
        result = self._run("--read-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        self._assert_argv(
            [
                _bash_path(self.skillfs),
                "mount",
                "/source",
                "/mount",
                "--foreground",
                "--allow-other",
                "--skill-discover-root",
                "/discover",
                "--read-only",
            ]
        )

    def test_rejects_managed_flag(self) -> None:
        self._assert_rejected("--managed")

    def test_rejects_managed_equals_form(self) -> None:
        self._assert_rejected("--managed=true")

    def test_rejects_foreground_flag(self) -> None:
        self._assert_rejected("--foreground")

    def test_rejects_foreground_equals_form(self) -> None:
        self._assert_rejected("--foreground=true")

    def test_rejects_allow_other_flag(self) -> None:
        self._assert_rejected("--allow-other")

    def test_rejects_allow_other_equals_form(self) -> None:
        self._assert_rejected("--allow-other=true")

    def test_rejects_config_separate_value(self) -> None:
        self._assert_rejected("--config /tmp/evil.toml")

    def test_rejects_config_equals_value(self) -> None:
        self._assert_rejected("--config=/tmp/evil.toml")

    def test_rejects_skill_discover_root_separate_value(self) -> None:
        self._assert_rejected("--skill-discover-root /evil")

    def test_rejects_skill_discover_root_equals_value(self) -> None:
        self._assert_rejected("--skill-discover-root=/evil")

    def test_rejects_reserved_flag_across_multiline_extra_args(self) -> None:
        self._assert_rejected("--read-only\n--managed")

    def test_rejects_reserved_flag_in_mixed_whitespace(self) -> None:
        self._assert_rejected("--security\t--config=/tmp/evil.toml")

    def test_rejects_reserved_flag_after_double_dash(self) -> None:
        self._assert_rejected("-- --managed")

    def test_explicit_command_override_still_execs(self) -> None:
        result = subprocess.run(
            [BASH, str(ENTRYPOINT), BASH, "-c", "exit 7"],
            env={**os.environ},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 7, result.stderr)


if __name__ == "__main__":
    unittest.main()
