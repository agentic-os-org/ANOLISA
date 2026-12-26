#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Unit-level checks for ensure_path() in install-claude-code.sh."""
from __future__ import annotations

import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-claude-code"
    / "scripts"
    / "install-claude-code.sh"
)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class EnsurePathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        source = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"^ensure_path\(\) \{.*?^\}", source, re.M | re.S)
        if match is None:
            raise unittest.SkipTest("ensure_path() not found in installer")
        cls.function = match.group(0)

    def invoke(self, home, target, path_prefix=""):
        driver = (
            "set -euo pipefail\n"
            'warn() { echo "WARN: $*"; }\n'
            'info() { echo "INFO: $*"; }\n'
            f"{self.function}\n"
            'ensure_path "$1"\n'
        )
        return subprocess.run(
            [self.bash, "-c", driver, "ensure_path", target],
            env={"HOME": str(home),
                 "PATH": path_prefix + os.pathsep + os.environ.get("PATH", "")},
            text=True, capture_output=True, timeout=15,
        )

    def make_home(self, bashrc_content=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        if bashrc_content is not None:
            (home / ".bashrc").write_text(bashrc_content, encoding="utf-8")
        return home

    def test_appends_newline_for_unterminated_file(self):
        home = self.make_home("alias ll='ls -l'")
        target = str(home / "bin")
        result = self.invoke(home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            (home / ".bashrc").read_text(encoding="utf-8"),
            "alias ll='ls -l'\n" f'export PATH="{target}:$PATH"\n',
        )
        home = self.make_home("# rc\n")
        target = str(home / "bin")
        self.assertEqual(self.invoke(home, target).returncode, 0)
        expected = f'# rc\nexport PATH="{target}:$PATH"\n'
        self.assertEqual((home / ".bashrc").read_text(encoding="utf-8"), expected)

    def test_comment_mention_does_not_suppress_export(self):
        home = self.make_home()
        target = str(home / "bin")
        (home / ".bashrc").write_text(f"# {target} is the bin dir\n", encoding="utf-8")
        result = self.invoke(home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = f'# {target} is the bin dir\nexport PATH="{target}:$PATH"\n'
        self.assertEqual((home / ".bashrc").read_text(encoding="utf-8"), expected)

    def test_existing_path_before_many_other_exports_is_not_duplicated(self):
        home = self.make_home()
        target = str(home / "bin")
        rc = home / ".bashrc"
        self.assertEqual(self.invoke(home, target).returncode, 0)
        self.assertEqual(rc.read_text(encoding="utf-8"), f'export PATH="{target}:$PATH"\n')
        content = rc.read_text(encoding="utf-8") + 'export PATH="/other:$PATH"\n' * 10000
        rc.write_text(content, encoding="utf-8")
        result = self.invoke(home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(rc.read_text(encoding="utf-8"), content)

    def test_bashrc_directory_warns_without_aborting(self):
        home = self.make_home()
        (home / ".bashrc").mkdir()
        result = self.invoke(home, str(home / "bin"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Could not update", result.stdout)
        self.assertTrue((home / ".bashrc").is_dir())

    def test_lookalike_unrelated_and_inline_comment_entries_do_not_suppress_export(self):
        cases = (
            ("prefix_directory", 'export PATH="/opt{t}:$PATH"\n'),
            ("suffix_hyphen", 'export PATH="{t}-custom:$PATH"\n'),
            ("suffix_hyphen_var_expansion", 'export PATH="{t}-custom${{PATH:+:$PATH}}"\n'),
            ("suffix_digit", 'export PATH="{t}2:$PATH"\n'),
            ("subdirectory", 'export PATH="{t}/shims:$PATH"\n'),
            ("escaped_space_lookalike", "export PATH={t}\\ custom:$PATH\n"),
            ("other_var_name", 'export MY_PATH="{t}:$MY_PATH"\n'),
            ("inline_comment", 'export PATH="/usr/bin:$PATH" # todo {t}\n'),
            ("inline_commented_export", 'export PATH="/usr/bin:$PATH" # export PATH="{t}:$PATH"\n'),
            ("separate_command", 'export PATH="/usr/bin:$PATH"; echo "{t}"\n'),
            ("other_assignment", 'export PATH="/usr/bin:$PATH" FOO="{t}"\n'),
            ("regex_dot_wildcard", 'export PATH="{dot_wild}:$PATH"\n'),
        )
        for label, template in cases:
            with self.subTest(case=label):
                home = self.make_home()
                target = str(home / ".local" / "bin")
                content = template.format(
                    t=target, dot_wild=str(home / "Xlocal" / "bin")
                )
                rc = home / ".bashrc"
                rc.write_text(content, encoding="utf-8")
                result = self.invoke(home, target)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                updated = rc.read_text(encoding="utf-8")
                self.assertEqual(updated, content + f'export PATH="{target}:$PATH"\n')
                rerun = self.invoke(home, target)
                self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                self.assertEqual(rc.read_text(encoding="utf-8"), updated)

    def test_valid_path_assignments_are_not_duplicated(self):
        cases = (
            ("prepended_export", 'export PATH="{t}:$PATH"\n'),
            ("appended_export", 'export PATH="$PATH:{t}"\n'),
            ("trailing_slash", 'export PATH="{t}/:$PATH"\n'),
            ("single_quoted", "export PATH='{t}:/usr/bin'\n"),
            ("plain_assignment", "PATH={t}:$PATH\n"),
            ("plus_equals", 'PATH+=":{t}"\n'),
            ("var_expansion_suffix", 'export PATH="{t}${{PATH:+:$PATH}}"\n'),
            ("line_continuation", "export PATH={t}\\\n:$PATH\n"),
            ("with_inline_comment", 'export PATH="{t}:$PATH" # claude\n'),
            ("second_statement", 'export PATH="/usr/bin:$PATH"; export PATH="{t}:$PATH"\n'),
            ("after_lookalike", 'export PATH="{t}-custom:{t}:$PATH"\n'),
        )
        for label, template in cases:
            with self.subTest(case=label):
                home = self.make_home()
                target = str(home / ".local" / "bin")
                content = template.format(t=target)
                rc = home / ".bashrc"
                rc.write_text(content, encoding="utf-8")
                result = self.invoke(home, target)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(rc.read_text(encoding="utf-8"), content)

    def test_regex_metacharacters_in_target_dir_are_matched_literally(self):
        home = self.make_home()
        target = str(home / "dir[1]+(a)" / ".local" / "bin")
        lookalike = str(home / "dir[1]+(a)" / "Xlocal" / "bin")
        rc = home / ".bashrc"
        initial = f'export PATH="{lookalike}:$PATH"\n'
        rc.write_text(initial, encoding="utf-8")
        result = self.invoke(home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = initial + f'export PATH="{target}:$PATH"\n'
        self.assertEqual(rc.read_text(encoding="utf-8"), expected)
        rerun = self.invoke(home, target)
        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
        self.assertEqual(rc.read_text(encoding="utf-8"), expected)

    def test_home_relative_path_entries_are_not_duplicated(self):
        cases = (
            ("double_quoted", 'export PATH="$HOME/.local/bin:$PATH"\n'),
            ("braced", 'export PATH="${HOME}/.local/bin:$PATH"\n'),
            ("unquoted", "export PATH=$HOME/.local/bin:$PATH\n"),
            ("no_suffix", 'export PATH="$HOME/.local/bin"\n'),
            ("trailing_slash", 'export PATH="$HOME/.local/bin/:$PATH"\n'),
            ("middle", 'export PATH="/usr/bin:$HOME/.local/bin:$PATH"\n'),
            ("after_var", 'export PATH="$PATH:$HOME/.local/bin"\n'),
            ("plus_equals", 'PATH+=":$HOME/.local/bin"\n'),
            (
                "second_statement",
                'export PATH="/usr/bin:$PATH"; export PATH="$HOME/.local/bin:$PATH"\n',
            ),
            (
                "after_lookalike",
                'export PATH="$HOME/.local/bin-custom:$HOME/.local/bin:$PATH"\n',
            ),
            ("inline_comment", 'export PATH="$HOME/.local/bin:$PATH" # claude\n'),
            ("tilde_unquoted", "export PATH=~/.local/bin:$PATH\n"),
            ("tilde_after_colon", "export PATH=/usr/bin:~/.local/bin\n"),
            ("tilde_after_var", "export PATH=${PATH}:~/.local/bin\n"),
        )
        for label, content in cases:
            with self.subTest(case=label):
                home = self.make_home(content)
                target = str(home / ".local" / "bin")
                result = self.invoke(home, target)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((home / ".bashrc").read_text(encoding="utf-8"), content)

    def test_home_relative_npm_global_entry_is_not_duplicated(self):
        content = 'export PATH="$HOME/.npm-global/bin:$PATH"\n'
        home = self.make_home(content)
        target = str(home / ".npm-global" / "bin")
        result = self.invoke(home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((home / ".bashrc").read_text(encoding="utf-8"), content)

    def test_quoted_home_and_tilde_literals_do_not_suppress_export(self):
        cases = (
            ("single_quoted_home", "export PATH='$HOME/.local/bin:$PATH'\n"),
            ("single_quoted_braced", "export PATH='${HOME}/.local/bin:$PATH'\n"),
            ("single_quoted_middle", "export PATH='/usr/bin:$HOME/.local/bin'\n"),
            ("double_quoted_tilde", 'export PATH="~/.local/bin:$PATH"\n'),
            ("single_quoted_tilde", "export PATH='~/.local/bin:$PATH'\n"),
            ("quoted_tilde_after_var", 'export PATH="${PATH}:~/.local/bin"\n'),
        )
        for label, content in cases:
            with self.subTest(case=label):
                home = self.make_home(content)
                target = str(home / ".local" / "bin")
                result = self.invoke(home, target)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(
                    (home / ".bashrc").read_text(encoding="utf-8"),
                    content + f'export PATH="{target}:$PATH"\n',
                )

    def test_home_relative_lookalikes_do_not_suppress_export(self):
        cases = (
            ("suffix", 'export PATH="$HOME/.local/bin-custom:$PATH"\n'),
            ("digit", 'export PATH="$HOME/.local/bin2:$PATH"\n'),
            ("subdirectory", 'export PATH="$HOME/.local/bin/shims:$PATH"\n'),
            ("other_var", 'export PATH="$HOME_OTHER/.local/bin:$PATH"\n'),
            ("other_braced_var", 'export PATH="${HOME_OTHER}/.local/bin:$PATH"\n'),
            ("other_home_var", 'export PATH="$HOME2/.local/bin:$PATH"\n'),
            ("tilde_suffix", "export PATH=~/.local/bin2:$PATH\n"),
            ("tilde_other_user", "export PATH=~other/.local/bin:$PATH\n"),
            ("comment", '# export PATH="$HOME/.local/bin:$PATH"\n'),
            ("inline_comment", 'export PATH="/usr/bin:$PATH" # $HOME/.local/bin\n'),
            ("other_var_name", 'export MY_PATH="$HOME/.local/bin:$MY_PATH"\n'),
        )
        for label, content in cases:
            with self.subTest(case=label):
                home = self.make_home(content)
                target = str(home / ".local" / "bin")
                result = self.invoke(home, target)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(
                    (home / ".bashrc").read_text(encoding="utf-8"),
                    content + f'export PATH="{target}:$PATH"\n',
                )

    def test_home_relative_entry_with_trailing_slash_home(self):
        content = 'export PATH="$HOME/.local/bin:$PATH"\n'
        home = self.make_home(content)
        target = str(home / ".local" / "bin")
        result = self.invoke(str(home) + "/", target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((home / ".bashrc").read_text(encoding="utf-8"), content)

    def test_home_relative_entry_with_regex_metacharacters(self):
        base = self.make_home()
        special_home = base / "dir[1]+(a)"
        special_home.mkdir()
        rc = special_home / ".bashrc"
        target = str(special_home / ".local" / "bin")

        content = 'export PATH="$HOME/.local/bin:$PATH"\n'
        rc.write_text(content, encoding="utf-8")
        result = self.invoke(special_home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(rc.read_text(encoding="utf-8"), content)

        literal = f'export PATH="{target}:$PATH"\n'
        rc.write_text(literal, encoding="utf-8")
        result = self.invoke(special_home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(rc.read_text(encoding="utf-8"), literal)

        lookalike = f'export PATH="{special_home}X/.local/bin:$PATH"\n'
        rc.write_text(lookalike, encoding="utf-8")
        result = self.invoke(special_home, target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            rc.read_text(encoding="utf-8"),
            lookalike + f'export PATH="{target}:$PATH"\n',
        )


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "bash required")
class EnsurePathHardeningTests(unittest.TestCase):
    """Hardening checks for non-regular/unreadable ~/.bashrc and slash normalization."""

    PATH_MARKER = "__PATH_AFTER__="
    DEFAULT_TIMEOUT = 3

    @classmethod
    def setUpClass(cls) -> None:
        cls.bash = shutil.which("bash")
        source = SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"^ensure_path\(\) \{.*?^\}", source, re.M | re.S)
        if match is None:
            raise unittest.SkipTest("ensure_path() not found in installer")
        cls.function = match.group(0)

    def _make_root(self):
        tmp = tempfile.TemporaryDirectory(prefix="claude-ensure-path-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home = root / "home"
        home.mkdir()
        return root, home

    def _run_pgroup(self, cmd, *, env, cwd=None, timeout=DEFAULT_TIMEOUT):
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
            self.fail(f"command timed out after {timeout}s (likely blocked on FIFO)")
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)

    def invoke_with_path(self, home, target, path_value=None, timeout=DEFAULT_TIMEOUT):
        driver = (
            "set -euo pipefail\n"
            'warn() { echo "WARN: $*"; }\n'
            'info() { echo "INFO: $*"; }\n'
            f"{self.function}\n"
            'ensure_path "$1"\n'
            f'printf "{self.PATH_MARKER}%s\\n" "$PATH"\n'
        )
        if path_value is None:
            path_value = os.environ.get("PATH", "/usr/bin:/bin")
        res = self._run_pgroup(
            [self.bash, "-c", driver, "ensure_path", target],
            env={"HOME": str(home), "PATH": path_value, "LC_ALL": "C"},
            timeout=timeout,
        )
        path_after = None
        for line in res.stdout.splitlines():
            if line.startswith(self.PATH_MARKER):
                path_after = line[len(self.PATH_MARKER):]
        return res, path_after

    def test_fifo_and_symlink_to_fifo_warn_without_hanging_and_export_path(self):
        for label, use_symlink in (("direct-fifo", False), ("symlink-to-fifo", True)):
            with self.subTest(case=label):
                root, home = self._make_root()
                rc = home / ".bashrc"
                if use_symlink:
                    fifo_target = root / "external.fifo"
                    os.mkfifo(fifo_target)
                    rc.symlink_to(fifo_target)
                else:
                    os.mkfifo(rc)
                target = str(home / ".local" / "bin")
                res, path_after = self.invoke_with_path(home, target, timeout=3)
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                self.assertIn("Could not update", output)
                self.assertIn("not a regular file", output)
                self.assertTrue(stat.S_ISFIFO(os.stat(rc).st_mode))
                self.assertEqual(rc.is_symlink(), use_symlink)
                self.assertIsNotNone(path_after)
                self.assertTrue(
                    path_after.startswith(target + os.pathsep),
                    f"expected {target} exported in PATH, got {path_after!r}",
                )

    def test_dangling_symlink_and_symlink_loop_skip_without_creating_target(self):
        for label in ("dangling-absolute", "dangling-relative", "symlink-loop"):
            with self.subTest(case=label):
                root, home = self._make_root()
                rc = home / ".bashrc"
                outside = root / "outside-created-file"
                if label == "dangling-absolute":
                    rc.symlink_to(outside)
                elif label == "dangling-relative":
                    rc.symlink_to(os.path.relpath(outside, home))
                else:
                    rc.symlink_to(rc)
                target = str(home / ".local" / "bin")
                res, path_after = self.invoke_with_path(home, target)
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                self.assertIn("Could not update", output)
                self.assertIn("not a regular file", output)
                self.assertFalse(
                    outside.exists(),
                    "dangling symlink target must never be created",
                )
                self.assertTrue(rc.is_symlink(), "symlink must remain untouched")
                self.assertIsNotNone(path_after)
                self.assertTrue(path_after.startswith(target + os.pathsep))

    def test_directory_and_symlink_to_directory_warn_and_skip(self):
        for label, use_symlink in (("direct-dir", False), ("symlink-to-dir", True)):
            with self.subTest(case=label):
                root, home = self._make_root()
                rc = home / ".bashrc"
                if use_symlink:
                    real_dir = root / "real-bashrc-dir"
                    real_dir.mkdir()
                    (real_dir / "keep.txt").write_text("ok\n", encoding="utf-8")
                    rc.symlink_to(real_dir)
                else:
                    real_dir = rc
                    rc.mkdir()
                    (rc / "keep.txt").write_text("ok\n", encoding="utf-8")
                target = str(home / ".local" / "bin")
                res, path_after = self.invoke_with_path(home, target)
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                self.assertIn("Could not update", output)
                self.assertIn("not a regular file", output)
                self.assertTrue(rc.is_dir())
                self.assertEqual(rc.is_symlink(), use_symlink)
                self.assertEqual([p.name for p in real_dir.iterdir()], ["keep.txt"])
                self.assertIsNotNone(path_after)
                self.assertTrue(path_after.startswith(target + os.pathsep))

    def test_valid_dotfile_symlink_is_preserved_and_idempotent(self):
        for label, initial, sep in (
            ("unterminated", "alias ll='ls -l'", "\n"),
            ("terminated", "alias ll='ls -l'\n", ""),
        ):
            with self.subTest(case=label):
                root, home = self._make_root()
                dotfiles = root / "dotfiles"
                dotfiles.mkdir()
                real_rc = dotfiles / "bashrc"
                real_rc.write_text(initial, encoding="utf-8")
                rc = home / ".bashrc"
                rc.symlink_to(real_rc)
                target = str(home / ".local" / "bin")

                res, path_after = self.invoke_with_path(home, target)
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                self.assertTrue(rc.is_symlink(), "valid dotfile symlink must be preserved")
                self.assertEqual(rc.resolve(), real_rc.resolve())
                expected = f'{initial}{sep}export PATH="{target}:$PATH"\n'
                self.assertEqual(real_rc.read_text(encoding="utf-8"), expected)
                self.assertIsNotNone(path_after)
                self.assertTrue(path_after.startswith(target + os.pathsep))

                rerun, _ = self.invoke_with_path(home, target)
                self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                self.assertTrue(rc.is_symlink())
                self.assertEqual(real_rc.read_text(encoding="utf-8"), expected)

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        "write-only 0200 permission test requires non-root POSIX process",
    )
    def test_write_only_bashrc_warns_without_corrupting_or_duplicating(self):
        cases = (
            ("unterminated-file", "alias x=1", False),
            ("existing-path-file", 'export PATH="{target}:$PATH"\n', False),
            ("symlink-to-write-only", "alias x=1", True),
        )
        for label, template, use_symlink in cases:
            with self.subTest(case=label):
                root, home = self._make_root()
                target = str(home / ".local" / "bin")
                initial = template.format(target=target)
                rc = home / ".bashrc"
                if use_symlink:
                    backing = root / "secret-bashrc"
                    backing.write_text(initial, encoding="utf-8")
                    backing.chmod(0o200)
                    self.addCleanup(backing.chmod, 0o600)
                    rc.symlink_to(backing)
                else:
                    backing = rc
                    backing.write_text(initial, encoding="utf-8")
                    backing.chmod(0o200)
                    self.addCleanup(backing.chmod, 0o600)

                res, path_after = self.invoke_with_path(home, target)
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                self.assertIn("Could not update", output)
                self.assertIn("not readable", output)
                backing.chmod(0o600)
                self.assertEqual(
                    backing.read_bytes(),
                    initial.encode("utf-8"),
                    "write-only ~/.bashrc must remain byte-for-byte unchanged",
                )
                self.assertIsNotNone(path_after)
                self.assertTrue(path_after.startswith(target + os.pathsep))

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        "read-only 0444 permission test requires non-root POSIX process",
    )
    def test_readonly_bashrc_with_existing_entry_stays_quiet(self):
        _, home = self._make_root()
        target = str(home / ".local" / "bin")
        rc = home / ".bashrc"
        initial = f'export PATH="{target}:$PATH"\n'
        rc.write_text(initial, encoding="utf-8")
        rc.chmod(0o444)
        self.addCleanup(rc.chmod, 0o600)
        res, _ = self.invoke_with_path(home, target)
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 0, output)
        self.assertNotIn("Could not update", output)
        self.assertEqual(rc.read_text(encoding="utf-8"), initial)

    def test_trailing_and_repeated_slashes_dedup_against_existing_path(self):
        base_path = os.environ.get("PATH", "/usr/bin:/bin")
        cases = (
            ("home-single-slash", "{h}/", "{h}//.local/bin", "{h}/.local/bin"),
            ("home-triple-slash", "{h}///", "{h}////.local/bin", "{h}/.local/bin"),
            ("dir-double-and-trailing", "{h}", "{h}//.local//bin///", "{h}/.local/bin"),
            ("existing-path-trailing-slash", "{h}", "{h}/.local/bin", "{h}/.local/bin/"),
        )
        for label, home_tpl, dir_tpl, existing_tpl in cases:
            with self.subTest(case=label):
                _, home = self._make_root()
                h = str(home)
                existing_entry = existing_tpl.format(h=h)
                full_path = f"{existing_entry}{os.pathsep}{base_path}"
                res, path_after = self.invoke_with_path(
                    home_tpl.format(h=h), dir_tpl.format(h=h), path_value=full_path
                )
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                self.assertEqual(path_after, full_path)
                self.assertFalse(
                    (home / ".bashrc").exists(),
                    "should not touch ~/.bashrc when normalized dir is already on PATH",
                )

    def test_trailing_and_repeated_slashes_match_existing_bashrc_and_normalize_writes(self):
        cases = (
            ("home-slash-literal", "{h}/", "{h}//.local/bin", 'export PATH="{h}/.local/bin:$PATH"\n'),
            ("home-triple-slash-literal", "{h}///", "{h}////.local/bin", 'export PATH="{h}/.local/bin:$PATH"\n'),
            ("home-triple-slash-home-var", "{h}///", "{h}////.local/bin", 'export PATH="$HOME/.local/bin:$PATH"\n'),
            ("home-triple-slash-braced-var", "{h}///", "{h}////.local/bin", 'export PATH="${{HOME}}/.local/bin:$PATH"\n'),
            ("home-triple-slash-tilde", "{h}///", "{h}////.local/bin", "export PATH=~/.local/bin:$PATH\n"),
            ("dir-trailing-and-double", "{h}", "{h}//.local//bin///", 'export PATH="{h}/.local/bin:$PATH"\n'),
        )
        for label, home_tpl, dir_tpl, rc_tpl in cases:
            with self.subTest(case=label):
                _, home = self._make_root()
                h = str(home)
                rc = home / ".bashrc"
                initial = rc_tpl.format(h=h)
                rc.write_text(initial, encoding="utf-8")
                res, path_after = self.invoke_with_path(
                    home_tpl.format(h=h), dir_tpl.format(h=h)
                )
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                self.assertEqual(rc.read_text(encoding="utf-8"), initial)
                self.assertIsNotNone(path_after)
                self.assertTrue(path_after.startswith(f"{h}/.local/bin{os.pathsep}"))
                self.assertNotIn("//", path_after.split(os.pathsep)[0])

        write_cases = (
            ("home-slash-new-rc", "{h}/", "{h}//.local/bin", None),
            ("home-triple-slash-new-rc", "{h}///", "{h}////.local/bin/", None),
            ("dir-repeated-slashes-existing-rc", "{h}", "{h}//.local//bin///", "alias x=1"),
        )
        for label, home_tpl, dir_tpl, initial in write_cases:
            with self.subTest(case=label):
                _, home = self._make_root()
                h = str(home)
                rc = home / ".bashrc"
                if initial is not None:
                    rc.write_text(initial, encoding="utf-8")
                res, path_after = self.invoke_with_path(
                    home_tpl.format(h=h), dir_tpl.format(h=h)
                )
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                prefix = (initial + "\n") if initial else ""
                expected = f'{prefix}export PATH="{h}/.local/bin:$PATH"\n'
                self.assertEqual(rc.read_text(encoding="utf-8"), expected)
                self.assertNotIn("//", rc.read_text(encoding="utf-8"))
                self.assertIsNotNone(path_after)
                self.assertTrue(path_after.startswith(f"{h}/.local/bin{os.pathsep}"))
                rerun, _ = self.invoke_with_path(
                    home_tpl.format(h=h), dir_tpl.format(h=h)
                )
                self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
                self.assertEqual(rc.read_text(encoding="utf-8"), expected)

    def test_missing_empty_and_unterminated_regular_bashrc(self):
        cases = (
            ("missing", None, ""),
            ("empty", "", ""),
            ("unterminated", "alias x=1", "alias x=1\n"),
        )
        for label, initial, prefix in cases:
            with self.subTest(case=label):
                _, home = self._make_root()
                rc = home / ".bashrc"
                if initial is not None:
                    rc.write_text(initial, encoding="utf-8")
                target = str(home / ".local" / "bin")
                res, _ = self.invoke_with_path(home, target)
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertEqual(
                    rc.read_text(encoding="utf-8"),
                    f'{prefix}export PATH="{target}:$PATH"\n',
                )

    def test_end_to_end_installer_handles_trailing_slash_home_fifo_and_dangling_bashrc(self):
        tools_needed = (
            "bash", "cat", "chmod", "cut", "date", "dirname", "env",
            "grep", "head", "mkdir", "mv", "rm", "sed", "tr",
        )
        for mode in ("trailing-slash-home", "fifo-bashrc", "dangling-bashrc"):
            with self.subTest(mode=mode):
                root, home = self._make_root()
                tools = root / "bin"
                tools.mkdir()
                for name in tools_needed:
                    found = shutil.which(name)
                    if found:
                        (tools / name).symlink_to(found)

                def stub(path, body):
                    path.write_text("#!/bin/bash\n" + body + "\n", encoding="utf-8")
                    path.chmod(0o755)

                stub(
                    tools / "curl",
                    'mkdir -p "$HOME/.local/bin"\n'
                    'printf "#!/bin/bash\\necho claude-ok\\n" > "$HOME/.local/bin/claude"\n'
                    'chmod +x "$HOME/.local/bin/claude"\n'
                    "exit 0",
                )
                for tool in ("git", "tar", "gzip", "rpm"):
                    stub(tools / tool, "exit 0")
                for tool in ("node", "npm"):
                    stub(tools / tool, "exit 1")

                rc = home / ".bashrc"
                outside = root / "outside-e2e"
                home_env = str(home)
                if mode == "trailing-slash-home":
                    home_env = str(home) + "/"
                elif mode == "fifo-bashrc":
                    os.mkfifo(rc)
                elif mode == "dangling-bashrc":
                    rc.symlink_to(outside)

                res = self._run_pgroup(
                    [str(tools / "bash"), str(SCRIPT), "--skip-tokenless"],
                    cwd=root,
                    env={"HOME": home_env, "PATH": str(tools), "LC_ALL": "C"},
                    timeout=5,
                )
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                self.assertIn("claude-ok", output)
                if mode == "trailing-slash-home":
                    content = rc.read_text(encoding="utf-8")
                    self.assertEqual(content, f'export PATH="{home}/.local/bin:$PATH"\n')
                    self.assertNotIn("//", content)
                elif mode == "fifo-bashrc":
                    self.assertIn("Could not update", output)
                    self.assertTrue(stat.S_ISFIFO(os.stat(rc).st_mode))
                elif mode == "dangling-bashrc":
                    self.assertIn("Could not update", output)
                    self.assertFalse(outside.exists())
                    self.assertTrue(rc.is_symlink())


if __name__ == "__main__":
    unittest.main()
