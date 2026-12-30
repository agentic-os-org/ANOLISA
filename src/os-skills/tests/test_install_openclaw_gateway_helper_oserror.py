# SPDX-License-Identifier: Apache-2.0
"""Regression tests for non-ENOENT OSError handling in OpenClaw gateway helpers.

Verifies that `gateway_port_listeners()`, `process_command()`, and `tail_file()`
in `src/os-skills/ai/install-openclaw/scripts/install_openclaw.py` degrade
cleanly when helper binaries (`fuser`, `lsof`, `ps`) fail `execve` with
`PermissionError` (`EACCES`) or `OSError` (`ENOEXEC`, `EIO`), or when the
fallback gateway log path is a directory, unreadable (`0o000`), or raises
`EIO`/`ENAMETOOLONG`.
"""

from __future__ import annotations

import contextlib, errno, importlib.util, io, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_gateway_helper_oserror", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class OpenClawGatewayHelperOSErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-gw-oserror-")
        self.addCleanup(self.tmp.cleanup)
        self.args = SimpleNamespace(dry_run=False, gateway_port=18789, gateway_status_timeout=8, gateway_log=str(Path(self.tmp.name) / "gateway.log"))
        getpid_patcher = mock.patch.object(self.installer.os, "getpid", return_value=7777)
        self.addCleanup(getpid_patcher.stop)
        getpid_patcher.start()

    def test_lsof_permission_error_and_enoexec_fall_through_to_fuser(self) -> None:
        """PermissionError (EACCES) and OSError (ENOEXEC) on lsof must fall through to fuser."""
        fake_find = lambda name, **_: {"fuser": "/usr/bin/fuser", "lsof": "/usr/bin/lsof"}.get(name, "")
        fuser_ok = subprocess.CompletedProcess(["/usr/bin/fuser", "-n", "tcp", "18789"], 0, stdout="4242\n5353\n", stderr="")
        for err in (
            PermissionError(errno.EACCES, "Permission denied", "/usr/bin/lsof"),
            OSError(errno.ENOEXEC, "Exec format error", "/usr/bin/lsof"),
        ):
            with self.subTest(lsof_errno=err.errno):
                with mock.patch.object(self.installer, "find_command", side_effect=fake_find), \
                     mock.patch.object(self.installer, "run_command", side_effect=[err, fuser_ok]) as run_mock, \
                     contextlib.redirect_stdout(io.StringIO()):
                    pids = self.installer.gateway_port_listeners(self.args)
                self.assertEqual(pids, ["4242", "5353"], "gateway_port_listeners() must return fuser PIDs after lsof OSError")
                self.assertEqual(run_mock.call_args_list[0].args[0], ["/usr/bin/lsof", "-tiTCP:18789", "-sTCP:LISTEN"])
                self.assertEqual(run_mock.call_args_list[1].args[0], ["/usr/bin/fuser", "-n", "tcp", "18789"])

    def test_both_fuser_and_lsof_oserror_or_missing_fuser_return_empty_list(self) -> None:
        """When both lsof and fuser raise OSError, or lsof fails with no fuser, return [] cleanly."""
        fake_find = lambda name, **_: {"fuser": "/usr/bin/fuser", "lsof": "/usr/bin/lsof"}.get(name, "")
        for lsof_err, fuser_err in (
            (PermissionError(errno.EACCES, "Permission denied"), PermissionError(errno.EACCES, "Permission denied")),
            (OSError(errno.ENOEXEC, "Exec format error"), OSError(errno.ENOEXEC, "Exec format error")),
            (PermissionError(errno.EACCES, "Permission denied"), OSError(errno.EIO, "Input/output error")),
        ):
            with self.subTest(lsof_errno=lsof_err.errno, fuser_errno=fuser_err.errno):
                with mock.patch.object(self.installer, "find_command", side_effect=fake_find), \
                     mock.patch.object(self.installer, "run_command", side_effect=[lsof_err, fuser_err]), \
                     contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(self.installer.gateway_port_listeners(self.args), [])
        out_buf = io.StringIO()
        with mock.patch.object(self.installer, "find_command", side_effect=lambda name, **_: "/usr/bin/lsof" if name == "lsof" else ""), \
             mock.patch.object(self.installer, "run_command", side_effect=PermissionError(errno.EACCES, "Permission denied")), \
             contextlib.redirect_stdout(out_buf):
            self.assertEqual(self.installer.gateway_port_listeners(self.args), [])
        self.assertIn("fuser not found", out_buf.getvalue())

    def test_process_command_oserror_returns_empty_string(self) -> None:
        """PermissionError (EACCES), ENOEXEC, and EIO while spawning ps must return '' cleanly."""
        for err in (
            PermissionError(errno.EACCES, "Permission denied", "/bin/ps"),
            OSError(errno.ENOEXEC, "Exec format error", "/bin/ps"),
            OSError(errno.EIO, "Input/output error", "/bin/ps"),
        ):
            with self.subTest(ps_errno=err.errno):
                with mock.patch.object(self.installer, "resolve_command", return_value=["/bin/ps", "-p", "4242", "-o", "command="]), \
                     mock.patch.object(self.installer.subprocess, "run", side_effect=err):
                    self.assertEqual(self.installer.process_command(4242), "")

    def test_tail_bounds_reads_if_the_log_grows_after_seek(self) -> None:
        class GrowingLog(io.BytesIO):
            def seek(self, offset, whence=0):
                position = super().seek(offset, whence)
                if whence == os.SEEK_END:
                    super().seek(0, os.SEEK_END)
                    self.write(b"x" * 8192)
                    super().seek(position)
                return position

        path = Path(self.tmp.name) / "gateway.log"
        with mock.patch.object(Path, "open", return_value=GrowingLog(b"12345678")):
            self.assertEqual(self.installer.tail_file(path, max_bytes=4), "5678")
        path.write_bytes(b"ok")
        self.assertEqual(self.installer.tail_file(path, max_bytes=4), "ok")

    def test_tail_file_handles_directory_permission_eio_and_enametoolong(self) -> None:
        """tail_file() must return '' cleanly on directory, PermissionError, EIO, and ENAMETOOLONG."""
        dir_log = Path(self.tmp.name) / "log-dir"
        dir_log.mkdir()
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            self.assertEqual(self.installer.tail_file(dir_log), "")
        self.assertIn("Cannot read gateway log", err_buf.getvalue())

        quiet_err = io.StringIO()
        with contextlib.redirect_stderr(quiet_err):
            self.assertEqual(self.installer.tail_file(Path(self.tmp.name) / "missing.log"), "")
        self.assertEqual(quiet_err.getvalue(), "", "missing log file must remain silent during rotation")

        synthetic_path = Path(self.tmp.name) / "synthetic.log"
        for exc in (
            PermissionError(errno.EACCES, "Permission denied", str(synthetic_path)),
            OSError(errno.EIO, "Input/output error", str(synthetic_path)),
            OSError(errno.ENAMETOOLONG, "File name too long", str(synthetic_path)),
        ):
            with self.subTest(open_errno=exc.errno):
                buf = io.StringIO()
                with mock.patch.object(Path, "open", side_effect=exc), contextlib.redirect_stderr(buf):
                    self.assertEqual(self.installer.tail_file(synthetic_path), "")
                self.assertIn("Cannot read gateway log", buf.getvalue())

    @unittest.skipUnless(os.name == "posix", "POSIX file permission bits are required")
    def test_tail_file_real_unreadable_000_file_non_root(self) -> None:
        """A real chmod 0o000 gateway log file must return '' cleanly without raising PermissionError."""
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root bypasses 0o000 POSIX read permission bits")
        unreadable = Path(self.tmp.name) / "unreadable.log"
        unreadable.write_text("gateway diagnostic tail line\n", encoding="utf-8")
        unreadable.chmod(0o000)
        self.addCleanup(lambda: unreadable.chmod(0o600) if unreadable.exists() else None)
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            self.assertEqual(self.installer.tail_file(unreadable), "")
        self.assertIn("Cannot read gateway log", err_buf.getvalue())

    @unittest.skipUnless(os.name == "posix", "POSIX executable stubs are required")
    def test_real_posix_non_executable_and_enoexec_stubs(self) -> None:
        """Real 0o644 (EACCES) and invalid-header 0o755 (ENOEXEC) stubs must degrade cleanly."""
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir()
        no_exec, bad_elf = bin_dir / "helper-noexec", bin_dir / "helper-enoexec"
        no_exec.write_text("#!/bin/sh\necho 1111\n", encoding="utf-8"); no_exec.chmod(0o644)
        bad_elf.write_bytes(b"\x7fELF\x00\x00\x00\x00invalid-exec-header\n"); bad_elf.chmod(0o755)
        good_fuser = bin_dir / "fuser-good"
        good_fuser.write_text("#!/bin/sh\necho 6161\n", encoding="utf-8"); good_fuser.chmod(0o755)
        for broken in (no_exec, bad_elf):
            with self.subTest(stub=broken.name):
                with mock.patch.object(self.installer, "find_command", side_effect=lambda name, _l=str(broken), _f=str(good_fuser), **_: {"lsof": _l, "fuser": _f}.get(name, "")), \
                     contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(self.installer.gateway_port_listeners(self.args), ["6161"])
                with mock.patch.object(self.installer, "find_command", side_effect=lambda name, _p=str(broken), **_: _p if name == "ps" else ""):
                    self.assertEqual(self.installer.process_command(6161), "")

    def test_control_healthy_tail_file_and_port_process_helpers(self) -> None:
        """Control checks: readable log tails and healthy fuser/lsof/ps outputs remain intact."""
        healthy_log = Path(self.tmp.name) / "healthy.log"
        healthy_log.write_text("a" * 4200 + "gateway-ready-tail\n", encoding="utf-8")
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            tail = self.installer.tail_file(healthy_log, max_bytes=4000)
        self.assertEqual(err_buf.getvalue(), "")
        self.assertEqual(len(tail), 4000)
        self.assertTrue(tail.endswith("gateway-ready-tail\n"))
        fuser_ok = subprocess.CompletedProcess(["/usr/bin/fuser", "-n", "tcp", "18789"], 0, stdout="8181\n", stderr="")
        with mock.patch.object(self.installer, "find_command", side_effect=lambda name, **_: "/usr/bin/fuser" if name == "fuser" else ""), \
             mock.patch.object(self.installer, "run_command", return_value=fuser_ok), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.installer.gateway_port_listeners(self.args), ["8181"])
        ps_ok = subprocess.CompletedProcess(["/bin/ps", "-p", "8181", "-o", "command="], 0, stdout="  openclaw gateway --port 18789  \n", stderr="")
        with mock.patch.object(self.installer, "resolve_command", return_value=["/bin/ps", "-p", "8181", "-o", "command="]), \
             mock.patch.object(self.installer.subprocess, "run", return_value=ps_ok):
            self.assertEqual(self.installer.process_command(8181), "openclaw gateway --port 18789")


if __name__ == "__main__":
    unittest.main()
