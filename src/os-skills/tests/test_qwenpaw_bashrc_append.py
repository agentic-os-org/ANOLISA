#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for updating ~/.bashrc in install-qwenpaw/scripts/setup.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

SETUP_SCRIPT = (
    Path(__file__).resolve().parents[1] / "ai/install-qwenpaw/scripts/setup.sh"
)
PATH_LINE = 'export PATH="$HOME/.qwenpaw/bin:$PATH"'


def _write_stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\nset -eu\n" + body + "\n", encoding="utf-8")
    path.chmod(0o755)


class QwenPawBashrcAppendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        if not cls.bash:
            raise unittest.SkipTest("bash not available")

    def _run_fresh_install(
        self, initial_bashrc: bytes | None, read_only: bool = False
    ) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            (home / ".qwenpaw/bin").mkdir(parents=True)
            stubs = root / "stub-bin"
            stubs.mkdir()
            log = root / "events"
            log.touch()
            if initial_bashrc is not None:
                (home / ".bashrc").write_bytes(initial_bashrc)
                if read_only:
                    (home / ".bashrc").chmod(0o444)

            _write_stub(stubs / "pgrep", "exit 1")
            _write_stub(stubs / "sleep", "exit 0")
            _write_stub(
                stubs / "curl",
                'if [ "${!#}" = "http://localhost:8088/" ]; then echo 200; else exit 1; fi',
            )
            _write_stub(stubs / "nohup", '"$@"; echo launch-finished >> "$EVENT_LOG"')
            _write_stub(
                stubs / "uv",
                'if [ "$*" = "--version" ]; then echo uv-fixture; exit 0; fi\n'
                'cp "$FIXTURE_BIN/qwenpaw-fixture" "$HOME/.qwenpaw/bin/qwenpaw"\n'
                'chmod 755 "$HOME/.qwenpaw/bin/qwenpaw"',
            )
            _write_stub(
                stubs / "qwenpaw-fixture",
                '[ "$1" != --version ] || echo qwenpaw-fixture',
            )

            env = {
                "HOME": str(home),
                "PATH": f"{stubs}:/usr/bin:/bin",
                "EVENT_LOG": str(log),
                "FIXTURE_BIN": str(stubs),
            }
            result = subprocess.run(
                [self.bash, str(SETUP_SCRIPT), "sk-fixture", "fixture-id", "fixture-value"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for _ in range(100):
                if "launch-finished" in log.read_text(encoding="utf-8"):
                    break
                time.sleep(0.01)
            return (home / ".bashrc").read_text(encoding="utf-8")

    def test_literal_dot_match_does_not_skip_when_unrelated_entry_exists(self) -> None:
        updated = self._run_fresh_install(b"# cache=/tmp/xqwenpaw/bin\n")
        self.assertEqual(updated, f"# cache=/tmp/xqwenpaw/bin\n{PATH_LINE}\n")

    def test_unterminated_bashrc_gets_newline_before_path_export(self) -> None:
        updated = self._run_fresh_install(b'alias ll="ls -l"')
        self.assertEqual(updated, f'alias ll="ls -l"\n{PATH_LINE}\n')

    def test_existing_literal_entry_is_not_duplicated(self) -> None:
        existing = f"{PATH_LINE}\n"
        updated = self._run_fresh_install(existing.encode("utf-8"))
        self.assertEqual(updated, existing)

    def test_missing_bashrc_creates_clean_file(self) -> None:
        updated = self._run_fresh_install(None)
        self.assertEqual(updated, f"{PATH_LINE}\n")

    def test_inactive_and_lookalike_entries_do_not_skip_append(self) -> None:
        cases = (
            ("comment", b'# export PATH="$HOME/.qwenpaw/bin:$PATH"\n'),
            ("suffix_lookalike", b'export PATH="$HOME/.qwenpaw/bin-custom:$PATH"\n'),
            ("prefix_lookalike", b'export PATH="/opt/home/alice/.qwenpaw/bin:$PATH"\n'),
            ("echo_text", b'echo "$HOME/.qwenpaw/bin"\n'),
            ("function_body", b'foo() {\n  export PATH="$HOME/.qwenpaw/bin:$PATH"\n}\n'),
            ("heredoc", b"cat <<'EOF'\nexport PATH=\"$HOME/.qwenpaw/bin:$PATH\"\nEOF\n"),
            ("subshell", b'( export PATH="$HOME/.qwenpaw/bin:$PATH" )\n'),
            ("alias", b"alias q='export PATH=\"$HOME/.qwenpaw/bin:$PATH\"'\n"),
            ("literal_home_dot_wildcard", b'export PATH="/home/alice/Xqwenpaw/bin:$PATH"\n'),
            ("literal_root_dot_wildcard", b'export PATH="/root/Xqwenpaw/bin:$PATH"\n'),
        )
        for label, content in cases:
            with self.subTest(case=label):
                updated = self._run_fresh_install(content)
                self.assertEqual(updated, content.decode("utf-8") + PATH_LINE + "\n")

    def test_effective_entries_are_not_duplicated(self) -> None:
        cases = (
            ("plain", b'export PATH="$HOME/.qwenpaw/bin:$PATH"\n'),
            ("braced", b'export PATH="${HOME}/.qwenpaw/bin:$PATH"\n'),
            ("tilde", b'export PATH=~/.qwenpaw/bin:$PATH\n'),
            ("literal_home", b"export PATH='/home/alice/.qwenpaw/bin:$PATH'\n"),
            ("appended", b'export PATH="$PATH:$HOME/.qwenpaw/bin"\n'),
        )
        for label, content in cases:
            with self.subTest(case=label):
                updated = self._run_fresh_install(content)
                self.assertEqual(updated, content.decode("utf-8"))

    @unittest.skipIf(os.geteuid() == 0, "root can write read-only fixtures")
    def test_read_only_bashrc_does_not_abort_install(self) -> None:
        updated = self._run_fresh_install(b"alias ll='ls -l'\n", read_only=True)
        self.assertEqual(updated, "alias ll='ls -l'\n")


if __name__ == "__main__":
    unittest.main()
