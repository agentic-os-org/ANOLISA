# SPDX-License-Identifier: Apache-2.0
"""Run the documented Git bundle backup and restore on temporary repositories."""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "system-admin/backup-restore/references/workspace.md"
BACKUP, RESTORE = "方法三：Git Bundle（代码仓库）", "从 Git Bundle 恢复"
REAL_GIT = shutil.which("git")
# Runs the real command, then damages its result as the test asks.
GIT_STUB = r"""args=" $* "
"$REAL_GIT" "$@" || exit
case "$args" in *" bundle create "*)
    for file in "$@"; do case "$file" in *.bundle) break ;; esac; done
    case "$DAMAGE" in
        truncate) size=$(($(wc -c < "$file") - 25)); head -c "$size" "$file" > "$file.cut"; mv "$file.cut" "$file" ;;
        drop-ref) "$REAL_GIT" -C "$REPO" bundle create "$file" HEAD main ;;
    esac ;;
esac"""


@unittest.skipUnless(REAL_GIT and shutil.which("bash"), "needs git and bash")
class WorkspaceGitBundleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bundle test ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "my repo"
        self.dest = self.root / "saved bundles"
        self.target = self.root / "restored repo"
        stubs = self.root / "stubs"
        stubs.mkdir()
        for name, body in (("git", GIT_STUB), ("date", "echo 20260101_000000")):
            (stubs / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
            (stubs / name).chmod(0o755)
        self.env = {
            "PATH": f"{stubs}:{os.environ['PATH']}", "HOME": str(self.root), "REAL_GIT": REAL_GIT,
            "REPO": str(self.repo), "GIT_CONFIG_NOSYSTEM": "1", "DAMAGE": "",
            **{f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
               for key, value in (("NAME", "Test"), ("EMAIL", "test@example.org"))},
        }
        self.git("init", "-q", str(self.repo), cwd=self.root)
        self.git("symbolic-ref", "HEAD", "refs/heads/main")
        for text in ("one", "two"):
            (self.repo / "file").write_text(text)
            self.git("add", "file")
            self.git("commit", "-qm", text)
        self.git("branch", "side", "HEAD~1")
        self.git("tag", "-a", "v1", "-m", "v1")

    def git(self, *args, cwd=None):
        result = subprocess.run([REAL_GIT, *args], cwd=cwd or self.repo, env=self.env,
                                check=True, capture_output=True, text=True)
        return result.stdout

    def run_example(self, heading, bundle="", url="", **env):
        section = GUIDE.read_text(encoding="utf-8").split(f"\n### {heading}\n", 1)[1]
        script = re.search(r"```bash\n(.*?)```", section, re.S).group(1)
        script = re.sub(r"/backups/repo_\d+\w*\.bundle", str(bundle), script)
        for old, new in (("/path/to/restored-repo", self.target), ("/path/to/repo", self.repo),
                         ('"/backups"', f'"{self.dest}"'), ('REMOTE_URL=""', f'REMOTE_URL="{url}"')):
            script = script.replace(old, str(new))
        return subprocess.run(["bash", "-c", script], cwd=self.root, env={**self.env, **env},
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    def published(self):
        return sorted(self.dest.iterdir()) if self.dest.is_dir() else []

    def assert_not_published(self, result, before=()):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("备份完成", result.stdout)
        self.assertEqual(self.published(), list(before))

    def test_round_trip_keeps_branches_tags_and_remote(self):
        result = self.run_example(BACKUP)
        self.assertEqual(result.returncode, 0, result.stderr)
        (bundle,) = self.published()
        self.assertEqual(bundle.stat().st_mode & 0o777, 0o600)
        url = "https://example.org/a b.git"
        result = self.run_example(RESTORE, bundle, url)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.target / "file").read_text(), "two")
        for ref in ("HEAD", "refs/tags/v1"):
            self.assertEqual(self.git("rev-parse", ref, cwd=self.target), self.git("rev-parse", ref))
        self.assertEqual(self.git("rev-parse", "origin/side", cwd=self.target), self.git("rev-parse", "side"))
        self.assertEqual(self.git("remote", "get-url", "origin", cwd=self.target).strip(), url)

    def test_detached_head_is_accepted(self):
        self.git("checkout", "-q", "--detach", "HEAD~1")
        self.git("commit", "-q", "--allow-empty", "-m", "detached")
        self.assertEqual(self.run_example(BACKUP).returncode, 0)
        (bundle,) = self.published()
        result = self.run_example(RESTORE, bundle)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.git("rev-parse", "HEAD", cwd=self.target),
            self.git("rev-parse", "HEAD"),
        )

    def test_unborn_head_does_not_replace_a_backup(self):
        self.assertEqual(self.run_example(BACKUP).returncode, 0)
        (previous,) = self.published()
        content = previous.read_bytes()
        # Only the tag remains, so a mirror can match every ref without a HEAD.
        self.git("checkout", "-q", "--orphan", "unborn")
        self.git("branch", "-D", "side", "main")
        self.assert_not_published(self.run_example(BACKUP), [previous])
        self.assertEqual(previous.read_bytes(), content)

    def test_tag_only_restore_stops_before_changing_origin(self):
        bundle = self.root / "tags.bundle"
        self.git("bundle", "create", str(bundle), "--tags")
        url = "https://example.org/repo.git"
        result = self.run_example(RESTORE, bundle, url)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("已恢复", result.stdout)
        if (self.target / ".git").is_dir():
            origin = self.git("remote", "get-url", "origin", cwd=self.target)
            self.assertNotEqual(origin.strip(), url)

    def test_incomplete_bundle_is_not_published(self):
        self.assertEqual(self.run_example(BACKUP).returncode, 0)
        (previous,) = self.published()
        content = previous.read_bytes()
        for damage in ("truncate", "drop-ref"):
            with self.subTest(damage=damage):
                self.assert_not_published(self.run_example(BACKUP, DAMAGE=damage), [previous])
                self.assertEqual(previous.read_bytes(), content)

    def test_shallow_history_is_rejected(self):
        source, url = self.repo, self.repo.as_uri()
        for state in ("branch", "detached"):
            with self.subTest(state=state):
                # Git clones a detached shallow bundle without an error, so only fsck finds the gap.
                if state == "detached":
                    self.git("checkout", "-q", "--detach", cwd=source)
                    self.git("commit", "-q", "--allow-empty", "-m", "detached", cwd=source)
                self.repo = self.root / state
                self.git("clone", "-q", "--depth", "1", url, str(self.repo), cwd=self.root)
                self.assert_not_published(self.run_example(BACKUP))
                bundle = self.root / f"{state}.bundle"
                self.git("bundle", "create", str(bundle), "--all")
                shutil.rmtree(self.target, ignore_errors=True)
                result = self.run_example(RESTORE, bundle)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("已恢复", result.stdout)

    def test_unusable_source_is_not_published(self):
        self.repo = self.root / "missing"
        self.assert_not_published(self.run_example(BACKUP))

    def test_failed_restore_is_reported(self):
        bundle = self.root / "old.bundle"
        self.git("bundle", "create", str(bundle), "--all")
        good = bundle.read_bytes()
        bundle.write_bytes(good[:-25])
        # The check that the guide used before accepts this file.
        self.git("bundle", "verify", str(bundle))
        result = self.run_example(RESTORE, bundle, "https://example.org/repo.git")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("已恢复", result.stdout)
        self.assertFalse(self.target.exists())

        bundle.write_bytes(good)
        self.target.mkdir()
        (self.target / "mine").write_text("keep")
        self.assertNotEqual(self.run_example(RESTORE, bundle).returncode, 0)
        self.assertEqual([p.name for p in self.target.iterdir()], ["mine"])


if __name__ == "__main__":
    unittest.main()
