#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for OSError and ValueError handling in install_openclaw.find_command()."""

from __future__ import annotations

import errno
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_find_command_oserror", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(os.name == "posix", "POSIX executable probing is required")
class OpenClawFindCommandOSErrorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-find-cmd-oserror-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.blocked_dir, self.valid_dir = self.root / "blocked-bin", self.root / "valid-bin"
        self.blocked_dir.mkdir()
        self.valid_dir.mkdir()

    def _write_executable(self, directory: Path, name: str, body: str = "#!/bin/sh\nexit 0\n") -> Path:
        executable = directory / name
        executable.write_text(body, encoding="utf-8")
        executable.chmod(0o755)
        return executable

    def test_find_command_skips_is_file_oserrors_and_resolves_later_path_entry(self) -> None:
        """PermissionError, ENAMETOOLONG, and EIO from Path.is_file() must not abort PATH probing."""
        target = self._write_executable(self.valid_dir, "openclaw-probe-tool")
        blocked_candidate = str(self.blocked_dir / "openclaw-probe-tool")
        real_is_file = Path.is_file
        path_env = os.pathsep.join([str(self.blocked_dir), str(self.valid_dir)])
        for label, exc in (
            ("EACCES", PermissionError(errno.EACCES, "Permission denied", blocked_candidate)),
            ("ENAMETOOLONG", OSError(errno.ENAMETOOLONG, "File name too long", blocked_candidate)),
            ("EIO", OSError(errno.EIO, "Input/output error", blocked_candidate)),
        ):
            with self.subTest(error=label):
                def flaky_is_file(path_obj: Path, _exc=exc) -> bool:
                    if str(path_obj) == blocked_candidate:
                        raise _exc
                    return real_is_file(path_obj)
                with mock.patch.object(Path, "is_file", autospec=True, side_effect=flaky_is_file):
                    resolved = self.installer.find_command("openclaw-probe-tool", path_env=path_env)
                self.assertEqual(resolved, str(target), f"find_command() must skip {label} from Path.is_file() and find later PATH entry")

    def test_find_command_skips_os_access_oserrors_and_resolves_later_path_entry(self) -> None:
        """PermissionError and EIO raised by os.access() on an earlier candidate must fall through."""
        shadow = self._write_executable(self.blocked_dir, "openclaw-access-tool")
        target = self._write_executable(self.valid_dir, "openclaw-access-tool")
        real_access = os.access
        path_env = os.pathsep.join([str(self.blocked_dir), str(self.valid_dir)])
        for label, exc in (
            ("EACCES", PermissionError(errno.EACCES, "Permission denied", str(shadow))),
            ("EIO", OSError(errno.EIO, "Input/output error", str(shadow))),
        ):
            with self.subTest(error=label):
                def flaky_access(path_obj, mode, _exc=exc) -> bool:
                    if str(path_obj) == str(shadow):
                        raise _exc
                    return real_access(path_obj, mode)
                with mock.patch.object(self.installer.os, "access", side_effect=flaky_access):
                    resolved = self.installer.find_command("openclaw-access-tool", path_env=path_env)
                self.assertEqual(resolved, str(target), f"find_command() must skip {label} from os.access() and continue searching PATH")

    def test_find_command_skips_embedded_nul_and_overlong_path_entries(self) -> None:
        """Embedded NUL bytes (ValueError), kernel ENAMETOOLONG entries, and empty names must fail closed."""
        target = self._write_executable(self.valid_dir, "openclaw-nul-tool")
        path_env = os.pathsep.join([f"{self.root}/bad\x00dir", "/" + ("segment-" * 600), str(self.valid_dir)])
        self.assertEqual(self.installer.find_command("openclaw-nul-tool", path_env=path_env), str(target), "find_command() must skip NUL-byte and ENAMETOOLONG PATH entries before valid directories")
        self.assertEqual(self.installer.find_command("bad\x00tool", path_env=str(self.valid_dir)), "", "find_command() must return empty string instead of raising ValueError on NUL in command name")
        self.assertEqual(self.installer.find_command("", path_env=str(self.valid_dir)), "", "find_command() must return empty string for an empty command name")

    def test_all_probes_raising_oserror_returns_empty_and_keeps_resolve_command_unchanged(self) -> None:
        """When every PATH and fallback probe raises OSError, discovery returns empty and preserves argv."""
        path_env = os.pathsep.join([str(self.blocked_dir), str(self.valid_dir)])
        with mock.patch.object(Path, "is_file", side_effect=PermissionError(errno.EACCES, "denied")):
            self.assertEqual(self.installer.find_command("mytool", path_env=path_env), "", "find_command() must return empty string when all PATH and fallback probes raise OSError")
            with mock.patch.dict(os.environ, {"PATH": path_env}, clear=False):
                self.assertFalse(self.installer.command_exists("mytool"), "command_exists() must return False when all candidate probes raise OSError")
            resolved_cmd = self.installer.resolve_command(["mytool", "--version"], env={"PATH": path_env})
        self.assertEqual(resolved_cmd, ["mytool", "--version"], "resolve_command() must return the original argv list unchanged when discovery fails")

    def test_real_unsearchable_directory_in_path_falls_through_for_non_root(self) -> None:
        """A real POSIX 0o000 directory ahead of a valid bin directory must not abort discovery."""
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root bypasses POSIX 0o000 directory search permission bits")
        unsearchable = self.root / "locked-000-bin"
        unsearchable.mkdir()
        self._write_executable(unsearchable, "openclaw-real-perm-tool")
        target = self._write_executable(self.valid_dir, "openclaw-real-perm-tool")
        unsearchable.chmod(0o000)
        self.addCleanup(lambda: unsearchable.chmod(0o700))
        path_env = os.pathsep.join([str(unsearchable), str(self.valid_dir)])
        self.assertEqual(self.installer.find_command("openclaw-real-perm-tool", path_env=path_env), str(target), "find_command() must bypass a real 0o000 unsearchable directory and resolve the later executable")
        self.assertEqual(self.installer.resolve_command(["openclaw-real-perm-tool", "--check"], env={"PATH": path_env}), [str(target), "--check"], "resolve_command() must resolve executables positioned after a real 0o000 PATH directory")

    def test_resolve_command_end_to_end_skips_inaccessible_and_nul_entries(self) -> None:
        """resolve_command() must preserve trailing arguments while skipping invalid and blocked PATH entries."""
        target = self._write_executable(self.valid_dir, "openclaw-e2e-tool")
        blocked_candidate = str(self.blocked_dir / "openclaw-e2e-tool")
        real_is_file = Path.is_file
        def flaky_is_file(path_obj: Path) -> bool:
            if str(path_obj) == blocked_candidate:
                raise PermissionError(errno.EACCES, "Permission denied", blocked_candidate)
            return real_is_file(path_obj)
        path_env = os.pathsep.join([f"{self.root}/corrupt\x00entry", str(self.blocked_dir), str(self.valid_dir)])
        with mock.patch.object(Path, "is_file", autospec=True, side_effect=flaky_is_file):
            resolved = self.installer.resolve_command(["openclaw-e2e-tool", "--format", "json"], env={"PATH": path_env})
        self.assertEqual(resolved, [str(target), "--format", "json"], "resolve_command() must preserve trailing arguments while skipping invalid and inaccessible PATH entries")


if __name__ == "__main__":
    unittest.main()
