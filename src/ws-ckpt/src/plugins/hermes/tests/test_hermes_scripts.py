"""Run the Hermes lifecycle scripts with an isolated external CLI."""

import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import tempfile
import unittest

import yaml


SCRIPTS = Path(__file__).resolve().parents[4] / "scripts" / "hermes"


class TestHermesScripts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ws-ckpt-hermes-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "hermes home"
        self.plugin = self.root / "payload/share/anolisa/plugins/ws-ckpt/hermes"
        self.plugin.mkdir(parents=True)
        for name in ("plugin.yaml", "__init__.py"):
            (self.plugin / name).touch()
        self.link = self.home / "plugins/ws-ckpt"
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.plugin, target_is_directory=True)
        self.skill = self.home / "skills/ws-ckpt"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").touch()
        self.config = self.home / "config.yaml"
        self.config.write_text(
            "model: keep-model\nplugins:\n  enabled:\n    - ws-ckpt\n"
            "    - keep-plugin\n  ws-ckpt:\n    workspace: /work\n"
            "  keep-plugin:\n    option: keep-value\n"
        )
        self.calls = self.root / "calls.json"
        hermes = self.root / "hermes cli"
        hermes.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, signal, sys\n"
            "from pathlib import Path\n"
            "mode = os.environ['TEST_HERMES_MODE']\n"
            "if mode == 'hang':\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "Path(os.environ['TEST_HERMES_CALLS']).write_text(json.dumps(\n"
            "    [sys.argv[1:], os.environ['HERMES_HOME'], os.getpid()]))\n"
            "if mode == 'hang':\n"
            "    while True: signal.pause()\n"
            "sys.exit(7 if mode == 'fail' else 0)\n"
        )
        hermes.chmod(0o755)
        self.env = {
            **os.environ,
            "HOME": str(self.root),
            "HERMES_HOME": str(self.home) + "/",
            "HERMES_BIN": str(hermes),
            "HERMES_SKILLS_DIR": str(self.home / "skills"),
            "HERMES_CONFIG_PATH": str(self.config),
            "ANOLISA_TARGET_DIR": str(self.root / "payload"),
            "ANOLISA_PROJECT_ROOT": "",
            "ANOLISA_DRY_RUN": "0",
            "TEST_HERMES_CALLS": str(self.calls),
        }

    def run_script(self, action, mode="success", dry_run=False):
        process = subprocess.Popen(
            ["bash", str(SCRIPTS / f"{action}-hermes.sh")],
            env={**self.env, "TEST_HERMES_MODE": mode,
                 "ANOLISA_DRY_RUN": "1" if dry_run else "0"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=45)
        except subprocess.TimeoutExpired:
            # GNU timeout creates its own process group. Kill the stub too
            # so a missing --kill-after cannot leave the capture pipes open.
            if self.calls.exists():
                try:
                    os.kill(json.loads(self.calls.read_text())[2], signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, stderr = process.communicate(timeout=5)
            self.fail(f"{action} blocked for 45s\n{stdout}\n{stderr}")
        self.assertEqual(process.returncode, 0, stderr)
        if not dry_run:
            verb = "enable" if action == "install" else "disable"
            self.assertEqual(
                json.loads(self.calls.read_text())[:2],
                [["plugins", verb, "ws-ckpt"], str(self.home)],
            )
        return stdout, stderr

    def assert_removed(self):
        self.assertFalse(self.link.exists())
        self.assertFalse(self.link.is_symlink())
        self.assertFalse(self.skill.exists())
        self.assertTrue((self.plugin / "plugin.yaml").is_file())
        self.assertEqual(
            self.config.read_text(),
            "model: keep-model\nplugins:\n  enabled:\n    - keep-plugin\n"
            "  keep-plugin:\n    option: keep-value\n",
        )

    def test_uninstall_kills_unresponsive_cli_and_cleans_up(self):
        _, stderr = self.run_script("uninstall", "hang")
        self.assertIn("Warning:", stderr)
        self.assert_removed()

    def test_install_kills_unresponsive_cli_without_claiming_enabled(self):
        stdout, stderr = self.run_script("install", "hang")
        self.assertEqual(self.link.resolve(), self.plugin)
        self.assertIn("Warning:", stdout + stderr)
        self.assertNotIn("linked and enabled", stdout)

    def test_successful_cli(self):
        self.run_script("install")
        self.assertEqual(self.link.resolve(), self.plugin)
        self.run_script("uninstall")
        self.assert_removed()

    def test_failed_cli_remains_best_effort(self):
        stdout, stderr = self.run_script("install", "fail")
        self.assertIn("Warning:", stdout + stderr)
        self.assertNotIn("linked and enabled", stdout)
        self.assertEqual(self.link.resolve(), self.plugin)
        self.run_script("uninstall", "fail")
        self.assert_removed()

    def test_dry_run_does_not_call_cli_or_change_files(self):
        original_config = self.config.read_bytes()
        for action in ("install", "uninstall"):
            with self.subTest(action=action):
                stdout, _ = self.run_script(action, "hang", dry_run=True)
                self.assertIn("DRY-RUN:", stdout)
                self.assertFalse(self.calls.exists())
                self.assertEqual(self.config.read_bytes(), original_config)
                self.assertEqual(self.link.resolve(), self.plugin)
                self.assertTrue((self.skill / "SKILL.md").is_file())


class TestHermesUninstallConfigCleanup(unittest.TestCase):
    """Exercise config.yaml cleanup in uninstall-hermes.sh directly."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ws-ckpt-hermes-cfg-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "hermes-home"
        self.home.mkdir()
        self.config = self.home / "config.yaml"

    def run_uninstall(
        self,
        *,
        config_path: Path | None = None,
        extra_env: dict | None = None,
        expect_rc: int | None = 0,
    ):
        env = {
            **os.environ,
            "HOME": str(self.root),
            "HERMES_HOME": str(self.home),
            # Point HERMES_BIN at a nonexistent path so the script exercises
            # local config cleanup without depending on GNU timeout or a CLI.
            "HERMES_BIN": str(self.root / "missing-hermes"),
            "HERMES_SKILLS_DIR": str(self.home / "skills"),
            "HERMES_CONFIG_PATH": str(config_path or self.config),
            "ANOLISA_DRY_RUN": "0",
        }
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(
            ["bash", str(SCRIPTS / "uninstall-hermes.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        if expect_rc is not None:
            self.assertEqual(result.returncode, expect_rc, result.stderr)
        return result

    def test_sole_enabled_plugin_keeps_enabled_as_empty_list(self):
        self.config.write_text(
            "model: qwen3\n"
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        parsed = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"model": "qwen3", "plugins": {"enabled": []}})

    def test_ws_ckpt_only_plugins_section_keeps_mapping_not_null(self):
        self.config.write_text(
            "model: qwen3\n"
            "plugins:\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n"
            "other: 1\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        parsed = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"model": "qwen3", "plugins": {}, "other": 1})

    def test_column_zero_comment_inside_plugins_does_not_abort_cleanup(self):
        self.config.write_text(
            "plugins:\n"
            "# user comment at column 0\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        text = self.config.read_text(encoding="utf-8")
        self.assertIn("# user comment at column 0", text)
        parsed = yaml.safe_load(text)
        self.assertEqual(parsed, {"plugins": {"enabled": ["keep-plugin"]}})

    def test_column_zero_comment_inside_ws_ckpt_does_not_orphan_children(self):
        self.config.write_text(
            "plugins:\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n"
            "# note inside ws-ckpt block\n"
            "    autoCheckpoint: true\n"
            "  keep-plugin:\n"
            "    option: keep-value\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        text = self.config.read_text(encoding="utf-8")
        parsed = yaml.safe_load(text)
        self.assertEqual(parsed, {"plugins": {"keep-plugin": {"option": "keep-value"}}})
        self.assertNotIn("autoCheckpoint", text)
        self.assertNotIn("/work", text)

    def test_unrelated_nested_plugin_keys_and_lists_are_preserved(self):
        self.config.write_text(
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - ws-ckpt-helper\n"
            "    - other-plugin\n"
            "  disabled:\n"
            "    - ws-ckpt\n"
            "  ws-ckpt-helper:\n"
            "    enabled: true\n"
            "  other-plugin:\n"
            "    depends:\n"
            "      - ws-ckpt\n"
            "    ws-ckpt:\n"
            "      compat: true\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        parsed = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        self.assertEqual(
            parsed,
            {
                "plugins": {
                    "enabled": ["ws-ckpt-helper", "other-plugin"],
                    "disabled": ["ws-ckpt"],
                    "ws-ckpt-helper": {"enabled": True},
                    "other-plugin": {
                        "depends": ["ws-ckpt"],
                        "ws-ckpt": {"compat": True},
                    },
                }
            },
        )

    def test_flow_enabled_list_quoted_items_and_inline_ws_ckpt_mapping(self):
        self.config.write_text(
            "plugins: # plugin settings\n"
            '  enabled: ["ws-ckpt", keep-plugin] # inline\n'
            "  ws-ckpt: {workspace: /work}\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        parsed = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"plugins": {"enabled": ["keep-plugin"]}})

    def test_flow_enabled_single_item_becomes_empty_list(self):
        self.config.write_text(
            "plugins:\n"
            "  enabled: [ws-ckpt]\n"
            "  ws-ckpt: {}\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        parsed = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"plugins": {"enabled": []}})

    def test_pyyaml_unindented_sequence_and_quoted_list_entries(self):
        self.config.write_text(
            "plugins:\n"
            "  enabled:\n"
            "  - 'ws-ckpt'\n"
            "  - keep-plugin\n"
            "  ws-ckpt: # comment\n"
            "    cronSchedules:\n"
            "    - '0 * * * *'\n"
            "  keep-plugin:\n"
            "    flag: true\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        parsed = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        self.assertEqual(
            parsed,
            {
                "plugins": {
                    "enabled": ["keep-plugin"],
                    "keep-plugin": {"flag": True},
                }
            },
        )

    def test_utf8_config_cleans_under_c_locale_and_preserves_mode_and_symlink(self):
        dotfiles = self.root / "dotfiles"
        dotfiles.mkdir()
        real_cfg = dotfiles / "config.yaml"
        real_cfg.write_text(
            "# 中文注释\n"
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "  ws-ckpt:\n"
            "    workspace: /data/项目\n",
            encoding="utf-8",
        )
        real_cfg.chmod(0o600)
        self.config.symlink_to(real_cfg)

        self.run_uninstall(extra_env={"LC_ALL": "C", "LANG": "C"})

        self.assertTrue(self.config.is_symlink(), "valid dotfile symlink must be preserved")
        self.assertEqual(self.config.resolve(), real_cfg.resolve())
        self.assertEqual(stat.S_IMODE(real_cfg.stat().st_mode), 0o600)
        self.assertEqual(list(dotfiles.glob("*.tmp")), [])
        parsed = yaml.safe_load(real_cfg.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"plugins": {"enabled": []}})

    def test_standard_multi_plugin_layout_preserves_exact_formatting(self):
        self.config.write_text(
            "model: keep-model\n"
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n"
            "  # keep-plugin configuration\n"
            "  keep-plugin:\n"
            "    option: keep-value\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        self.assertEqual(
            self.config.read_text(encoding="utf-8"),
            "model: keep-model\n"
            "plugins:\n"
            "  enabled:\n"
            "    - keep-plugin\n"
            "  # keep-plugin configuration\n"
            "  keep-plugin:\n"
            "    option: keep-value\n",
        )

    def test_unchanged_config_is_not_rewritten(self):
        original = (
            "model: keep-model\n"
            "plugins:\n"
            "  enabled:\n"
            "    - keep-plugin\n"
        )
        self.config.write_text(original, encoding="utf-8")
        before_ino = self.config.stat().st_ino
        self.run_uninstall()
        self.assertEqual(self.config.stat().st_ino, before_ino)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)

    def test_multiline_flow_mapping_with_same_indent_closing_brace(self):
        cases = [
            (
                "same_indent_closing_brace",
                "model: qwen3\n"
                "plugins:\n"
                "  enabled:\n"
                "    - ws-ckpt\n"
                "    - keep-plugin\n"
                "  ws-ckpt: {\n"
                "    enabled: true,\n"
                "    workspace: /work\n"
                "  }\n"
                "  keep-plugin:\n"
                "    option: keep-value\n",
                {
                    "model": "qwen3",
                    "plugins": {
                        "enabled": ["keep-plugin"],
                        "keep-plugin": {"option": "keep-value"},
                    },
                },
            ),
            (
                "col_zero_closing_brace_and_nested_flow_quotes_comments",
                "plugins:\n"
                "  ws-ckpt: {\n"
                '    # comment with } and "\n'
                '    msg: "hello } # not comment", # trailing {\n'
                "    single: 'it''s } here',\n"
                "    plain: don't break,\n"
                "    nested: {a: [1, 2]}\n"
                "} # close at col 0\n"
                "  keep-plugin:\n"
                "    option: keep-value\n",
                {"plugins": {"keep-plugin": {"option": "keep-value"}}},
            ),
            (
                "sole_multiline_flow_ws_ckpt_keeps_empty_plugins_mapping",
                "model: qwen3\n"
                "plugins:\n"
                "  ws-ckpt: {\n"
                "    enabled: true\n"
                "  }\n"
                "other: 1\n",
                {"model": "qwen3", "plugins": {}, "other": 1},
            ),
            (
                "multiline_flow_starting_on_next_line",
                "plugins:\n"
                "  ws-ckpt:\n"
                "    {\n"
                "      enabled: true\n"
                "  }\n"
                "  keep-plugin:\n"
                "    option: 1\n",
                {"plugins": {"keep-plugin": {"option": 1}}},
            ),
            (
                "unindented_sequence_under_ws_ckpt",
                "plugins:\n"
                "  ws-ckpt:\n"
                "  - item1\n"
                "  - item2\n"
                "  keep-plugin:\n"
                "    option: 1\n",
                {"plugins": {"keep-plugin": {"option": 1}}},
            ),
        ]
        for name, content, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(yaml.safe_load(content)["plugins"].get("ws-ckpt") is not None, True)
                self.config.write_text(content, encoding="utf-8")
                self.run_uninstall()
                cleaned = self.config.read_text(encoding="utf-8")
                self.assertEqual(yaml.safe_load(cleaned), expected)

    def test_unterminated_or_ambiguous_multiline_flow_preserves_original_and_fails(self):
        skill = self.home / "skills/ws-ckpt"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").touch()
        plugin_dir = self.home / "plugins/ws-ckpt"
        plugin_dir.mkdir(parents=True)

        bad_cases = [
            (
                "unterminated_flow",
                "plugins:\n"
                "  ws-ckpt: {\n"
                "    enabled: true\n"
                "  keep-plugin:\n"
                "    option: 1\n",
            ),
            (
                "trailing_tokens_after_closing_brace",
                "plugins:\n"
                "  ws-ckpt: {\n"
                "    enabled: true\n"
                "  }, extra: 1\n"
                "  keep-plugin:\n"
                "    option: 1\n",
            ),
        ]
        for name, original in bad_cases:
            with self.subTest(case=name):
                self.config.write_text(original, encoding="utf-8")
                result = self.run_uninstall(expect_rc=None)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Error:", result.stderr)
                self.assertEqual(self.config.read_text(encoding="utf-8"), original)
                self.assertTrue((skill / "SKILL.md").is_file())
                self.assertTrue(plugin_dir.is_dir())

    def test_nested_flow_quoted_block_scalar_and_flow_enabled_comment(self):
        content = (
            "plugins:\n"
            "  enabled: [ws-ckpt, keep-plugin] # see [docs]\n"
            "  ws-ckpt:\n"
            "    nested: {\n"
            "      a: 1\n"
            "  }\n"
            '    quoted: "line1\n'
            '  line2"\n'
            "    script: |\n"
            "      # literal hash\n"
            "      &not_an_anchor\n"
            "    after: true\n"
            "  keep-plugin:\n"
            "    note: '*not_an_anchor'\n"
        )
        self.config.write_text(content, encoding="utf-8")
        self.run_uninstall()
        cleaned = self.config.read_text(encoding="utf-8")
        self.assertIn("# see [docs]", cleaned)
        self.assertEqual(
            yaml.safe_load(cleaned),
            {
                "plugins": {
                    "enabled": ["keep-plugin"],
                    "keep-plugin": {"note": "*not_an_anchor"},
                }
            },
        )

    def test_ws_ckpt_anchor_referenced_by_sibling_preserves_original_and_fails(self):
        skill = self.home / "skills/ws-ckpt"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").touch()
        plugin_dir = self.home / "plugins/ws-ckpt"
        plugin_dir.mkdir(parents=True)

        original = (
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - other-plugin\n"
            "  ws-ckpt: &shared\n"
            "    foo: 1\n"
            "  other-plugin: *shared\n"
        )
        before_parsed = yaml.safe_load(original)
        self.assertEqual(before_parsed["plugins"]["other-plugin"], {"foo": 1})

        self.config.write_text(original, encoding="utf-8")
        result = self.run_uninstall(expect_rc=None)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("shared", result.stderr)
        self.assertIn("Recovery:", result.stderr)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertEqual(yaml.safe_load(self.config.read_text(encoding="utf-8")), before_parsed)
        self.assertTrue((skill / "SKILL.md").is_file())
        self.assertTrue(plugin_dir.is_dir())

    def test_nested_anchor_and_aliased_enabled_preserve_original_and_fail(self):
        cases = [
            (
                "nested_anchor_merge_outside_plugins",
                "plugins:\n"
                "  ws-ckpt:\n"
                "    defaults: &shared\n"
                "      foo: 1\n"
                "  keep-plugin:\n"
                "    option: keep\n"
                "extra:\n"
                "  <<: *shared\n",
            ),
            (
                "anchored_enabled_list_aliased_by_sibling",
                "plugins:\n"
                "  enabled: &en\n"
                "    - ws-ckpt\n"
                "    - keep-plugin\n"
                "  mirror: *en\n",
            ),
            (
                "anchored_enabled_item_aliased_by_sibling",
                "plugins:\n"
                "  enabled:\n"
                "    - &primary ws-ckpt\n"
                "    - keep-plugin\n"
                "  primary_ref: *primary\n",
            ),
        ]
        for name, original in cases:
            with self.subTest(case=name):
                before_parsed = yaml.safe_load(original)
                self.config.write_text(original, encoding="utf-8")
                result = self.run_uninstall(expect_rc=None)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Error:", result.stderr)
                self.assertEqual(self.config.read_text(encoding="utf-8"), original)
                self.assertEqual(
                    yaml.safe_load(self.config.read_text(encoding="utf-8")),
                    before_parsed,
                )

    def test_unreferenced_and_internal_anchors_clean_safely(self):
        content = (
            "defaults: &base\n"
            "  timeout: 30\n"
            "plugins:\n"
            "  ws-ckpt: &unused\n"
            "    <<: *base\n"
            "    inner: &inner\n"
            "      a: 1\n"
            "    copy: *inner\n"
            "  other-plugin:\n"
            "    <<: *base\n"
        )
        self.config.write_text(content, encoding="utf-8")
        self.run_uninstall()
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {
                "defaults": {"timeout": 30},
                "plugins": {"other-plugin": {"timeout": 30}},
            },
        )

    def test_readonly_parent_dir_reports_error_propagates_failure_and_keeps_skill(self):
        if os.geteuid() == 0:
            self.skipTest("root bypasses POSIX read-only directory permissions")

        cfg_dir = self.root / "readonly-cfg-dir"
        cfg_dir.mkdir()
        self.addCleanup(cfg_dir.chmod, 0o755)
        cfg_file = cfg_dir / "config.yaml"
        original = (
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n"
        )
        cfg_file.write_text(original, encoding="utf-8")
        cfg_file.chmod(0o644)

        skill = self.home / "skills/ws-ckpt"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").touch()
        plugin_dir = self.home / "plugins/ws-ckpt"
        plugin_dir.mkdir(parents=True)

        cfg_dir.chmod(0o555)
        # Verify the OS actually enforces the read-only directory for this user.
        self.assertTrue(os.access(cfg_file, os.W_OK))

        result = self.run_uninstall(config_path=cfg_file, expect_rc=None)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not writable", result.stderr)
        self.assertIn(str(cfg_dir), result.stderr)
        self.assertIn("Recovery:", result.stderr)
        self.assertEqual(cfg_file.read_text(encoding="utf-8"), original)
        self.assertTrue((skill / "SKILL.md").is_file())
        self.assertTrue(plugin_dir.is_dir())

        # Following the recovery instructions (restoring write permission and re-running)
        # completes cleanup cleanly.
        cfg_dir.chmod(0o755)
        self.run_uninstall(config_path=cfg_file, expect_rc=0)
        self.assertEqual(
            yaml.safe_load(cfg_file.read_text(encoding="utf-8")),
            {"plugins": {"enabled": ["keep-plugin"]}},
        )
        self.assertFalse(skill.exists())
        self.assertFalse(plugin_dir.exists())

    def test_stdlib_only_python_without_pyyaml_handles_flow_and_anchor_safely(self):
        no_yaml_dir = self.root / "no-pyyaml"
        no_yaml_dir.mkdir()
        (no_yaml_dir / "yaml.py").write_text(
            'raise ImportError("PyYAML disabled for stdlib-only test")\n',
            encoding="utf-8",
        )
        extra_env = {"PYTHONPATH": str(no_yaml_dir)}

        # 1. Multi-line flow mapping with same-indent '}' cleans validly without PyYAML.
        flow_cfg = (
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "  ws-ckpt: {\n"
            "    enabled: true\n"
            "  }\n"
            "  keep-plugin:\n"
            "    option: 1\n"
        )
        self.config.write_text(flow_cfg, encoding="utf-8")
        self.run_uninstall(extra_env=extra_env, expect_rc=0)
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {"plugins": {"enabled": [], "keep-plugin": {"option": 1}}},
        )

        # 2. Anchor referenced by sibling fails safely without PyYAML.
        anchor_cfg = (
            "plugins:\n"
            "  ws-ckpt: &shared\n"
            "    foo: 1\n"
            "  other-plugin: *shared\n"
        )
        self.config.write_text(anchor_cfg, encoding="utf-8")
        res = self.run_uninstall(extra_env=extra_env, expect_rc=None)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("shared", res.stderr)
        self.assertEqual(self.config.read_text(encoding="utf-8"), anchor_cfg)

        # 3. Unterminated flow fails safely without PyYAML.
        bad_flow = (
            "plugins:\n"
            "  ws-ckpt: {\n"
            "    enabled: true\n"
            "  keep-plugin:\n"
            "    option: 1\n"
        )
        self.config.write_text(bad_flow, encoding="utf-8")
        res = self.run_uninstall(extra_env=extra_env, expect_rc=None)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self.config.read_text(encoding="utf-8"), bad_flow)

        # 4. JSON-like quoted value immediately after ':' cleans validly without PyYAML.
        json_flow_cfg = (
            "plugins:\n"
            "  ws-ckpt: {\n"
            '    "a":"val } # not end"\n'
            "  }\n"
            "  keep-plugin:\n"
            "    option: 1\n"
        )
        self.config.write_text(json_flow_cfg, encoding="utf-8")
        self.run_uninstall(extra_env=extra_env, expect_rc=0)
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {"plugins": {"keep-plugin": {"option": 1}}},
        )

    def test_stdlib_only_python_without_pyyaml_blocks_adjacent_colon_aliases(self):
        no_yaml_dir = self.root / "no-pyyaml-aliases"
        no_yaml_dir.mkdir()
        (no_yaml_dir / "yaml.py").write_text(
            'raise ImportError("PyYAML disabled for stdlib-only test")\n',
            encoding="utf-8",
        )
        extra_env = {"PYTHONPATH": str(no_yaml_dir)}

        skill = self.home / "skills/ws-ckpt"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").touch()
        plugin_target = self.root / "plugin-payload"
        plugin_target.mkdir()
        plugin_link = self.home / "plugins/ws-ckpt"
        plugin_link.parent.mkdir(parents=True)
        plugin_link.symlink_to(plugin_target, target_is_directory=True)

        cases = [
            (
                "double_quoted_key_adjacent_colon",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                '  other-plugin: {"copy":*shared}\n',
            ),
            (
                "single_quoted_key_adjacent_colon",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin: {'copy':*shared}\n",
            ),
            (
                "quoted_key_space_before_colon_adjacent_alias",
                "plugins:\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                '  other-plugin: {"copy" :*shared}\n',
            ),
            (
                "flow_sequence_comma_adjacent_alias",
                "plugins:\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin: [a,*shared]\n",
            ),
            (
                "flow_merge_colon_adjacent_alias",
                "plugins:\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin: {<<:*shared}\n",
            ),
            (
                "alias_key_adjacent_to_colon_in_flow",
                "plugins:\n"
                "  ws-ckpt: &shared key\n"
                "  other-plugin: {*shared:1}\n",
            ),
            (
                "alias_key_adjacent_to_colon_in_block",
                "plugins:\n"
                "  ws-ckpt: &shared key\n"
                "  other-plugin:\n"
                "    *shared: 1\n",
            ),
            (
                "anchor_adjacent_to_quoted_key_colon_in_ws_ckpt",
                "plugins:\n"
                '  ws-ckpt: {"copy":&shared 1}\n'
                "  other-plugin: *shared\n",
            ),
            (
                "apostrophe_plain_scalar_before_quoted_key_adjacent_alias",
                "plugins:\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                '  other-plugin: {note: don\'t, "copy":*shared}\n',
            ),
        ]

        for name, original in cases:
            with self.subTest(case=name):
                before_parsed = yaml.safe_load(original)
                self.config.write_bytes(original.encode("utf-8"))
                res = self.run_uninstall(extra_env=extra_env, expect_rc=None)
                self.assertNotEqual(res.returncode, 0, f"{name}: expected non-zero exit")
                self.assertIn("shared", res.stderr)
                self.assertIn("Recovery:", res.stderr)
                self.assertEqual(self.config.read_bytes(), original.encode("utf-8"))
                self.assertEqual(
                    yaml.safe_load(self.config.read_text(encoding="utf-8")),
                    before_parsed,
                )
                self.assertTrue(plugin_link.is_symlink())
                self.assertTrue((skill / "SKILL.md").is_file())

    def test_stdlib_only_python_without_pyyaml_blocks_seq_mapping_block_scalar_aliases(self):
        no_yaml_dir = self.root / "no-pyyaml-seq-bs"
        no_yaml_dir.mkdir()
        (no_yaml_dir / "yaml.py").write_text(
            'raise ImportError("PyYAML disabled for stdlib-only test")\n',
            encoding="utf-8",
        )
        extra_env = {"PYTHONPATH": str(no_yaml_dir)}

        skill = self.home / "skills/ws-ckpt"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").touch()
        plugin_target = self.root / "plugin-payload-bs"
        plugin_target.mkdir()
        plugin_link = self.home / "plugins/ws-ckpt"
        plugin_link.parent.mkdir(parents=True)
        plugin_link.symlink_to(plugin_target, target_is_directory=True)

        cases = [
            (
                "seq_mapping_literal_pipe",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - note: |\n"
                "        ordinary text\n"
                "      copy: *shared\n",
            ),
            (
                "seq_mapping_folded_strip",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - note: >-\n"
                "        ordinary text\n"
                "      copy: *shared\n",
            ),
            (
                "seq_mapping_explicit_indent_2",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - note: |2\n"
                "        ordinary text\n"
                "      copy: *shared\n",
            ),
            (
                "seq_mapping_explicit_indent_2_indented_first_line",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - note: |2\n"
                "          line 1\n"
                "        line 2\n"
                "      copy: *shared\n",
            ),
            (
                "seq_mapping_explicit_indent_1",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - note: |1\n"
                "       ordinary text\n"
                "      copy: *shared\n",
            ),
            (
                "nested_seq_mapping_literal_pipe",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - - note: |\n"
                "          ordinary text\n"
                "        copy: *shared\n",
            ),
            (
                "seq_mapping_quoted_key_with_colon",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                '    - "note:x": |\n'
                "        ordinary text\n"
                "      copy: *shared\n",
            ),
            (
                "seq_mapping_multiline_explicit_quoted_key",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                '    - ? "multi\n'
                '        line"\n'
                "      : |\n"
                "          ordinary text\n"
                "      copy: *shared\n",
            ),
            (
                "complex_block_scalar_fail_closed_when_content_mentions_alias",
                "plugins:\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - note: |2\n"
                "        *shared\n",
            ),
            (
                "seq_explicit_question_key_pipe",
                "plugins:\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - ? |\n"
                "        mykey\n"
                "      : *shared\n",
            ),
            (
                "seq_explicit_question_key_colon_pipe",
                "plugins:\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - ? note\n"
                "      : |\n"
                "          ordinary text\n"
                "      copy: *shared\n",
            ),
            (
                "seq_mapping_next_line_standalone_pipe",
                "plugins:\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - note:\n"
                "        |\n"
                "          ordinary text\n"
                "      copy: *shared\n",
            ),
            (
                "seq_direct_pipe_then_alias_item",
                "plugins:\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - |\n"
                "        ordinary text\n"
                "    - *shared\n",
            ),
            (
                "anchor_defined_inside_ws_ckpt_after_seq_mapping_pipe",
                "plugins:\n"
                "  ws-ckpt:\n"
                "    items:\n"
                "      - note: |\n"
                "          ordinary text\n"
                "        exported: &shared\n"
                "          foo: 1\n"
                "  other-plugin: *shared\n",
            ),
        ]

        for name, original in cases:
            with self.subTest(case=name):
                before_parsed = yaml.safe_load(original)
                self.config.write_bytes(original.encode("utf-8"))
                res = self.run_uninstall(extra_env=extra_env, expect_rc=None)
                self.assertNotEqual(res.returncode, 0, f"{name}: expected non-zero exit")
                self.assertIn("shared", res.stderr)
                self.assertIn("Recovery:", res.stderr)
                self.assertEqual(self.config.read_bytes(), original.encode("utf-8"))
                self.assertEqual(
                    yaml.safe_load(self.config.read_text(encoding="utf-8")),
                    before_parsed,
                )
                self.assertTrue(plugin_link.is_symlink())
                self.assertTrue((skill / "SKILL.md").is_file())

    def test_ordinary_block_scalar_fake_alias_and_ws_ckpt_seq_block_scalar_clean_safely(self):
        no_yaml_dir = self.root / "no-pyyaml-ordinary-bs"
        no_yaml_dir.mkdir()
        (no_yaml_dir / "yaml.py").write_text(
            'raise ImportError("PyYAML disabled for stdlib-only test")\n',
            encoding="utf-8",
        )

        ordinary_fake_alias = (
            "plugins:\n"
            "  ws-ckpt: &shared\n"
            "    workspace: /work\n"
            "  other-plugin:\n"
            "    note: |\n"
            "      *shared\n"
        )
        ws_ckpt_seq_bs_then_flow = (
            "plugins:\n"
            "  ws-ckpt:\n"
            "    - note: |\n"
            "        ordinary text\n"
            "      nested: {\n"
            "        a: 1\n"
            "  }\n"
            "  keep-plugin: 1\n"
        )

        for label, extra_env in [("with_pyyaml", None), ("without_pyyaml", {"PYTHONPATH": str(no_yaml_dir)})]:
            with self.subTest(env=label, case="ordinary_block_scalar_fake_alias"):
                self.config.write_text(ordinary_fake_alias, encoding="utf-8")
                self.run_uninstall(extra_env=extra_env, expect_rc=0)
                self.assertEqual(
                    yaml.safe_load(self.config.read_text(encoding="utf-8")),
                    {"plugins": {"other-plugin": {"note": "*shared\n"}}},
                )

            with self.subTest(env=label, case="ws_ckpt_seq_block_scalar_then_multiline_flow"):
                self.config.write_text(ws_ckpt_seq_bs_then_flow, encoding="utf-8")
                self.run_uninstall(extra_env=extra_env, expect_rc=0)
                self.assertEqual(
                    yaml.safe_load(self.config.read_text(encoding="utf-8")),
                    {"plugins": {"keep-plugin": 1}},
                )

    def test_mixed_ordinary_and_complex_block_scalars_scope_fallback_locally(self):
        no_yaml_dir = self.root / "no-pyyaml-mixed-bs"
        no_yaml_dir.mkdir()
        (no_yaml_dir / "yaml.py").write_text(
            'raise ImportError("PyYAML disabled for stdlib-only test")\n',
            encoding="utf-8",
        )
        no_yaml_env = {"PYTHONPATH": str(no_yaml_dir)}

        # Safe mixed-scalar configs: literal '*shared' / '&foo' lives ONLY in an
        # ordinary block scalar while an unrelated complex block scalar appears
        # elsewhere in the file. Must clean cleanly both with and without PyYAML.
        safe_cases = [
            (
                "ordinary_note_before_seq_values",
                "plugins:\n"
                "  ws-ckpt: &shared {}\n"
                "  other-plugin:\n"
                "    note: |\n"
                "      *shared\n"
                "    values:\n"
                "      - |\n"
                "        ordinary\n",
                {
                    "plugins": {
                        "other-plugin": {
                            "note": "*shared\n",
                            "values": ["ordinary\n"],
                        }
                    }
                },
            ),
            (
                "seq_values_before_ordinary_note",
                "plugins:\n"
                "  ws-ckpt: &shared {}\n"
                "  other-plugin:\n"
                "    values:\n"
                "      - |\n"
                "        ordinary\n"
                "    note: |\n"
                "      *shared\n",
                {
                    "plugins": {
                        "other-plugin": {
                            "values": ["ordinary\n"],
                            "note": "*shared\n",
                        }
                    }
                },
            ),
            (
                "ws_ckpt_ordinary_fake_anchor_mixed_with_seq_scalar",
                "base: &foo\n"
                "  x: 1\n"
                "plugins:\n"
                "  ws-ckpt:\n"
                "    script: |\n"
                "      &foo\n"
                "    values:\n"
                "      - |\n"
                "        ordinary\n"
                "  other-plugin: *foo\n",
                {"base": {"x": 1}, "plugins": {"other-plugin": {"x": 1}}},
            ),
        ]

        for label, extra_env in [("with_pyyaml", None), ("without_pyyaml", no_yaml_env)]:
            for name, content, expected in safe_cases:
                with self.subTest(env=label, case=name):
                    self.config.write_text(content, encoding="utf-8")
                    self.run_uninstall(extra_env=extra_env, expect_rc=0)
                    self.assertEqual(
                        yaml.safe_load(self.config.read_text(encoding="utf-8")),
                        expected,
                    )

        # Unsafe mixed-scalar configs (without PyYAML): the ambiguous/complex
        # scalar itself either contains '*shared' or is followed by a real
        # sibling '*shared' alias. Must refuse and preserve config, plugin, skill.
        skill = self.home / "skills/ws-ckpt"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").touch()
        plugin_target = self.root / "plugin-payload-mixed"
        plugin_target.mkdir()
        plugin_link = self.home / "plugins/ws-ckpt"
        plugin_link.parent.mkdir(parents=True)
        plugin_link.symlink_to(plugin_target, target_is_directory=True)

        unsafe_cases = [
            (
                "ambiguous_scalar_itself_mentions_alias",
                "plugins:\n"
                "  ws-ckpt: &shared {}\n"
                "  other-plugin:\n"
                "    note: |\n"
                "      ordinary\n"
                "    values:\n"
                "      - |2\n"
                "        *shared\n",
            ),
            (
                "ordinary_fake_alias_plus_real_sibling_alias_after_seq_scalar",
                "plugins:\n"
                "  ws-ckpt: &shared {}\n"
                "  other-plugin:\n"
                "    note: |\n"
                "      *shared\n"
                "    values:\n"
                "      - note: |\n"
                "          ordinary\n"
                "        copy: *shared\n",
            ),
        ]

        for name, original in unsafe_cases:
            with self.subTest(env="without_pyyaml", case=name):
                before_parsed = yaml.safe_load(original)
                self.config.write_bytes(original.encode("utf-8"))
                res = self.run_uninstall(extra_env=no_yaml_env, expect_rc=None)
                self.assertNotEqual(res.returncode, 0, f"{name}: expected non-zero exit")
                self.assertIn("shared", res.stderr)
                self.assertIn("Recovery:", res.stderr)
                self.assertEqual(self.config.read_bytes(), original.encode("utf-8"))
                self.assertEqual(
                    yaml.safe_load(self.config.read_text(encoding="utf-8")),
                    before_parsed,
                )
                self.assertTrue(plugin_link.is_symlink())
                self.assertTrue((skill / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
