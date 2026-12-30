"""Exercise the real Hermes update function against local Git repositories."""

import os
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "src/os-skills/ai/install-hermes/scripts/install.sh"


@unittest.skipUnless(
    os.name == "posix" and shutil.which("bash") and shutil.which("git"), "POSIX tools"
)
class HermesAutostashTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="hermes-autostash-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.remote = self.base / "remote.git"
        self.checkout = self.base / "checkout"
        self.remote.mkdir()
        self.git("init", "--bare", "--initial-branch=main", directory=self.remote)
        self.git("clone", str(self.remote), str(self.checkout), directory=self.base)
        self.git("config", "user.name", "Hermes Test")
        self.git("config", "user.email", "hermes-test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "core.autocrlf", "false")
        (self.checkout / "local.txt").write_text("committed\n", encoding="utf-8")
        (self.checkout / "other.txt").write_text("other committed\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "seed")
        self.git("push", "origin", "main")

    def git(self, *arguments: str, directory: Path | None = None) -> str:
        result = subprocess.run(
            ["git", *arguments],
            cwd=directory or self.checkout,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=True,
        )
        return result.stdout.strip()

    def dirty_checkout(self) -> None:
        (self.checkout / "local.txt").write_text("local customization\n", encoding="utf-8")
        (self.checkout / "untracked.txt").write_text("untracked customization\n", encoding="utf-8")

    def existing_stash(self) -> str:
        (self.checkout / "other.txt").write_text("unrelated customization\n", encoding="utf-8")
        self.git("stash", "push", "-m", "user-owned stash")
        return self.git("rev-parse", "refs/stash")

    def dirty_submodule(self) -> Path:
        # Use the seed commit as a local submodule. Only the child worktree
        # changes, so status sees it but the parent's stash push saves nothing.
        self.git("-c", "protocol.file.allow=always", "submodule", "add", str(self.remote), "child")
        self.git("commit", "-m", "add local submodule")
        self.git("push", "origin", "main")
        child_file = self.checkout / "child" / "local.txt"
        child_file.write_text("child edit\n", encoding="utf-8")
        return child_file

    def run_update(self, wrapper: str = "") -> subprocess.CompletedProcess[str]:
        source = SCRIPT.read_text(encoding="utf-8")
        function = re.search(r"^clone_repo\(\) \{.*?^\}", source, re.M | re.S)
        self.assertIsNotNone(function)
        loggers = "\n".join(
            f"{name}() {{ printf '%s\\n' \"$*\"; }}"
            for name in ("log_info", "log_success", "log_warn", "log_error")
        )
        driver = (
            loggers
            + "\n"
            + function.group(0)
            + "\n"
            + wrapper
            + f"\nINSTALL_DIR={shlex.quote(str(self.checkout))}\nBRANCH=main\nclone_repo\n"
        )
        return subprocess.run(
            ["bash", "-e"],
            input=driver,
            cwd=self.base,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

    def assert_customizations_restored(self) -> None:
        self.assertEqual(
            (self.checkout / "local.txt").read_text(encoding="utf-8"), "local customization\n"
        )
        self.assertEqual(
            (self.checkout / "untracked.txt").read_text(encoding="utf-8"),
            "untracked customization\n",
        )

    def test_successful_dirty_update_restores_and_removes_only_autostash(self) -> None:
        self.dirty_checkout()
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_customizations_restored()
        self.assertEqual(self.git("stash", "list"), "")
        self.assertIn("Repository ready", result.stdout)

    def test_successful_update_preserves_preexisting_stash(self) -> None:
        previous = self.existing_stash()
        self.dirty_checkout()
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_customizations_restored()
        self.assertEqual(self.git("stash", "list", "--format=%H"), previous)

    def test_restore_keeps_a_version_present_only_in_the_index(self) -> None:
        previous = self.existing_stash()
        local = self.checkout / "local.txt"
        original = local.read_bytes()
        local.write_text("staged customization\n", encoding="utf-8")
        self.git("add", "local.txt")
        staged = self.git("rev-parse", ":local.txt")
        local.write_bytes(original)

        result = self.run_update()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", ":local.txt"), staged)
        self.assertEqual(local.read_bytes(), original)
        self.assertEqual(self.git("stash", "list", "--format=%H"), previous)

    def test_conflicting_staged_edit_keeps_the_autostash(self) -> None:
        local = self.checkout / "local.txt"
        self.git("switch", "-c", "upstream")
        local.write_text("upstream change\n", encoding="utf-8")
        self.git("commit", "-am", "update upstream")
        self.git("push", "origin", "HEAD:main")
        self.git("switch", "main")
        local.write_text("staged customization\n", encoding="utf-8")
        self.git("add", "local.txt")
        local.write_text("committed\n", encoding="utf-8")

        result = self.run_update()

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restoring local changes failed", result.stdout)
        self.assertEqual(self.git("show", "refs/stash^2:local.txt"), "staged customization")
        saved = self.git("rev-parse", "refs/stash")
        self.assertIn(f"git stash apply --index {saved}", result.stdout)

    def test_dirty_submodule_without_a_stash_does_not_abort_update(self) -> None:
        child_file = self.dirty_submodule()
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Repository ready", result.stdout)
        self.assertEqual(child_file.read_text(encoding="utf-8"), "child edit\n")
        self.assertEqual(self.git("stash", "list"), "")

    def test_dirty_submodule_does_not_restore_or_drop_a_user_stash(self) -> None:
        child_file = self.dirty_submodule()
        previous = self.existing_stash()
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("stash", "list", "--format=%H"), previous)
        self.assertEqual(
            (self.checkout / "other.txt").read_text(encoding="utf-8"), "other committed\n"
        )
        self.assertEqual(child_file.read_text(encoding="utf-8"), "child edit\n")

    def test_newer_unrelated_stash_is_not_dropped(self) -> None:
        previous = self.existing_stash()
        self.dirty_checkout()
        wrapper = f"""
git() {{
    command git "$@"
    if [ "$1" = stash ] && [ "${{2:-}}" = apply ]; then
        command git stash store -m inserted-after-apply {shlex.quote(previous)}
    fi
}}
"""
        result = self.run_update(wrapper)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_customizations_restored()
        self.assertEqual(
            self.git("stash", "list", "--format=%H").splitlines(), [previous, previous]
        )

    def test_missing_restored_entry_does_not_drop_an_unrelated_stash(self) -> None:
        previous = self.existing_stash()
        self.dirty_checkout()
        wrapper = """
git() {
    command git "$@"
    if [ "$1" = stash ] && [ "${2:-}" = apply ]; then
        command git stash drop 'stash@{0}' >/dev/null
    fi
}
"""
        result = self.run_update(wrapper)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_customizations_restored()
        self.assertEqual(self.git("stash", "list", "--format=%H"), previous)

    def test_failed_restore_keeps_autostash_and_returns_failure(self) -> None:
        self.dirty_checkout()
        wrapper = """
git() {
    if [ "$1" = stash ] && [ "${2:-}" = apply ]; then
        return 1
    fi
    command git "$@"
}
"""
        result = self.run_update(wrapper)
        self.assertEqual(result.returncode, 1)
        self.assertIn("restoring local changes failed", result.stdout)
        self.assertIn("hermes-install-autostash", self.git("stash", "list"))
        self.assertEqual((self.checkout / "local.txt").read_text(encoding="utf-8"), "committed\n")

    def test_clean_update_does_not_change_an_existing_stash(self) -> None:
        previous = self.existing_stash()
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("stash", "list", "--format=%H"), previous)


if __name__ == "__main__":
    unittest.main()
