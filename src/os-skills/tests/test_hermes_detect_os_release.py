# SPDX-License-Identifier: Apache-2.0
"""Regression tests for safe /etc/os-release parsing in install-hermes detect_os()."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"
BASH = shutil.which("bash")


def _extract_detect_os_block(source: str) -> str:
    """Extract is_termux() and detect_os() verbatim from install.sh."""
    return "\n\n".join(source[s : source.index("\n}", s) + 2] for s in (source.index("is_termux() {"), source.index("detect_os() {")))


@unittest.skipUnless(BASH, "requires Bash")
class HermesDetectOsReleaseTests(unittest.TestCase):
    def _run_detect_os(
        self, *, uname_s: str = "Linux", os_release_path: Path | None = None,
        extra_env: dict[str, str] | None = None, second_pass_unlink: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
        funcs = _extract_detect_os_block(SCRIPT.read_text(encoding="utf-8"))
        if os_release_path is not None:
            funcs = funcs.replace("/etc/os-release", str(os_release_path))
        second = ""
        if second_pass_unlink and os_release_path is not None:
            second = f'rm -f "{os_release_path}"\ndetect_os\nprintf "SECOND_OS=%s\\nSECOND_DISTRO=%s\\n" "${{OS-}}" "${{DISTRO-}}"\n'
        driver = (
            'set -e\nBRANCH="main"\nINSTALL_DIR="/safe/default/checkout"\nHERMES_HOME="/safe/default/hermes"\nunset ID OS DISTRO\n'
            'log_info() { printf "INFO:%s\\n" "$*"; }; log_warn() { printf "WARN:%s\\n" "$*"; }\n'
            'log_error() { printf "ERROR:%s\\n" "$*"; }; log_success() { printf "SUCCESS:%s\\n" "$*"; }\n'
            f'uname() {{ printf "%s\\n" "{uname_s}"; }}\n' + funcs + '\ndetect_os\n'
            'printf "RESULT_OS=%s\\nRESULT_DISTRO=%s\\nRESULT_BRANCH=%s\\nRESULT_INSTALL_DIR=%s\\nRESULT_HERMES_HOME=%s\\nRESULT_ID=%s\\n" '
            '"${OS-}" "${DISTRO-}" "${BRANCH-}" "${INSTALL_DIR-}" "${HERMES_HOME-}" "${ID-__UNSET__}"\n' + second
        )
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C", **(extra_env or {})}
        proc = subprocess.run([BASH, "-c", driver], capture_output=True, text=True, encoding="utf-8", env=env, timeout=15, check=False)
        parsed = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line and line.startswith(("RESULT_", "SECOND_")))
        return proc, parsed

    def test_malicious_os_release_does_not_execute_commands_or_clobber_globals(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            marker_sub, marker_bt, marker_id = root / "pwned_subshell", root / "pwned_backtick", root / "pwned_id_value"
            payloads = [
                ("command_substitution_in_id_and_globals",
                 f'# ID="commented"\nOS=hijacked\nBRANCH=evil-branch\nINSTALL_DIR=/tmp/hijacked-checkout\nHERMES_HOME=/tmp/hijacked-home\n'
                 f'$(touch "{marker_sub}")\n`touch "{marker_bt}"`\nID="$(touch {marker_id})"\n', f"$(touch {marker_id})"),
                ("globals_clobber_attempt_with_valid_id",
                 f'OS=hijacked\nBRANCH=evil-branch\nINSTALL_DIR=/tmp/hijacked-checkout\nID_LIKE="debian"\n$(touch "{marker_sub}")\nID="ubuntu"\n', "ubuntu"),
            ]
            for label, content, expected_distro in payloads:
                with self.subTest(case=label):
                    for marker in (marker_sub, marker_bt, marker_id):
                        if marker.exists():
                            marker.unlink()
                    os_rel = root / f"os-release-{label}"
                    os_rel.write_text(content, encoding="utf-8")
                    proc, parsed = self._run_detect_os(os_release_path=os_rel)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertFalse(marker_sub.exists() or marker_bt.exists() or marker_id.exists(), "shell syntax in os-release was executed")
                    self.assertEqual((parsed["RESULT_OS"], parsed["RESULT_DISTRO"], parsed["RESULT_BRANCH"]), ("linux", expected_distro, "main"))
                    self.assertEqual((parsed["RESULT_INSTALL_DIR"], parsed["RESULT_HERMES_HOME"], parsed["RESULT_ID"]), ("/safe/default/checkout", "/safe/default/hermes", "__UNSET__"))

    @unittest.skipIf(os.geteuid() == 0, "root bypasses 0o000 file permission checks")
    def test_unreadable_os_release_falls_back_to_unknown_under_set_e(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            os_rel = Path(directory).resolve() / "os-release-unreadable"
            os_rel.write_text('ID="ubuntu"\n', encoding="utf-8")
            os_rel.chmod(0o000)
            try:
                proc, parsed = self._run_detect_os(os_release_path=os_rel)
            finally:
                os_rel.chmod(stat.S_IRUSR | stat.S_IWUSR)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual((parsed["RESULT_OS"], parsed["RESULT_DISTRO"]), ("linux", "unknown"))
            self.assertIn("SUCCESS:Detected: linux (unknown)", proc.stdout)
            self.assertNotIn("Permission denied", proc.stderr)

    def test_missing_empty_directory_or_idless_os_release_falls_back_to_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            dir_path = root / "os-release-dir"
            dir_path.mkdir()
            cases = [
                ("missing_file", root / "does-not-exist", None), ("directory_path", dir_path, None),
                ("empty_file", root / "os-empty", b""), ("no_id_key", root / "os-no-id", b'NAME="Linux"\nID_LIKE="debian"\nVERSION_ID="24.04"\n'),
                ("empty_unquoted_id", root / "os-empty-id", b"ID=\nNAME=Linux\n"), ("empty_double_quoted_id", root / "os-empty-dq", b'ID=""\nNAME="Linux"\n'),
                ("empty_single_quoted_id", root / "os-empty-sq", b"ID=''\nNAME='Linux'\n"), ("whitespace_only_id", root / "os-ws-id", b"ID=   \t \r\nVERSION_ID=4\n"),
                ("last_id_clears_previous", root / "os-cleared-id", b'ID="ubuntu"\nID=""\n'),
            ]
            for label, target, raw_bytes in cases:
                with self.subTest(case=label):
                    if raw_bytes is not None:
                        target.write_bytes(raw_bytes)
                    proc, parsed = self._run_detect_os(os_release_path=target)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertEqual((parsed["RESULT_OS"], parsed["RESULT_DISTRO"]), ("linux", "unknown"))
                    self.assertIn("SUCCESS:Detected: linux (unknown)", proc.stdout)

    def test_parses_quoted_unquoted_crlf_eof_and_last_id_without_matching_id_like(self) -> None:
        cases = [
            ("double_quoted", b'NAME="Ubuntu"\nID="ubuntu"\nID_LIKE=debian\n', "ubuntu"), ("single_quoted", b"ID='debian'\nVERSION_ID='12'\n", "debian"),
            ("unquoted_crlf", b"ID=arch\r\nID_LIKE=linux\r\n", "arch"), ("quoted_with_trailing_spaces_crlf", b'ID="almalinux"  \r\nID_LIKE="rhel fedora"\r\n', "almalinux"),
            ("anolis_8_rpm_id_like", b'NAME="Anolis OS"\nID="anolis"\nID_LIKE="rhel fedora centos"\nVERSION_ID="8.9"\n', "anolis"),
            ("anolis_23_fedora_id_like", b'NAME="Anolis OS"\nID="anolis"\nID_LIKE="fedora"\nVERSION_ID="23"\n', "anolis"),
            ("trailing_line_without_newline_eof", b'NAME="Alpine Linux"\nID=alpine', "alpine"), ("ignores_comments_and_keeps_last_id", b'ID="first"\n# ID="commented"\nID=\'second\'\n', "second"),
            ("strips_only_matching_outer_quotes", b'ID="\'quoted\'"\n', "'quoted'"), ("preserves_single_quote_character_literally", b'ID="\n', '"'),
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for label, raw_bytes, expected_distro in cases:
                with self.subTest(case=label):
                    os_rel = root / f"os-release-{label}"
                    os_rel.write_bytes(raw_bytes)
                    proc, parsed = self._run_detect_os(os_release_path=os_rel)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertEqual((parsed["RESULT_OS"], parsed["RESULT_DISTRO"]), ("linux", expected_distro))
                    self.assertIn(f"SUCCESS:Detected: linux ({expected_distro})", proc.stdout)

    def test_reinvocation_resets_stale_distro_and_preserves_non_linux_branches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            os_rel = Path(directory).resolve() / "etc-os-release"
            os_rel.write_text('ID="alinux"\nID_LIKE="rhel fedora"\n', encoding="utf-8")
            proc, parsed = self._run_detect_os(os_release_path=os_rel, second_pass_unlink=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual((parsed["RESULT_OS"], parsed["RESULT_DISTRO"], parsed["SECOND_OS"], parsed["SECOND_DISTRO"]), ("linux", "alinux", "linux", "unknown"))
            for uname_s, extra_env, expected in (("Darwin", None, ("macos", "macos")), ("Linux", {"TERMUX_VERSION": "0.118.1"}, ("android", "termux")), ("FreeBSD", None, ("unknown", "unknown"))):
                with self.subTest(uname=uname_s, termux=bool(extra_env)):
                    b_proc, b_parsed = self._run_detect_os(uname_s=uname_s, extra_env=extra_env)
                    self.assertEqual(b_proc.returncode, 0, b_proc.stdout + b_proc.stderr)
                    self.assertEqual((b_parsed["RESULT_OS"], b_parsed["RESULT_DISTRO"]), expected)


if __name__ == "__main__":
    unittest.main()
