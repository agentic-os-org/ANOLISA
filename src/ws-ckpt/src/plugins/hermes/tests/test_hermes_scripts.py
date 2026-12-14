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

    def _make_no_pyyaml_env(self, name: str) -> dict:
        no_yaml_dir = self.root / name
        no_yaml_dir.mkdir(exist_ok=True)
        (no_yaml_dir / "yaml.py").write_text(
            'raise ImportError("PyYAML disabled for stdlib-only test")\n',
            encoding="utf-8",
        )
        return {"PYTHONPATH": str(no_yaml_dir)}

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
            '  enabled: ["ws-ckpt", keep-plugin] # see [docs]\n'
            "  ws-ckpt: {workspace: /work} # inline\n",
            encoding="utf-8",
        )
        self.run_uninstall()
        text = self.config.read_text(encoding="utf-8")
        self.assertIn("# see [docs]", text)
        parsed = yaml.safe_load(text)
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

    def test_supported_simple_forms_clean_identically_with_and_without_pyyaml(self):
        no_yaml_env = self._make_no_pyyaml_env("no-pyyaml-ok")
        cases = [
            (
                "leading_doc_marker_and_other_plugin_block_scalars",
                "---\n"
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: {workspace: /work}\n"
                "  other-plugin:\n"
                "    note: |\n"
                "      *shared\n"
                "    values:\n"
                "      - |\n"
                "        ordinary\n"
                "...\n",
                {
                    "plugins": {
                        "enabled": ["other-plugin"],
                        "other-plugin": {
                            "note": "*shared\n",
                            "values": ["ordinary\n"],
                        },
                    }
                },
            ),
            (
                "plain_url_and_apostrophe_inside_ws_ckpt",
                "plugins:\n"
                "  enabled:\n"
                '    - "ws-ckpt"\n'
                "  ws-ckpt:\n"
                "    url: https://example.com/?a=1&b=2\n"
                "    note: don't touch\n"
                "  keep-plugin:\n"
                "    option: 1\n",
                {"plugins": {"enabled": [], "keep-plugin": {"option": 1}}},
            ),
        ]
        for label, extra_env in [("with_pyyaml", None), ("without_pyyaml", no_yaml_env)]:
            for name, content, expected in cases:
                with self.subTest(env=label, case=name):
                    self.config.write_text(content, encoding="utf-8")
                    self.run_uninstall(extra_env=extra_env, expect_rc=0)
                    self.assertEqual(
                        yaml.safe_load(self.config.read_text(encoding="utf-8")),
                        expected,
                    )

    def test_fail_closed_on_unsupported_yaml_structures_with_and_without_pyyaml(self):
        no_yaml_env = self._make_no_pyyaml_env("no-pyyaml-fail")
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
                "multiline_flow_ws_ckpt_same_indent_brace",
                "plugins:\n"
                "  enabled:\n"
                "    - ws-ckpt\n"
                "  ws-ckpt: {\n"
                "    enabled: true\n"
                "  }\n"
                "  keep-plugin:\n"
                "    option: 1\n",
                True,
            ),
            (
                "unterminated_flow_ws_ckpt",
                "plugins:\n"
                "  ws-ckpt: {\n"
                "    enabled: true\n"
                "  keep-plugin:\n"
                "    option: 1\n",
                False,
            ),
            (
                "ws_ckpt_anchor_referenced_by_sibling",
                "plugins:\n"
                "  enabled:\n"
                "    - ws-ckpt\n"
                "    - other-plugin\n"
                "  ws-ckpt: &shared\n"
                "    foo: 1\n"
                "  other-plugin: *shared\n",
                True,
            ),
            (
                "ws_ckpt_anchor_referenced_by_adjacent_colon_alias",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                '  other-plugin: {"copy":*shared}\n',
                True,
            ),
            (
                "ws_ckpt_anchor_referenced_after_seq_mapping_block_scalar",
                "plugins:\n"
                "  enabled: [ws-ckpt, other-plugin]\n"
                "  ws-ckpt: &shared\n"
                "    workspace: /work\n"
                "  other-plugin:\n"
                "    - note: |\n"
                "        ordinary text\n"
                "      copy: *shared\n",
                True,
            ),
            (
                "nested_anchor_inside_ws_ckpt",
                "plugins:\n"
                "  ws-ckpt:\n"
                "    defaults: &shared\n"
                "      foo: 1\n"
                "  keep-plugin:\n"
                "    option: 1\n"
                "extra:\n"
                "  <<: *shared\n",
                True,
            ),
            (
                "block_scalar_inside_ws_ckpt",
                "plugins:\n"
                "  ws-ckpt:\n"
                "    note: |\n"
                "      hello\n"
                "  keep-plugin:\n"
                "    option: 1\n",
                True,
            ),
            (
                "inline_flow_plugins_mapping",
                "plugins: {enabled: [ws-ckpt, keep], ws-ckpt: {a: 1}, keep: {b: 2}}\n",
                True,
            ),
            (
                "multiline_flow_enabled_list",
                "plugins:\n"
                "  enabled: [\n"
                "    ws-ckpt,\n"
                "    keep-plugin\n"
                "  ]\n",
                True,
            ),
            (
                "anchored_enabled_list_aliased_by_sibling",
                "plugins:\n"
                "  enabled: &en\n"
                "    - ws-ckpt\n"
                "    - keep-plugin\n"
                "  mirror: *en\n",
                True,
            ),
            (
                "anchored_enabled_item",
                "plugins:\n"
                "  enabled:\n"
                "    - &primary ws-ckpt\n"
                "    - keep-plugin\n"
                "  primary_ref: *primary\n",
                True,
            ),
            (
                "explicit_complex_key_under_plugins",
                "plugins:\n"
                "  ? ws-ckpt\n"
                "  : {workspace: /work}\n",
                True,
            ),
            (
                "duplicate_plugins_key",
                "plugins:\n"
                "  ws-ckpt: {}\n"
                "plugins:\n"
                "  keep-plugin: {}\n",
                True,
            ),
            (
                "multi_document_yaml",
                "plugins:\n"
                "  ws-ckpt: {}\n"
                "---\n"
                "plugins:\n"
                "  enabled: [ws-ckpt]\n",
                True,
            ),
        ]

        for label, extra_env in [("with_pyyaml", None), ("without_pyyaml", no_yaml_env)]:
            for name, original, valid_yaml in cases:
                with self.subTest(env=label, case=name):
                    before_docs = list(yaml.safe_load_all(original)) if valid_yaml else None
                    self.config.write_bytes(original.encode("utf-8"))
                    res = self.run_uninstall(extra_env=extra_env, expect_rc=None)
                    self.assertNotEqual(res.returncode, 0, f"{label}/{name}: expected non-zero")
                    self.assertIn("Error:", res.stderr)
                    self.assertIn("manually", res.stderr)
                    self.assertIn("Recovery:", res.stderr)
                    self.assertEqual(self.config.read_bytes(), original.encode("utf-8"))
                    if valid_yaml:
                        self.assertEqual(
                            list(yaml.safe_load_all(self.config.read_text(encoding="utf-8"))),
                            before_docs,
                        )
                    self.assertTrue(plugin_link.is_symlink())
                    self.assertTrue((skill / "SKILL.md").is_file())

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
        self.assertTrue(os.access(cfg_file, os.W_OK))

        result = self.run_uninstall(config_path=cfg_file, expect_rc=None)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not writable", result.stderr)
        self.assertIn(str(cfg_dir), result.stderr)
        self.assertIn("Recovery:", result.stderr)
        self.assertEqual(cfg_file.read_text(encoding="utf-8"), original)
        self.assertTrue((skill / "SKILL.md").is_file())
        self.assertTrue(plugin_dir.is_dir())

        cfg_dir.chmod(0o755)
        self.run_uninstall(config_path=cfg_file, expect_rc=0)
        self.assertEqual(
            yaml.safe_load(cfg_file.read_text(encoding="utf-8")),
            {"plugins": {"enabled": ["keep-plugin"]}},
        )
        self.assertFalse(skill.exists())
        self.assertFalse(plugin_dir.exists())


if __name__ == "__main__":
    unittest.main()
