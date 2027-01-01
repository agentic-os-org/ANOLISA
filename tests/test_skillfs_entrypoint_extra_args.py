"""Regression tests for SkillFS sidecar entrypoint reserved extra arguments."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ENTRYPOINT = (
    Path(__file__).resolve().parents[1] / "src" / "skillfs" / "container" / "entrypoint.sh"
)


def _shell_path(path):
    resolved = Path(path).resolve()
    if os.name != "nt":
        return str(resolved)
    posix = resolved.as_posix()
    return f"/{posix[0].lower()}{posix[2:]}"


class SkillfsEntrypointExtraArgsTests(unittest.TestCase):
    def setUp(self):
        bash = shutil.which("bash")
        if bash is None:
            self.skipTest("bash is not available")
        self.bash = bash
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.skillfs = self.root / "bin" / "skillfs"
        self.supervisor = self.root / "bin" / "skillfs-supervisor"
        self.capture = self.root / "supervisor-args.txt"
        self.skillfs.parent.mkdir()
        self._write_executable(
            self.skillfs,
            '#!/usr/bin/env bash\n'
            'if [[ "${1:-}" == "--version" ]]; then\n'
            '  printf "skillfs stub 1.0\\n"\n'
            '  exit 0\n'
            'fi\n'
            'exit 1\n',
        )
        self._write_executable(
            self.supervisor,
            '#!/usr/bin/env bash\n'
            ': > "$CAPTURE_FILE"\n'
            'for arg in "$@"; do\n'
            '  printf "%s\\n" "$arg" >> "$CAPTURE_FILE"\n'
            'done\n',
        )

    def _write_executable(self, path, content):
        path.write_text(content, encoding="utf-8", newline="\n")
        path.chmod(0o755)

    def _run_entrypoint(self, extra_args, discover_root=None):
        env = os.environ.copy()
        env.update(
            {
                "SKILLFS_BIN": _shell_path(self.skillfs),
                "SKILLFS_SOURCE": "/tmp/source",
                "SKILLFS_MOUNTPOINT": "/tmp/mount",
                "SKILLFS_SUPERVISOR_BIN": _shell_path(self.supervisor),
                "SKILLFS_EXTRA_ARGS": extra_args,
                "CAPTURE_FILE": _shell_path(self.capture),
            }
        )
        env.pop("SKILLFS_DISCOVER_ROOT", None)
        if discover_root is not None:
            env["SKILLFS_DISCOVER_ROOT"] = discover_root
        return subprocess.run(
            [self.bash, _shell_path(ENTRYPOINT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )

    def test_rejects_reserved_options(self):
        cases = [
            "--managed",
            "--foreground",
            "--allow-other",
            "--config /tmp/other.toml",
            "--skill-discover-root /tmp/skills",
            "--config=/tmp/other.toml",
            "--foreground=true",
            "--read-only --managed",
            "--read-only\n\t--config /tmp/other.toml",
            "--skill-discover-root\t=/tmp/skills",
        ]
        for extra_args in cases:
            with self.subTest(extra_args=repr(extra_args)):
                result = self._run_entrypoint(extra_args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("reserved SkillFS option", result.stderr)
                self.assertFalse(self.capture.exists())

    def test_allows_non_reserved_extra_args_in_order(self):
        result = self._run_entrypoint(
            "--read-only --security none --activation-mode on-demand "
            "--decision-command /bin/echo",
            discover_root="/tmp/skills",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        captured = self.capture.read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            captured,
            [
                _shell_path(self.skillfs),
                "mount",
                "/tmp/source",
                "/tmp/mount",
                "--foreground",
                "--allow-other",
                "--skill-discover-root",
                "/tmp/skills",
                "--read-only",
                "--security",
                "none",
                "--activation-mode",
                "on-demand",
                "--decision-command",
                "/bin/echo",
            ],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
