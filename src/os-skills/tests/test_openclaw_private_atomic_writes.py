# Copyright 2026 Alibaba Cloud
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

"""Regression tests for private atomic credential/backup writes in install_openclaw.py.

Covers security and atomicity defects across all five secret-bearing write sites
in src/os-skills/ai/install-openclaw/scripts/install_openclaw.py
(openclaw.json, openclaw.json.bak, devices/paired.json, identity/device-auth.json,
and identity/device-auth.json.bak):
1. Staging writes opened predictable `<name>.tmp` files under the caller's umask
   before calling chmod, leaving a pre-chmod world-readable window and clobbering
   or following pre-existing `<name>.tmp` files/symlinks.
2. Backups wrote cleartext secrets with `Path.write_bytes()` under the caller's
   umask before calling chmod, exposing secrets until chmod completed, following
   a pre-existing `<name>.bak` symlink, and truncating backups non-atomically.
3. Failed writes or `os.replace()` errors left `<name>.tmp` files containing
   cleartext API keys or operator tokens behind on disk.
4. An `OSError` reading `identity/device-auth.json` in
   `clear_cached_operator_device_auth()` re-read the same path in the except
   block and raised an unhandled `OSError`.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Must stay set while loading the skill script so no __pycache__ is written into
# the skill tree (which would break raw packaging's tracked-file check).
sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)

API_KEY = "sk-test-placeholder-not-a-real-key"
OLD_API_KEY = "sk-rotated-placeholder-not-a-real-key"
OPERATOR_TOKEN = "operator-token-placeholder-not-a-real-token"


def _load_installer():
    spec = importlib.util.spec_from_file_location(
        "install_openclaw_private_atomic_writes", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _config_payload(api_key: str) -> dict:
    return {
        "models": {
            "providers": {
                "bailian": {
                    "apiKey": api_key,
                    "baseUrl": "https://dashscope.aliyuncs.com/apps/anthropic",
                }
            }
        }
    }


def _mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class OpenClawPrivateAtomicWritesTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def _symlink_or_skip(self, link_path: Path, target_path: Path) -> None:
        try:
            link_path.symlink_to(target_path)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"symlinks are unavailable in this environment: {exc}")

    def _write_device_auth(self, root: Path) -> Path:
        path = root / "identity" / "device-auth.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "role": "operator",
                    "tokens": {
                        "operator": {
                            "accessToken": OPERATOR_TOKEN,
                            "scopes": ["operator.read"],
                        },
                        "viewer": {
                            "accessToken": "viewer-token-placeholder",
                            "scopes": ["viewer.read"],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        return path

    def _write_paired_devices(self, root: Path) -> Path:
        path = root / "devices" / "paired.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "read-only-device": {
                        "role": "operator",
                        "scopes": ["operator.read"],
                        "tokens": {"operator": {"accessToken": OPERATOR_TOKEN}},
                    },
                    "admin-device": {"role": "operator", "scopes": ["operator.admin"]},
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_apply_config_ignores_preexisting_fixed_tmp_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "openclaw.json"
            decoy_tmp = root / "openclaw.json.tmp"
            decoy_tmp.write_text("unrelated-content", encoding="utf-8")

            with contextlib.redirect_stdout(io.StringIO()):
                self.installer.apply_config(_config_payload(API_KEY), config_path)

            self.assertEqual(
                json.loads(config_path.read_text(encoding="utf-8")),
                _config_payload(API_KEY),
            )
            self.assertTrue(decoy_tmp.exists())
            self.assertEqual(
                decoy_tmp.read_text(encoding="utf-8"), "unrelated-content"
            )

    def test_device_auth_and_paired_rewrites_ignore_preexisting_fixed_tmp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "openclaw.json"
            args = argparse.Namespace(config=str(config_path))

            device_auth = self._write_device_auth(root)
            device_decoy = device_auth.with_name("device-auth.json.tmp")
            device_decoy.write_text("decoy-auth", encoding="utf-8")

            paired = self._write_paired_devices(root)
            paired_decoy = paired.with_name("paired.json.tmp")
            paired_decoy.write_text("decoy-paired", encoding="utf-8")

            with contextlib.redirect_stdout(io.StringIO()):
                self.installer.clear_cached_operator_device_auth(args)
                self.installer.clear_read_only_operator_pairings(args)

            self.assertEqual(device_decoy.read_text(encoding="utf-8"), "decoy-auth")
            self.assertEqual(paired_decoy.read_text(encoding="utf-8"), "decoy-paired")
            self.assertNotIn(
                "operator", json.loads(device_auth.read_text(encoding="utf-8"))["tokens"]
            )
            self.assertNotIn(
                "read-only-device", json.loads(paired.read_text(encoding="utf-8"))
            )

    def test_backup_writes_replace_symlinks_instead_of_following_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            victim = root / "victim.txt"
            victim.write_text("do-not-overwrite", encoding="utf-8")

            config_path = root / "openclaw.json"
            config_path.write_text(
                json.dumps(_config_payload(OLD_API_KEY)), encoding="utf-8"
            )
            config_bak = config_path.with_name("openclaw.json.bak")
            self._symlink_or_skip(config_bak, victim)

            with contextlib.redirect_stdout(io.StringIO()):
                self.installer.apply_config(_config_payload(API_KEY), config_path)

            self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-overwrite")
            self.assertFalse(config_bak.is_symlink())
            self.assertIn(OLD_API_KEY, config_bak.read_text(encoding="utf-8"))

            device_auth = root / "identity" / "device-auth.json"
            device_auth.parent.mkdir(parents=True, exist_ok=True)
            device_auth.write_bytes(b'{"tokens": "\xff"}')
            auth_bak = device_auth.with_name("device-auth.json.bak")
            self._symlink_or_skip(auth_bak, victim)

            args = argparse.Namespace(config=str(config_path))
            with contextlib.redirect_stdout(io.StringIO()):
                self.installer.clear_cached_operator_device_auth(args)

            self.assertEqual(victim.read_text(encoding="utf-8"), "do-not-overwrite")
            self.assertFalse(auth_bak.is_symlink())
            self.assertEqual(auth_bak.read_bytes(), b'{"tokens": "\xff"}')

    def test_tmp_symlink_is_never_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            victim = root / "victim.txt"
            victim.write_text("untouched-victim", encoding="utf-8")

            config_path = root / "openclaw.json"
            tmp_link = root / "openclaw.json.tmp"
            self._symlink_or_skip(tmp_link, victim)

            with contextlib.redirect_stdout(io.StringIO()):
                self.installer.apply_config(_config_payload(API_KEY), config_path)

            self.assertEqual(victim.read_text(encoding="utf-8"), "untouched-victim")
            self.assertTrue(tmp_link.is_symlink())
            self.assertIn(API_KEY, config_path.read_text(encoding="utf-8"))

    def test_encoding_failure_preserves_the_recovery_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "openclaw.json"
            backup = root / "openclaw.json.bak"
            current = br'{"agents":{"list":[{"id":"main","name":"\ud83d"}]}}'
            previous = b'{"gateway":{"mode":"local"}}'
            config.write_bytes(current)
            backup.write_bytes(previous)

            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(SystemExit, "unpaired Unicode surrogate"):
                    self.installer.apply_config(_config_payload(API_KEY), config)

            self.assertEqual(config.read_bytes(), current)
            self.assertEqual(backup.read_bytes(), previous)
            self.assertEqual(set(root.iterdir()), {config, backup})

    def test_config_write_error_does_not_create_a_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "openclaw.json"
            current = b'{"gateway":{"mode":"local"}}'
            config.write_bytes(current)
            with (
                mock.patch.object(
                    self.installer.json,
                    "dump",
                    side_effect=OSError(errno.ENOSPC, "No space left on device"),
                ),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaises(OSError) as raised,
            ):
                self.installer.apply_config(_config_payload(API_KEY), config)

            self.assertEqual(raised.exception.errno, errno.ENOSPC)
            self.assertEqual(config.read_bytes(), current)
            self.assertEqual(list(root.iterdir()), [config])

    def test_late_flush_error_keeps_both_files_and_allows_retry(self) -> None:
        real_fdopen = os.fdopen

        @contextlib.contextmanager
        def fail_on_close(fd, mode, **kwargs):
            with real_fdopen(fd, mode, **kwargs) as fh:
                yield fh
            if mode == "w":
                raise OSError(errno.ENOSPC, "late flush failure")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "openclaw.json"
            backup = root / "openclaw.json.bak"
            current = b'{"gateway":{"mode":"local"}}'
            previous = b'{"gateway":{"mode":"remote"}}'
            config.write_bytes(current)
            backup.write_bytes(previous)

            with (
                mock.patch.object(self.installer.os, "fdopen", fail_on_close),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(OSError, "late flush failure"),
            ):
                self.installer.apply_config(_config_payload(API_KEY), config)

            self.assertEqual(config.read_bytes(), current)
            self.assertEqual(backup.read_bytes(), previous)
            self.assertEqual(set(root.iterdir()), {config, backup})
            with contextlib.redirect_stdout(io.StringIO()):
                self.installer.apply_config(_config_payload(API_KEY), config)
            self.assertEqual(backup.read_bytes(), current)
            self.assertIn(API_KEY, config.read_text(encoding="utf-8"))

    def test_failed_replace_cleans_up_staging_files_across_all_write_sites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "openclaw.json"
            config_path.write_text(
                json.dumps(_config_payload(OLD_API_KEY)), encoding="utf-8"
            )
            args = argparse.Namespace(config=str(config_path))

            with mock.patch.object(
                self.installer.os, "replace", side_effect=OSError("simulated replace error")
            ):
                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaises(OSError):
                        self.installer.apply_config(_config_payload(API_KEY), config_path)
            self.assertEqual(list(root.glob("*.tmp")), [])
            self.assertIn(OLD_API_KEY, config_path.read_text(encoding="utf-8"))

            paired = self._write_paired_devices(root)
            with mock.patch.object(
                self.installer.os, "replace", side_effect=OSError("simulated replace error")
            ):
                stderr = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                    self.installer.clear_read_only_operator_pairings(args)
            self.assertIn("simulated replace error", stderr.getvalue())
            self.assertEqual(list(paired.parent.glob("*.tmp")), [])

            device_auth = self._write_device_auth(root)
            with mock.patch.object(
                self.installer.os, "replace", side_effect=OSError("simulated replace error")
            ):
                stderr = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                    self.installer.clear_cached_operator_device_auth(args)
            self.assertIn("simulated replace error", stderr.getvalue())
            self.assertEqual(list(device_auth.parent.glob("*.tmp")), [])

            device_auth.write_text("NOT JSON {{{", encoding="utf-8")
            with mock.patch.object(
                self.installer.os, "replace", side_effect=OSError("simulated replace error")
            ):
                stderr = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                    self.installer.clear_cached_operator_device_auth(args)
            self.assertIn("simulated replace error", stderr.getvalue())
            self.assertEqual(list(device_auth.parent.glob("*.tmp")), [])
            self.assertTrue(device_auth.exists())

    def test_clear_cached_device_auth_handles_read_oserror_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "openclaw.json"
            device_auth = root / "identity" / "device-auth.json"
            device_auth.parent.mkdir(parents=True, exist_ok=True)
            # A directory at the cache path triggers OSError on read on all OSes.
            device_auth.mkdir()
            args = argparse.Namespace(config=str(config_path))

            with contextlib.redirect_stdout(io.StringIO()):
                self.installer.clear_cached_operator_device_auth(args)

            self.assertTrue(device_auth.is_dir())
            self.assertFalse(device_auth.with_name("device-auth.json.bak").exists())

    @unittest.skipUnless(os.name == "posix", "POSIX file modes are required")
    def test_all_secret_files_and_backups_are_0600_from_creation_without_chmod(self) -> None:
        """Even with post-creation chmod disabled, every written inode starts 0600."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "openclaw.json"
            config_path.write_text(
                json.dumps(_config_payload(OLD_API_KEY)), encoding="utf-8"
            )
            config_path.chmod(0o644)
            args = argparse.Namespace(config=str(config_path))

            paired = self._write_paired_devices(root)
            paired.chmod(0o644)
            device_auth = self._write_device_auth(root)
            device_auth.chmod(0o644)

            observed_json_modes: list[int] = []
            real_dump = self.installer.json.dump

            def spy_dump(obj, fp, *dump_args, **dump_kwargs):
                observed_json_modes.append(stat.S_IMODE(os.fstat(fp.fileno()).st_mode))
                return real_dump(obj, fp, *dump_args, **dump_kwargs)

            config_bak = config_path.with_name("openclaw.json.bak")
            config_bak.write_text("stale-world-readable-backup", encoding="utf-8")
            config_bak.chmod(0o644)

            old_umask = os.umask(0o022)
            try:
                with mock.patch.object(
                    self.installer, "restrict_to_owner", lambda *_args, **_kwargs: None
                ), mock.patch.object(
                    self.installer.json, "dump", side_effect=spy_dump
                ), contextlib.redirect_stdout(io.StringIO()):
                    self.installer.apply_config(_config_payload(API_KEY), config_path)
                    self.installer.clear_read_only_operator_pairings(args)
                    self.installer.clear_cached_operator_device_auth(args)
                    device_auth_rewrite_mode = _mode_of(device_auth)

                    device_auth.write_text("NOT JSON {{{", encoding="utf-8")
                    device_auth.chmod(0o644)
                    self.installer.clear_cached_operator_device_auth(args)
            finally:
                os.umask(old_umask)

            self.assertEqual(observed_json_modes, [0o600, 0o600, 0o600])
            self.assertEqual(_mode_of(config_path), 0o600)
            self.assertEqual(_mode_of(config_path.with_name("openclaw.json.bak")), 0o600)
            self.assertEqual(_mode_of(paired), 0o600)
            self.assertEqual(device_auth_rewrite_mode, 0o600)
            self.assertEqual(
                _mode_of(device_auth.with_name("device-auth.json.bak")), 0o600
            )


if __name__ == "__main__":
    unittest.main()
