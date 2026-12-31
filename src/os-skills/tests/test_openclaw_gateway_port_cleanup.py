"""Regression tests for gateway port listener parsing and cleanup in install_openclaw.py."""

from __future__ import annotations

import importlib.util
import io
import subprocess
import sys
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("install_openclaw_port_cleanup", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class GatewayPortListenersTest(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_module()
        self.args = types.SimpleNamespace(
            dry_run=False,
            gateway_port=18789,
            gateway_status_timeout=8,
        )
        getpid_patcher = mock.patch.object(self.module.os, "getpid", return_value=7777)
        self.addCleanup(getpid_patcher.stop)
        getpid_patcher.start()

    def test_lsof_preferred_over_fuser_and_no_listener_does_not_fall_back(self) -> None:
        def fake_find(name: str) -> str:
            return {"fuser": "/usr/bin/fuser", "lsof": "/usr/bin/lsof"}.get(name, "")

        lsof_result = subprocess.CompletedProcess(
            ["/usr/bin/lsof", "-tiTCP:18789", "-sTCP:LISTEN"],
            0,
            stdout="4242\n",
            stderr="",
        )
        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find),
            mock.patch.object(self.module, "run_command", return_value=lsof_result) as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            pids = self.module.gateway_port_listeners(self.args)

        self.assertEqual(pids, ["4242"])
        run_mock.assert_called_once_with(
            ["/usr/bin/lsof", "-tiTCP:18789", "-sTCP:LISTEN"],
            check=False,
            timeout=8,
            capture_output=True,
        )

        # Exit 1 with empty stdout means lsof confirmed no LISTEN socket;
        # do not fall back to fuser -n tcp which also reports client connections.
        lsof_none = subprocess.CompletedProcess(
            ["/usr/bin/lsof", "-tiTCP:18789", "-sTCP:LISTEN"],
            1,
            stdout="",
            stderr="",
        )
        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find),
            mock.patch.object(self.module, "run_command", return_value=lsof_none) as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            pids = self.module.gateway_port_listeners(self.args)

        self.assertEqual(pids, [])
        run_mock.assert_called_once()

    def test_lsof_timeout_falls_back_to_fuser(self) -> None:
        def fake_find(name: str) -> str:
            return {"fuser": "/usr/bin/fuser", "lsof": "/usr/bin/lsof"}.get(name, "")

        fuser_result = subprocess.CompletedProcess(
            ["/usr/bin/fuser", "-n", "tcp", "18789"],
            0,
            stdout="4242\n",
            stderr="",
        )
        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find),
            mock.patch.object(
                self.module,
                "run_command",
                side_effect=[
                    subprocess.TimeoutExpired(
                        cmd=["/usr/bin/lsof", "-tiTCP:18789", "-sTCP:LISTEN"],
                        timeout=8,
                    ),
                    fuser_result,
                ],
            ) as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            pids = self.module.gateway_port_listeners(self.args)

        self.assertEqual(pids, ["4242"])
        self.assertEqual(
            run_mock.call_args_list[0].args[0],
            ["/usr/bin/lsof", "-tiTCP:18789", "-sTCP:LISTEN"],
        )
        self.assertEqual(
            run_mock.call_args_list[1].args[0],
            ["/usr/bin/fuser", "-n", "tcp", "18789"],
        )

    def test_fuser_stdout_not_concatenated_with_stderr(self) -> None:
        def fake_find(name: str) -> str:
            return "/usr/bin/fuser" if name == "fuser" else ""

        fuser_result = subprocess.CompletedProcess(
            ["/usr/bin/fuser", "-n", "tcp", "18789"],
            0,
            stdout="12345",
            stderr="18789/tcp:\n",
        )
        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find),
            mock.patch.object(self.module, "run_command", return_value=fuser_result) as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            pids = self.module.gateway_port_listeners(self.args)

        self.assertEqual(pids, ["12345"])
        self.assertNotIn("-v", run_mock.call_args.args[0])

    def test_stderr_numeric_uid_and_warnings_ignored_for_fuser_and_lsof(self) -> None:
        def fake_find_fuser_only(name: str) -> str:
            return "/usr/bin/fuser" if name == "fuser" else ""

        fuser_with_uid_stderr = subprocess.CompletedProcess(
            ["/usr/bin/fuser", "-n", "tcp", "18789"],
            0,
            stdout=" 4242\n",
            stderr="18789/tcp: 1000\nCannot stat /proc/999/fd/1: Permission denied\n",
        )
        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find_fuser_only),
            mock.patch.object(self.module, "run_command", return_value=fuser_with_uid_stderr),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.module.gateway_port_listeners(self.args), ["4242"])

        fuser_stderr_only = subprocess.CompletedProcess(
            ["/usr/bin/fuser", "-n", "tcp", "18789"],
            1,
            stdout="",
            stderr=(
                "                     USER        PID ACCESS COMMAND\n"
                "18789/tcp:           1000       4242 F.... openclaw-gateway\n"
            ),
        )
        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find_fuser_only),
            mock.patch.object(self.module, "run_command", return_value=fuser_stderr_only),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.module.gateway_port_listeners(self.args), [])

        def fake_find_both(name: str) -> str:
            return {"fuser": "/usr/bin/fuser", "lsof": "/usr/bin/lsof"}.get(name, "")

        lsof_with_warning = subprocess.CompletedProcess(
            ["/usr/bin/lsof", "-tiTCP:18789", "-sTCP:LISTEN"],
            0,
            stdout="5150",
            stderr=(
                "lsof: WARNING: can't stat() fuse.portal file system /run/user/1000/doc\n"
                "uid 1000 port 18789\n"
            ),
        )
        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find_both),
            mock.patch.object(self.module, "run_command", return_value=lsof_with_warning) as run_mock,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.module.gateway_port_listeners(self.args), ["5150"])
        run_mock.assert_called_once()

    def test_filters_self_pid_and_non_positive_pids(self) -> None:
        def fake_find_fuser_only(name: str) -> str:
            return "/usr/bin/fuser" if name == "fuser" else ""

        fuser_result = subprocess.CompletedProcess(
            ["/usr/bin/fuser", "-n", "tcp", "18789"],
            0,
            stdout="0 00 -1 7777 4242 4242 8888\n",
            stderr="18789/tcp:\n",
        )
        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find_fuser_only),
            mock.patch.object(self.module, "run_command", return_value=fuser_result),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.module.gateway_port_listeners(self.args), ["4242", "8888"])

        def fake_find_lsof_only(name: str) -> str:
            return "/usr/bin/lsof" if name == "lsof" else ""

        lsof_result = subprocess.CompletedProcess(
            ["/usr/bin/lsof", "-tiTCP:18789", "-sTCP:LISTEN"],
            0,
            stdout="0\n7777\n-9\n6161\n6161\n",
            stderr="",
        )
        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find_lsof_only),
            mock.patch.object(self.module, "run_command", return_value=lsof_result),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.module.gateway_port_listeners(self.args), ["6161"])

        def fake_find_both(name: str) -> str:
            return {"fuser": "/usr/bin/fuser", "lsof": "/usr/bin/lsof"}.get(name, "")

        with (
            mock.patch.object(self.module, "find_command", side_effect=fake_find_both),
            mock.patch.object(
                self.module,
                "run_command",
                side_effect=[
                    subprocess.CompletedProcess(
                        ["/usr/bin/lsof", "-tiTCP:18789", "-sTCP:LISTEN"],
                        2,
                        stdout="",
                        stderr="lsof failed\n",
                    ),
                    subprocess.CompletedProcess(
                        ["/usr/bin/fuser", "-n", "tcp", "18789"],
                        0,
                        stdout="9191\n",
                        stderr="18789/tcp:\n",
                    ),
                ],
            ),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.module.gateway_port_listeners(self.args), ["9191"])

    def test_lsof_oserror_falls_back_to_fuser_and_both_oserror_return_empty(self) -> None:
        fake_find = lambda name, **_: {"fuser": "/usr/bin/fuser", "lsof": "/usr/bin/lsof"}.get(name, "")
        fuser_ok = subprocess.CompletedProcess(["/usr/bin/fuser", "-n", "tcp", "18789"], 0, stdout="7373\n", stderr="")
        with mock.patch.object(self.module, "find_command", side_effect=fake_find), \
             mock.patch.object(self.module, "run_command", side_effect=[PermissionError(13, "Permission denied"), fuser_ok]), \
             redirect_stdout(io.StringIO()):
            self.assertEqual(self.module.gateway_port_listeners(self.args), ["7373"])
        with mock.patch.object(self.module, "find_command", side_effect=fake_find), \
             mock.patch.object(self.module, "run_command", side_effect=[OSError(8, "Exec format error"), PermissionError(13, "Permission denied")]), \
             redirect_stdout(io.StringIO()):
            self.assertEqual(self.module.gateway_port_listeners(self.args), [])


class ClearOpenClawGatewayPortTest(unittest.TestCase):
    def setUp(self) -> None:
        self.module = _load_module()
        self.args = types.SimpleNamespace(
            dry_run=False,
            gateway_port=18789,
            gateway_status_timeout=8,
        )

    def test_permission_error_raises_clean_system_exit(self) -> None:
        with (
            mock.patch.object(self.module, "gateway_port_listeners", return_value=["4242"]),
            mock.patch.object(
                self.module,
                "process_command",
                return_value="openclaw-gateway --port 18789",
            ),
            mock.patch.object(
                self.module.os,
                "kill",
                side_effect=PermissionError(1, "Operation not permitted"),
            ),
            redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(SystemExit) as raised:
                self.module.clear_openclaw_gateway_port(self.args)

        message = str(raised.exception)
        self.assertIn("4242", message)
        self.assertIn("--gateway-port", message)

    def test_vanished_pid_skipped_without_aborting(self) -> None:
        with (
            mock.patch.object(self.module, "gateway_port_listeners", return_value=["4242"]),
            mock.patch.object(self.module, "process_command", return_value=""),
            mock.patch.object(
                self.module.os,
                "kill",
                side_effect=ProcessLookupError(3, "No such process"),
            ) as kill_mock,
            mock.patch.object(self.module.time, "sleep") as sleep_mock,
            redirect_stdout(io.StringIO()),
        ):
            self.module.clear_openclaw_gateway_port(self.args)

        kill_mock.assert_called_once_with(4242, 0)
        sleep_mock.assert_not_called()

    def test_vanished_pid_skipped_while_live_openclaw_pid_stopped(self) -> None:
        def fake_command(pid: str) -> str:
            return "" if pid == "4242" else "openclaw-gateway --port 18789"

        stopped: set[int] = set()

        def fake_kill(pid: int, sig: int) -> None:
            if pid == 4242 and sig == 0:
                raise ProcessLookupError(3, "No such process")
            if sig == 15:
                stopped.add(pid)
                return
            if sig == 0 and pid in stopped:
                raise ProcessLookupError(3, "No such process")

        with (
            mock.patch.object(
                self.module,
                "gateway_port_listeners",
                side_effect=[["4242", "5353"], []],
            ),
            mock.patch.object(self.module, "process_command", side_effect=fake_command),
            mock.patch.object(self.module.os, "kill", side_effect=fake_kill) as kill_mock,
            mock.patch.object(self.module.time, "sleep") as sleep_mock,
            redirect_stdout(io.StringIO()),
        ):
            self.module.clear_openclaw_gateway_port(self.args)

        self.assertEqual(
            kill_mock.call_args_list,
            [mock.call(4242, 0), mock.call(5353, 15), mock.call(5353, 0)],
        )
        sleep_mock.assert_not_called()

    def test_live_unknown_pid_still_aborts_cleanly(self) -> None:
        buf = io.StringIO()
        with (
            mock.patch.object(self.module, "gateway_port_listeners", return_value=["4242"]),
            mock.patch.object(self.module, "process_command", return_value=""),
            mock.patch.object(self.module.os, "kill", return_value=None) as kill_mock,
            mock.patch.object(self.module.time, "sleep") as sleep_mock,
            redirect_stdout(buf),
            self.assertRaises(SystemExit) as raised,
        ):
            self.module.clear_openclaw_gateway_port(self.args)

        kill_mock.assert_called_once_with(4242, 0)
        sleep_mock.assert_not_called()
        self.assertIn("pid 4242: unknown", buf.getvalue())
        self.assertIn("--gateway-port", str(raised.exception))

    def test_empty_command_permission_error_raises_clean_system_exit(self) -> None:
        with (
            mock.patch.object(self.module, "gateway_port_listeners", return_value=["4242"]),
            mock.patch.object(self.module, "process_command", return_value=""),
            mock.patch.object(
                self.module.os,
                "kill",
                side_effect=PermissionError(1, "Operation not permitted"),
            ) as kill_mock,
            mock.patch.object(self.module.time, "sleep") as sleep_mock,
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            self.module.clear_openclaw_gateway_port(self.args)

        kill_mock.assert_called_once_with(4242, 0)
        sleep_mock.assert_not_called()
        message = str(raised.exception)
        self.assertIn("4242", message)
        self.assertIn("--gateway-port", message)

    def test_sigterm_process_lookup_error_skips_sleep(self) -> None:
        with (
            mock.patch.object(self.module, "gateway_port_listeners", return_value=["4242"]),
            mock.patch.object(
                self.module,
                "process_command",
                return_value="openclaw-gateway --port 18789",
            ),
            mock.patch.object(
                self.module.os,
                "kill",
                side_effect=ProcessLookupError(3, "No such process"),
            ) as kill_mock,
            mock.patch.object(self.module.time, "sleep") as sleep_mock,
            redirect_stdout(io.StringIO()),
        ):
            self.module.clear_openclaw_gateway_port(self.args)

        kill_mock.assert_called_once_with(4242, 15)
        sleep_mock.assert_not_called()

    def test_process_command_oserror_degrades_to_clean_unknown_listener_exit(self) -> None:
        buf = io.StringIO()
        with mock.patch.object(self.module, "gateway_port_listeners", return_value=["4242"]), \
             mock.patch.object(self.module, "resolve_command", return_value=["/bin/ps", "-p", "4242", "-o", "command="]), \
             mock.patch.object(self.module.subprocess, "run", side_effect=PermissionError(13, "Permission denied")), \
             mock.patch.object(self.module.os, "kill", return_value=None) as kill_mock, \
             redirect_stdout(buf), self.assertRaises(SystemExit) as raised:
            self.module.clear_openclaw_gateway_port(self.args)
        kill_mock.assert_called_once_with(4242, 0)
        self.assertIn("pid 4242: unknown", buf.getvalue())
        self.assertIn("--gateway-port", str(raised.exception))

    def test_new_listener_taking_over_port_aborts_after_old_pid_exits(self) -> None:
        stopped: set[int] = set()

        def fake_kill(pid: int, sig: int) -> None:
            if sig == 15:
                stopped.add(pid)
                return
            if sig == 0 and pid in stopped:
                raise ProcessLookupError(3, "No such process")

        with (
            mock.patch.object(
                self.module,
                "gateway_port_listeners",
                side_effect=[["4242"], ["9999"]],
            ),
            mock.patch.object(
                self.module,
                "process_command",
                return_value="openclaw-gateway --port 18789",
            ),
            mock.patch.object(self.module.os, "kill", side_effect=fake_kill),
            mock.patch.object(self.module.time, "sleep"),
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            self.module.clear_openclaw_gateway_port(self.args)

        message = str(raised.exception)
        self.assertIn("9999", message)
        self.assertIn("18789", message)
        self.assertIn("--gateway-port", message)

    def test_stale_listener_still_present_reports_timeout(self) -> None:
        monotonic_values = iter([0.0, 0.0, 10.0])
        with (
            mock.patch.object(
                self.module,
                "gateway_port_listeners",
                side_effect=[["4242"], ["4242"]],
            ),
            mock.patch.object(
                self.module,
                "process_command",
                return_value="openclaw-gateway --port 18789",
            ),
            mock.patch.object(self.module.os, "kill", return_value=None),
            mock.patch.object(
                self.module.time,
                "monotonic",
                side_effect=lambda: next(monotonic_values),
            ),
            mock.patch.object(self.module.time, "sleep"),
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            self.module.clear_openclaw_gateway_port(self.args)

        message = str(raised.exception)
        self.assertIn("stale OpenClaw listener pid(s) 4242", message)
        self.assertIn("--gateway-port", message)

    def test_old_pid_exits_and_port_is_free_succeeds(self) -> None:
        stopped: set[int] = set()

        def fake_kill(pid: int, sig: int) -> None:
            if sig == 15:
                stopped.add(pid)
                return
            if sig == 0 and pid in stopped:
                raise ProcessLookupError(3, "No such process")

        with (
            mock.patch.object(
                self.module,
                "gateway_port_listeners",
                side_effect=[["4242"], []],
            ),
            mock.patch.object(
                self.module,
                "process_command",
                return_value="openclaw-gateway --port 18789",
            ),
            mock.patch.object(self.module.os, "kill", side_effect=fake_kill),
            mock.patch.object(self.module.time, "sleep"),
            redirect_stdout(io.StringIO()),
        ):
            self.module.clear_openclaw_gateway_port(self.args)

    def test_non_openclaw_listener_mentioning_openclaw_is_reported_not_killed(self) -> None:
        non_openclaw_commands = [
            "python3 -m http.server 18789 --directory /home/user/.openclaw",
            "python3 /tmp/server.py --log /var/log/my-openclaw-proxy.log",
            "python3 /home/user/.openclaw/proxy.py",
            "nginx -c /etc/nginx/openclaw.conf",
            "ssh -L 18789:localhost:18789 openclaw@example.com",
            "my-openclaw-proxy --port 18789",
            "openclaw-proxy --port 18789",
            "node /home/user/.openclaw/server.js",
            "node /home/user/my-openclaw-proxy/index.js",
            "node server.js --dir /home/user/.openclaw",
            "node -r openclaw /tmp/server.js",
            "node -e 'require(\"http\").createServer().listen(18789)' openclaw",
            "node /tmp/node_modules/openclaw/../../../tmp/server.js",
            "node --permission --allow-fs-read /usr/local/bin/openclaw /tmp/server.js",
            "node --watch-path /usr/local/bin/openclaw /tmp/server.js",
            "node --test /usr/local/bin/openclaw",
            "/usr/bin/env -C /home/user/.openclaw python3 -m http.server 18789",
        ]
        for command in non_openclaw_commands:
            with self.subTest(command=command):
                buf = io.StringIO()
                with (
                    mock.patch.object(
                        self.module, "gateway_port_listeners", return_value=["4242"]
                    ),
                    mock.patch.object(self.module, "process_command", return_value=command),
                    mock.patch.object(self.module.os, "kill") as kill_mock,
                    mock.patch.object(self.module.time, "sleep") as sleep_mock,
                    redirect_stdout(buf),
                    self.assertRaises(SystemExit) as raised,
                ):
                    self.module.clear_openclaw_gateway_port(self.args)

                kill_mock.assert_not_called()
                sleep_mock.assert_not_called()
                self.assertIn("non-OpenClaw process", buf.getvalue())
                self.assertIn(f"pid 4242: {command}", buf.getvalue())
                self.assertIn("--gateway-port", str(raised.exception))

    def test_legitimate_openclaw_listener_commands_are_recognized(self) -> None:
        openclaw_commands = [
            "openclaw-gateway --port 18789",
            "/usr/local/bin/openclaw-gateway --port 18789",
            "openclaw gateway --port 18789",
            "/opt/homebrew/bin/openclaw gateway",
            "node /usr/local/bin/openclaw gateway --port 18789",
            "/usr/bin/node /usr/lib/node_modules/openclaw/dist/index.js gateway --port 18789",
            "/opt/homebrew/bin/node --max-old-space-size=4096 /opt/homebrew/lib/node_modules/openclaw/openclaw.mjs gateway",
            "node /usr/lib/node_modules/@openclaw/gateway/dist/cli.js --port 18789",
            "/usr/bin/env NODE_ENV=production node /usr/local/bin/openclaw gateway",
            "/usr/bin/env -S 'node /usr/local/bin/openclaw gateway'",
            "/usr/bin/env --split-string='node /usr/lib/node_modules/openclaw/dist/index.js gateway'",
            "/usr/bin/env -S'node /usr/lib/node_modules/openclaw/dist/index.js gateway'",
            "node --disable-warning DEP0005 /usr/local/bin/openclaw gateway",
            "node --experimental-default-type module /usr/local/bin/openclaw gateway",
            "node --inspect-port 9229 /usr/local/bin/openclaw gateway",
            "node --watch-path /tmp /usr/local/bin/openclaw gateway",
            "node --v8-pool-size 4 /usr/local/bin/openclaw gateway",
            "node --secure-heap 2 /usr/local/bin/openclaw gateway",
            "node --trace-event-categories v8 /usr/local/bin/openclaw gateway",
            "node --test-reporter spec /usr/local/bin/openclaw gateway",
            "node --experimental-config-file /tmp/openclaw.json /usr/local/bin/openclaw gateway",
            "node --allow-fs-read /tmp /usr/local/bin/openclaw gateway",
            "node --localstorage-file /tmp/openclaw-localstorage /usr/local/bin/openclaw gateway",
            "openclaw gateway --label it's",
        ]
        for command in openclaw_commands:
            with self.subTest(command=command):
                self.assertTrue(self.module.is_openclaw_listener_command(command))

    def test_node_value_options_and_scriptless_modes_are_classified(self) -> None:
        openclaw_commands = [
            "node --debug-port 9229 /usr/local/bin/openclaw gateway",
            "node --inspect-port=9229 /usr/local/bin/openclaw gateway",
            "node --allow-fs-write /tmp /usr/local/bin/openclaw gateway",
            "node --disable-warning=DEP0005 /usr/local/bin/openclaw gateway",
            "node --cpu-prof-dir /tmp /usr/local/bin/openclaw gateway",
            "node --heap-prof-dir /tmp /usr/local/bin/openclaw gateway",
            "node --tls-keylog /tmp/keys.log /usr/local/bin/openclaw gateway",
            "node --trace-event-file-pattern /tmp/trace.log /usr/local/bin/openclaw gateway",
            "node --test-concurrency 2 /usr/local/bin/openclaw gateway",
            "node --test-name-pattern gateway /usr/local/bin/openclaw gateway",
            "node --test-skip-pattern slow /usr/local/bin/openclaw gateway",
            "node --test-timeout 60000 /usr/local/bin/openclaw gateway",
            "node --test-isolation process /usr/local/bin/openclaw gateway",
            "node --test-coverage-lines 80 /usr/local/bin/openclaw gateway",
            "node --test-shard 1/2 /usr/local/bin/openclaw gateway",
            "node --test-reporter-destination /tmp/report.log /usr/local/bin/openclaw gateway",
            "node --conditions node /usr/local/bin/openclaw gateway",
            "node --max-http-header-size 32768 /usr/local/bin/openclaw gateway",
            "node --redirect-warnings /tmp/warn.log /usr/local/bin/openclaw gateway",
            "node --report-dir /tmp /usr/local/bin/openclaw gateway",
            "/usr/bin/env --split-string 'node /usr/local/bin/openclaw gateway'",
            "/usr/bin/env --split-string='NODE_ENV=production node /usr/local/bin/openclaw gateway'",
            "/usr/bin/env -S'node /usr/lib/node_modules/openclaw/dist/index.js gateway --port 18789'",
        ]
        non_openclaw_commands = [
            "node --run /usr/local/bin/openclaw",
            "node --run=gateway",
            "node --test /usr/local/bin/openclaw",
            "node --build-snapshot /usr/local/bin/openclaw",
            "node --build-snapshot-config /tmp/cfg /usr/local/bin/openclaw",
            "node --experimental-sea-config /tmp/cfg /usr/local/bin/openclaw",
            "node --permission --allow-fs-read /usr/local/bin/openclaw /tmp/server.js",
            "node --watch-path /usr/local/bin/openclaw /tmp/server.js",
            "node --watch-path=/usr/local/bin/openclaw /tmp/server.js",
            "node --eval=/usr/local/bin/openclaw",
            "/usr/bin/env --split-string='node /tmp/server.js'",
            "/usr/bin/env -S'node /tmp/server.js'",
        ]
        for expected, commands in (
            (True, openclaw_commands),
            (False, non_openclaw_commands),
        ):
            for command in commands:
                with self.subTest(command=command):
                    self.assertIs(
                        self.module.is_openclaw_listener_command(command), expected
                    )


if __name__ == "__main__":
    unittest.main()
