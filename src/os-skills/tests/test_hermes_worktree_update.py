# SPDX-License-Identifier: Apache-2.0
"""Verify install-hermes clone_repo recognizes linked Git worktrees."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-hermes/scripts/install.sh"


@unittest.skipUnless(os.name == "posix" and shutil.which("bash") and shutil.which("git"), "bash and git required")
class HermesWorktreeTests(unittest.TestCase):
    def _load_no_main(self, dest: Path) -> Path:
        src = SCRIPT.read_text(encoding="utf-8")
        out = dest / "install-no-main.sh"
        out.write_text(src.rsplit("\nmain", 1)[0] + "\n", encoding="utf-8")
        return out

    def _run_clone_repo(self, script: Path, install_dir: Path, branch: str = "agent"):
        cmd = (
            f'source "{script}"; set +e; '
            f'INSTALL_DIR="{install_dir}"; BRANCH="{branch}"; USE_VENV=false; '
            'git() { command git "$@"; }; '
            'clone_repo'
        )
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=20)

    def test_linked_git_worktree_enters_update_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            no_main = self._load_no_main(root)
            origin = root / "origin"
            dest = root / "worktree-dest"
            subprocess.run(["git", "init", "-q", str(origin)], check=True)
            subprocess.run(["git", "-C", str(origin), "-c", "user.name=T", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "init"], check=True)
            subprocess.run(["git", "-C", str(origin), "worktree", "add", "-q", "-b", "agent", str(dest)], check=True)
            # Local branch without remote fails at pull/fetch ONLY AFTER passing the git-repo check;
            # confirm the error is NOT "Path exists but is not a git repository".
            res = self._run_clone_repo(no_main, dest)
            self.assertNotIn("is not a git repository", res.stdout + res.stderr)

    def test_non_git_dir_inside_parent_repo_is_still_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            no_main = self._load_no_main(root)
            parent = root / "parent"
            subprocess.run(["git", "init", "-q", str(parent)], check=True)
            sub = parent / "plain-subdir"
            sub.mkdir()
            res = self._run_clone_repo(no_main, sub)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("is not a git repository", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
