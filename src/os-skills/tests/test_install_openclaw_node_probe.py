#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for Node.js version probe validation in install_openclaw.py.

Verifies that failed or stderr-only `node` version probes are never accepted as
satisfying the Node.js v22+ requirement during `--precheck-only` or
`ensure_node_and_npm()` execution, while valid zero-exit stdout probes pass.
"""

import argparse
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"
FAILED_NODE_PROBES = (
    ("nonzero-stdout", "#!/bin/sh\necho 22\nexit 1\n"),
    ("nonzero-stderr", "#!/bin/sh\necho 22 >&2\nexit 1\n"),
    ("zero-stderr-only", "#!/bin/sh\necho 22 >&2\nexit 0\n"),
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_node_probe", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class OpenClawNodeProbeTests(unittest.TestCase):
    def setUp(self):
        self.installer = _load_installer()
        self.temporary = tempfile.TemporaryDirectory(prefix="openclaw-node-probe-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def _make_fake_bin(self, name, node_script):
        bin_dir = self.root / name
        bin_dir.mkdir()
        for tool, body in (("node", node_script), ("npm", "#!/bin/sh\necho 10.9.0\n"), ("openclaw", "#!/bin/sh\necho 1.2.3\n")):
            exe = bin_dir / tool
            exe.write_text(body, encoding="utf-8")
            exe.chmod(0o755)
        return bin_dir

    def _env_with_bin(self, bin_dir):
        env = os.environ.copy()
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _run_cli_precheck(self, bin_dir):
        cmd = [sys.executable, "-I", "-B", str(SCRIPT), "--precheck-only", "--no-install-node", "--skip-gateway"]
        return subprocess.run(cmd, env=self._env_with_bin(bin_dir), check=False, capture_output=True, text=True, timeout=15)

    @unittest.skipUnless(os.name == "posix", "POSIX executable fixtures are required")
    def test_cli_precheck_rejects_failed_and_stderr_only_node_probes(self):
        for label, script_body in FAILED_NODE_PROBES:
            with self.subTest(case=label):
                result = self._run_cli_precheck(self._make_fake_bin("cli-" + label, script_body))
                combined = (result.stdout or "") + (result.stderr or "")
                self.assertNotEqual(result.returncode, 0, "expected precheck failure for %s: %s" % (label, combined))
                self.assertIn("node=unavailable major=0", result.stdout)
                self.assertNotIn("major=22", result.stdout)
                self.assertNotIn("Dependency precheck passed.", result.stdout)
                self.assertIn("Dependency precheck failed", combined)

    @unittest.skipUnless(os.name == "posix", "POSIX executable fixtures are required")
    def test_cli_precheck_accepts_zero_exit_stdout_node_22_with_stderr_warning(self):
        node_script = (
            "#!/bin/sh\necho 'warning: runtime diagnostic on stderr' >&2\n"
            "if [ \"$1\" = \"--version\" ]; then echo v22.14.0; else echo 22; fi\nexit 0\n"
        )
        result = self._run_cli_precheck(self._make_fake_bin("cli-valid", node_script))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("node=v22.14.0 major=22", result.stdout)
        self.assertIn("Dependency precheck passed.", result.stdout)

    def test_node_major_rejects_nonzero_stderr_and_invalid_outputs(self):
        cases = (
            ("nonzero-stdout-22", 1, "22\n", "", 0),
            ("nonzero-stderr-22", 1, "", "22\n", 0),
            ("zero-stderr-only-22", 0, "", "22\n", 0),
            ("zero-negative-major", 0, "-22\n", "", 0),
            ("zero-non-numeric", 0, "NaN\n", "", 0),
            ("zero-stdout-22-with-warning", 0, "22\n", "warning: runtime notice\n", 22),
        )
        for label, status, stdout, stderr, expected in cases:
            with self.subTest(case=label):
                proc = subprocess.CompletedProcess(["node"], status, stdout, stderr)
                with mock.patch.object(self.installer.subprocess, "run", return_value=proc):
                    self.assertEqual(self.installer.node_major(), expected, "unexpected node_major for %s" % label)

    @unittest.skipUnless(os.name == "posix", "POSIX executable fixtures are required")
    def test_ensure_node_and_npm_rejects_failed_probes_and_post_install_failures(self):
        for label, node_script in FAILED_NODE_PROBES:
            with self.subTest(phase="no-install-node", case=label):
                env = self._env_with_bin(self._make_fake_bin("ensure-" + label, node_script))
                args = argparse.Namespace(no_install_node=True, dry_run=False)
                buf = io.StringIO()
                with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(buf):
                    with self.assertRaisesRegex(SystemExit, "Node.js v22\\+ and npm are required\\."):
                        self.installer.ensure_node_and_npm(args)
                self.assertIn("node=unavailable major=0", buf.getvalue())

        env = self._env_with_bin(self._make_fake_bin("ensure-post-fail", "#!/bin/sh\necho 22\nexit 1\n"))
        args = argparse.Namespace(no_install_node=False, dry_run=False)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(self.installer, "install_node_with_system_package_manager") as install_pkg, \
             redirect_stdout(buf):
            with self.assertRaisesRegex(SystemExit, "Node.js v22\\+ is required, found unavailable\\."):
                self.installer.ensure_node_and_npm(args)
        install_pkg.assert_called_once_with(args)


if __name__ == "__main__":
    unittest.main()
