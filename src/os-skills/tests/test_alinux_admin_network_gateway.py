# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the alinux-admin default gateway helper."""

from __future__ import annotations

import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parents[1] / "system-admin/alinux-admin"
SCRIPT = SKILL_DIR / "scripts/network_gateway.sh"
NETWORKING_DOC = SKILL_DIR / "references/networking.md"
BASH = shutil.which("bash")

PING_STUB = (
    'printf "ping %s\\n" "$*" >> "$LOG_FILE"\n'
    'exit "${PING_RC:-0}"\n'
)

STRICT_PING_STUB = (
    'printf "ping %s\\n" "$*" >> "$LOG_FILE"\n'
    'shift 2 2>/dev/null || true\n'
    'if [ "$#" -gt 1 ]; then\n'
    '    exit 2\n'
    'fi\n'
    'exit "${PING_RC:-0}"\n'
)


def _write_stub(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _ip_stub_body(routes: list[str]) -> str:
    if not routes:
        return "exit 0\n"
    quoted = " ".join(shlex.quote(route) for route in routes)
    return f"printf '%s\\n' {quoted}\n"


def _section_bash_block(markdown: str, heading: str) -> str:
    start = markdown.index(heading)
    match = re.search(r"```bash\n(.*?)```", markdown[start:], re.DOTALL)
    if not match:
        raise AssertionError(f"no bash block found after {heading!r}")
    return match.group(1)


@unittest.skipUnless(BASH, "requires Bash")
class AlinuxAdminNetworkGatewayTests(unittest.TestCase):
    """Verify multiple default routes do not expand into extra ping arguments."""

    def _prepare(
        self,
        tmpdir: str,
        routes: list[str],
        ping_stub: str = PING_STUB,
        ping_rc: str = "0",
        ping_count: str | None = "4",
    ) -> tuple[Path, Path, Path, dict[str, str]]:
        root = Path(tmpdir)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        log_file = root / "commands.log"
        _write_stub(bin_dir, "ip", _ip_stub_body(routes))
        _write_stub(bin_dir, "ping", ping_stub)
        env = {
            "HOME": tmpdir,
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "LOG_FILE": str(log_file),
            "PING_RC": ping_rc,
        }
        if ping_count is not None:
            env["PING_COUNT"] = ping_count
        return root, bin_dir, log_file, env

    @staticmethod
    def _log_lines(log_file: Path) -> list[str]:
        return log_file.read_text(encoding="utf-8").splitlines() if log_file.exists() else []

    def _run_script(
        self,
        tmpdir: str,
        routes: list[str],
        args: tuple[str, ...] = (),
        ping_rc: str = "0",
        ping_count: str | None = "4",
        ping_stub: str = PING_STUB,
    ) -> tuple[subprocess.CompletedProcess[str], list[str], str]:
        root, bin_dir, log_file, env = self._prepare(tmpdir, routes, ping_stub, ping_rc, ping_count)
        result = subprocess.run(
            [BASH, str(SCRIPT), *args],
            cwd=root,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        ip_output = subprocess.run(
            [BASH, str(bin_dir / "ip")],
            cwd=root,
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        ).stdout
        return result, self._log_lines(log_file), ip_output

    def test_multiple_default_routes_use_first_gateway_only(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0", "default via 10.0.0.1 dev eth1"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, ip_output = self._run_script(tmpdir, routes)
            self.assertEqual(ip_output.splitlines(), routes)
            self.assertEqual(len(ip_output.splitlines()), 2, ip_output)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Default gateway: 192.168.1.1", result.stdout)
            self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_nexthop_id_preserves_gateway_order(self) -> None:
        primary = "default nhid 14 via 192.0.2.1 dev eth0 proto static metric 20"
        backup = "default via 192.0.2.2 dev eth1 metric 50"
        for routes, expected in (
            ([primary], "192.0.2.1"),
            ([primary, backup], "192.0.2.1"),
            ([backup, primary], "192.0.2.2"),
        ):
            with self.subTest(routes=routes), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, routes)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(lines, [f"ping -c 4 {expected}"])

    def test_nexthop_id_requires_a_direct_ipv4_gateway(self) -> None:
        for route in (
            "default nhid 14 dev eth0",
            "default nhid 14 nexthop via 192.0.2.1 dev eth0",
            "default nhid invalid via 192.0.2.1 dev eth0",
            "default nhid 14 via 192.0.2.256 dev eth0",
        ):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, [route])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(lines, [])

    def test_previous_documented_command_expands_all_gateways(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0", "default via 10.0.0.1 dev eth1"]
        old_command = "ping -c 4 $(ip route | awk '/default/ {print $3}')"
        with tempfile.TemporaryDirectory() as tmpdir:
            root, _, log_file, env = self._prepare(tmpdir, routes, ping_stub=STRICT_PING_STUB)
            result = subprocess.run(
                [BASH, "-c", old_command],
                cwd=root,
                text=True,
                capture_output=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertEqual(self._log_lines(log_file), ["ping -c 4 192.168.1.1 10.0.0.1"])

    def test_networking_doc_block_pings_only_first_gateway(self) -> None:
        block = _section_bash_block(NETWORKING_DOC.read_text(encoding="utf-8"), "### 3. 测试网关可达性")
        self.assertIn("scripts/network_gateway.sh", block)
        command = block.replace("scripts/network_gateway.sh", shlex.quote(SCRIPT.as_posix()))
        routes = ["default via 192.168.1.1 dev eth0", "default via 10.0.0.1 dev eth1"]
        with tempfile.TemporaryDirectory() as tmpdir:
            root, _, log_file, env = self._prepare(tmpdir, routes)
            result = subprocess.run(
                [BASH, "-c", command],
                cwd=root,
                text=True,
                capture_output=True,
                env=env,
                timeout=15,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(self._log_lines(log_file), ["ping -c 4 192.168.1.1"])

    def test_ping_count_override_is_forwarded(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ping_count="2")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(lines, ["ping -c 2 192.168.1.1"])

    def test_failed_route_query_never_pings_partial_output(self) -> None:
        for routes in ([], ["default via 192.0.2.1 dev eth0"]):
            with self.subTest(routes=routes), tempfile.TemporaryDirectory() as tmpdir:
                root, bin_dir, log_file, env = self._prepare(tmpdir, routes)
                output = _ip_stub_body(routes) if routes else ""
                _write_stub(bin_dir, "ip", output + "echo 'route lookup failed' >&2\nexit 2\n")
                result = subprocess.run(
                    [BASH, str(SCRIPT)], cwd=root, env=env, timeout=15,
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("route lookup failed", result.stderr)
                self.assertIn("default route lookup failed (status 2)", result.stderr)
                self.assertNotIn("no IPv4 default gateway", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self._log_lines(log_file), [])

    def test_missing_default_route_fails_without_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, [])
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("no IPv4 default gateway found", result.stderr)
            self.assertEqual(lines, [])

    def test_non_via_default_routes_fail_without_ping(self) -> None:
        for route in ("default dev eth0", "blackhole default", "unreachable default"):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, [route])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("no IPv4 default gateway found", result.stderr)
                self.assertEqual(lines, [])

    def test_non_via_route_is_skipped_for_first_via_route(self) -> None:
        routes = ["default dev eth0", "default via 192.168.1.1 dev eth1"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_non_ipv4_default_gateway_is_skipped_for_first_ipv4_gateway(self) -> None:
        routes = [
            "default via 2001:db8::1 dev eth0",
            "default via 192.168.1.1 dev eth1",
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_ipv4_fallback_uses_the_original_route_dump(self) -> None:
        routes = [
            "default via inet6 2001:db8::1 dev eth0",
            "default nhid 42 via 192.0.2.1 dev eth1",
        ]
        for retry in ("exit 2", "echo default via 192.0.2.2 dev eth2"):
            with self.subTest(retry=retry), tempfile.TemporaryDirectory() as tmpdir:
                root, bin_dir, log_file, env = self._prepare(tmpdir, routes)
                _write_stub(
                    bin_dir,
                    "ip",
                    'echo "ip $*" >> "$LOG_FILE"\n'
                    "if [ -e queried ]; then\n"
                    f"    {retry}\n"
                    "    exit 0\n"
                    "fi\n"
                    ": > queried\n" + _ip_stub_body(routes),
                )
                result = subprocess.run(
                    [BASH, str(SCRIPT)],
                    cwd=root,
                    env=env,
                    timeout=15,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    self._log_lines(log_file),
                    ["ip route show default", "ping -c 4 192.0.2.1"],
                )

    def test_non_ipv4_default_gateway_falls_back_to_nexthop_route(self) -> None:
        routes = [
            "default via 2001:db8::1 dev eth0",
            "default nhid 42 via 192.168.1.1 dev eth1",
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_non_ipv4_nexthop_gateway_falls_back_to_next_nexthop_route(self) -> None:
        routes = [
            "default nhid 41 via 2001:db8::1 dev eth0",
            "default nhid 42 via 192.168.1.1 dev eth1",
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_all_non_ipv4_via_and_nexthop_gateways_fail_without_ping(self) -> None:
        routes = [
            "default via 2001:db8::1 dev eth0",
            "default nhid 42 via 2001:db8::2 dev eth1",
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("no IPv4 default gateway found", result.stderr)
            self.assertEqual(lines, [])

    def test_invalid_ipv4_gateway_fails_without_ping(self) -> None:
        for route in (
            "default via not-an-ip dev eth0",
            "default via 192.168.1.256 dev eth0",
            "default via 192.168.01.1 dev eth0",
            "default via 192.168.1.1extra dev eth0",
            "default via 192.168.1 dev eth0",
        ):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, [route])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("no IPv4 default gateway found", result.stderr)
                self.assertEqual(lines, [])

    def test_ping_failure_status_is_preserved(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ping_rc="2")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_help_and_invalid_arguments_do_not_run_commands(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ("--help",))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Usage:", result.stdout)
            self.assertEqual(lines, [])
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ("unexpected",))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("Error: unexpected argument", result.stderr)
            self.assertEqual(lines, [])

    def test_explicit_empty_argument_is_rejected(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        for args in (("",), ("", "foo")):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, routes, args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("Error: unexpected argument", result.stderr)
                self.assertIn("Usage:", result.stderr)
                self.assertEqual(lines, [])

    def test_help_rejects_extra_arguments(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        for args in (("--help", "extra"), ("-h", "extra")):
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, routes, args)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("Error: unexpected argument: extra", result.stderr)
                self.assertIn("Usage:", result.stderr)
                self.assertEqual(lines, [])

    def test_short_help_still_succeeds(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ("-h",))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Usage:", result.stdout)
            self.assertEqual(lines, [])

    def test_extra_arguments_after_unknown_argument_are_rejected(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ("unexpected", "extra"))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("Error: unexpected argument: extra", result.stderr)
            self.assertEqual(lines, [])

    def test_no_arguments_pings_first_gateway(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Default gateway: 192.168.1.1", result.stdout)
            self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_unknown_argument_prints_usage_to_stderr(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ("unexpected",))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("Error: unexpected argument: unexpected", result.stderr)
            self.assertIn("Usage:", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(lines, [])

    def test_unexpected_argument_is_reported_literally_with_xpg_echo(self) -> None:
        cases = (
            (r"bad\cargument",),
            ("--help", r"bad\cargument"),
            (r"bad\nargument",),
            ("-h", r"bad\\argument"),
        )
        for args in cases:
            unexpected = args[-1]
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmpdir:
                root, _, log_file, env = self._prepare(tmpdir, [])
                result = subprocess.run(
                    [BASH, "-O", "xpg_echo", str(SCRIPT), *args],
                    cwd=root,
                    env=env,
                    timeout=15,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"Error: unexpected argument: {unexpected}\nUsage:", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self._log_lines(log_file), [])

    def test_multiple_extra_arguments_are_rejected(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ("a", "b", "c"))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("Error: unexpected argument: b", result.stderr)
            self.assertEqual(lines, [])

    def test_empty_argument_before_help_is_rejected(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ("", "--help"))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("Error: unexpected argument: --help", result.stderr)
            self.assertEqual(lines, [])

    def test_help_with_extra_empty_argument_is_rejected(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ("-h", ""))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("Error: unexpected argument", result.stderr)
            self.assertEqual(lines, [])

    def test_via_route_not_in_default_prefix_is_ignored(self) -> None:
        routes = ["default dev eth0 via 192.168.1.1"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("no IPv4 default gateway found", result.stderr)
            self.assertEqual(lines, [])

    def test_route_with_extra_fields_uses_third_column(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0 proto static metric 100"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_non_via_route_before_via_route_is_skipped(self) -> None:
        routes = ["blackhole default", "unreachable default", "default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_gateway_with_invalid_octet_forms_is_rejected(self) -> None:
        for route in (
            "default via +192.168.1.1 dev eth0",
            "default via 192.168.-1.1 dev eth0",
            "default via 192.168.1000.1 dev eth0",
            "default via 192.168.1.1.1 dev eth0",
            "default via 192.168.1.1. dev eth0",
        ):
            with self.subTest(route=route), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, [route])
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("no IPv4 default gateway found", result.stderr)
                self.assertEqual(lines, [])

    def test_help_does_not_require_a_default_gateway(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, [], ("--help",))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Usage:", result.stdout)
            self.assertEqual(lines, [])

    def test_short_help_does_not_require_a_default_gateway(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, [], ("-h",))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Usage:", result.stdout)
            self.assertEqual(lines, [])

    def test_invalid_argument_does_not_require_a_default_gateway(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, [], ("unexpected",))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("Error: unexpected argument: unexpected", result.stderr)
            self.assertEqual(lines, [])

    def test_invalid_ping_count_fails_before_route_lookup(self) -> None:
        invalid_counts = (
            "0", "00", "04", "-1", "+4", "1.5", "abc",
            " 4", "4 ", "\t4", "   ", "2 3", "2\n3",
            "-c", "--help", "-w 1",
            "2147483648", "99999999999999999999",
        )
        for bad_count in invalid_counts:
            with self.subTest(ping_count=bad_count), tempfile.TemporaryDirectory() as tmpdir:
                root, bin_dir, log_file, env = self._prepare(tmpdir, [], ping_count=bad_count)
                _write_stub(bin_dir, "ip", 'printf "ip %s\\n" "$*" >> "$LOG_FILE"\nexit 3\n')
                result = subprocess.run(
                    [BASH, str(SCRIPT)],
                    cwd=root,
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"Error: invalid PING_COUNT: {bad_count}", result.stderr)
                self.assertIn("Usage:", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self._log_lines(log_file), [])

    def test_ping_count_within_int_range_is_accepted(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        for count in ("2147483647", "2147483646"):
            with self.subTest(ping_count=count), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, routes, ping_count=count)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(lines, [f"ping -c {count} 192.168.1.1"])

    def test_ping_count_overflow_reports_invalid_before_route_lookup(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        # Values above the C int range fail before ping runs.
        for bad_count in ("2147483648", "99999999999999999999", "1" + "0" * 10):
            with self.subTest(ping_count=bad_count), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, routes, ping_count=bad_count)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"Error: invalid PING_COUNT: {bad_count}", result.stderr)
                self.assertEqual(lines, [])

    def test_usage_documents_ping_count_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, [], ("--help",))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("2147483647", result.stdout)
            self.assertEqual(lines, [])

    def test_ten_digit_ping_count_within_limit_is_accepted(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        with tempfile.TemporaryDirectory() as tmpdir:
            result, lines, _ = self._run_script(tmpdir, routes, ping_count="1000000000")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(lines, ["ping -c 1000000000 192.168.1.1"])

    def test_unset_and_empty_ping_count_default_to_four(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        for ping_count in (None, ""):
            with self.subTest(ping_count=ping_count), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, routes, ping_count=ping_count)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Default gateway: 192.168.1.1", result.stdout)
                self.assertEqual(lines, ["ping -c 4 192.168.1.1"])

    def test_help_succeeds_with_invalid_ping_count(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, routes, (flag,), ping_count="0")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Usage:", result.stdout)
                self.assertEqual(result.stderr, "")
                self.assertEqual(lines, [])

    def test_argument_checks_precede_ping_count_validation(self) -> None:
        routes = ["default via 192.168.1.1 dev eth0"]
        cases = (
            (("unexpected",), "Error: unexpected argument: unexpected"),
            (("--help", "extra"), "Error: unexpected argument: extra"),
            (("",), "Error: unexpected argument"),
        )
        for args, expected_err in cases:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmpdir:
                result, lines, _ = self._run_script(tmpdir, routes, args, ping_count="0")
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(expected_err, result.stderr)
                self.assertNotIn("invalid PING_COUNT", result.stderr)
                self.assertIn("Usage:", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(lines, [])


if __name__ == "__main__":
    unittest.main()
