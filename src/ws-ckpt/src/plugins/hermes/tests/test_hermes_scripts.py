"""Run the Hermes lifecycle scripts with an isolated external CLI."""

import errno
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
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
                if action == "uninstall":
                    self.assertIn("plugins disable ws-ckpt", stdout)
                    self.assertNotIn("plugins remove", stdout)
                self.assertFalse(self.calls.exists())
                self.assertEqual(self.config.read_bytes(), original_config)
                self.assertEqual(self.link.resolve(), self.plugin)
                self.assertTrue((self.skill / "SKILL.md").is_file())

    def _minimal_non_hermes_path(self) -> str:
        base_dirs = ["/usr/bin", "/bin"]
        for tool_path in (sys.executable, shutil.which("timeout") or ""):
            if tool_path:
                parent = str(Path(tool_path).parent)
                if parent not in base_dirs and not (Path(parent) / "hermes").exists():
                    base_dirs.append(parent)
        return os.pathsep.join(base_dirs)

    def test_install_and_uninstall_find_hermes_in_detect_fallback_paths(self):
        hermes_stub = Path(self.env["HERMES_BIN"])
        minimal_path = self._minimal_non_hermes_path()

        for label, rel_dir in (("local_bin", ".local/bin"), ("hermes_bin", "hermes home/bin")):
            with self.subTest(location=label):
                bin_dir = self.root / rel_dir
                bin_dir.mkdir(parents=True, exist_ok=True)
                target = bin_dir / "hermes"
                target.write_bytes(hermes_stub.read_bytes())
                target.chmod(0o755)
                self.addCleanup(lambda p=target: p.unlink(missing_ok=True))

                env = {**self.env, "HERMES_BIN": "", "PATH": minimal_path, "TEST_HERMES_MODE": "success"}
                for action, verb in (("install", "enable"), ("uninstall", "disable")):
                    self.calls.unlink(missing_ok=True)
                    if action == "install":
                        self.skill.mkdir(parents=True, exist_ok=True)
                        (self.skill / "SKILL.md").touch()
                        self.config.write_text(
                            "model: keep-model\nplugins:\n  enabled:\n    - ws-ckpt\n"
                            "    - keep-plugin\n  ws-ckpt:\n    workspace: /work\n"
                            "  keep-plugin:\n    option: keep-value\n"
                        )
                    proc = subprocess.run(
                        ["bash", str(SCRIPTS / f"{action}-hermes.sh")],
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertTrue(
                        self.calls.exists(),
                        f"{action}-hermes.sh did not find hermes in {rel_dir}: {proc.stdout}",
                    )
                    self.assertEqual(
                        json.loads(self.calls.read_text())[:2],
                        [["plugins", verb, "ws-ckpt"], str(self.home)],
                    )
                target.unlink(missing_ok=True)

    def test_fallback_lookup_preserves_precedence_overrides_and_env_guards(self):
        minimal_path = self._minimal_non_hermes_path()
        bash_bin = shutil.which("bash") or "/bin/bash"

        local_bin = self.root / ".local/bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        local_hermes = local_bin / "hermes"
        local_hermes.write_text("#!/bin/sh\necho fallback-should-not-run >&2\nexit 99\n")
        local_hermes.chmod(0o755)

        path_bin = self.root / "path-priority-bin"
        path_bin.mkdir()
        path_hermes = path_bin / "hermes"
        path_hermes.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "Path(os.environ['TEST_HERMES_CALLS']).write_text(\n"
            "    json.dumps(['path', sys.argv[1:], os.environ.get('PATH', '')]))\n"
        )
        path_hermes.chmod(0o755)

        with self.subTest(case="inherited_path_precedence_and_unmodified_child_path"):
            expected_path = f"{path_bin}{os.pathsep}{minimal_path}"
            env = {**self.env, "HERMES_BIN": "", "PATH": expected_path}
            for action, verb in (("install", "enable"), ("uninstall", "disable")):
                self.calls.unlink(missing_ok=True)
                proc = subprocess.run(
                    [bash_bin, str(SCRIPTS / f"{action}-hermes.sh")],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(
                    json.loads(self.calls.read_text()),
                    ["path", ["plugins", verb, "ws-ckpt"], expected_path],
                )

        local_hermes.write_bytes(Path(self.env["HERMES_BIN"]).read_bytes())
        local_hermes.chmod(0o755)

        with self.subTest(case="explicit_missing_hermes_bin_does_not_fallback"):
            env = {
                **self.env,
                "HERMES_BIN": str(self.root / "missing-hermes"),
                "PATH": minimal_path,
                "TEST_HERMES_MODE": "success",
            }
            for action in ("install", "uninstall"):
                self.calls.unlink(missing_ok=True)
                proc = subprocess.run(
                    [bash_bin, str(SCRIPTS / f"{action}-hermes.sh")],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertFalse(self.calls.exists())

        with self.subTest(case="empty_path_ignores_cwd_decoy"):
            decoy_cwd = self.root / "untrusted-cwd"
            decoy_cwd.mkdir()
            decoy = decoy_cwd / "hermes"
            decoy.write_text("#!/bin/sh\nexit 88\n")
            decoy.chmod(0o755)
            proc = subprocess.run(
                [bash_bin, str(SCRIPTS / "uninstall-hermes.sh")],
                cwd=str(decoy_cwd),
                env={**self.env, "HERMES_BIN": "", "PATH": "", "ANOLISA_DRY_RUN": "1"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn(f"{local_hermes} plugins disable ws-ckpt", proc.stdout)
            self.assertNotIn("./hermes", proc.stdout)

        with self.subTest(case="unset_home_and_unset_path_under_nounset"):
            local_hermes.unlink(missing_ok=True)
            state_hermes = self.home / "bin/hermes"
            state_hermes.parent.mkdir(parents=True, exist_ok=True)
            state_hermes.write_bytes(Path(self.env["HERMES_BIN"]).read_bytes())
            state_hermes.chmod(0o755)
            env_no_home = {
                k: v for k, v in self.env.items() if k != "HOME"
            }
            env_no_home.update({"HERMES_BIN": "", "PATH": minimal_path, "TEST_HERMES_MODE": "success"})
            self.calls.unlink(missing_ok=True)
            proc = subprocess.run(
                [bash_bin, str(SCRIPTS / "uninstall-hermes.sh")],
                env=env_no_home,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertNotIn("unbound variable", proc.stderr)
            self.assertEqual(
                json.loads(self.calls.read_text())[:2],
                [["plugins", "disable", "ws-ckpt"], str(self.home)],
            )
            proc_unset_path = subprocess.run(
                [bash_bin, "-c", 'unset PATH; source "$1"', "_", str(SCRIPTS / "uninstall-hermes.sh")],
                env={**env_no_home, "ANOLISA_DRY_RUN": "1"},
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc_unset_path.returncode, 0, proc_unset_path.stdout + proc_unset_path.stderr)
            self.assertIn(f"{state_hermes} plugins disable ws-ckpt", proc_unset_path.stdout)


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
        self.assertEqual([p for p in dotfiles.iterdir() if p.name.endswith(".tmp")], [])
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
            (
                "hash_without_preceding_space_preserved_and_real_comment_removed",
                "plugins:\n"
                "  enabled:\n"
                "    - ws-ckpt#beta\n"
                "    - ws-ckpt\n"
                "    - ws-ckpt # note\n"
                "    - keep\n"
                "  ws-ckpt: {}\n",
                {"plugins": {"enabled": ["ws-ckpt#beta", "keep"]}},
            ),
            (
                "flow_enabled_hash_without_preceding_space_preserved",
                "plugins:\n"
                "  enabled: [ws-ckpt#beta, ws-ckpt, keep] # trailing comment\n"
                "  ws-ckpt: {}\n",
                {"plugins": {"enabled": ["ws-ckpt#beta", "keep"]}},
            ),
            (
                "sibling_block_scalar_with_literal_braces_and_quotes",
                "plugins:\n"
                "  enabled: [ws-ckpt, other]\n"
                "  ws-ckpt: {}\n"
                "  other:\n"
                "    note: |\n"
                '      literal {brace and "quote\n',
                {
                    "plugins": {
                        "enabled": ["other"],
                        "other": {"note": 'literal {brace and "quote\n'},
                    }
                },
            ),
            (
                "unrelated_outer_anchor_without_merge_key_in_plugins",
                "defaults: &d {option: 1}\n"
                "plugins:\n"
                "  enabled: [ws-ckpt, keep]\n"
                "  ws-ckpt: {workspace: /work}\n"
                "  keep: *d\n",
                {
                    "defaults": {"option": 1},
                    "plugins": {"enabled": ["keep"], "keep": {"option": 1}},
                },
            ),
            (
                "quoted_bang_item_in_flow_enabled_list",
                "plugins:\n"
                '  enabled: [ws-ckpt, "!quoted"]\n'
                "  ws-ckpt: {}\n",
                {"plugins": {"enabled": ["!quoted"]}},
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
            (
                "sibling_multiline_flow_mapping_containing_ws_ckpt",
                "plugins:\n"
                "  enabled: [ws-ckpt, keep]\n"
                "  other: {\n"
                "  ws-ckpt: {compat: true}\n"
                "  }\n",
                True,
            ),
            (
                "sibling_nested_multiline_flow_mapping_containing_ws_ckpt",
                "plugins:\n"
                "  enabled: [ws-ckpt, keep]\n"
                "  other:\n"
                "    nested: {\n"
                "  ws-ckpt: {compat: true}\n"
                "    }\n",
                True,
            ),
            (
                "sibling_multiline_quoted_string_containing_ws_ckpt",
                "plugins:\n"
                "  enabled: [ws-ckpt, keep]\n"
                '  other: "hello\n'
                "  ws-ckpt: {compat: true}\n"
                '  "\n',
                True,
            ),
            (
                "enabled_block_scalar_item_with_quoted_ws_ckpt_body",
                "plugins:\n"
                "  enabled:\n"
                "    - |\n"
                '      - "ws-ckpt"\n'
                "    - keep\n"
                "  ws-ckpt: {}\n",
                True,
            ),
            (
                "enabled_multiline_plain_scalar_item",
                "plugins:\n"
                "  enabled:\n"
                "    - foo\n"
                '      - "ws-ckpt"\n'
                "    - keep\n"
                "  ws-ckpt: {}\n",
                True,
            ),
            (
                "unclosed_double_quoted_scalar_containing_plugins",
                'note: "first line\n'
                "plugins:\n"
                "  ws-ckpt: fake\n",
                False,
            ),
            (
                "unclosed_single_quoted_scalar_containing_plugins",
                "note: 'first line\n"
                "plugins:\n"
                "  ws-ckpt: fake\n",
                False,
            ),
            (
                "merge_key_under_plugins_reintroduces_ws_ckpt",
                "defaults: &d {ws-ckpt: {workspace: /backup}}\n"
                "plugins:\n"
                "  <<: *d\n"
                "  enabled: [ws-ckpt]\n"
                "  ws-ckpt: {workspace: /work}\n",
                True,
            ),
            (
                "merge_key_sequence_under_plugins",
                "defaults: &d {ws-ckpt: {workspace: /backup}}\n"
                "plugins:\n"
                "  <<: [*d]\n"
                "  enabled: [ws-ckpt]\n",
                True,
            ),
            (
                "quoted_double_merge_key_under_plugins",
                "defaults: &d {ws-ckpt: {workspace: /backup}}\n"
                "plugins:\n"
                '  "<<": *d\n'
                "  enabled: [ws-ckpt]\n"
                "  ws-ckpt: {workspace: /work}\n",
                True,
            ),
            (
                "quoted_single_merge_key_under_plugins",
                "defaults: &d {ws-ckpt: {workspace: /backup}}\n"
                "plugins:\n"
                "  '<<': *d\n"
                "  enabled: [ws-ckpt]\n"
                "  ws-ckpt: {workspace: /work}\n",
                True,
            ),
            (
                "flow_plugins_mapping_with_merge_key",
                "defaults: &d {ws-ckpt: {workspace: /backup}}\n"
                "plugins: {<<: *d, keep: {option: 1}}\n",
                True,
            ),
            (
                "flow_enabled_list_with_tag_uri",
                "plugins:\n"
                "  enabled: [ws-ckpt, !<tag:yaml.org,2002:str> keep]\n"
                "  ws-ckpt: {}\n",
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
                    self.assertNotIn("ws-ckpt config removed", res.stdout)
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

    def _setup_plugin_and_skill(self):
        skill = self.home / "skills/ws-ckpt"
        skill.mkdir(parents=True, exist_ok=True)
        (skill / "SKILL.md").touch()
        plugin_target = self.root / "plugin-meta-payload"
        plugin_target.mkdir(exist_ok=True)
        plugin_link = self.home / "plugins/ws-ckpt"
        plugin_link.parent.mkdir(parents=True, exist_ok=True)
        if not plugin_link.exists() and not plugin_link.is_symlink():
            plugin_link.symlink_to(plugin_target, target_is_directory=True)
        return plugin_link, skill

    def _make_metadata_hook_env(self, name: str, spec: dict) -> tuple[dict, Path]:
        hook_dir = self.root / f"meta-hook-{name}"
        hook_dir.mkdir(exist_ok=True)
        spec_path = hook_dir / "spec.json"
        log_path = hook_dir / "events.json"
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        log_path.write_text("[]", encoding="utf-8")
        (hook_dir / "sitecustomize.py").write_text(
            "import errno, json, os, signal, stat, tempfile\n"
            "spec = json.loads(open(os.environ['TEST_META_SPEC'], encoding='utf-8').read())\n"
            "log_path = os.environ['TEST_META_LOG']\n"
            "events = []\n"
            "def _log(item):\n"
            "    events.append(item)\n"
            "    with open(log_path, 'w', encoding='utf-8') as f:\n"
            "        json.dump(events, f)\n"
            "target = os.path.realpath(spec['target'])\n"
            "target_dir = os.path.dirname(target)\n"
            "orig_xattrs = {k: v.encode('latin1') for k, v in spec.get('orig_xattrs', {}).items()}\n"
            "init_tmp_xattrs = {k: v.encode('latin1') for k, v in spec.get('tmp_xattrs', {}).items()}\n"
            "staging_fds = set()\n"
            "staging_uid = {}\n"
            "staging_gid = {}\n"
            "staging_mode = {}\n"
            "staging_xattrs = {}\n"
            "_orig_ntf = tempfile.NamedTemporaryFile\n"
            "def _ntf(*args, **kwargs):\n"
            "    h = _orig_ntf(*args, **kwargs)\n"
            "    d = kwargs.get('dir')\n"
            "    if d and os.path.realpath(d) == target_dir:\n"
            "        fd = h.fileno()\n"
            "        staging_fds.add(fd)\n"
            "        staging_xattrs[fd] = dict(init_tmp_xattrs)\n"
            "    return h\n"
            "tempfile.NamedTemporaryFile = _ntf\n"
            "_orig_listxattr = getattr(os, 'listxattr', None)\n"
            "def _listxattr(path):\n"
            "    if isinstance(path, (str, bytes, os.PathLike)) and os.path.realpath(os.fsdecode(path)) == target:\n"
            "        err = spec.get('fail_listxattr')\n"
            "        if err is not None:\n"
            "            raise OSError(err, os.strerror(err))\n"
            "        if spec.get('only_mock_listxattr') and _orig_listxattr:\n"
            "            return _orig_listxattr(path)\n"
            "        return list(orig_xattrs.keys())\n"
            "    return _orig_listxattr(path) if _orig_listxattr else []\n"
            "os.listxattr = _listxattr\n"
            "if not spec.get('only_mock_listxattr'):\n"
            "    def _replace_stat(st, uid=None, gid=None, mode=None):\n"
            "        vals = list(st)\n"
            "        if mode is not None:\n"
            "            vals[stat.ST_MODE] = stat.S_IFMT(st.st_mode) | mode\n"
            "        if uid is not None:\n"
            "            vals[stat.ST_UID] = uid\n"
            "        if gid is not None:\n"
            "            vals[stat.ST_GID] = gid\n"
            "        return os.stat_result(vals)\n"
            "    _orig_stat = os.stat\n"
            "    def _stat(path, *args, **kwargs):\n"
            "        st = _orig_stat(path, *args, **kwargs)\n"
            "        try:\n"
            "            if isinstance(path, (str, bytes, os.PathLike)) and os.path.realpath(os.fsdecode(path)) == target:\n"
            "                return _replace_stat(st, spec.get('orig_uid'), spec.get('orig_gid'), spec.get('orig_mode'))\n"
            "        except OSError:\n"
            "            pass\n"
            "        return st\n"
            "    os.stat = _stat\n"
            "    _orig_fstat = os.fstat\n"
            "    def _fstat(fd):\n"
            "        st = _orig_fstat(fd)\n"
            "        if fd in staging_fds:\n"
            "            return _replace_stat(st, staging_uid.get(fd), staging_gid.get(fd), staging_mode.get(fd))\n"
            "        return st\n"
            "    os.fstat = _fstat\n"
            "    _orig_fchown = os.fchown\n"
            "    def _fchown(fd, uid, gid):\n"
            "        if fd in staging_fds:\n"
            "            _log(['fchown', uid, gid])\n"
            "            err = spec.get('fail_fchown')\n"
            "            if err is not None:\n"
            "                raise OSError(err, os.strerror(err))\n"
            "            staging_uid[fd] = uid\n"
            "            staging_gid[fd] = gid\n"
            "            return\n"
            "        return _orig_fchown(fd, uid, gid)\n"
            "    os.fchown = _fchown\n"
            "    _orig_fchmod = os.fchmod\n"
            "    def _fchmod(fd, mode):\n"
            "        if fd in staging_fds:\n"
            "            _log(['fchmod', mode])\n"
            "            err = spec.get('fail_fchmod')\n"
            "            if err is not None:\n"
            "                raise OSError(err, os.strerror(err))\n"
            "            _orig_fchmod(fd, mode & 0o777)\n"
            "            mask = spec.get('drop_mode_mask')\n"
            "            staging_mode[fd] = (mode & mask) if mask is not None else mode\n"
            "            return\n"
            "        return _orig_fchmod(fd, mode)\n"
            "    os.fchmod = _fchmod\n"
            "    _orig_getxattr = getattr(os, 'getxattr', None)\n"
            "    def _getxattr(path_or_fd, attr):\n"
            "        if isinstance(path_or_fd, int) and path_or_fd in staging_fds:\n"
            "            err = spec.get('fail_tmp_getxattr', {}).get(attr)\n"
            "            if err is not None:\n"
            "                raise OSError(err, os.strerror(err))\n"
            "            if attr in staging_xattrs[path_or_fd]:\n"
            "                return staging_xattrs[path_or_fd][attr]\n"
            "            raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))\n"
            "        if isinstance(path_or_fd, (str, bytes, os.PathLike)) and os.path.realpath(os.fsdecode(path_or_fd)) == target:\n"
            "            err = spec.get('fail_getxattr', {}).get(attr)\n"
            "            if err is not None:\n"
            "                raise OSError(err, os.strerror(err))\n"
            "            if attr in orig_xattrs:\n"
            "                return orig_xattrs[attr]\n"
            "            raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))\n"
            "        if _orig_getxattr:\n"
            "            return _orig_getxattr(path_or_fd, attr)\n"
            "        raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))\n"
            "    os.getxattr = _getxattr\n"
            "    _orig_setxattr = getattr(os, 'setxattr', None)\n"
            "    def _setxattr(fd, attr, val):\n"
            "        if isinstance(fd, int) and fd in staging_fds:\n"
            "            _log(['setxattr', attr, bytes(val).decode('latin1')])\n"
            "            err = spec.get('fail_setxattr', {}).get(attr)\n"
            "            if err is not None:\n"
            "                raise OSError(err, os.strerror(err))\n"
            "            staging_xattrs[fd][attr] = bytes(val)\n"
            "            return\n"
            "        if _orig_setxattr:\n"
            "            return _orig_setxattr(fd, attr, val)\n"
            "        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP))\n"
            "    os.setxattr = _setxattr\n"
            "    _orig_removexattr = getattr(os, 'removexattr', None)\n"
            "    def _removexattr(fd, attr):\n"
            "        if isinstance(fd, int) and fd in staging_fds:\n"
            "            _log(['removexattr', attr])\n"
            "            err = spec.get('fail_removexattr', {}).get(attr)\n"
            "            if err is not None:\n"
            "                raise OSError(err, os.strerror(err))\n"
            "            if attr in staging_xattrs[fd]:\n"
            "                del staging_xattrs[fd][attr]\n"
            "                return\n"
            "            raise OSError(errno.ENODATA, os.strerror(errno.ENODATA))\n"
            "        if _orig_removexattr:\n"
            "            return _orig_removexattr(fd, attr)\n"
            "        raise OSError(errno.EOPNOTSUPP, os.strerror(errno.EOPNOTSUPP))\n"
            "    os.removexattr = _removexattr\n"
            "    _orig_fsync = os.fsync\n"
            "    def _fsync(fd):\n"
            "        _orig_fsync(fd)\n"
            "        if fd in staging_fds:\n"
            "            sig = spec.get('signal_on_fsync')\n"
            "            if sig is not None:\n"
            "                _log(['signal', sig])\n"
            "                os.kill(os.getpid(), sig)\n"
            "    os.fsync = _fsync\n",
            encoding="utf-8",
        )
        existing_py = os.environ.get("PYTHONPATH")
        py_path = f"{hook_dir}{os.pathsep}{existing_py}" if existing_py else str(hook_dir)
        return (
            {
                "PYTHONPATH": py_path,
                "TEST_META_SPEC": str(spec_path),
                "TEST_META_LOG": str(log_path),
            },
            log_path,
        )

    def test_preserves_real_extended_attributes(self):
        if not hasattr(os, "setxattr"):
            self.skipTest("Python os.setxattr is unavailable on this platform")
        self.config.write_text(
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n",
            encoding="utf-8",
        )
        self.config.chmod(0o640)
        try:
            os.setxattr(self.config, "user.hermes_test", b"keep-me")
        except OSError as exc:
            if exc.errno in (
                errno.ENOTSUP,
                errno.EOPNOTSUPP,
                errno.ENOSYS,
                errno.EPERM,
                errno.EACCES,
            ):
                self.skipTest(f"filesystem does not support user xattrs: {exc}")
            raise

        self.run_uninstall(expect_rc=0)
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {"plugins": {"enabled": ["keep-plugin"]}},
        )
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)
        self.assertEqual(os.getxattr(self.config, "user.hermes_test"), b"keep-me")

    def test_preserves_real_posix_acl(self):
        if not hasattr(os, "listxattr") or not shutil.which("setfacl") or not shutil.which("getfacl"):
            self.skipTest("POSIX ACL tools or os.listxattr are unavailable on this platform")
        self.config.write_text(
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n",
            encoding="utf-8",
        )
        self.config.chmod(0o600)
        set_res = subprocess.run(
            ["setfacl", "-m", "u:0:r--", str(self.config)],
            capture_output=True,
            text=True,
        )
        if set_res.returncode != 0:
            self.skipTest(f"filesystem does not support POSIX ACLs: {set_res.stderr.strip()}")
        before_mode = stat.S_IMODE(self.config.stat().st_mode)
        before_acl = subprocess.check_output(
            ["getfacl", "--omit-header", "--numeric", str(self.config)],
            text=True,
        )
        self.assertIn("user:0:r--", before_acl)

        self.run_uninstall(expect_rc=0)
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {"plugins": {"enabled": ["keep-plugin"]}},
        )
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), before_mode)
        after_acl = subprocess.check_output(
            ["getfacl", "--omit-header", "--numeric", str(self.config)],
            text=True,
        )
        self.assertEqual(after_acl, before_acl)

    def test_preserves_real_ownership_when_privileged(self):
        if os.geteuid() != 0:
            self.skipTest("requires root privileges to create a config owned by another UID/GID")
        self.config.write_text(
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n",
            encoding="utf-8",
        )
        self.config.chmod(0o600)
        os.chown(self.config, 65534, 65534)

        self.run_uninstall(expect_rc=0)
        st = self.config.stat()
        self.assertEqual((st.st_uid, st.st_gid), (65534, 65534))
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {"plugins": {"enabled": ["keep-plugin"]}},
        )

    def test_metadata_preservation_order_and_inherited_selinux_with_mocks(self):
        self.config.write_text(
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n",
            encoding="utf-8",
        )
        self.config.chmod(0o640)
        env, log_path = self._make_metadata_hook_env(
            "order-ok",
            {
                "target": str(self.config),
                "orig_uid": 23456,
                "orig_gid": 34567,
                "orig_mode": 0o640,
                "orig_xattrs": {
                    "user.hermes_test": "keep-me",
                    "security.selinux": "u:r:t:s0\x00",
                    "system.posix_acl_access": "\x02\x00acl",
                },
                "tmp_xattrs": {
                    "security.selinux": "u:r:t:s0\x00",
                },
                "fail_setxattr": {
                    "security.selinux": errno.EPERM,
                },
            },
        )
        self.run_uninstall(extra_env=env, expect_rc=0)
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {"plugins": {"enabled": ["keep-plugin"]}},
        )
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o640)
        self.assertEqual(
            json.loads(log_path.read_text(encoding="utf-8")),
            [
                ["fchown", 23456, 34567],
                ["setxattr", "user.hermes_test", "keep-me"],
                ["fchmod", 0o640],
                ["setxattr", "system.posix_acl_access", "\x02\x00acl"],
            ],
        )

    def test_clears_inherited_default_acl_when_original_had_none_with_mocks(self):
        self.config.write_text(
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "  ws-ckpt: {}\n",
            encoding="utf-8",
        )
        self.config.chmod(0o640)
        env, log_path = self._make_metadata_hook_env(
            "clear-default-acl",
            {
                "target": str(self.config),
                "orig_mode": 0o640,
                "orig_xattrs": {},
                "tmp_xattrs": {
                    "system.posix_acl_access": "\x02\x00default-acl",
                },
            },
        )
        self.run_uninstall(extra_env=env, expect_rc=0)
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {"plugins": {"enabled": []}},
        )
        self.assertEqual(
            json.loads(log_path.read_text(encoding="utf-8")),
            [
                ["removexattr", "system.posix_acl_access"],
                ["fchmod", 0o640],
            ],
        )

    def test_metadata_restoration_failures_fail_closed_and_preserve_config_and_install(self):
        plugin_link, skill = self._setup_plugin_and_skill()
        original = (
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n"
        )
        cases = [
            (
                "fchown_permission_error",
                {"orig_uid": 23456, "orig_gid": 34567, "fail_fchown": errno.EPERM},
                "ownership",
            ),
            (
                "fchmod_permission_error",
                {"orig_mode": 0o640, "fail_fchmod": errno.EPERM},
                "permissions",
            ),
            (
                "setxattr_user_attr_failure",
                {
                    "orig_xattrs": {"user.hermes_test": "keep-me"},
                    "fail_setxattr": {"user.hermes_test": errno.EOPNOTSUPP},
                },
                "user.hermes_test",
            ),
            (
                "setxattr_posix_acl_failure",
                {
                    "orig_xattrs": {"system.posix_acl_access": "\x02\x00acl"},
                    "fail_setxattr": {"system.posix_acl_access": errno.EPERM},
                },
                "system.posix_acl_access",
            ),
            (
                "setxattr_mismatched_selinux_failure",
                {
                    "orig_xattrs": {"security.selinux": "custom_t\x00"},
                    "tmp_xattrs": {"security.selinux": "default_t\x00"},
                    "fail_setxattr": {"security.selinux": errno.EPERM},
                },
                "security.selinux",
            ),
            (
                "listxattr_unexpected_error",
                {"fail_listxattr": errno.EACCES},
                "extended attributes",
            ),
            (
                "listxattr_enosys_refuses_replacement",
                {"orig_xattrs": {"user.review": "keep"}, "fail_listxattr": errno.ENOSYS},
                "extended attributes",
            ),
            (
                "staging_acl_getxattr_eio_fails_closed",
                {
                    "orig_mode": 0o640,
                    "orig_xattrs": {},
                    "tmp_xattrs": {"system.posix_acl_access": "\x02\x00default-acl"},
                    "fail_tmp_getxattr": {"system.posix_acl_access": errno.EIO},
                },
                "system.posix_acl_access",
            ),
            (
                "staging_selinux_getxattr_eio_fails_closed",
                {
                    "orig_xattrs": {"security.selinux": "u:r:t:s0\x00"},
                    "tmp_xattrs": {"security.selinux": "u:r:t:s0\x00"},
                    "fail_tmp_getxattr": {"security.selinux": errno.EIO},
                },
                "security.selinux",
            ),
            (
                "removexattr_inherited_acl_failure",
                {
                    "orig_xattrs": {},
                    "tmp_xattrs": {"system.posix_acl_access": "\x02\x00default-acl"},
                    "fail_removexattr": {"system.posix_acl_access": errno.EPERM},
                },
                "inherited ACL",
            ),
            (
                "removexattr_inherited_acl_eopnotsupp_failure",
                {
                    "orig_xattrs": {},
                    "tmp_xattrs": {"system.posix_acl_access": "\x02\x00default-acl"},
                    "fail_removexattr": {"system.posix_acl_access": errno.EOPNOTSUPP},
                },
                "inherited ACL",
            ),
            (
                "final_stat_mode_verification_mismatch",
                {"orig_mode": 0o2640, "drop_mode_mask": 0o777},
                "cannot verify preserved ownership/permissions",
            ),
        ]

        for name, spec_overrides, expected_err in cases:
            with self.subTest(case=name):
                self.config.write_text(original, encoding="utf-8")
                self.config.chmod(0o640)
                before_ino = self.config.stat().st_ino
                env, _ = self._make_metadata_hook_env(
                    name,
                    {"target": str(self.config), **spec_overrides},
                )
                res = self.run_uninstall(extra_env=env, expect_rc=None)
                self.assertNotEqual(res.returncode, 0, f"{name}: expected non-zero")
                self.assertIn("Error:", res.stderr)
                self.assertIn(expected_err, res.stderr)
                self.assertIn("Recovery:", res.stderr)
                self.assertEqual(self.config.read_text(encoding="utf-8"), original)
                self.assertEqual(self.config.stat().st_ino, before_ino)
                self.assertEqual([p for p in self.home.iterdir() if p.name.endswith(".tmp")], [])
                self.assertTrue(plugin_link.is_symlink())
                self.assertTrue((skill / "SKILL.md").is_file())

    def test_listxattr_enosys_preserves_real_user_xattr(self):
        if not hasattr(os, "setxattr"):
            self.skipTest("Python os.setxattr is unavailable on this platform")
        plugin_link, skill = self._setup_plugin_and_skill()
        original = (
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt: {}\n"
        )
        self.config.write_text(original, encoding="utf-8")
        try:
            os.setxattr(self.config, "user.review", b"keep-real")
        except OSError as exc:
            if exc.errno in (
                errno.ENOTSUP,
                errno.EOPNOTSUPP,
                errno.ENOSYS,
                errno.EPERM,
                errno.EACCES,
            ):
                self.skipTest(f"filesystem does not support user xattrs: {exc}")
            raise
        before_ino = self.config.stat().st_ino
        env, _ = self._make_metadata_hook_env(
            "real-enosys",
            {
                "target": str(self.config),
                "only_mock_listxattr": True,
                "fail_listxattr": errno.ENOSYS,
            },
        )
        res = self.run_uninstall(extra_env=env, expect_rc=None)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("extended attributes", res.stderr)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertEqual(self.config.stat().st_ino, before_ino)
        self.assertEqual(os.getxattr(self.config, "user.review"), b"keep-real")
        self.assertTrue(plugin_link.is_symlink())
        self.assertTrue((skill / "SKILL.md").is_file())

    def test_listxattr_eopnotsupp_allows_clean_replacement_with_mocks(self):
        self.config.write_text(
            "plugins:\n"
            "  enabled: [ws-ckpt, keep]\n"
            "  ws-ckpt: {}\n",
            encoding="utf-8",
        )
        self.config.chmod(0o640)
        env, _ = self._make_metadata_hook_env(
            "listxattr-eopnotsupp",
            {"target": str(self.config), "orig_mode": 0o640, "fail_listxattr": errno.EOPNOTSUPP},
        )
        self.run_uninstall(extra_env=env, expect_rc=0)
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {"plugins": {"enabled": ["keep"]}},
        )

    def test_sigterm_during_staging_cleans_only_own_tmp_and_retry_succeeds(self):
        plugin_link, skill = self._setup_plugin_and_skill()
        original = (
            "plugins:\n"
            "  enabled:\n"
            "    - ws-ckpt\n"
            "    - keep-plugin\n"
            "  ws-ckpt:\n"
            "    workspace: /work\n"
        )
        self.config.write_text(original, encoding="utf-8")
        self.config.chmod(0o640)
        before_ino = self.config.stat().st_ino
        unrelated_tmp = self.home / ".unrelated.tmp"
        unrelated_tmp.write_text("do not delete\n", encoding="utf-8")

        env, log_path = self._make_metadata_hook_env(
            "sigterm-staging",
            {
                "target": str(self.config),
                "orig_mode": 0o640,
                "signal_on_fsync": int(signal.SIGTERM),
            },
        )
        res = self.run_uninstall(extra_env=env, expect_rc=None)
        self.assertEqual(res.returncode, 128 + int(signal.SIGTERM), res.stderr)
        self.assertIn(["signal", int(signal.SIGTERM)], json.loads(log_path.read_text(encoding="utf-8")))
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)
        self.assertEqual(self.config.stat().st_ino, before_ino)
        self.assertEqual(
            [p.name for p in self.home.iterdir() if p.name.endswith(".tmp")],
            [".unrelated.tmp"],
        )
        self.assertTrue(plugin_link.is_symlink())
        self.assertTrue((skill / "SKILL.md").is_file())

        self.run_uninstall(expect_rc=0)
        self.assertEqual(
            yaml.safe_load(self.config.read_text(encoding="utf-8")),
            {"plugins": {"enabled": ["keep-plugin"]}},
        )
        self.assertEqual(
            [p.name for p in self.home.iterdir() if p.name.endswith(".tmp")],
            [".unrelated.tmp"],
        )
        self.assertFalse(plugin_link.exists())
        self.assertFalse(skill.exists())

    def test_multiline_quoted_scalars_containing_plugins_with_and_without_pyyaml(self):
        no_yaml_env = self._make_no_pyyaml_env("no-pyyaml-quoted")
        unchanged_cases = [
            (
                "double_quoted_multiline_scalar_only",
                'note: "first line\n'
                "plugins:\n"
                "  ws-ckpt: fake\n"
                'last line"\n'
                "server: 1\n",
            ),
            (
                "single_quoted_multiline_scalar_only",
                "note: 'first line\n"
                "plugins:\n"
                "  ws-ckpt: fake\n"
                "last line'\n"
                "server: 1\n",
            ),
            (
                "double_quoted_with_escaped_quotes_and_backslash",
                'note: "first \\"line\\" \\\\\n'
                "plugins:\n"
                "  ws-ckpt: fake\n"
                'last line"\n'
                "server: 1\n",
            ),
            (
                "single_quoted_with_doubled_quotes",
                "note: 'it''s first line\n"
                "plugins:\n"
                "  ws-ckpt: fake\n"
                "still ''inside'' line'\n"
                "server: 1\n",
            ),
            (
                "outer_flow_mapping_containing_plugins_key",
                "other: {\n"
                "plugins: {ws-ckpt: fake}\n"
                "}\n",
            ),
        ]

        cleaned_cases = [
            (
                "real_plugins_after_double_quoted_multiline_scalar",
                'note: "first line\n'
                "plugins:\n"
                "  ws-ckpt: fake\n"
                '# closing line"\n'
                "plugins:\n"
                "  enabled:\n"
                "    - ws-ckpt\n"
                "    - keep\n"
                "  ws-ckpt:\n"
                "    workspace: /work\n",
                {
                    "note": "first line plugins: ws-ckpt: fake # closing line",
                    "plugins": {"enabled": ["keep"]},
                },
            ),
            (
                "real_plugins_after_single_quoted_multiline_scalar",
                "note: 'first line\n"
                "plugins:\n"
                "  ws-ckpt: fake\n"
                "last line'\n"
                "plugins:\n"
                "  enabled: [ws-ckpt, keep]\n"
                "  ws-ckpt: {}\n",
                {
                    "note": "first line plugins: ws-ckpt: fake last line",
                    "plugins": {"enabled": ["keep"]},
                },
            ),
            (
                "real_plugins_before_multiline_quoted_scalar",
                "plugins:\n"
                "  enabled: [ws-ckpt, keep]\n"
                "  ws-ckpt: {}\n"
                'note: "first line\n'
                "plugins:\n"
                "  ws-ckpt: fake\n"
                'last line"\n',
                {
                    "plugins": {"enabled": ["keep"]},
                    "note": "first line plugins: ws-ckpt: fake last line",
                },
            ),
            (
                "real_plugins_after_block_scalar_and_midline_quotes",
                "prompt: |\n"
                '  "unclosed quote inside block scalar\n'
                "  don't break\n"
                'desc: hello "world\n'
                "other: it's 'great\n"
                "plugins:\n"
                "  enabled: [ws-ckpt, keep]\n"
                "  ws-ckpt: {}\n",
                {
                    "prompt": '"unclosed quote inside block scalar\ndon\'t break\n',
                    "desc": 'hello "world',
                    "other": "it's 'great",
                    "plugins": {"enabled": ["keep"]},
                },
            ),
        ]

        for label, extra_env in [("with_pyyaml", None), ("without_pyyaml", no_yaml_env)]:
            for name, original in unchanged_cases:
                with self.subTest(env=label, case=name):
                    expected = yaml.safe_load(original)
                    self.config.write_bytes(original.encode("utf-8"))
                    before_ino = self.config.stat().st_ino
                    res = self.run_uninstall(extra_env=extra_env, expect_rc=0)
                    self.assertNotIn("ws-ckpt config removed", res.stdout)
                    self.assertEqual(self.config.read_bytes(), original.encode("utf-8"))
                    self.assertEqual(self.config.stat().st_ino, before_ino)
                    self.assertEqual(yaml.safe_load(self.config.read_text(encoding="utf-8")), expected)
            for name, original, expected in cleaned_cases:
                with self.subTest(env=label, case=name):
                    self.config.write_text(original, encoding="utf-8")
                    res = self.run_uninstall(extra_env=extra_env, expect_rc=0)
                    self.assertIn("ws-ckpt config removed", res.stdout)
                    self.assertEqual(yaml.safe_load(self.config.read_text(encoding="utf-8")), expected)

    def test_dry_run_preview_without_cli_matches_uninstall_actions(self):
        original = "plugins:\n  enabled: [ws-ckpt]\n  ws-ckpt: {}\n"
        self.config.write_text(original, encoding="utf-8")
        res = self.run_uninstall(extra_env={"ANOLISA_DRY_RUN": "1"}, expect_rc=0)
        self.assertIn("DRY-RUN: hermes CLI not found; skip CLI disable", res.stdout)
        self.assertNotIn("plugins remove", res.stdout)
        self.assertNotIn("disable/remove", res.stdout)
        self.assertEqual(self.config.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
