# SPDX-License-Identifier: Apache-2.0
"""Offline regression tests for extracted Node.js version probing in install_node()."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


class HermesInstallNodeProbeTest(unittest.TestCase):
    def _run_install_node(
        self, home: Path, *, node_body: str | None, executable: bool = True,
        hermes_home_rel: str = ".hermes", initial_has_node: str = "true", subsequent_stage: str = "",
    ) -> dict[str, str]:
        source = SCRIPT.read_text(encoding="utf-8")
        start = source.index("install_node() {")
        function = source[start : source.index("\n}", start) + 2]
        tmp_dir = home / "tmp"
        tmp_dir.mkdir(exist_ok=True)
        payload_file = home / "node_payload.sh"
        if node_body is not None:
            payload_file.write_text(node_body, encoding="utf-8")
        harness = r"""
DISTRO=linux OS=linux NODE_VERSION=22 HAS_NODE="$INITIAL_HAS_NODE" HERMES_HOME="$HOME/$HERMES_HOME_REL"
ORIG_PATH="$PATH"
log_info() { printf 'INFO: %s\n' "$*"; }; log_warn() { printf 'WARN: %s\n' "$*"; }; log_success() { printf 'SUCCESS: %s\n' "$*"; }
uname() { echo x86_64; }; mktemp() { command mktemp -d "$TMPDIR/node-probe.XXXXXXXX"; }
curl() { [ "$3" = "-o" ] && : > "$4" || echo "node-v22.14.0-linux-x64.tar.xz"; }
tar() {
    local dest="$4/node-v22.14.0-linux-x64/bin"
    mkdir -p "$dest"
    printf '#!/bin/sh\necho npm\n' > "$dest/npm"; printf '#!/bin/sh\necho npx\n' > "$dest/npx"
    chmod +x "$dest/npm" "$dest/npx"
    if [ "$CREATE_NODE" = "yes" ]; then
        cp "$NODE_PAYLOAD_FILE" "$dest/node"
        [ "$NODE_EXECUTABLE" = "yes" ] && chmod +x "$dest/node" || chmod -x "$dest/node"
    fi
}
install_node
printf 'AFTER_INSTALL_NODE=reached\nFINAL_HAS_NODE=%s\nFINAL_PATH=%s\nORIG_PATH=%s\n' "$HAS_NODE" "$PATH" "$ORIG_PATH"
"""
        env = {
            "PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(tmp_dir),
            "HERMES_HOME_REL": hermes_home_rel, "INITIAL_HAS_NODE": initial_has_node,
            "CREATE_NODE": "yes" if node_body is not None else "no",
            "NODE_EXECUTABLE": "yes" if executable else "no", "NODE_PAYLOAD_FILE": str(payload_file),
        }
        result = subprocess.run(
            ["bash", "-c", "set -e\n" + function + harness + subsequent_stage],
            cwd=home, capture_output=True, text=True, env=env, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, 0, f"install_node() aborted under set -e:\n{result.stdout}\n{result.stderr}")
        self.assertEqual(list(tmp_dir.iterdir()), [], "temporary extraction directory leaked after install_node()")
        keys = {"AFTER_INSTALL_NODE", "FINAL_HAS_NODE", "FINAL_PATH", "ORIG_PATH", "STAGE_TWO"}
        parsed: dict[str, str] = {"stdout": result.stdout, "stderr": result.stderr}
        parsed.update(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line and line.split("=", 1)[0] in keys
        )
        return parsed

    def _assert_degraded(self, home: Path, outcome: dict[str, str]) -> None:
        self.assertEqual(outcome.get("AFTER_INSTALL_NODE"), "reached", outcome["stdout"])
        self.assertEqual(outcome.get("FINAL_HAS_NODE"), "false", outcome["stdout"])
        self.assertEqual(outcome.get("FINAL_PATH"), outcome.get("ORIG_PATH"), "PATH must stay unchanged when node probe fails")
        self.assertIn("WARN: Installed Node.js at ", outcome["stdout"])
        self.assertNotIn("SUCCESS:", outcome["stdout"])
        self.assertFalse((home / ".local/bin").exists(), "failed probe must not create ~/.local/bin or broken symlinks")

    def test_nonzero_or_unexec_node_probe_degrades_without_aborting_or_linking(self) -> None:
        for label, body, executable in (
            ("exit_127_abi_error", "#!/bin/sh\necho 'libstdc++.so.6: cannot open shared object file' >&2\nexit 127\n", True),
            ("exit_1_with_stdout", "#!/bin/sh\necho v22.14.0\nexit 1\n", True),
            ("non_executable_binary", "#!/bin/sh\necho v22.14.0\n", False),
            ("missing_node_binary", None, False),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                self._assert_degraded(home, self._run_install_node(home, node_body=body, executable=executable))

    def test_empty_or_whitespace_node_version_degrades_cleanly(self) -> None:
        for label, body in (
            ("empty_stdout", "#!/bin/sh\nexit 0\n"),
            ("spaces_and_cr", "#!/bin/sh\nprintf '   \\t\\r\\n  \\r\\n'\n"),
            ("blank_lines_only", "#!/bin/sh\nprintf '\\n\\n'\n"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                self._assert_degraded(home, self._run_install_node(home, node_body=body))

    def test_valid_node_probe_links_binaries_and_exports_path(self) -> None:
        for label, body, expected_ver in (
            ("plain_version", "#!/bin/sh\necho v22.14.0\n", "v22.14.0"),
            ("crlf_padded_multiline", "#!/bin/sh\nprintf '  v22.14.0 \\r\\nextra diagnostic\\n'\n", "v22.14.0"),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as root:
                home = Path(root)
                outcome = self._run_install_node(home, node_body=body, initial_has_node="false")
                self.assertEqual(outcome.get("AFTER_INSTALL_NODE"), "reached", outcome["stdout"])
                self.assertEqual(outcome.get("FINAL_HAS_NODE"), "true", outcome["stdout"])
                self.assertEqual(outcome.get("FINAL_PATH"), f"{home / '.hermes/node/bin'}:{outcome.get('ORIG_PATH')}")
                self.assertIn(f"SUCCESS: Node.js {expected_ver} installed to ~/.hermes/node/", outcome["stdout"])
                for tool in ("node", "npm", "npx"):
                    link = home / ".local/bin" / tool
                    self.assertTrue(link.is_symlink(), f"expected managed symlink at ~/.local/bin/{tool}")
                    self.assertEqual(link.resolve(), (home / ".hermes/node/bin" / tool).resolve())

    def test_subsequent_stage_continues_under_errexit_with_spaced_hermes_home(self) -> None:
        stage_two = 'next_stage() { printf "STAGE_TWO=ok:%s\\n" "$HAS_NODE"; }\nnext_stage\n'
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            outcome = self._run_install_node(
                home, node_body="#!/bin/sh\nexit 127\n", hermes_home_rel="custom hermes home", subsequent_stage=stage_two,
            )
            self._assert_degraded(home, outcome)
            self.assertEqual(outcome.get("STAGE_TWO"), "ok:false", outcome["stdout"])
            self.assertNotIn("custom hermes home/node/bin", outcome.get("FINAL_PATH", ""))


if __name__ == "__main__":
    unittest.main()
