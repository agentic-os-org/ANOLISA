#!/usr/bin/env python3
"""Regression tests for safe, atomic .npmrc prefix cleanup in install-claude-code.sh."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import Dict, Optional
import unittest

sys.dont_write_bytecode = True

INSTALLER = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)
AUTH_TOKEN_LINE = "//registry.npmjs.org/:_authToken=npm_secret_token_do_not_leak"
CONFLICTING_NPMRC = (
    f"{AUTH_TOKEN_LINE}\n"
    "registry=https://registry.npmmirror.com/\n"
    "prefix=/opt/conflicting-prefix\n"
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "POSIX bash required")
class InstallClaudeCodeNpmrcCleanupTests(unittest.TestCase):
    """Verify clear_nvm_conflicting_npm_prefix() stages privately and preserves symlinks."""

    def _minimal_path(self, root: Path, extra_dirs: Optional[list[Path]] = None, omit: tuple[str, ...] = ()) -> str:
        sysbin = root / "_sysbin"
        sysbin.mkdir(exist_ok=True)
        tools = ("bash", "cat", "chmod", "dirname", "grep", "ln", "mktemp", "mv", "readlink", "rm", "sed")
        for tool in tools:
            if tool in omit:
                continue
            resolved = shutil.which(tool)
            if resolved:
                link = sysbin / tool
                if not link.exists():
                    link.symlink_to(resolved)
        parts = [str(d) for d in (extra_dirs or ())]
        parts.append(str(sysbin))
        return os.pathsep.join(parts)

    def _run_cleanup(
        self,
        home: Path,
        *,
        npmrc_path: Optional[Path] = None,
        extra_env: Optional[Dict[str, str]] = None,
        pre_hook: str = "",
        path_override: Optional[str] = None,
        umask: str = "022",
        bash_flags: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess:
        env: Dict[str, str] = {
            "HOME": str(home),
            "LC_ALL": "C",
            "PATH": path_override if path_override is not None else self._minimal_path(home.parent),
        }
        if npmrc_path is not None:
            env["NPM_CONFIG_USERCONFIG"] = str(npmrc_path)
        if extra_env:
            env.update(extra_env)

        # Load the real installer definitions via a regular temporary file
        # (sourcing a process substitution `<(...)` is a silent no-op on
        # macOS /bin/bash 3.2).
        raw_lines = INSTALLER.read_text(encoding="utf-8").splitlines(keepends=True)
        stripped_lines = [
            line for line in raw_lines if line.rstrip("\r\n") != 'main "$@"'
        ]
        self.assertEqual(
            len(stripped_lines),
            len(raw_lines) - 1,
            msg='Expected exactly one `main "$@"` entrypoint line in installer',
        )
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", prefix="claude_driver_", suffix=".sh", delete=False
        ) as tf:
            tf.writelines(stripped_lines)
            driver_path = tf.name

        env["INSTALLER_DRIVER"] = driver_path
        driver = (
            f"umask {umask}\n"
            'source "$INSTALLER_DRIVER"\n'
            f"{pre_hook}\n"
            "clear_nvm_conflicting_npm_prefix\n"
        )
        try:
            return subprocess.run(
                [str(shutil.which("bash")), *bash_flags, "-c", driver],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            Path(driver_path).unlink(missing_ok=True)

    def _tmp_leftovers(self, directory: Path) -> list[str]:
        return sorted(
            entry.name
            for entry in directory.iterdir()
            if ".npmrc.tmp" in entry.name
        )

    def test_preexisting_predictable_tmp_symlink_does_not_clobber_victim_or_replace_npmrc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            npmrc = home / ".npmrc"
            npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            npmrc.chmod(0o600)

            victim = root / "victim.txt"
            victim.write_text("DO_NOT_OVERWRITE\n", encoding="utf-8")

            # Plant a symlink at the exact legacy predictable path ${npmrc}.tmp.$$
            # inside the same bash process that executes clear_nvm_conflicting_npm_prefix().
            pre_hook = f'ln -s "{victim}" "{npmrc}.tmp.$$"'
            res = self._run_cleanup(home, pre_hook=pre_hook)
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertEqual(victim.read_text(encoding="utf-8"), "DO_NOT_OVERWRITE\n")
            self.assertFalse(npmrc.is_symlink(), msg=".npmrc was replaced with a symlink")
            updated = npmrc.read_text(encoding="utf-8")
            self.assertIn(AUTH_TOKEN_LINE, updated)
            self.assertNotIn("prefix=", updated)
            self.assertEqual(stat.S_IMODE(npmrc.lstat().st_mode), 0o600)

    def test_legitimate_relative_symlink_is_preserved_and_target_updated_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            dotfiles = home / "dotfiles"
            dotfiles.mkdir(parents=True)
            real_npmrc = dotfiles / "npmrc"
            real_npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            real_npmrc.chmod(0o600)

            npmrc_link = home / ".npmrc"
            npmrc_link.symlink_to("dotfiles/npmrc")

            # Stub mv to verify atomic rename targets the resolved file, not the symlink.
            stubs = root / "stubs"
            stubs.mkdir()
            mv_log = root / "mv.log"
            real_mv = shutil.which("mv")
            assert real_mv is not None
            mv_stub = stubs / "mv"
            mv_stub.write_text(
                f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{mv_log}"\nexec "{real_mv}" "$@"\n',
                encoding="utf-8",
            )
            mv_stub.chmod(0o755)

            path_val = self._minimal_path(root, extra_dirs=[stubs])
            res = self._run_cleanup(home, path_override=path_val)
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertTrue(npmrc_link.is_symlink(), msg="dotfile symlink must be preserved")
            self.assertEqual(os.readlink(npmrc_link), "dotfiles/npmrc")

            updated = real_npmrc.read_text(encoding="utf-8")
            self.assertIn(AUTH_TOKEN_LINE, updated)
            self.assertNotIn("prefix=", updated)
            self.assertEqual(stat.S_IMODE(real_npmrc.lstat().st_mode), 0o600)
            self.assertEqual(self._tmp_leftovers(home), [])
            self.assertEqual(self._tmp_leftovers(dotfiles), [])

            self.assertTrue(mv_log.exists(), msg="expected atomic mv onto resolved target")
            mv_entry = mv_log.read_text(encoding="utf-8")
            self.assertIn(str(real_npmrc.resolve()), mv_entry)
            self.assertIn(str(dotfiles.resolve()) + "/.npmrc.tmp.", mv_entry)

    def test_chained_symlinks_resolve_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            layer1 = home / "layer1"
            layer2 = home / "layer2"
            layer1.mkdir(parents=True)
            layer2.mkdir(parents=True)

            real_npmrc = layer2 / "real_npmrc"
            real_npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            real_npmrc.chmod(0o600)

            mid_link = layer1 / "mid_npmrc"
            mid_link.symlink_to("../layer2/real_npmrc")
            npmrc_link = home / ".npmrc"
            npmrc_link.symlink_to("layer1/mid_npmrc")

            res = self._run_cleanup(home)
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertTrue(npmrc_link.is_symlink())
            self.assertTrue(mid_link.is_symlink())
            updated = real_npmrc.read_text(encoding="utf-8")
            self.assertIn(AUTH_TOKEN_LINE, updated)
            self.assertNotIn("prefix=", updated)
            self.assertEqual(stat.S_IMODE(real_npmrc.lstat().st_mode), 0o600)
            self.assertEqual(self._tmp_leftovers(home), [])
            self.assertEqual(self._tmp_leftovers(layer1), [])
            self.assertEqual(self._tmp_leftovers(layer2), [])

    def test_broken_and_cyclic_symlinks_fail_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()

            broken = home / ".npmrc_broken"
            broken.symlink_to(home / "does-not-exist")
            res = self._run_cleanup(home, npmrc_path=broken)
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("[WARN]", res.stdout + res.stderr)
            self.assertTrue(broken.is_symlink())
            self.assertFalse((home / "does-not-exist").exists())
            self.assertEqual(self._tmp_leftovers(home), [])

            cyc_a = home / "cycle_a"
            cyc_b = home / "cycle_b"
            cyc_a.symlink_to(cyc_b)
            cyc_b.symlink_to(cyc_a)
            res = self._run_cleanup(home, npmrc_path=cyc_a)
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("[WARN]", res.stdout + res.stderr)
            self.assertTrue(cyc_a.is_symlink())
            self.assertTrue(cyc_b.is_symlink())
            self.assertEqual(self._tmp_leftovers(home), [])

    def test_unwritable_target_dir_leaves_target_untouched_without_temp_secrets(self) -> None:
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("directory write-permission test requires non-root user")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            ro_dir = root / "ro_dotfiles"
            home.mkdir()
            ro_dir.mkdir()
            real_npmrc = ro_dir / "npmrc"
            real_npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            real_npmrc.chmod(0o600)

            npmrc_link = home / ".npmrc"
            npmrc_link.symlink_to(real_npmrc)

            ro_dir.chmod(0o555)
            try:
                res = self._run_cleanup(home)
                output = res.stdout + res.stderr
            finally:
                ro_dir.chmod(0o755)

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertIn("leaving", output)
            self.assertIn("untouched", output)
            self.assertTrue(npmrc_link.is_symlink())
            self.assertEqual(real_npmrc.read_text(encoding="utf-8"), CONFLICTING_NPMRC)
            self.assertEqual(self._tmp_leftovers(home), [])
            self.assertEqual(self._tmp_leftovers(ro_dir), [])

    def test_prefix_only_npmrc_clears_to_empty_file_on_grep_exit_1(self) -> None:
        for as_symlink in (False, True):
            with self.subTest(as_symlink=as_symlink), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                home = root / "home"
                home.mkdir()
                if as_symlink:
                    target_dir = home / "dots"
                    target_dir.mkdir()
                    real_npmrc = target_dir / "npmrc"
                    real_npmrc.write_text("prefix=/custom/prefix\n", encoding="utf-8")
                    real_npmrc.chmod(0o600)
                    (home / ".npmrc").symlink_to("dots/npmrc")
                else:
                    target_dir = home
                    real_npmrc = home / ".npmrc"
                    real_npmrc.write_text("prefix=/custom/prefix\n", encoding="utf-8")
                    real_npmrc.chmod(0o600)

                res = self._run_cleanup(home)
                output = res.stdout + res.stderr

                self.assertEqual(res.returncode, 0, msg=output)
                self.assertEqual(real_npmrc.read_text(encoding="utf-8"), "")
                self.assertEqual(stat.S_IMODE(real_npmrc.lstat().st_mode), 0o600)
                if as_symlink:
                    self.assertTrue((home / ".npmrc").is_symlink())
                self.assertEqual(self._tmp_leftovers(home), [])
                self.assertEqual(self._tmp_leftovers(target_dir), [])

    def test_grep_error_and_mv_failure_clean_up_staged_secret_file(self) -> None:
        real_grep = shutil.which("grep")
        assert real_grep is not None
        for mode in ("grep_exit_2", "mv_exit_1"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                home = root / "home"
                stubs = root / "stubs"
                home.mkdir()
                stubs.mkdir()
                npmrc = home / ".npmrc"
                npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
                npmrc.chmod(0o600)

                if mode == "grep_exit_2":
                    stub = stubs / "grep"
                    stub.write_text(
                        "#!/usr/bin/env bash\n"
                        'for arg in "$@"; do\n'
                        '  if [[ "$arg" == "-iEv" ]]; then exit 2; fi\n'
                        "done\n"
                        f'exec "{real_grep}" "$@"\n',
                        encoding="utf-8",
                    )
                    stub.chmod(0o755)
                else:
                    stub = stubs / "mv"
                    stub.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
                    stub.chmod(0o755)

                path_val = self._minimal_path(root, extra_dirs=[stubs])
                res = self._run_cleanup(home, path_override=path_val)
                output = res.stdout + res.stderr

                self.assertEqual(res.returncode, 0, msg=output)
                self.assertIn("Failed to", output)
                self.assertEqual(npmrc.read_text(encoding="utf-8"), CONFLICTING_NPMRC)
                self.assertEqual(self._tmp_leftovers(home), [])

    def test_npm_stub_not_allowed_to_clobber_symlinked_npmrc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            dotfiles = home / "dotfiles"
            stubs = root / "stubs"
            dotfiles.mkdir(parents=True)
            stubs.mkdir()

            real_npmrc = dotfiles / "npmrc"
            real_npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            real_npmrc.chmod(0o600)
            npmrc_link = home / ".npmrc"
            npmrc_link.symlink_to(real_npmrc)

            npm_stub = stubs / "npm"
            npm_stub.write_text(
                "#!/usr/bin/env bash\n"
                f'rm -f "{npmrc_link}"\n'
                f'printf "clobbered\\n" > "{npmrc_link}"\n'
                "exit 0\n",
                encoding="utf-8",
            )
            npm_stub.chmod(0o755)

            path_val = self._minimal_path(root, extra_dirs=[stubs])
            res = self._run_cleanup(home, path_override=path_val)
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertTrue(npmrc_link.is_symlink(), msg="npm must not replace symlinked .npmrc")
            updated = real_npmrc.read_text(encoding="utf-8")
            self.assertIn(AUTH_TOKEN_LINE, updated)
            self.assertNotIn("prefix=", updated)
            self.assertEqual(self._tmp_leftovers(home), [])
            self.assertEqual(self._tmp_leftovers(dotfiles), [])

    def test_non_regular_target_is_left_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            target_dir = home / "npmrc_dir"
            target_dir.mkdir()
            npmrc_link = home / ".npmrc"
            npmrc_link.symlink_to(target_dir)

            res = self._run_cleanup(home)
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertIn("leaving", output)
            self.assertIn("untouched", output)
            self.assertTrue(npmrc_link.is_symlink())
            self.assertTrue(target_dir.is_dir())
            self.assertEqual(self._tmp_leftovers(home), [])

    def test_no_mktemp_fallback_stages_privately_without_following_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            npmrc = home / ".npmrc"
            npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            npmrc.chmod(0o600)

            victim = root / "victim.txt"
            victim.write_text("SAFE\n", encoding="utf-8")
            # Seed RANDOM deterministically and plant a symlink at the exact
            # first fallback candidate so removing `set -C` clobbers victim.txt.
            pre_hook = (
                "RANDOM=42\n"
                "r1=$RANDOM\n"
                "RANDOM=42\n"
                f'ln -s "{victim}" "{npmrc}.tmp.$$.${{r1}}.1"\n'
            )
            path_val = self._minimal_path(root, omit=("mktemp",))
            res = self._run_cleanup(home, pre_hook=pre_hook, path_override=path_val)
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertEqual(victim.read_text(encoding="utf-8"), "SAFE\n")
            self.assertFalse(npmrc.is_symlink())
            updated = npmrc.read_text(encoding="utf-8")
            self.assertIn(AUTH_TOKEN_LINE, updated)
            self.assertNotIn("prefix=", updated)
            self.assertEqual(stat.S_IMODE(npmrc.lstat().st_mode), 0o600)

    def test_inherited_noclobber_and_unwritable_staging_reopen_do_not_wipe_npmrc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            npmrc = home / ".npmrc"
            npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            npmrc.chmod(0o600)

            # Inherited bash -C (set -o noclobber) must still filter cleanly.
            res = self._run_cleanup(home, bash_flags=("-C",))
            output = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, msg=output)
            updated = npmrc.read_text(encoding="utf-8")
            self.assertIn(AUTH_TOKEN_LINE, updated)
            self.assertNotIn("prefix=", updated)
            self.assertEqual(stat.S_IMODE(npmrc.lstat().st_mode), 0o600)
            self.assertEqual(self._tmp_leftovers(home), [])

        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("staging reopen EACCES test requires non-root user")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            stubs = root / "stubs"
            home.mkdir()
            stubs.mkdir()
            npmrc = home / ".npmrc"
            npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            npmrc.chmod(0o600)

            real_mktemp = shutil.which("mktemp")
            real_chmod = shutil.which("chmod")
            assert real_mktemp is not None and real_chmod is not None
            mktemp_stub = stubs / "mktemp"
            mktemp_stub.write_text(
                "#!/usr/bin/env bash\n"
                f'f="$("{real_mktemp}" "$@")" || exit $?\n'
                f'"{real_chmod}" 0400 "$f" || exit $?\n'
                'printf "%s\\n" "$f"\n',
                encoding="utf-8",
            )
            mktemp_stub.chmod(0o755)

            path_val = self._minimal_path(root, extra_dirs=[stubs])
            for flags in ((), ("-C",)):
                with self.subTest(bash_flags=flags):
                    res = self._run_cleanup(home, path_override=path_val, bash_flags=flags)
                    output = res.stdout + res.stderr
                    self.assertEqual(res.returncode, 0, msg=output)
                    self.assertIn("Failed to filter", output)
                    self.assertEqual(npmrc.read_text(encoding="utf-8"), CONFLICTING_NPMRC)
                    self.assertEqual(self._tmp_leftovers(home), [])

    def test_newline_paths_and_symlink_targets_are_rejected_safely(self) -> None:
        real_readlink = shutil.which("readlink")
        assert real_readlink is not None
        for case in (
            "userconfig_newline",
            "symlink_trailing_newline",
            "symlink_embedded_newline",
            "bsd_readlink_trailing_newline",
            "bsd_readlink_post_npm_trailing_newline",
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                home = root / "home"
                home.mkdir()
                sibling = home / "npmrc"
                sibling.write_text(CONFLICTING_NPMRC, encoding="utf-8")
                sibling.chmod(0o600)

                if case == "userconfig_newline":
                    nl_path = home / "npmrc\n"
                    nl_path.write_text(CONFLICTING_NPMRC, encoding="utf-8")
                    nl_path.chmod(0o600)
                    res = self._run_cleanup(home, npmrc_path=nl_path)
                    self.assertEqual(nl_path.read_text(encoding="utf-8"), CONFLICTING_NPMRC)
                    expected_warn = "Cannot safely resolve"
                elif case in ("bsd_readlink_trailing_newline", "bsd_readlink_post_npm_trailing_newline"):
                    # Emulate macOS BSD readlink, whose output for a target ending
                    # in '\n' matches the sibling name without the trailing '\n'.
                    stubs = root / "stubs"
                    stubs.mkdir()
                    readlink_stub = stubs / "readlink"
                    readlink_stub.write_text(
                        "#!/usr/bin/env bash\n"
                        f'target="$("{real_readlink}" "$@")" || exit $?\n'
                        'printf "%s\\n" "$target"\n',
                        encoding="utf-8",
                    )
                    readlink_stub.chmod(0o755)
                    nl_target = home / "npmrc\n"
                    nl_target.write_text(CONFLICTING_NPMRC, encoding="utf-8")
                    nl_target.chmod(0o600)
                    npmrc_entry = home / ".npmrc"
                    if case == "bsd_readlink_trailing_newline":
                        npmrc_entry.symlink_to("npmrc\n")
                        expected_warn = "Cannot safely resolve"
                    else:
                        npmrc_entry.write_text(CONFLICTING_NPMRC, encoding="utf-8")
                        npmrc_entry.chmod(0o600)
                        npm_stub = stubs / "npm"
                        npm_stub.write_text(
                            "#!/usr/bin/env bash\n"
                            f'rm -f "{npmrc_entry}"\n'
                            f'ln -s $\'npmrc\\n\' "{npmrc_entry}"\n'
                            "exit 0\n",
                            encoding="utf-8",
                        )
                        npm_stub.chmod(0o755)
                        expected_warn = "Cannot safely re-check"
                    path_val = self._minimal_path(root, extra_dirs=[stubs])
                    res = self._run_cleanup(home, path_override=path_val)
                    self.assertTrue(npmrc_entry.is_symlink())
                    self.assertEqual(nl_target.read_text(encoding="utf-8"), CONFLICTING_NPMRC)
                else:
                    target_name = "npmrc\n" if case == "symlink_trailing_newline" else "npmrc\nbad"
                    nl_target = home / target_name
                    nl_target.write_text(CONFLICTING_NPMRC, encoding="utf-8")
                    nl_target.chmod(0o600)
                    link = home / ".npmrc"
                    link.symlink_to(target_name)
                    res = self._run_cleanup(home)
                    self.assertTrue(link.is_symlink())
                    self.assertEqual(nl_target.read_text(encoding="utf-8"), CONFLICTING_NPMRC)
                    expected_warn = "Cannot safely resolve"

                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, msg=output)
                self.assertIn(expected_warn, output)
                self.assertEqual(sibling.read_text(encoding="utf-8"), CONFLICTING_NPMRC)
                self.assertEqual(self._tmp_leftovers(home), [])

    def test_symlinked_npmrc_without_readlink_is_left_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            dotfiles = home / "dotfiles"
            dotfiles.mkdir(parents=True)
            real_npmrc = dotfiles / "npmrc"
            real_npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            real_npmrc.chmod(0o600)

            npmrc_link = home / ".npmrc"
            npmrc_link.symlink_to("dotfiles/npmrc")

            path_val = self._minimal_path(root, omit=("readlink",))
            res = self._run_cleanup(home, path_override=path_val)
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertIn("Cannot safely resolve", output)
            self.assertTrue(npmrc_link.is_symlink())
            self.assertEqual(real_npmrc.read_text(encoding="utf-8"), CONFLICTING_NPMRC)
            self.assertEqual(self._tmp_leftovers(home), [])
            self.assertEqual(self._tmp_leftovers(dotfiles), [])

    def test_mv_less_fallback_without_cat_leaves_npmrc_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            npmrc = home / ".npmrc"
            npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            npmrc.chmod(0o600)

            path_val = self._minimal_path(root, omit=("mv", "cat"))
            res = self._run_cleanup(home, path_override=path_val)
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertIn("neither mv nor cat found", output)
            self.assertIn("leaving it untouched", output)
            self.assertEqual(npmrc.read_text(encoding="utf-8"), CONFLICTING_NPMRC)
            self.assertEqual(self._tmp_leftovers(home), [])

    def test_mv_less_cat_fallback_handles_noclobber_chmod_and_failure_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            stubs = root / "stubs"
            home.mkdir()
            stubs.mkdir()
            npmrc = home / ".npmrc"
            npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            npmrc.chmod(0o644)

            # Emulate macOS BSD chmod, which rejects `--` after an octal mode.
            real_chmod = shutil.which("chmod")
            assert real_chmod is not None
            chmod_log = root / "chmod.log"
            chmod_stub = stubs / "chmod"
            chmod_stub.write_text(
                "#!/usr/bin/env bash\n"
                'for arg in "$@"; do\n'
                '  if [[ "$arg" == "--" ]]; then\n'
                f'    printf "bad_double_dash\\n" >> "{chmod_log}"\n'
                '    exit 1\n'
                '  fi\n'
                'done\n'
                f'printf "ok\\n" >> "{chmod_log}"\n'
                f'exec "{real_chmod}" "$@"\n',
                encoding="utf-8",
            )
            chmod_stub.chmod(0o755)

            path_val = self._minimal_path(root, extra_dirs=[stubs], omit=("mv",))
            res = self._run_cleanup(home, path_override=path_val, bash_flags=("-C",))
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            updated = npmrc.read_text(encoding="utf-8")
            self.assertIn(AUTH_TOKEN_LINE, updated)
            self.assertNotIn("prefix=", updated)
            self.assertEqual(stat.S_IMODE(npmrc.lstat().st_mode), 0o600)
            self.assertEqual(chmod_log.read_text(encoding="utf-8").strip(), "ok")
            self.assertEqual(self._tmp_leftovers(home), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            stubs = root / "stubs"
            home.mkdir()
            stubs.mkdir()
            npmrc = home / ".npmrc"
            npmrc.write_text(CONFLICTING_NPMRC, encoding="utf-8")
            npmrc.chmod(0o600)

            cat_stub = stubs / "cat"
            cat_stub.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            cat_stub.chmod(0o755)

            path_val = self._minimal_path(root, extra_dirs=[stubs], omit=("mv",))
            res = self._run_cleanup(home, path_override=path_val)
            output = res.stdout + res.stderr

            self.assertEqual(res.returncode, 0, msg=output)
            self.assertIn("Failed to update", output)
            self.assertNotIn("leaving it untouched", output)
            self.assertEqual(self._tmp_leftovers(home), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
