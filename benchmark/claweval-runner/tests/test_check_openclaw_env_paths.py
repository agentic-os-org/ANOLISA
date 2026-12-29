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

"""Filesystem boundaries for a profile reached through directory links."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_openclaw_env.py"
spec = importlib.util.spec_from_file_location("check_env_paths", SCRIPT)
assert spec is not None and spec.loader is not None
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)

CANDIDATES = (
    "workspace-claweval-live",
    "agents/ClawEval-Live",
    "mcporter/claw-eval-live.JSON",
)
BACKUPS = (".bak", ".last-good")


class ProfilePaths(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        try:
            (self.root / "probe").symlink_to(".", target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory symlinks unavailable: {exc}")
        (self.root / "probe").unlink()

    def profile(self, name: str) -> tuple[Path, Path]:
        root = self.root / name
        target = root / "profiles" / "main.json"
        target.parent.mkdir(parents=True)
        target.write_bytes(b'{"owner":"main"}\n')
        return root / "openclaw.json", target

    def directory_chain(self, root: Path, candidate: str) -> Path:
        """Hide a cleanup-shaped directory link behind a neutral alias."""
        hop = root / candidate
        hop.parent.mkdir(exist_ok=True)
        destination = os.path.relpath(root / "profiles", hop.parent)
        hop.symlink_to(destination, target_is_directory=True)
        (root / "current").symlink_to(candidate, target_is_directory=True)
        return hop

    def test_check_excludes_each_intermediate_link(self) -> None:
        for candidate in CANDIDATES:
            with self.subTest(candidate=candidate):
                config, target = self.profile(Path(candidate).name)
                hop = self.directory_chain(config.parent, candidate)
                config.symlink_to("current/main.json")
                self.assertTrue(config.samefile(target))
                self.assertEqual(checker.check_filesystem(config), [])
                self.assertTrue(hop.is_symlink())

    def test_fix_unlinks_only_unused_aliases_of_the_same_directory(self) -> None:
        for candidate in CANDIDATES:
            with self.subTest(candidate=candidate):
                config, target = self.profile(Path(candidate).name)
                hop = self.directory_chain(config.parent, candidate)
                config.symlink_to("current/main.json")
                stale = hop.with_name(hop.name.lower().replace("live", "old"))
                stale.symlink_to(target.parent, target_is_directory=True)

                self.assertEqual(checker._fix_filesystem(config), [f"removed {stale}"])
                self.assertFalse(stale.is_symlink())
                self.assertTrue(hop.is_symlink())
                self.assertTrue(config.samefile(target))
                self.assertEqual(checker.check_filesystem(config), [])

    def test_real_directories_containing_a_hidden_link_survive(self) -> None:
        for candidate in CANDIDATES[:2]:
            with self.subTest(candidate=candidate):
                config, target = self.profile(Path(candidate).name)
                live = config.parent / candidate
                nested = live / "user" / "settings"
                nested.mkdir(parents=True)
                note = live / "notes"
                note.write_bytes(b"personal data")
                (nested / "active").symlink_to(target.parent, target_is_directory=True)
                selected = config.parent / "selected"
                selected.symlink_to(nested / "active", target_is_directory=True)
                config.symlink_to("selected/main.json")

                self.assertEqual(checker._fix_filesystem(config), [])
                self.assertEqual(note.read_bytes(), b"personal data")
                self.assertTrue(config.samefile(target))

    def test_config_parent_itself_crosses_an_artifact(self) -> None:
        for candidate in CANDIDATES:
            with self.subTest(candidate=candidate):
                config, target = self.profile(Path(candidate).name)
                root = config.parent
                target.rename(config)
                hop = root / candidate
                hop.parent.mkdir(exist_ok=True)
                hop.symlink_to(root, target_is_directory=True)
                alias = root / "state"
                alias.symlink_to(candidate, target_is_directory=True)
                selected = alias / config.name
                self.assertTrue(selected.samefile(config))
                self.assertEqual(checker._fix_filesystem(selected), [])
                self.assertTrue(selected.samefile(config))

    def test_relative_targets_start_at_the_link_parent(self) -> None:
        for link in ("../workspace-claweval-live", "../agents/claweval-live"):
            with self.subTest(link=link):
                config, target = self.profile(Path(link).name)
                aliases = config.parent / "aliases with spaces"
                aliases.mkdir()
                hop = aliases / link
                hop.parent.mkdir(exist_ok=True)
                hop.symlink_to(target.parent, target_is_directory=True)
                (aliases / "current").symlink_to(link, target_is_directory=True)
                config.symlink_to("aliases with spaces/current/main.json")

                self.assertEqual(checker.check_filesystem(config), [])
                self.assertEqual(checker._fix_filesystem(config), [])
                self.assertTrue(config.samefile(target))

    def test_parent_step_after_a_link_retains_both_directories(self) -> None:
        config, target = self.profile("parent-step")
        root = config.parent
        child = root / "workspace-claweval-live" / "child"
        child.mkdir(parents=True)
        (root / "current").symlink_to(child, target_is_directory=True)
        (child.parent / "profile").symlink_to(target.parent, target_is_directory=True)
        config.symlink_to("current/../profile/main.json")

        self.assertTrue(config.samefile(target))
        self.assertEqual(checker._fix_filesystem(config), [])
        self.assertTrue(child.is_dir())
        self.assertTrue(config.samefile(target))

    def test_distinct_links_in_a_single_path_are_all_retained(self) -> None:
        config, target = self.profile("successive")
        root = config.parent
        first = root / "workspace-claweval-first"
        second = root / "agents" / "claweval-second"
        second.parent.mkdir()
        first.symlink_to("agents", target_is_directory=True)
        second.symlink_to("../profiles", target_is_directory=True)
        (root / "current").symlink_to(f"{first.name}/{second.name}", target_is_directory=True)
        config.symlink_to("current/main.json")

        self.assertEqual(checker._fix_filesystem(config), [])
        for link in (first, second):
            self.assertTrue(link.is_symlink())
        self.assertTrue(config.samefile(target))

    def test_both_named_backups_keep_their_own_directory_links(self) -> None:
        config, target = self.profile("named")
        config.symlink_to(target)
        for suffix in BACKUPS:
            folder = config.parent / f"workspace-claweval-backup{suffix}"
            folder.symlink_to(target.parent, target_is_directory=True)
            alias = config.parent / f"saved{suffix}"
            alias.symlink_to(folder.name, target_is_directory=True)
            (target.parent / f"copy{suffix}").write_bytes(suffix.encode())
            Path(str(config) + suffix).symlink_to(f"{alias.name}/copy{suffix}")

        self.assertEqual(checker._fix_filesystem(config), [])
        for suffix in BACKUPS:
            self.assertEqual(Path(str(config) + suffix).read_bytes(), suffix.encode())

    def test_resolved_target_backup_depends_on_a_directory_link(self) -> None:
        for suffix in BACKUPS:
            with self.subTest(suffix=suffix):
                config, target = self.profile(suffix)
                config.symlink_to(target)
                self.directory_chain(config.parent, "agents/claweval-live")
                saved = target.parent / "saved.json"
                saved.write_bytes(b"previous")
                backup = Path(str(target) + suffix)
                backup.symlink_to("../current/saved.json")

                self.assertEqual(checker.check_filesystem(config), [])
                self.assertEqual(checker._fix_filesystem(config), [])
                self.assertEqual(backup.read_bytes(), b"previous")

    def test_backup_and_config_reach_the_same_file_by_different_routes(self) -> None:
        for suffix in BACKUPS:
            with self.subTest(suffix=suffix):
                config, target = self.profile(suffix)
                self.directory_chain(config.parent, "workspace-claweval-backup")
                config.symlink_to(target)
                backup = Path(str(config) + suffix)
                backup.symlink_to("current/main.json")

                self.assertEqual(checker._fix_filesystem(config), [])
                self.assertTrue(backup.samefile(config))

    def test_missing_backup_destination_keeps_existing_links(self) -> None:
        for suffix in BACKUPS:
            with self.subTest(suffix=suffix):
                config, target = self.profile(suffix)
                target.rename(config)
                hop = self.directory_chain(config.parent, "workspace-claweval-live")
                backup = Path(str(config) + suffix)
                backup.symlink_to("current/future.json")
                self.assertFalse(backup.exists())

                self.assertEqual(checker._fix_filesystem(config), [])
                self.assertTrue(hop.is_symlink())
                (target.parent / "future.json").write_bytes(b"saved")
                self.assertEqual(backup.read_bytes(), b"saved")

    def test_backup_link_cycle_does_not_block_unrelated_cleanup(self) -> None:
        config, target = self.profile("cycle")
        target.rename(config)
        first, second = [Path(str(config) + suffix) for suffix in BACKUPS]
        first.symlink_to(second.name)
        second.symlink_to(first.name)
        stale = config.parent / "workspace-claweval-old"
        stale.mkdir()

        self.assertEqual(checker._fix_filesystem(config), [f"removed {stale}"])
        for link in (first, second):
            self.assertTrue(link.is_symlink())
        self.assertEqual(checker.check_filesystem(config), [])

    def test_unreadable_directory_link_stops_filesystem_cleanup(self) -> None:
        config, _ = self.profile("denied")
        root = config.parent
        hop = self.directory_chain(root, "workspace-claweval-live")
        config.symlink_to("current/main.json")
        stale = root / "agents" / "claweval-stale"
        stale.mkdir(parents=True)
        readlink = Path.readlink

        def deny_intermediate(path: Path) -> Path:
            if path == hop:
                raise PermissionError("cannot read intermediate link")
            return readlink(path)

        with patch.object(Path, "readlink", deny_intermediate):
            issues = checker.check_filesystem(config)
            self.assertEqual(len(issues), 1)
            self.assertIn("cannot read intermediate link", issues[0])
            self.assertEqual(checker._fix_filesystem(config), [])
        self.assertTrue(stale.is_dir())
        self.assertTrue(hop.is_symlink())
        self.assertTrue(config.is_file())
