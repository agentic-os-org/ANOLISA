#!/usr/bin/env python3
# Copyright 2026 Alibaba Cloud Linux Team
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Regression tests for numeric version guards in install-claude-code.sh."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)


def _extract_functions_before_main(script_text: str) -> str:
    """Return script up to (excluding) the final `main "$@"` invocation."""
    lines = script_text.splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].strip().startswith("main "):
            return "\n".join(lines[:idx]) + "\n"
    raise AssertionError("Could not locate `main` invocation in install-claude-code.sh")


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class ClaudeCodeNumericVersionGuardTests(unittest.TestCase):
    def _run_snippet(
        self,
        snippet: str,
        *,
        node_script: str | None = None,
        os_release_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory(prefix="claude-ver-") as tmp:
            root = Path(tmp)
            bindir = root / "bin"
            bindir.mkdir()
            for tool in ("bash", "cut", "sed"):
                real = shutil.which(tool)
                if real:
                    (bindir / tool).symlink_to(real)

            if node_script is not None:
                node_path = bindir / "node"
                node_path.write_text("#!/usr/bin/env bash\n" + node_script, encoding="utf-8")
                node_path.chmod(0o755)

            script_text = _extract_functions_before_main(
                INSTALLER.read_text(encoding="utf-8")
            )
            if os_release_text is not None:
                os_rel = root / "os-release"
                os_rel.write_text(os_release_text, encoding="utf-8")
                script_text = script_text.replace("/etc/os-release", str(os_rel))

            harness = root / "harness.sh"
            harness.write_text(script_text + "\n" + snippet + "\n", encoding="utf-8")
            harness.chmod(0o755)

            return subprocess.run(
                [str(bindir / "bash"), str(harness)],
                env={"HOME": str(root), "PATH": str(bindir), "LC_ALL": "C"},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=15,
            )

    def test_node_version_ok_returns_false_without_crashing_on_non_numeric_output(self):
        proc = self._run_snippet(
            'if node_version_ok; then echo "OK"; else echo "REJECTED"; fi',
            node_script='echo "vfoo-bar.1.0"\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "REJECTED")
        self.assertEqual(proc.stderr.strip(), "")

    def test_node_version_ok_returns_false_when_node_exits_nonzero(self):
        proc = self._run_snippet(
            'if node_version_ok; then echo "OK"; else echo "REJECTED"; fi',
            node_script='echo "v22.0.0"; exit 1\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "REJECTED")
        self.assertEqual(proc.stderr.strip(), "")

    def test_node_version_ok_does_not_evaluate_variable_indirection_or_strip_inner_v(self):
        # `sed 's/v//'` turned `1v8.0.0` into `18.0.0`, and bash `[[ "$major" -ge 18 ]]`
        # resolves variable names in arithmetic context (`foo=99` -> true).
        proc = self._run_snippet(
            'foo=99\n'
            'if node_version_ok; then echo "OK"; else echo "REJECTED"; fi',
            node_script='echo "vfoo.0.0"\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "REJECTED")

        proc_inner_v = self._run_snippet(
            'if node_version_ok; then echo "OK"; else echo "REJECTED"; fi',
            node_script='echo "1v8.0.0"\n',
        )
        self.assertEqual(proc_inner_v.returncode, 0, proc_inner_v.stdout + proc_inner_v.stderr)
        self.assertEqual(proc_inner_v.stdout.strip(), "REJECTED")

    def test_node_version_ok_accepts_valid_semver_and_rejects_old_major(self):
        proc_ok = self._run_snippet(
            'if node_version_ok; then echo "OK"; else echo "REJECTED"; fi',
            node_script='echo "v20.11.1"\n',
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
        self.assertEqual(proc_ok.stdout.strip(), "OK")

        proc_old = self._run_snippet(
            'if node_version_ok; then echo "OK"; else echo "REJECTED"; fi',
            node_script='echo "v16.20.2"\n',
        )
        self.assertEqual(proc_old.returncode, 0, proc_old.stdout + proc_old.stderr)
        self.assertEqual(proc_old.stdout.strip(), "REJECTED")

    def test_check_alinux_warns_instead_of_crashing_on_non_numeric_version_id(self):
        proc = self._run_snippet(
            'check_alinux\necho "CONTINUED"',
            os_release_text='ID="alinux"\nVERSION_ID="4-beta"\n',
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("non-numeric VERSION_ID", proc.stdout)
        self.assertIn("CONTINUED", proc.stdout)
        self.assertEqual(proc.stderr.strip(), "")

    def test_check_alinux_handles_numeric_versions_normally(self):
        proc4 = self._run_snippet(
            "check_alinux",
            os_release_text='ID="alinux"\nVERSION_ID="4.0"\n',
        )
        self.assertEqual(proc4.returncode, 0, proc4.stdout + proc4.stderr)
        self.assertIn("Alinux 4 detected.", proc4.stdout)

        proc3 = self._run_snippet(
            "check_alinux",
            os_release_text='ID="alinux"\nVERSION_ID="3.2"\n',
        )
        self.assertEqual(proc3.returncode, 0, proc3.stdout + proc3.stderr)
        self.assertIn("Detected Alinux 3", proc3.stdout)


if __name__ == "__main__":
    unittest.main()
