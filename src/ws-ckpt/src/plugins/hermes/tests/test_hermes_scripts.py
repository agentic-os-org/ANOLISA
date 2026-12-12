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

    def run_uninstall(self, *, config_path: Path | None = None, extra_env: dict | None = None):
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
        self.assertEqual(result.returncode, 0, result.stderr)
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


if __name__ == "__main__":
    unittest.main()
