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

    def _init_cloned_repo(self, root: Path):
        origin = root / "origin"
        dest = root / "checkout"
        env = dict(
            os.environ,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_ALLOW_PROTOCOL="file",
            GIT_AUTHOR_NAME="T",
            GIT_AUTHOR_EMAIL="t@t",
            GIT_COMMITTER_NAME="T",
            GIT_COMMITTER_EMAIL="t@t",
        )
        subprocess.run(["git", "init", "-q", "-b", "agent", str(origin)], check=True, env=env)
        (origin / "app.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(origin), "add", "app.txt"], check=True, env=env)
        subprocess.run(["git", "-C", str(origin), "commit", "-qm", "base"], check=True, env=env)
        subprocess.run(["git", "clone", "-q", str(origin), str(dest)], check=True, env=env)
        return origin, dest, env

    def _run_update_with_env(self, script: Path, install_dir: Path, env: dict, branch: str = "agent"):
        cmd = (
            f'source "{script}"; '
            f'INSTALL_DIR="{install_dir}"; BRANCH="{branch}"; USE_VENV=false; '
            'clone_repo'
        )
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=20, env=env)

    def test_autostash_ref_reported_when_pull_ff_only_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            no_main = self._load_no_main(root)
            origin, dest, env = self._init_cloned_repo(root)
            # Diverge local and remote so git pull --ff-only fails.
            (origin / "remote.txt").write_text("remote\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(origin), "add", "remote.txt"], check=True, env=env)
            subprocess.run(["git", "-C", str(origin), "commit", "-qm", "remote"], check=True, env=env)
            (dest / "local.txt").write_text("local\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(dest), "add", "local.txt"], check=True, env=env)
            subprocess.run(["git", "-C", str(dest), "commit", "-qm", "local"], check=True, env=env)
            # Leave an uncommitted edit to trigger autostash.
            (dest / "dirty.txt").write_text("keep-me\n", encoding="utf-8")

            res = self._run_update_with_env(no_main, dest, env)
            self.assertNotEqual(res.returncode, 0)
            stash_oid = subprocess.run(
                ["git", "-C", str(dest), "stash", "list", "-1", "--format=%H"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            ).stdout.strip()
            self.assertTrue(stash_oid)
            combined = res.stdout + res.stderr
            self.assertIn("preserved in git stash", combined)
            self.assertIn(f"git stash apply --index {stash_oid}", combined)

    def test_autostash_ref_reported_when_fetch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            no_main = self._load_no_main(root)
            _, dest, env = self._init_cloned_repo(root)
            subprocess.run(
                ["git", "-C", str(dest), "remote", "set-url", "origin", str(root / "missing-remote")],
                check=True,
                env=env,
            )
            (dest / "dirty.txt").write_text("keep-me\n", encoding="utf-8")

            res = self._run_update_with_env(no_main, dest, env)
            self.assertNotEqual(res.returncode, 0)
            stash_oid = subprocess.run(
                ["git", "-C", str(dest), "stash", "list", "-1", "--format=%H"],
                capture_output=True,
                text=True,
                check=True,
                env=env,
            ).stdout.strip()
            self.assertTrue(stash_oid)
            combined = res.stdout + res.stderr
            self.assertIn("preserved in git stash", combined)
            self.assertIn(f"git stash apply --index {stash_oid}", combined)


if __name__ == "__main__":
    unittest.main()
