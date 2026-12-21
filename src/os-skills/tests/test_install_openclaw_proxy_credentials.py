# SPDX-License-Identifier: Apache-2.0
"""Exercise the OpenClaw CLI with a simulated non-root apt installation."""

import io
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-openclaw/scripts/install_openclaw.py"
)
PROXY = "http://proxyuser:secretpass@proxy.example:8080"
BYPASS = "localhost,.example.org"


@unittest.skipUnless(os.name == "posix", "POSIX executable stubs required")
class OpenClawProxyCredentialsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("env", "ln"):
            (self.root / name).symlink_to(shutil.which(name))
        self.stub("node", "echo 22")
        self.stub("openclaw", "echo openclaw")
        self.stub(
            "sudo",
            """printf '%s\\n' "$@" >> "$HOME/argv"
case "$1" in
    --preserve-env=HTTPS_PROXY,NO_PROXY) shift ;;
    *) unset HTTPS_PROXY NO_PROXY ;;
esac
exec "$@"
""",
        )
        self.stub(
            "apt-get",
            """printf '%s\\n' "$*" "$HTTPS_PROXY" "$NO_PROXY" "$DEBIAN_FRONTEND" >> "$HOME/packages"
if [ "$1" = install ]; then
    if [ -f "$HOME/fail" ]; then exit 42; fi
    ln -s "$HOME/node" "$HOME/npm"
fi
""",
        )

    def stub(self, name: str, body: str) -> None:
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    def invoke(self, *options: str, status: int = 0) -> str:
        args = [
            str(SCRIPT),
            "--skip-preflight",
            "--skip-tokenless",
            "--skip-gateway",
            "--api-key",
            "test-placeholder",
            *options,
        ]
        env = {
            "HOME": str(self.root),
            "PATH": str(self.root),
            "HTTPS_PROXY": PROXY,
            "NO_PROXY": BYPASS,
            "NPM_CONFIG_REGISTRY": "https://proxyuser:secretpass@registry.example.org",
        }
        output = io.StringIO()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(sys, "argv", args),
            patch.object(os, "geteuid", return_value=1000),
            # Exclude host executables from the standard fallback directories.
            patch.object(
                os,
                "access",
                side_effect=lambda path, mode: Path(path).parent == self.root,
            ),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            try:
                runpy.run_path(str(SCRIPT), run_name="__main__")
            except SystemExit as exc:
                self.assertEqual(exc.code, status, output.getvalue())
            else:
                self.assertEqual(status, 0)
        text = output.getvalue()
        for value in ("proxyuser", "secretpass", "proxy.example", BYPASS):
            self.assertNotIn(value, text)
        return text

    def test_precheck_and_dry_run_do_not_expose_proxy_or_execute_sudo(self) -> None:
        plan = self.invoke("--precheck-only")
        self.assertIn("Install npm with apt-get.", plan)
        self.assertIn("npm_registry=https://***@registry.example.org", plan)
        self.assertIn("apt-get install -y npm", self.invoke("--dry-run"))
        self.assertFalse((self.root / "argv").exists())
        self.assertFalse((self.root / "packages").exists())

    def check_install(self) -> None:
        prefix = [
            "--preserve-env=HTTPS_PROXY,NO_PROXY",
            str(self.root / "env"),
            "DEBIAN_FRONTEND=noninteractive",
            str(self.root / "apt-get"),
        ]
        self.assertEqual(
            (self.root / "argv").read_text().splitlines(),
            [*prefix, "update", *prefix, "install", "-y", "npm"],
        )
        values = [PROXY, BYPASS, "noninteractive"]
        self.assertEqual(
            (self.root / "packages").read_text().splitlines(),
            ["update", *values, "install -y npm", *values],
        )

    def test_install_preserves_proxy_only_in_environment(self) -> None:
        self.assertIn("Node.js/npm installed", self.invoke())
        self.check_install()

    def test_failed_install_reports_exit_code_without_proxy(self) -> None:
        (self.root / "fail").touch()
        self.assertIn("Command failed with exit code 42", self.invoke(status=42))
        self.check_install()

    def test_rpm_install_preserves_proxy_only_in_environment(self) -> None:
        for manager in ("dnf", "yum"):
            with self.subTest(manager=manager):
                binary = self.root / manager
                binary.symlink_to(self.root / "apt-get")
                self.assertIn("Node.js/npm installed", self.invoke())
                self.assertEqual(
                    (self.root / "argv").read_text().splitlines(),
                    [
                        "--preserve-env=HTTPS_PROXY,NO_PROXY",
                        str(binary),
                        "install",
                        "-y",
                        "nodejs",
                        "nodejs-npm",
                    ],
                )
                self.assertEqual(
                    (self.root / "packages").read_text().splitlines(),
                    ["install -y nodejs nodejs-npm", PROXY, BYPASS, ""],
                )
                for name in (manager, "npm", "argv", "packages"):
                    (self.root / name).unlink()

    def test_command_url_is_redacted_in_logs_and_exception(self) -> None:
        run_command = runpy.run_path(str(SCRIPT))["run_command"]
        cmd = [sys.executable, "-c", "raise SystemExit(7)", f"--registry={PROXY}"]
        output = io.StringIO()
        with redirect_stdout(output):
            preview = run_command(cmd, dry_run=True)
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                run_command(cmd)
        self.assertEqual(caught.exception.returncode, 7)
        for text in (
            output.getvalue(),
            repr(preview.args),
            str(caught.exception),
            repr(caught.exception),
        ):
            self.assertIn("proxy.example:8080", text)
            self.assertNotIn("proxyuser", text)
            self.assertNotIn("secretpass", text)
