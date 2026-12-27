# SPDX-License-Identifier: Apache-2.0
"""Regression tests for install-claude-code.sh with unusual existing settings.json."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai/install-claude-code/scripts/install-claude-code.sh"
)


class InstallClaudeCodeInvalidConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.prefix = self.root / "custom-prefix"
        (self.prefix / "bin").mkdir(parents=True)
        self.settings = self.home / ".claude/settings.json"
        self.env = os.environ.copy()
        self.env.pop("CLAUDE_CONFIG_DIR", None)
        self._stub("rpm", "exit 0")
        self._stub("dpkg-query", "echo 'ok installed'")
        self._stub("apt-get", "exit 1")
        self._stub("curl", "exit 1")
        self._stub("node", "echo v22.0.0")
        self._stub(
            "npm",
            'case "$*" in\n'
            '"config get prefix") echo "$TEST_PREFIX" ;;\n'
            '"config set prefix "*) ;;\n'
            'esac',
        )

    def _stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    def _run(self, *args, search_path="/usr/bin:/bin"):
        env = dict(
            self.env,
            HOME=str(self.home),
            PATH=f"{self.bin}:{search_path}",
            TEST_PREFIX=str(self.prefix),
            CLAUDE_API_KEY="dummy-api-key-fixture",
        )
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            cwd=self.root,
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
        )

    def test_config_merges_and_backs_up_only_the_selected_profile(self):
        self.settings.parent.mkdir()
        self.settings.write_text('{"theme":"light"}', encoding="utf-8")
        before = self._snapshot()
        profile = self.root / "work profile"
        profile.mkdir()
        original = b'{"theme":"dark","env":{"KEEP":"1"}}\n'
        settings = profile / "settings.json"
        settings.write_bytes(original)
        self.env["CLAUDE_CONFIG_DIR"] = str(profile) + "/"

        res = self._run("--config", "--skip-tokenless")

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self._snapshot(), before)
        merged = json.loads(settings.read_bytes())
        self.assertEqual(merged["theme"], "dark")
        self.assertEqual(merged["env"]["KEEP"], "1")
        self.assertEqual(merged["env"]["ANTHROPIC_AUTH_TOKEN"], "dummy-api-key-fixture")
        self.assertEqual([p.read_bytes() for p in profile.glob("settings.json.bak.*")], [original])

    def test_config_uses_the_same_unicode_profile_as_claude(self):
        profile = self.root / "工作 café"
        self.env["CLAUDE_CONFIG_DIR"] = str(self.root / "工作 cafe\u0301")
        res = self._run("--config", "--skip-tokenless")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue((profile / "settings.json").is_file())
        self.assertFalse(self.settings.parent.exists())

    def test_missing_python3_creates_settings_in_selected_profile(self):
        profile = self.root / "profiles" / "work profile"
        self.env["CLAUDE_CONFIG_DIR"] = str(profile)
        res = self._run("--config", "--skip-tokenless", search_path=self._without_python3())
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(self.settings.parent.exists())
        settings = profile / "settings.json"
        self.assertEqual(list(profile.iterdir()), [settings])
        self.assertEqual(profile.stat().st_mode & 0o077, 0)
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
        env = json.loads(settings.read_bytes())["env"]
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "dummy-api-key-fixture")

    def test_missing_python3_does_not_guess_a_unicode_profile(self):
        profile = self.root / "cafe\u0301"
        self.env["CLAUDE_CONFIG_DIR"] = str(profile)
        res = self._run("--config", "--skip-tokenless", search_path=self._without_python3())
        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertIn("CLAUDE_CONFIG_DIR", res.stdout + res.stderr)
        self.assertFalse(profile.exists())
        self.assertFalse(self.settings.parent.exists())

    def test_unusable_profile_never_falls_back_to_default_settings(self):
        occupied = self.root / "occupied"
        occupied.write_text("keep", encoding="utf-8")
        for value in (
            "", "relative", str(occupied), str(self.root / "bad\nname"),
            str(self.root / "bad\u0085name"), str(self.root / "trailing\n"),
        ):
            with self.subTest(value=value):
                self.env["CLAUDE_CONFIG_DIR"] = value
                res = self._run("--config", "--skip-tokenless")
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertFalse(self.settings.parent.exists())
                self.assertNotIn("dummy-api-key-fixture", res.stdout + res.stderr)
        self.assertEqual(occupied.read_text(encoding="utf-8"), "keep")
        self.assertFalse((self.root / "relative").exists())
        self.assertFalse((self.root / "bad\nname").exists())
        self.assertFalse((self.root / "bad\u0085name").exists())
        self.assertFalse((self.root / "trailing").exists())

    def test_install_without_config_does_not_require_a_profile(self):
        self.env["CLAUDE_CONFIG_DIR"] = "relative"
        res = self._run("--skip-tokenless")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse((self.root / "relative").exists())
        self.assertFalse(self.settings.parent.exists())

    def test_invalid_existing_settings_exits_nonzero_and_leaves_file_untouched(self):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text("{broken", encoding="utf-8")
        res = self._run("--config")
        self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), "{broken")
        self.assertNotIn("Done! Run", res.stdout)

    def test_valid_existing_settings_merges_and_exits_zero(self):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        self.settings.write_text('{"existing": true}\n', encoding="utf-8")
        res = self._run("--config")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        merged = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertTrue(merged["existing"])

    def _snapshot(self):
        return {
            path.name: path.read_bytes() for path in self.settings.parent.iterdir()
        }

    def test_nonfinite_numbers_leave_settings_and_backups_untouched(self):
        self.settings.parent.mkdir(parents=True)
        old_backup = self.settings.with_name("settings.json.bak.1")
        for number in ("1e400", "-1e999", "NaN", "Infinity", "-Infinity"):
            for template in (
                '{"private-name":%s}',
                '{"env":{"KEEP":"private-value"},"a":[{"private-name":[1,%s]}]}\n',
                '\ufeff{"private-name":%s}',
            ):
                with self.subTest(number=number, template=template):
                    self.settings.write_text(template % number, encoding="utf-8")
                    old_backup.write_bytes(b"older backup")
                    before = self._snapshot()

                    res = self._run("--config", "--skip-tokenless")

                    output = res.stdout + res.stderr
                    self.assertEqual(res.returncode, 1, output)
                    # Same names and bytes: no new backup and no staging file.
                    self.assertEqual(self._snapshot(), before)
                    self.assertIn("non-finite JSON number", res.stderr)
                    self.assertNotIn("Traceback", res.stderr)
                    self.assertNotIn("private-", output)
                    self.assertNotIn("dummy-api-key-fixture", output)
                    self.assertNotIn("Done! Run", res.stdout)

    def test_finite_numbers_and_number_like_strings_are_merged(self):
        original = (
            '{"numbers":[0,-0.0,1.25,1e308,-1.7976931348623157e308,5e-324,'
            '12345678901234567890],"text":["NaN","Infinity","1e400"]}'
        )
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(original, encoding="utf-8")

        res = self._run("--config", "--skip-tokenless")

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        def reject(token):
            self.fail(f"settings.json is not standard JSON: {token}")

        merged = json.loads(
            self.settings.read_text(encoding="utf-8"), parse_constant=reject
        )
        env = merged.pop("env")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "dummy-api-key-fixture")
        # repr keeps the sign of -0.0 and the int/float distinction.
        self.assertEqual(repr(merged), repr(json.loads(original)))
        backups = list(self.settings.parent.glob("settings.json.bak.*"))
        self.assertEqual([b.read_text(encoding="utf-8") for b in backups], [original])

    def _without_python3(self):
        curated = self.root / "no-python3"
        curated.mkdir()
        # Keep unrelated commands and dangling links out of the test PATH.
        for name in ("bash", "cat", "mkdir", "mktemp", "mv", "rm", "sed"):
            binary = shutil.which(name)
            self.assertIsNotNone(binary, f"Missing test utility: {name}")
            (curated / name).symlink_to(os.path.abspath(binary))
        for name in ("git", "tar", "gzip"):
            self._stub(name, "exit 0")
        return str(curated)

    def test_lossy_numbers_leave_settings_and_backups_untouched(self):
        self.settings.parent.mkdir(parents=True)
        old_backup = self.settings.with_name("settings.json.bak.1")
        for number in (
            "9007199254740993.0",
            "0.1234567890123456789",
            "1e-400",
            "-1e-400",
            "2.5e-324",
        ):
            for template in (
                '{"private-name":%s}',
                '{"env":{"KEEP":"private-value"},"a":[{"private-name":[1,%s]}]}\n',
                '\ufeff{"private-name":%s}',
            ):
                with self.subTest(number=number, template=template):
                    self.settings.write_text(template % number, encoding="utf-8")
                    old_backup.write_bytes(b"older backup")
                    before = self._snapshot()

                    res = self._run("--config", "--skip-tokenless")

                    output = res.stdout + res.stderr
                    self.assertEqual(res.returncode, 1, output)
                    self.assertEqual(self._snapshot(), before)
                    self.assertIn("JSON number would lose precision", res.stderr)
                    self.assertNotIn("Traceback", res.stderr)
                    self.assertNotIn("private-", output)
                    self.assertNotIn(number, output)
                    self.assertNotIn("dummy-api-key-fixture", output)
                    self.assertNotIn("Done! Run", res.stdout)

    def test_exact_numbers_in_other_spellings_are_merged(self):
        original = (
            '{"a":{"b":[1.2500,1.25e2,0e0,-0.0,1E-5,5e-324,2.2250738585072014e-308,'
            '9007199254740992.0,123456789012345678901234567890]}}'
        )
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(original, encoding="utf-8")

        res = self._run("--config", "--skip-tokenless")

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        merged = json.loads(
            self.settings.read_text(encoding="utf-8"),
            parse_float=Decimal,
            parse_int=Decimal,
        )
        merged.pop("env")
        self.assertEqual(
            merged, json.loads(original, parse_float=Decimal, parse_int=Decimal)
        )

    def test_non_object_env_leaves_settings_and_backups_untouched(self):
        self.settings.parent.mkdir(parents=True)
        old_backup = self.settings.with_name("settings.json.bak.1")
        for env, kind in (
            ('["KEEP=private-value"]', "list"),
            ("[]", "list"),
            ('"KEEP=private-value"', "str"),
            ('""', "str"),
            ("8675309", "int"),
            ("0", "int"),
            ("86753.5", "float"),
            ("true", "bool"),
            ("false", "bool"),
        ):
            with self.subTest(env=env):
                self.settings.write_text(
                    '{"env":%s, "theme":"private-theme"}\n' % env, encoding="utf-8"
                )
                self.settings.chmod(0o640)
                old_backup.write_bytes(b"older backup")
                before = self._snapshot()

                res = self._run("--config", "--skip-tokenless")

                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 1, output)
                self.assertEqual(self._snapshot(), before)
                self.assertEqual(self.settings.stat().st_mode & 0o777, 0o640)
                self.assertIn(
                    f"env in {self.settings} is not a JSON object (got {kind})",
                    res.stderr,
                )
                self.assertIn("untouched", output)
                self.assertNotIn("Traceback", res.stderr)
                self.assertNotIn("private-", output)
                self.assertNotIn("86753", output)
                self.assertNotIn("dummy-api-key-fixture", output)
                self.assertNotIn("Configuration written", output)
                self.assertNotIn("Done! Run", res.stdout)

    def test_non_object_env_behind_a_symlink_is_left_untouched(self):
        self.settings.parent.mkdir(parents=True)
        dotfile = self.root / "dotfiles-settings.json"
        original = '{"env":["KEEP=private-value"]}\n'
        dotfile.write_text(original, encoding="utf-8")
        self.settings.symlink_to(dotfile)

        res = self._run("--config", "--skip-tokenless")

        self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
        self.assertEqual(os.readlink(self.settings), str(dotfile))
        self.assertEqual(dotfile.read_text(encoding="utf-8"), original)
        self.assertEqual(
            [p.name for p in self.settings.parent.iterdir()], ["settings.json"]
        )

    def test_missing_null_and_object_env_are_merged(self):
        for original, kept in (
            ('{"theme":"dark"}', {}),
            ('{"theme":"dark","env":null}', {}),
            ('{"theme":"dark","env":{}}', {}),
            (
                '{"theme":"dark","env":{"KEEP":"yes","ANTHROPIC_MODEL":"old"}}',
                {"KEEP": "yes"},
            ),
        ):
            with self.subTest(original=original):
                shutil.rmtree(self.settings.parent, ignore_errors=True)
                self.settings.parent.mkdir(parents=True)
                self.settings.write_text(original, encoding="utf-8")

                res = self._run("--config", "--skip-tokenless")

                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                merged = json.loads(self.settings.read_text(encoding="utf-8"))
                self.assertEqual(
                    merged,
                    {
                        "theme": "dark",
                        "env": {
                            **kept,
                            "ANTHROPIC_BASE_URL": "https://dashscope.aliyuncs.com/apps/anthropic",
                            "ANTHROPIC_AUTH_TOKEN": "dummy-api-key-fixture",
                            "ANTHROPIC_MODEL": "qwen3-coder-plus",
                            "ANTHROPIC_SMALL_FAST_MODEL": "qwen3-coder-plus",
                        },
                    },
                )
                backups = list(self.settings.parent.glob("settings.json.bak.*"))
                self.assertEqual(
                    [b.read_text(encoding="utf-8") for b in backups], [original]
                )

    def test_missing_python3_with_existing_settings_exits_nonzero(self):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        original = '{"existing": true}\n'
        self.settings.write_text(original, encoding="utf-8")
        env = dict(
            self.env,
            HOME=str(self.home),
            PATH=f"{self.bin}:{self._without_python3()}",
            TEST_PREFIX=str(self.prefix),
            CLAUDE_API_KEY="dummy-api-key-fixture",
        )
        res = subprocess.run(
            ["bash", str(SCRIPT), "--config", "--skip-tokenless"],
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
        )
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, output)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), original)
        self.assertIn("python3 not found", output)
        self.assertNotIn("Done! Run", res.stdout)

    def test_missing_python3_with_directory_settings_exits_nonzero_without_leak(self):
        self.settings.mkdir(parents=True, exist_ok=True)
        (self.settings / "keep.txt").write_text("keep\n", encoding="utf-8")
        env = dict(self.env, HOME=str(self.home), PATH=f"{self.bin}:{self._without_python3()}", TEST_PREFIX=str(self.prefix), CLAUDE_API_KEY="dummy-api-key-fixture")
        res = subprocess.run(["bash", str(SCRIPT), "--config", "--skip-tokenless"], env=env, text=True, capture_output=True, timeout=15)
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, f"expected directory settings rejection: {output}")
        self.assertTrue(self.settings.is_dir(), "existing settings.json directory must remain a directory")
        self.assertEqual([p.name for p in self.settings.iterdir()], ["keep.txt"], "staging file leaked inside directory")
        self.assertEqual([p.name for p in self.settings.parent.iterdir()], ["settings.json"], "staging file leaked in ~/.claude")
        self.assertIn("not a regular file", output)
        self.assertNotIn("Configuration written", res.stdout)
        self.assertNotIn("Done! Run", res.stdout)
        self.assertNotIn("dummy-api-key-fixture", output)

    def test_missing_python3_with_control_char_key_exits_nonzero(self):
        env = dict(
            self.env,
            HOME=str(self.home),
            PATH=f"{self.bin}:{self._without_python3()}",
            TEST_PREFIX=str(self.prefix),
            CLAUDE_API_KEY="dummy-api-key\nfixture",
        )
        res = subprocess.run(
            ["bash", str(SCRIPT), "--config", "--skip-tokenless"],
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
        )
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, output)
        self.assertFalse(self.settings.exists())
        self.assertIn("control characters", output)
        self.assertNotIn("Done! Run", res.stdout)

    def test_python3_rejects_control_char_and_blank_key_without_touching_settings(self):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        original = '{"env": {"KEEP_ME": "yes"}}\n'
        self.settings.write_text(original, encoding="utf-8")
        for label, bad_key, expected in (
            ("newline", "dummy-api-key\nfixture", "control characters"),
            ("carriage-return", "dummy-api-key\r", "control characters"),
            ("whitespace-only", "   ", "whitespace-only"),
        ):
            with self.subTest(case=label):
                env = dict(
                    self.env,
                    HOME=str(self.home),
                    PATH=f"{self.bin}:{os.environ.get('PATH', '')}",
                    TEST_PREFIX=str(self.prefix),
                    CLAUDE_API_KEY=bad_key,
                )
                res = subprocess.run(
                    ["bash", str(SCRIPT), "--config", "--skip-tokenless"],
                    env=env,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 1, output)
                self.assertIn(expected, output)
                self.assertNotIn("dummy-api-key", output)
                self.assertNotIn("Configuration written", res.stdout)
                self.assertNotIn("Done! Run", res.stdout)
                self.assertEqual(self.settings.read_text(encoding="utf-8"), original)
                self.assertEqual(list(self.settings.parent.glob("settings.json.bak*")), [])

    def test_unpaired_surrogate_settings_exits_nonzero_without_backup(self):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        original = '{"env": {"NOTE": "\\ud800"}}\n'
        self.settings.write_text(original, encoding="utf-8")
        res = subprocess.run(
            ["bash", str(SCRIPT), "--config", "--skip-tokenless"],
            env=dict(self.env, HOME=str(self.home), PATH=f"{self.bin}:{os.environ.get('PATH', '')}", TEST_PREFIX=str(self.prefix), CLAUDE_API_KEY="dummy-api-key-fixture"),
            text=True, capture_output=True, timeout=15,
        )
        output = res.stdout + res.stderr
        self.assertEqual(res.returncode, 1, output)
        self.assertIn("unpaired Unicode surrogate", output)
        self.assertEqual(self.settings.read_text(encoding="utf-8"), original)
        self.assertEqual(list(self.settings.parent.glob("settings.json.bak*")), [])

    def test_help_and_unknown_options_leave_settings_untouched(self):
        self.settings.parent.mkdir(parents=True, exist_ok=True)
        original = '{"env": {"KEEP_ME": "yes"}}\n'
        self.settings.write_text(original, encoding="utf-8")
        for args, expected_rc in (
            (("--config", "--help"), 0),
            (("--config", "--unknown-flag"), 2),
        ):
            with self.subTest(args=args):
                res = self._run(*args)
                self.assertEqual(res.returncode, expected_rc, res.stdout + res.stderr)
                self.assertEqual(self.settings.read_text(encoding="utf-8"), original)
                self.assertEqual(list(self.settings.parent.glob("settings.json.bak*")), [])


if __name__ == "__main__":
    unittest.main()
