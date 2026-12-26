# SPDX-License-Identifier: Apache-2.0
"""Exercise the Hermes Git preflight offline, including the Termux retry."""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
TERMUX_RETRY = ("git --version", "pkg install -y git", "git --version")
HARNESS = r"""
exec 3>&1
git() { printf 'call: git %s\n' "$*" >&3; printf '%s' "$BANNER"; return "$GIT_RC"; }
pkg() { printf 'call: pkg %s\n' "$*" >&3; BANNER="$RETRY_BANNER"; GIT_RC="$RETRY_RC"; return "$PKG_RC"; }
GIT_VERSION=stale
trap 'printf "version=<%s>\n" "$GIT_VERSION"' EXIT
check_git
echo "REACHED_NEXT_STAGE"
"""


class HermesGitVersionTests(unittest.TestCase):
    def probe(self, banner, *, distro="ubuntu", rc=0, retry="", retry_rc=0,
              pkg_rc=0, expected="", calls=("git --version",)):
        source = SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(source.endswith("\nmain"))
        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run(
                ["/bin/bash", "--noprofile", "--norc", "-s"],
                input=source[: -len("main")] + HARNESS, cwd=home, text=True,
                capture_output=True, timeout=5,
                env={"HOME": home, "PATH": "/usr/bin:/bin", "DISTRO": distro,
                     "OS": {"macos": "macos", "termux": "android"}.get(distro, "linux"),
                     "BANNER": banner, "GIT_RC": str(rc), "RETRY_BANNER": retry,
                     "RETRY_RC": str(retry_rc), "PKG_RC": str(pkg_rc)},
            )
        output = result.stdout
        status = 0 if expected else 1
        self.assertEqual(result.returncode, status, output + result.stderr)
        self.assertEqual(re.findall(r"^call: (.*)$", output, re.M), list(calls))
        self.assertIn(f"version=<{expected}>", output)
        if expected:
            self.assertIn("REACHED_NEXT_STAGE", output)
            self.assertNotIn("Please install Git:", output)
        else:
            self.assertNotIn("REACHED_NEXT_STAGE", output)
            self.assertNotRegex(output, r"Git .* (found|installed)")
            self.assertIn("Please install Git:", output)
        return output

    def test_first_line_reports_only_the_version_field(self) -> None:
        cases = [("git version 2.43.0\n", "2.43.0"), ("git version 2.39.5 (Apple Git-154)\n", "2.39.5"),
                 ("git version 1.9.5 (Apple Git-50.3)\r\n", "1.9.5"), ("git version 2.45.1.windows.1\r\n", "2.45.1.windows.1"),
                 ("git version 1.8.3.1", "1.8.3.1"), ("git version 2.48.0.rc1", "2.48.0.rc1"),
                 ("git version 2.48.0-rc2", "2.48.0-rc2"), ("git version 2.45.1.12.gabc1234", "2.45.1.12.gabc1234"),
                 ("git version 2.43.0-1ubuntu7.2", "2.43.0-1ubuntu7.2"), ("git version 2.39.5+deb12u1", "2.39.5+deb12u1"),
                 ("git version 2.43.0.rc2.123.gabcdef", "2.43.0.rc2.123.gabcdef"),
                 ("git version 2.43.0.rc2.123.gabcdef.dirty", "2.43.0.rc2.123.gabcdef.dirty"),
                 ("git version 2.43.0.rc2.dirty", "2.43.0.rc2.dirty"),
                 ("git version 2.43.0.123.gabcdef", "2.43.0.123.gabcdef"),
                 ("git\tversion  2.40 \nwrapper warning", "2.40")]
        for banner, version in cases:
            with self.subTest(banner=banner):
                output = self.probe(banner, expected=version)
                self.assertIn(f"Git {version} found", output)

    def test_diagnostics_and_wrong_prefixes_keep_platform_guidance(self) -> None:
        for banner in ("", "  \t\n", "git version unavailable", "git error 2.43.0",
                       "other version 2.43.0", "warning: git version 2.43.0",
                       "git version 2.43.0 (not installed)"):
            with self.subTest(banner=banner):
                self.assertIn("sudo apt install git", self.probe(banner))
        output = self.probe("developer tools missing", distro="macos")
        self.assertIn("xcode-select --install", output)
        self.assertIn("brew install git", output)

    def test_incomplete_or_corrupt_versions_are_rejected(self) -> None:
        for version in ("", "2", "v2.43.0", "2..0", "2.43.", "2.4\r3.0", "2.43.0garbage",
                        "2.43.0.windows.", "2.43.0.rc", "2.43.0-1.", "2.43.0 unavailable"):
            with self.subTest(version=version):
                self.probe(f"git version {version}")

    def test_later_lines_and_failure_status_cannot_rescue_a_probe(self) -> None:
        self.probe("\ngit version 2.43.0")
        self.probe("developer tools missing\ngit version 2.43.0")
        self.probe("git version 2.43.0", rc=1)

    def test_termux_retries_a_malformed_banner_once(self) -> None:
        self.probe("git version 2.46.0", distro="termux", expected="2.46.0")
        output = self.probe("git version unavailable", distro="termux",
                            retry="git version 2.46.0\r\n", expected="2.46.0", calls=TERMUX_RETRY)
        self.assertIn("Git 2.46.0 installed", output)

    def test_termux_rejects_failed_install_or_unusable_replacement(self) -> None:
        for retry, retry_rc, pkg_rc in (("git version unavailable", 0, 0), ("developer tools missing", 0, 0),
                                        ("git version 2.46.0", 1, 0), ("git version 2.46.0", 0, 1)):
            with self.subTest(retry=retry, retry_rc=retry_rc, pkg_rc=pkg_rc):
                output = self.probe("broken", distro="termux", rc=1, retry=retry, retry_rc=retry_rc,
                                    pkg_rc=pkg_rc, calls=TERMUX_RETRY[:2] if pkg_rc else TERMUX_RETRY)
                self.assertIn("Git installation via pkg did not produce", output)
                self.assertIn("pkg install git", output)


if __name__ == "__main__":
    unittest.main()
