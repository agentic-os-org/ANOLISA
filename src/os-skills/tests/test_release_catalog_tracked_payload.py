"""Check payload validation honors Git-tracked files for raw packaging."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging/release_catalog.py"
with patch.object(sys, "path", [str(ROOT / "packaging"), *sys.path]):
    from release_catalog import check_payload


class ReleaseCatalogTrackedPayloadTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.source = Path(temporary.name)
        (self.source / "packaging").mkdir()
        (self.source / "packaging/released-skills.txt").write_text(
            "devops/released\n", encoding="utf-8"
        )
        self.skill = self.source / "devops" / "released"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text("released\n", encoding="utf-8")
        self.released = [Path("devops/released")]

    def git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.source), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=True,
        )

    def commit_tracked(self, *paths: str) -> None:
        self.git("init", "-q")
        self.git("add", "--", *paths)
        self.git(
            "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"
        )

    def run_cli(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )

    def test_git_source_allows_untracked_nested_skill_manifest(self) -> None:
        draft = self.skill / "draft" / "SKILL.md"
        draft.parent.mkdir()
        draft.write_text("draft\n", encoding="utf-8")
        self.commit_tracked("packaging/released-skills.txt", "devops/released/SKILL.md")

        check_payload(self.source, self.released)
        result = self.run_cli("paths", str(self.source))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "./devops/released/SKILL.md\n")

    def test_git_source_rejects_tracked_nested_skill_manifest(self) -> None:
        draft = self.skill / "draft" / "SKILL.md"
        draft.parent.mkdir()
        draft.write_text("draft\n", encoding="utf-8")
        self.commit_tracked(
            "packaging/released-skills.txt",
            "devops/released/SKILL.md",
            "devops/released/draft/SKILL.md",
        )

        with self.assertRaisesRegex(
            ValueError, r"contains another Skill: devops[\\/]released[\\/]draft[\\/]SKILL\.md"
        ):
            check_payload(self.source, self.released)
        result = self.run_cli("paths", str(self.source))
        self.assertEqual(result.returncode, 1)
        self.assertIn("contains another Skill", result.stderr)

    def test_git_source_rejects_tracked_symlink(self) -> None:
        link = self.skill / "link"
        try:
            os.symlink("SKILL.md", link)
        except (AttributeError, NotImplementedError, OSError) as error:
            self.skipTest(f"file symlinks unavailable: {error}")
        self.commit_tracked("packaging/released-skills.txt", "devops/released/SKILL.md")
        self.git("add", "--", "devops/released/link")

        with self.assertRaisesRegex(ValueError, r"contains a symlink: devops[\\/]released[\\/]link"):
            check_payload(self.source, self.released)

    def test_git_source_rejects_untracked_symlink(self) -> None:
        self.commit_tracked(
            "packaging/released-skills.txt", "devops/released/SKILL.md"
        )
        link = self.skill / "untracked-link"
        try:
            os.symlink("SKILL.md", link)
        except (AttributeError, NotImplementedError, OSError) as error:
            self.skipTest(f"file symlinks unavailable: {error}")

        with self.assertRaisesRegex(
            ValueError, r"contains a symlink: devops[\\/]released[\\/]untracked-link"
        ):
            check_payload(self.source, self.released)
        result = self.run_cli("paths", str(self.source))
        self.assertEqual(result.returncode, 1)
        self.assertIn("symlink", result.stderr)

    def test_git_source_rejects_untracked_fifo(self) -> None:
        self.commit_tracked(
            "packaging/released-skills.txt", "devops/released/SKILL.md"
        )
        if not hasattr(os, "mkfifo"):
            self.skipTest("mkfifo is unavailable")
        fifo = self.skill / "pipe"
        try:
            os.mkfifo(fifo)
        except (AttributeError, NotImplementedError, OSError) as error:
            self.skipTest(f"FIFO creation unavailable: {error}")

        with self.assertRaisesRegex(
            ValueError, r"not a regular file or directory: devops[\\/]released[\\/]pipe"
        ):
            check_payload(self.source, self.released)
        result = self.run_cli("paths", str(self.source))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a regular file or directory", result.stderr)

    def _make_subdir_source(self, include_tracked_draft: bool = False) -> Path:
        component = self.source / "os-skills"
        (component / "packaging").mkdir(parents=True)
        (component / "packaging/released-skills.txt").write_text(
            "devops/released\n", encoding="utf-8"
        )
        skill = component / "devops" / "released"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("released\n", encoding="utf-8")
        draft = skill / "draft" / "SKILL.md"
        draft.parent.mkdir()
        draft.write_text("draft\n", encoding="utf-8")
        tracked = [
            "os-skills/packaging/released-skills.txt",
            "os-skills/devops/released/SKILL.md",
        ]
        if include_tracked_draft:
            tracked.append("os-skills/devops/released/draft/SKILL.md")
        self.commit_tracked(*tracked)
        return component

    def test_git_source_subdir_allows_untracked_nested_skill_manifest(self) -> None:
        component = self._make_subdir_source()

        check_payload(component, [Path("devops/released")])
        result = self.run_cli("paths", str(component))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "./devops/released/SKILL.md\n")

    def test_git_source_subdir_rejects_tracked_nested_skill_manifest(self) -> None:
        component = self._make_subdir_source(include_tracked_draft=True)

        with self.assertRaisesRegex(
            ValueError, r"contains another Skill: devops[\\/]released[\\/]draft[\\/]SKILL\.md"
        ):
            check_payload(component, [Path("devops/released")])
        result = self.run_cli("paths", str(component))
        self.assertEqual(result.returncode, 1)
        self.assertIn("contains another Skill", result.stderr)

    def test_non_git_source_keeps_conservative_validation(self) -> None:
        draft = self.skill / "draft" / "SKILL.md"
        draft.parent.mkdir()
        draft.write_text("draft\n", encoding="utf-8")

        with self.assertRaisesRegex(
            ValueError, r"contains another Skill: devops[\\/]released[\\/]draft[\\/]SKILL\.md"
        ):
            check_payload(self.source, self.released)

    def test_git_source_checks_non_ascii_tracked_paths_as_bytes(self) -> None:
        non_ascii = self.skill / "caf\u00e9.txt"
        non_ascii.write_text("payload\n", encoding="utf-8")
        self.commit_tracked(
            "packaging/released-skills.txt",
            "devops/released/SKILL.md",
            "devops/released/caf\u00e9.txt",
        )
        def guarded(func):
            def wrapper(path):
                str(path).encode("ascii")
                return func(path)

            return wrapper

        with mock.patch.object(Path, "is_symlink", guarded(Path.is_symlink)), \
                mock.patch.object(Path, "is_file", guarded(Path.is_file)), \
                mock.patch.object(Path, "is_dir", guarded(Path.is_dir)):
            check_payload(self.source, self.released)


if __name__ == "__main__":
    unittest.main()
