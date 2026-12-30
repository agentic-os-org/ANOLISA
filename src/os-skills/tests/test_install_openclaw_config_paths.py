#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for OpenClaw config symlink preservation, locking, and dot-segment validation.

Covers:
1. Valid dotfile symlinks are preserved when writing config: locking, staging,
   and ``os.replace`` target the resolved real file (mode 0600), a private
   backup is written cleanly, and ``OPENCLAW_CONFIG_PATH`` keeps the symlink
   spelling.
2. Concurrent writers targeting a valid symlink and its real target share the
   same lock directory instead of splitting locks across link/target parents.
3. Dangling and broken symlinks (``ENOENT``, ``ENOTDIR``, ``ELOOP``) are
   replaced atomically at the link path without creating missing targets or
   parents.
4. Symlinks pointing into an unsearchable (mode-000) directory fail closed
   (``EACCES``) in both real and ``--dry-run`` modes without replacing the link.
5. Unfollowable intermediate ``.`` / ``..`` segments (missing directory,
   regular file, or mode-000 directory) are rejected cleanly in both real and
   ``--dry-run`` modes without creating bogus directories or bypassing
   ``S_ISREG`` checks on directories or FIFOs.
6. Valid existing directory and symlinked-directory ``..`` traversals continue
   to work.
"""

import contextlib
import importlib.util
import io
import json
import os
import runpy
import stat
import subprocess
import sys
import tempfile
import types
import unittest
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
CONFIG_ENV_VAR = "OPENCLAW_CONFIG_PATH"
SKIP_FLAGS = ["--skip-install-openclaw", "--skip-gateway", "--skip-preflight"]
OLD_KEY = "sk-old-placeholder-key"
NEW_KEY = "sk-new-placeholder-key"

OTHER_WRITER = """
import runpy, sys
from pathlib import Path
apply = runpy.run_path(sys.argv[1])["apply_config"]
apply({"plugins": {"allow": [sys.argv[3]]}}, Path(sys.argv[2]))
"""


def _load_installer():
    spec = importlib.util.spec_from_file_location(
        "install_openclaw_config_paths_under_test", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


def _umask_022():
    os.umask(0o022)


def _can_create_symlinks(directory):
    target = directory / "_symlink_probe_target"
    link = directory / "_symlink_probe_link"
    target.write_text("probe", encoding="utf-8")
    try:
        link.symlink_to(target)
        return True
    except (OSError, NotImplementedError):
        return False
    finally:
        for item in (link, target):
            try:
                item.unlink()
            except OSError:
                pass


class OpenClawConfigPathsTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.installer = _load_installer()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-cfg-paths-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _require_symlinks(self):
        if not _can_create_symlinks(self.root):
            self.skipTest("symlinks unavailable in this environment")

    def _run_cli(self, config_path, *extra_flags, cwd=None, home=None):
        cmd = [
            sys.executable,
            "-B",
            str(SCRIPT),
            "--config",
            str(config_path),
            "--api-key",
            NEW_KEY,
            *SKIP_FLAGS,
            *extra_flags,
        ]
        env = {
            "HOME": str(home if home is not None else self.root),
            "PATH": os.defpath,
            "PYTHONUTF8": "1",
        }
        kwargs = {}
        if os.name == "posix":
            kwargs["preexec_fn"] = _umask_022
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=15,
            **kwargs,
        )

    def _run_other_writer(self, target_path, plugin_name):
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                OTHER_WRITER,
                str(SCRIPT),
                str(target_path),
                plugin_name,
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
        )

    def test_valid_dotfile_symlink_preserved_with_0600_target_backup_and_env_spelling(
        self,
    ):
        self._require_symlinks()
        for kind in ("absolute", "relative", "chained"):
            with self.subTest(kind=kind):
                case_root = self.root / ("valid-" + kind)
                dotfiles = case_root / "dotfiles"
                home_cfg_dir = case_root / "home" / ".openclaw"
                dotfiles.mkdir(parents=True)
                home_cfg_dir.mkdir(parents=True)

                original_data = {
                    "gateway": {"mode": "local", "port": 18789},
                    "models": {"providers": {"bailian": {"apiKey": OLD_KEY}}},
                }
                original_text = json.dumps(original_data, indent=2) + "\n"
                real_target = dotfiles / "openclaw-managed.json"
                real_target.write_text(original_text, encoding="utf-8")
                if os.name == "posix":
                    real_target.chmod(0o644)

                link = home_cfg_dir / "openclaw.json"
                hop = None
                if kind == "absolute":
                    link.symlink_to(real_target)
                    expected_readlink = str(real_target)
                elif kind == "relative":
                    rel = os.path.relpath(str(real_target), str(home_cfg_dir))
                    link.symlink_to(rel)
                    expected_readlink = rel
                else:
                    hop = case_root / "hop.json"
                    hop.symlink_to(real_target)
                    link.symlink_to(hop)
                    expected_readlink = str(hop)

                result = self._run_cli(link, home=case_root / "home")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Config written: " + str(link), result.stdout)

                # Symlink must remain intact and point to the original target.
                self.assertTrue(link.is_symlink(), "valid dotfile symlink was clobbered")
                self.assertEqual(os.readlink(str(link)), expected_readlink)
                self.assertEqual(link.resolve(), real_target.resolve())
                if hop is not None:
                    self.assertTrue(hop.is_symlink())

                # Real target must be updated with merged JSON and 0600 mode.
                merged = json.loads(real_target.read_text(encoding="utf-8"))
                self.assertEqual(merged["gateway"]["port"], 18789)
                self.assertEqual(
                    merged["models"]["providers"]["bailian"]["apiKey"], NEW_KEY
                )
                if os.name == "posix":
                    self.assertEqual(_mode_of(real_target), 0o600)

                # Backup must be created privately without leaving staging files.
                backup = home_cfg_dir / "openclaw.json.bak"
                self.assertTrue(backup.is_file())
                self.assertFalse(backup.is_symlink())
                self.assertEqual(backup.read_text(encoding="utf-8"), original_text)
                if os.name == "posix":
                    self.assertEqual(_mode_of(backup), 0o600)
                self.assertEqual(list(dotfiles.glob("*.tmp")), [])
                self.assertEqual(list(home_cfg_dir.glob("*.tmp")), [])
                self.assertEqual(list(dotfiles.glob("*.bak")), [])

                # OPENCLAW_CONFIG_PATH must preserve the symlink spelling.
                args = types.SimpleNamespace(config=str(link))
                self.assertEqual(
                    str(self.installer.resolved_config_path(args)), str(link)
                )
                self.assertEqual(
                    self.installer.openclaw_env(args)[CONFIG_ENV_VAR], str(link)
                )

    def test_config_cannot_depend_on_its_own_backup_slot(self):
        self._require_symlinks()
        for kind in ("direct", "chain", "directory"):
            with self.subTest(kind=kind):
                parent = self.root / kind
                parent.mkdir()
                link = parent / "openclaw.json"
                backup = parent / "openclaw.json.bak"
                if kind == "direct":
                    target = backup
                    link.symlink_to(backup.name)
                elif kind == "chain":
                    target = parent / "settings.json"
                    backup.symlink_to(target.name)
                    hop = parent / "hop.json"
                    hop.symlink_to(backup.name)
                    link.symlink_to(hop)
                else:
                    folder = parent / "profiles"
                    folder.mkdir()
                    target = folder / "settings.json"
                    backup.symlink_to(folder.name, target_is_directory=True)
                    link.symlink_to(Path(backup.name) / target.name)
                original = b'{"gateway": {"port": 18789}}\n'
                target.write_bytes(original)
                links = {p: os.readlink(p) for p in parent.iterdir() if p.is_symlink()}
                entries = set(parent.iterdir())

                for flags in ((), ("--dry-run",)):
                    result = self._run_cli(link, *flags)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("backup path", result.stderr)
                    self.assertIn("--config", result.stderr)
                    self.assertNotIn(NEW_KEY, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(set(parent.iterdir()), entries)
                    self.assertEqual(target.read_bytes(), original)
                    self.assertEqual(link.resolve(), target.resolve())
                    for path, destination in links.items():
                        self.assertEqual(os.readlink(path), destination)

    def test_independent_backup_link_to_the_same_target_is_replaceable(self):
        self._require_symlinks()
        target = self.root / "settings.json"
        original = b'{"gateway": {"port": 18789}}\n'
        target.write_bytes(original)
        link = self.root / "openclaw.json"
        backup = self.root / "openclaw.json.bak"
        link.symlink_to(target.name)
        backup.symlink_to(target.name)

        result = self._run_cli(link)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(link), target.name)
        self.assertFalse(backup.is_symlink())
        self.assertEqual(backup.read_bytes(), original)
        updated = json.loads(link.read_text(encoding="utf-8"))
        self.assertEqual(updated["gateway"]["port"], 18789)
        self.assertIn("bailian", updated["models"]["providers"])

    def test_symlink_and_direct_target_share_lock_serialization(self):
        self._require_symlinks()
        for holder_mode in ("symlink_holds_direct_competes", "direct_holds_symlink_competes"):
            with self.subTest(holder_mode=holder_mode):
                case_root = self.root / holder_mode
                dotfiles = case_root / "dotfiles"
                link_dir = case_root / "home" / ".openclaw"
                dotfiles.mkdir(parents=True)
                link_dir.mkdir(parents=True)

                real_target = dotfiles / "managed.json"
                real_target.write_text('{"gateway":{"mode":"local"}}\n', encoding="utf-8")
                link = link_dir / "openclaw.json"
                link.symlink_to(real_target)

                apply_fn = runpy.run_path(str(SCRIPT))["apply_config"]
                publish = apply_fn.__globals__["write_private_json"]
                attempts = []

                if holder_mode == "symlink_holds_direct_competes":
                    holder_path, competitor_path = link, real_target
                    holder_tag, competitor_tag = "via-link", "via-direct"
                else:
                    holder_path, competitor_path = real_target, link
                    holder_tag, competitor_tag = "via-direct", "via-link"

                def overlap(path, data, **kwargs):
                    before = real_target.read_bytes()
                    attempts.append(self._run_other_writer(competitor_path, competitor_tag))
                    self.assertEqual(real_target.read_bytes(), before)
                    publish(path, data, **kwargs)

                with mock.patch.dict(
                    apply_fn.__globals__, write_private_json=overlap
                ), contextlib.redirect_stdout(io.StringIO()):
                    apply_fn({"plugins": {"allow": [holder_tag]}}, holder_path)

                self.assertEqual(len(attempts), 1)
                self.assertEqual(
                    attempts[0].returncode,
                    1,
                    "concurrent writer across symlink/target must see busy lock: "
                    + attempts[0].stdout
                    + attempts[0].stderr,
                )
                self.assertIn("busy", attempts[0].stderr)
                self.assertTrue(link.is_symlink())
                self.assertEqual(
                    json.loads(real_target.read_text(encoding="utf-8"))["plugins"]["allow"],
                    [holder_tag],
                )

                # Once the lock is released, retrying the competitor merges cleanly.
                retry = self._run_other_writer(competitor_path, competitor_tag)
                self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
                self.assertTrue(link.is_symlink())
                saved = json.loads(real_target.read_text(encoding="utf-8"))
                self.assertEqual(saved["gateway"]["mode"], "local")
                self.assertEqual(saved["plugins"]["allow"], [holder_tag, competitor_tag])

    def test_dangling_and_broken_symlinks_replaced_atomically_without_creating_target(
        self,
    ):
        self._require_symlinks()
        with self.subTest(kind="single_dangling"):
            case_root = self.root / "dangling-single"
            cfg_dir = case_root / "home" / ".openclaw"
            cfg_dir.mkdir(parents=True)
            outside_root = case_root / "outside-missing"
            outside_target = outside_root / "nested" / "target.json"
            link = cfg_dir / "openclaw.json"
            link.symlink_to(outside_target)

            result = self._run_cli(link, home=case_root / "home")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(outside_root.exists())
            self.assertFalse(outside_target.exists())
            self.assertFalse(link.is_symlink())
            self.assertTrue(link.is_file())
            if os.name == "posix":
                self.assertEqual(_mode_of(link), 0o600)
            data = json.loads(link.read_text(encoding="utf-8"))
            self.assertEqual(data["models"]["providers"]["bailian"]["apiKey"], NEW_KEY)
            self.assertEqual(list(cfg_dir.glob("*.tmp")), [])

        with self.subTest(kind="chained_dangling"):
            case_root = self.root / "dangling-chain"
            cfg_dir = case_root / "home" / ".openclaw"
            cfg_dir.mkdir(parents=True)
            outside_root = case_root / "chain-missing"
            hop = case_root / "hop.json"
            hop.symlink_to(outside_root / "target.json")
            link = cfg_dir / "openclaw.json"
            link.symlink_to(hop)

            result = self._run_cli(link, home=case_root / "home")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(outside_root.exists())
            self.assertTrue(hop.is_symlink())
            self.assertFalse(link.is_symlink())
            self.assertTrue(link.is_file())
            if os.name == "posix":
                self.assertEqual(_mode_of(link), 0o600)

        with self.subTest(kind="enotdir_broken_symlink"):
            case_root = self.root / "dangling-enotdir"
            cfg_dir = case_root / "home" / ".openclaw"
            cfg_dir.mkdir(parents=True)
            blocker = case_root / "not-a-dir"
            blocker.write_text("file-content", encoding="utf-8")
            link = cfg_dir / "openclaw.json"
            link.symlink_to(blocker / "child.json")

            result = self._run_cli(link, home=case_root / "home")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(blocker.read_text(encoding="utf-8"), "file-content")
            self.assertFalse(link.is_symlink())
            self.assertTrue(link.is_file())
            if os.name == "posix":
                self.assertEqual(_mode_of(link), 0o600)

        with self.subTest(kind="eloop_symlink_cycle"):
            case_root = self.root / "dangling-eloop"
            cfg_dir = case_root / "home" / ".openclaw"
            cfg_dir.mkdir(parents=True)
            link_a = cfg_dir / "openclaw.json"
            link_b = cfg_dir / "loop-b.json"
            link_a.symlink_to(link_b)
            link_b.symlink_to(link_a)

            result = self._run_cli(link_a, home=case_root / "home")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(link_a.is_symlink())
            self.assertTrue(link_a.is_file())
            self.assertTrue(link_b.is_symlink())
            if os.name == "posix":
                self.assertEqual(_mode_of(link_a), 0o600)

    @unittest.skipIf(
        os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        "Requires non-root POSIX permissions",
    )
    def test_symlink_to_unsearchable_directory_fails_closed(self):
        self._require_symlinks()
        secret_dir = self.root / "unsearchable-target-dir"
        secret_dir.mkdir(mode=0o700)
        real_target = secret_dir / "openclaw.json"
        original = '{"gateway":{"mode":"local"}}\n'
        real_target.write_text(original, encoding="utf-8")

        link_dir = self.root / "home" / ".openclaw"
        link_dir.mkdir(parents=True)
        link = link_dir / "openclaw.json"
        link.symlink_to(real_target)

        self.addCleanup(lambda: os.chmod(str(secret_dir), 0o700))
        os.chmod(str(secret_dir), 0o000)

        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                extra = ("--dry-run",) if dry_run else ()
                result = self._run_cli(link, *extra, home=self.root / "home")
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Cannot read OpenClaw config", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertNotIn("Config written", result.stdout)
                self.assertTrue(link.is_symlink(), "EACCES symlink must not be replaced")
                self.assertEqual(list(link_dir.iterdir()), [link])

                with contextlib.redirect_stdout(io.StringIO()):
                    with self.assertRaisesRegex(SystemExit, "Cannot read OpenClaw config"):
                        self.installer.apply_config(
                            {"gateway": {"mode": "local"}}, link, dry_run=dry_run
                        )

        with self.assertRaisesRegex(SystemExit, "Cannot read OpenClaw config"):
            self.installer.resolved_config_path(types.SimpleNamespace(config=str(link)))

        os.chmod(str(secret_dir), 0o700)
        self.assertEqual(real_target.read_text(encoding="utf-8"), original)

    def test_unfollowable_intermediate_dot_segments_rejected_real_and_dry_run(self):
        can_test_mode000 = os.name == "posix" and (
            not hasattr(os, "geteuid") or os.geteuid() != 0
        )
        target_kinds = ["regular", "directory"]
        if hasattr(os, "mkfifo"):
            target_kinds.append("fifo")

        for target_kind in target_kinds:
            case_root = self.root / ("unfollowable-" + target_kind)
            case_root.mkdir()
            blocker_file = case_root / "regular-file"
            blocker_file.write_text("not-a-dir", encoding="utf-8")

            blocked_dir = case_root / "mode000"
            if can_test_mode000:
                blocked_dir.mkdir(mode=0o700)
                self.addCleanup(
                    lambda d=blocked_dir: os.chmod(str(d), 0o700)
                    if d.exists()
                    else None
                )
                os.chmod(str(blocked_dir), 0o000)

            target = case_root / "openclaw.json"
            if target_kind == "regular":
                target.write_text('{"keep": true}\n', encoding="utf-8")
            elif target_kind == "directory":
                target.mkdir()
            elif target_kind == "fifo":
                os.mkfifo(str(target))

            bad_paths = [
                os.path.join(str(case_root), "missing", "..", "openclaw.json"),
                os.path.join(str(case_root), "missing", ".", "openclaw.json"),
                os.path.join(str(case_root), "regular-file", "..", "openclaw.json"),
                os.path.join(str(case_root), "regular-file", ".", "openclaw.json"),
                "~/missing/../openclaw.json",
                "~/missing/./openclaw.json",
            ]
            if can_test_mode000:
                bad_paths.extend(
                    [
                        os.path.join(str(case_root), "mode000", "..", "openclaw.json"),
                        os.path.join(str(case_root), "mode000", ".", "openclaw.json"),
                    ]
                )

            for bad_path in bad_paths:
                for dry_run in (False, True):
                    with self.subTest(
                        target_kind=target_kind, bad_path=bad_path, dry_run=dry_run
                    ):
                        extra = ("--dry-run",) if dry_run else ()
                        result = self._run_cli(bad_path, *extra, home=case_root)
                        self.assertEqual(
                            result.returncode,
                            1,
                            "expected failure for %r (dry_run=%s): %s%s"
                            % (bad_path, dry_run, result.stdout, result.stderr),
                        )
                        self.assertIn("Invalid --config path", result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
                        self.assertNotIn("Config written", result.stdout)
                        self.assertFalse(
                            (case_root / "missing").exists(),
                            "must not materialize bogus missing/ directory",
                        )

                        if not bad_path.startswith("~"):
                            with contextlib.redirect_stdout(io.StringIO()):
                                with self.assertRaisesRegex(
                                    SystemExit, "Invalid --config path"
                                ):
                                    self.installer.apply_config(
                                        {"gateway": {"mode": "local"}},
                                        bad_path,
                                        dry_run=dry_run,
                                    )
                            self.assertFalse((case_root / "missing").exists())

            with self.subTest(target_kind=target_kind, check="target_intact"):
                if target_kind == "regular":
                    self.assertEqual(target.read_text(encoding="utf-8"), '{"keep": true}\n')
                elif target_kind == "directory":
                    self.assertTrue(target.is_dir())
                elif target_kind == "fifo":
                    self.assertTrue(stat.S_ISFIFO(target.stat().st_mode))
                self.assertFalse((case_root / "openclaw.json.bak").exists())

    def test_valid_existing_dir_and_symlink_dir_dot_dot_still_work(self):
        # 1. Valid existing regular directory before ".."
        real_case = self.root / "valid-real-dir"
        (real_case / "sub").mkdir(parents=True)
        rel_through_real = os.path.join(str(real_case), "sub", "..", "settings.json")

        dry = self._run_cli(rel_through_real, "--dry-run", home=real_case)
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertFalse((real_case / "settings.json").exists())

        live = self._run_cli(rel_through_real, home=real_case)
        self.assertEqual(live.returncode, 0, live.stdout + live.stderr)
        written = real_case / "settings.json"
        self.assertTrue(written.is_file())
        if os.name == "posix":
            self.assertEqual(_mode_of(written), 0o600)
        self.assertEqual(
            json.loads(written.read_text(encoding="utf-8"))["models"]["providers"][
                "bailian"
            ]["apiKey"],
            NEW_KEY,
        )

        # 2. Valid symlinked directory before ".." follows symlink before ".."
        if not _can_create_symlinks(self.root):
            return
        sym_case = self.root / "valid-symlink-dir"
        child = sym_case / "real" / "child"
        child.mkdir(parents=True)
        (sym_case / "alias").symlink_to(child, target_is_directory=True)
        sibling_decoy = sym_case / "settings.json"
        sibling_decoy.write_text('{"decoy": true}\n', encoding="utf-8")

        dry_sym = self._run_cli(
            os.path.join("alias", "..", "settings.json"),
            "--dry-run",
            cwd=sym_case,
            home=sym_case,
        )
        self.assertEqual(dry_sym.returncode, 0, dry_sym.stdout + dry_sym.stderr)

        live_sym = self._run_cli(
            os.path.join("alias", "..", "settings.json"),
            cwd=sym_case,
            home=sym_case,
        )
        self.assertEqual(live_sym.returncode, 0, live_sym.stdout + live_sym.stderr)

        real_settings = sym_case / "real" / "settings.json"
        self.assertTrue(real_settings.is_file())
        self.assertEqual(
            json.loads(real_settings.read_text(encoding="utf-8"))["models"][
                "providers"
            ]["bailian"]["apiKey"],
            NEW_KEY,
        )
        live_sym_update = self._run_cli(
            os.path.join("alias", "..", "settings.json"),
            cwd=sym_case,
            home=sym_case,
        )
        self.assertEqual(
            live_sym_update.returncode, 0, live_sym_update.stdout + live_sym_update.stderr
        )
        self.assertTrue((sym_case / "real" / "settings.json.bak").is_file())
        self.assertEqual(list((sym_case / "real").glob("*.tmp")), [])
        self.assertEqual(
            sibling_decoy.read_text(encoding="utf-8"), '{"decoy": true}\n'
        )

        prev_cwd = Path.cwd()
        self.addCleanup(os.chdir, prev_cwd)
        os.chdir(sym_case)
        env = self.installer.openclaw_env(
            types.SimpleNamespace(config=os.path.join("alias", "..", "settings.json"))
        )
        self.assertTrue(
            Path(os.path.abspath(env[CONFIG_ENV_VAR])).samefile(real_settings)
        )

        # 3. Valid ".." landing on a directory or FIFO is still rejected under --dry-run
        dir_target = sym_case / "real" / "dir-target"
        dir_target.mkdir()
        dir_res = self._run_cli(
            os.path.join("alias", "..", "dir-target"),
            "--dry-run",
            cwd=sym_case,
            home=sym_case,
        )
        self.assertEqual(dir_res.returncode, 1, dir_res.stdout + dir_res.stderr)
        self.assertIn("not a regular file", dir_res.stderr)


if __name__ == "__main__":
    unittest.main()
