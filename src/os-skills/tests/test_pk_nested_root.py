"""Regression tests for tracked nested Skill roots in raw payload checks."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGING = Path(__file__).resolve().parents[1] / "packaging"
sys.path.insert(0, str(PACKAGING))
import release_catalog


class NestedSkillRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.source = Path(self.temporary.name)
        self.skill = self.source / "ai/example"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text("root\n", encoding="utf-8")
        (self.source / "packaging").mkdir()
        (self.source / "packaging/released-skills.txt").write_text(
            "ai/example\n", encoding="utf-8"
        )
        subprocess.run(["git", "init", "-q", str(self.source)], check=True)
        self._git_add("ai/example/SKILL.md", "packaging/released-skills.txt")

    def _git_add(self, *paths: str) -> None:
        subprocess.run(
            ["git", "-C", str(self.source), "add", "--", *paths],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def _check(self) -> None:
        release_catalog.check_payload(self.source, [Path("ai/example")])

    def _nested(self, content: str = "nested\n") -> Path:
        path = self.skill / "references" / "SKILL.md"
        path.parent.mkdir()
        path.write_text(content, encoding="utf-8")
        return path

    def test_untracked_nested_skill_is_ignored(self) -> None:
        nested = self._nested()
        self._check()
        self.assertTrue(nested.is_file())

    def test_tracked_nested_skill_is_rejected(self) -> None:
        nested = self._nested()
        self._git_add("ai/example/references/SKILL.md")
        with self.assertRaisesRegex(ValueError, "contains another Skill") as raised:
            self._check()
        self.assertIn(str(nested.relative_to(self.source)), str(raised.exception))

    def test_nested_skill_below_untracked_directory_is_still_ignored(self) -> None:
        nested = self.skill / "draft" / "notes" / "SKILL.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("draft\n", encoding="utf-8")
        self._check()

    def test_sibling_with_same_prefix_is_not_in_payload(self) -> None:
        sibling = self.source / "ai/example-copy/SKILL.md"
        sibling.parent.mkdir()
        sibling.write_text("sibling\n", encoding="utf-8")
        self._git_add("ai/example-copy/SKILL.md")
        self._check()

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symbolic links")
    def test_untracked_symlink_is_rejected(self) -> None:
        link = self.skill / "draft-link"
        link.symlink_to(self.source / "outside.txt")
        with self.assertRaisesRegex(ValueError, "contains a symlink"):
            self._check()

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symbolic links")
    def test_tracked_symlink_is_rejected(self) -> None:
        target = self.source / "outside.txt"
        target.write_text("outside\n", encoding="utf-8")
        link = self.skill / "linked.txt"
        link.symlink_to(target)
        self._git_add("outside.txt", "ai/example/linked.txt")
        with self.assertRaisesRegex(ValueError, "contains a symlink"):
            self._check()

    def test_non_git_source_uses_conservative_nested_check(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            folder = source / "ai/example"
            (folder / "nested").mkdir(parents=True)
            (folder / "SKILL.md").write_text("root\n", encoding="utf-8")
            (folder / "nested/SKILL.md").write_text("nested\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "contains another Skill"):
                release_catalog.check_payload(source, [Path("ai/example")])

    def test_paths_cli_keeps_strict_tree_validation(self) -> None:
        self._nested()
        result = subprocess.run(
            [sys.executable, str(PACKAGING / "release_catalog.py"), "paths", str(self.source)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("contains another Skill", result.stderr)

    def test_paths_cli_rejects_tracked_nested_skill(self) -> None:
        self._nested()
        self._git_add("ai/example/references/SKILL.md")
        result = subprocess.run(
            [sys.executable, str(PACKAGING / "release_catalog.py"), "paths", str(self.source)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("contains another Skill", result.stderr)
        self.assertIn("ai/example/references/SKILL.md", result.stderr)

    def test_stage_cli_keeps_strict_tree_validation(self) -> None:
        self._nested()
        destination = self.source / "stage"
        result = subprocess.run(
            [
                sys.executable,
                str(PACKAGING / "release_catalog.py"),
                "stage",
                str(self.source),
                str(destination),
                "--layout",
                "flat",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("contains another Skill", result.stderr)
        self.assertFalse(destination.exists())

    def test_stage_cli_rejects_tracked_nested_skill(self) -> None:
        self._nested()
        self._git_add("ai/example/references/SKILL.md")
        destination = self.source / "stage"
        result = subprocess.run(
            [
                sys.executable,
                str(PACKAGING / "release_catalog.py"),
                "stage",
                str(self.source),
                str(destination),
                "--layout",
                "flat",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("contains another Skill", result.stderr)
        self.assertFalse(destination.exists())

    def test_tracked_utf8_path_is_decoded_for_membership(self) -> None:
        reference = self.skill / "references" / "café.txt"
        reference.parent.mkdir()
        reference.write_text("unicode\n", encoding="utf-8")
        self._git_add("ai/example/references/café.txt")
        tracked = release_catalog._tracked_paths(self.source)
        self.assertIn("ai/example/references/café.txt", tracked)

    def test_surrogate_escaped_path_matches_tracked_utf8_path(self) -> None:
        nested = self.skill / "café" / "SKILL.md"
        nested.parent.mkdir()
        nested.write_text("nested\n", encoding="utf-8")
        self._git_add("ai/example/café/SKILL.md")
        tracked = release_catalog._tracked_paths(self.source)
        escaped = self.source / "ai/example/caf\udcc3\udca9/SKILL.md"
        self.assertTrue(release_catalog._is_tracked(escaped, self.source, tracked))

    def _run_c_locale_check(self) -> subprocess.CompletedProcess:
        code = (
            "import sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(PACKAGING)!r})\n"
            "import release_catalog\n"
            "try:\n"
            f"    release_catalog.check_payload(Path({str(self.source)!r}), [Path('ai/example')])\n"
            "except ValueError as error:\n"
            "    print('REJECTED', 'contains another Skill' in str(error))\n"
            "    sys.exit(0)\n"
            "print('ACCEPTED')\n"
        )
        env = dict(os.environ, LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0")
        return subprocess.run(
            [sys.executable, "-c", code],
            env=env,
            capture_output=True,
            text=True,
        )

    def test_tracked_nested_skill_under_non_ascii_directory_is_rejected_in_c_locale(self) -> None:
        nested = self.skill / "café" / "SKILL.md"
        nested.parent.mkdir()
        nested.write_text("nested\n", encoding="utf-8")
        self._git_add("ai/example/café/SKILL.md")
        result = self._run_c_locale_check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "REJECTED True")

    def test_untracked_nested_skill_under_non_ascii_directory_is_ignored_in_c_locale(self) -> None:
        nested = self.skill / "café" / "draft" / "SKILL.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("draft\n", encoding="utf-8")
        result = self._run_c_locale_check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ACCEPTED")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires FIFOs")
    def test_non_regular_nested_skill_is_rejected(self) -> None:
        fifo = self.skill / "draft" / "SKILL.md"
        fifo.parent.mkdir()
        os.mkfifo(str(fifo))
        with self.assertRaisesRegex(ValueError, "not a regular file or directory"):
            self._check()

    def test_tracked_nested_skill_directory_is_rejected(self) -> None:
        notes = self.skill / "references" / "SKILL.md" / "notes.txt"
        notes.parent.mkdir(parents=True)
        notes.write_text("notes\n", encoding="utf-8")
        self._git_add("ai/example/references/SKILL.md/notes.txt")
        with self.assertRaisesRegex(ValueError, "contains another Skill"):
            self._check()

    def test_tracked_nested_skill_under_nfd_directory_is_rejected(self) -> None:
        nested = self.skill / "cafe\u0301" / "SKILL.md"
        nested.parent.mkdir()
        nested.write_text("nested\n", encoding="utf-8")
        self._git_add("ai/example/cafe\u0301/SKILL.md")
        with self.assertRaisesRegex(ValueError, "contains another Skill"):
            self._check()

    def test_untracked_nested_skill_under_nfd_directory_is_ignored(self) -> None:
        nested = self.skill / "cafe\u0301" / "draft" / "SKILL.md"
        nested.parent.mkdir(parents=True)
        nested.write_text("draft\n", encoding="utf-8")
        self._check()

    def test_untracked_subdirectory_inside_git_repo_uses_conservative_check(self) -> None:
        (self.source / "README.md").write_text("root\n", encoding="utf-8")
        self._git_add("README.md")
        unpacked = self.source / "unpacked"
        folder = unpacked / "ai/example"
        (folder / "nested").mkdir(parents=True)
        (folder / "SKILL.md").write_text("root\n", encoding="utf-8")
        (folder / "nested/SKILL.md").write_text("nested\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "contains another Skill"):
            release_catalog.check_payload(unpacked, [Path("ai/example")])

if __name__ == "__main__":
    unittest.main(verbosity=2)
