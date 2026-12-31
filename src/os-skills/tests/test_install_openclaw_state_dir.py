#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Regression tests for pinning OPENCLAW_STATE_DIR and clearing OPENCLAW_HOME."""

import contextlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
CONFIG_ENV, STATE_DIR_ENV, HOME_ENV = "OPENCLAW_CONFIG_PATH", "OPENCLAW_STATE_DIR", "OPENCLAW_HOME"

# Mirrors OPENCLAW_HOME / OPENCLAW_STATE_DIR resolution in
# src/tokenless/adapters/tokenless/openclaw/scripts/install.sh (L21-25, L126).
TOKENLESS_INSTALL_STUB = (
    "#!/usr/bin/env bash\nset -euo pipefail\n"
    'INHERITED_OPENCLAW_HOME="${OPENCLAW_HOME-<UNSET>}"\n'
    "export INHERITED_OPENCLAW_HOME\n"
    'OPENCLAW_BIN="${OPENCLAW_BIN:-openclaw}"\n'
    'OPENCLAW_HOME="${OPENCLAW_HOME:-$HOME/.openclaw}"\n'
    'OPENCLAW_STATE_DIR="${OPENCLAW_STATE_DIR:-$OPENCLAW_HOME}"\n'
    'OPENCLAW_STATE_DIR="${OPENCLAW_STATE_DIR%/}"\n'
    'OPENCLAW_HOME="${OPENCLAW_HOME%/}"\n'
    'env -u OPENCLAW_HOME OPENCLAW_STATE_DIR="$OPENCLAW_STATE_DIR" '
    '"$OPENCLAW_BIN" plugins install "$ANOLISA_ADAPTER_DIR/openclaw" --force\n'
)
OPENCLAW_STUB_BODY = (
    "import json, os, sys\n"
    'payload = {"argv": sys.argv[1:], "config": os.environ.get("OPENCLAW_CONFIG_PATH"), '
    '"state_dir": os.environ.get("OPENCLAW_STATE_DIR"), "openclaw_home": os.environ.get("OPENCLAW_HOME"), '
    '"gateway_port": os.environ.get("OPENCLAW_GATEWAY_PORT"), "gateway_url": os.environ.get("OPENCLAW_GATEWAY_URL"), '
    '"script_inherited_home": os.environ.get("INHERITED_OPENCLAW_HOME")}\n'
    'capture = os.environ.get("OPENCLAW_CAPTURE_PATH")\n'
    'if capture:\n'
    '    with open(capture, "w", encoding="utf-8") as fh:\n'
    '        json.dump(payload, fh)\n'
    'else:\n'
    '    print(json.dumps(payload))\n'
)
SYNTHETIC_METADATA = {
    key: "synthetic"
    for key in (
        "billing",
        "region",
        "provider_id",
        "api",
        "base_url",
        "primary_model",
        "api_key_url",
        "model_catalog_url",
    )
}


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_state_dir", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = _load_installer()


def _make_args(*extra_argv, **overrides):
    with patch.object(sys, "argv", ["install_openclaw.py", "--api-key", "test-key", "--skip-preflight", *extra_argv]):
        args = installer.parse_args()
    for name, value in overrides.items():
        setattr(args, name.replace("-", "_"), value)
    return args


class OpenClawStateDirEnvTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="openclaw-state-dir-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _make_openclaw_stub(self):
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / "openclaw"
        stub.write_text(f"#!{sys.executable}\n{OPENCLAW_STUB_BODY}", encoding="utf-8")
        stub.chmod(0o755)
        return bin_dir

    def _make_tokenless_fixture(self, adapter_dir):
        script = adapter_dir / "openclaw" / "scripts" / "install.sh"
        script.parent.mkdir(parents=True)
        (adapter_dir / "manifest.json").write_text("{}", encoding="utf-8")
        script.write_text(TOKENLESS_INSTALL_STUB, encoding="utf-8")
        script.chmod(0o755)
        return script, self._make_openclaw_stub()

    @unittest.skipIf(os.name == "nt", "POSIX symlinks required")
    def test_symlinked_config_uses_symlink_parent_for_state_and_device_paths(self):
        home = self.root / "home"
        dotfiles, profile_dir = home / "dotfiles", home / ".openclaw"
        dotfiles.mkdir(parents=True)
        profile_dir.mkdir(parents=True)
        target = dotfiles / "openclaw.json"
        target.write_text("{}", encoding="utf-8")
        link = profile_dir / "openclaw.json"
        link.symlink_to(target)

        dirty = {"HOME": str(home), STATE_DIR_ENV: str(self.root / "stale"), HOME_ENV: str(self.root / "home-stale")}
        with patch.dict(os.environ, dirty, clear=False):
            args = _make_args("--config", "~/.openclaw/openclaw.json")
            env = installer.openclaw_env(args)
            self.assertEqual(env[CONFIG_ENV], str(link))
            self.assertEqual(env.get(STATE_DIR_ENV), str(profile_dir))
            self.assertNotEqual(env.get(STATE_DIR_ENV), str(dotfiles))
            self.assertNotIn(HOME_ENV, env)
            self.assertEqual(installer.device_auth_path(args), profile_dir / "identity" / "device-auth.json")
            self.assertEqual(installer.paired_devices_path(args), profile_dir / "devices" / "paired.json")

    @unittest.skipIf(os.name == "nt", "POSIX symlink traversal required")
    def test_relative_parent_traversal_aligns_state_dir_and_device_paths(self):
        real_child = self.root / "real" / "child"
        real_child.mkdir(parents=True)
        (self.root / "alias").symlink_to(real_child, target_is_directory=True)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)

        args = _make_args("--config", "alias/../openclaw.json")
        env = installer.openclaw_env(args)
        expected = (self.root / "real").resolve()
        self.assertEqual(env.get(STATE_DIR_ENV), str(expected))
        self.assertEqual(installer.device_auth_path(args), expected / "identity" / "device-auth.json")
        self.assertEqual(installer.paired_devices_path(args), expected / "devices" / "paired.json")

    @unittest.skipUnless(os.name == "posix" and bool(shutil.which("bash")), "POSIX bash required")
    def test_install_tokenless_plugin_end_to_end_pins_state_dir(self):
        adapter_dir = self.root / "tokenless-adapter"
        _, bin_dir = self._make_tokenless_fixture(adapter_dir)
        selected, home, capture = self.root / "srv-prod" / "openclaw.json", self.root / "user-home", self.root / "capture.json"
        home.mkdir()
        scenarios = (
            ("default_home_fallback", {}),
            ("stale_openclaw_home_only", {HOME_ENV: str(self.root / "stale-home")}),
            ("stale_home_and_state", {HOME_ENV: str(self.root / "stale-home"), STATE_DIR_ENV: str(self.root / "stale-state")}),
        )
        for label, extra in scenarios:
            with self.subTest(scenario=label):
                if capture.exists():
                    capture.unlink()
                env_patch = {"HOME": str(home), "PATH": os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]), "OPENCLAW_CAPTURE_PATH": str(capture), **extra}
                with patch.dict(os.environ, env_patch, clear=True), patch.object(
                    installer, "find_tokenless_adapter_dir", lambda: adapter_dir
                ), contextlib.redirect_stdout(io.StringIO()):
                    installer.install_tokenless_plugin(_make_args("--config", str(selected)))
                record = json.loads(capture.read_text(encoding="utf-8"))
                self.assertEqual(
                    (record["config"], record["state_dir"], record["openclaw_home"], record["script_inherited_home"]),
                    (str(selected), str(selected.parent), None, "<UNSET>"),
                )

    @unittest.skipUnless(os.name == "posix" and bool(shutil.which("bash")), "POSIX bash required")
    def test_install_tokenless_plugin_failure_prints_quoted_retry_env(self):
        adapter_dir = self.root / "my adapter dir"
        script, bin_dir = self._make_tokenless_fixture(adapter_dir)
        selected = self.root / "my profile's dir" / "openclaw.json"
        buf = io.StringIO()
        with patch.object(installer, "find_tokenless_adapter_dir", lambda: adapter_dir), patch.object(
            installer, "run_command", side_effect=subprocess.CalledProcessError(1, ["bash", str(script)])
        ), contextlib.redirect_stdout(buf):
            installer.install_tokenless_plugin(_make_args("--config", str(selected)))

        hint_lines = [line.strip() for line in buf.getvalue().splitlines() if "ANOLISA_ADAPTER_DIR=" in line]
        self.assertEqual(len(hint_lines), 1, buf.getvalue())
        self.assertEqual(
            shlex.split(hint_lines[0]),
            [
                "env",
                "-u",
                HOME_ENV,
                f"{CONFIG_ENV}={selected}",
                f"{STATE_DIR_ENV}={selected.parent}",
                f"ANOLISA_ADAPTER_DIR={adapter_dir}",
                "bash",
                str(script),
            ],
        )
        capture = self.root / "retry-capture.json"
        dirty_shell = {
            "HOME": str(self.root / "user-home"), "PATH": os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]),
            "OPENCLAW_CAPTURE_PATH": str(capture), CONFIG_ENV: str(self.root / "stale" / "openclaw.json"),
            STATE_DIR_ENV: str(self.root / "stale-state"), HOME_ENV: str(self.root / "stale-home"),
        }
        subprocess.run(["/bin/sh", "-c", hint_lines[0]], env=dirty_shell, check=True, capture_output=True, text=True)
        record = json.loads(capture.read_text(encoding="utf-8"))
        self.assertEqual(
            (record["config"], record["state_dir"], record["openclaw_home"], record["script_inherited_home"]),
            (str(selected), str(selected.parent), None, "<UNSET>"),
        )

    @unittest.skipUnless(os.name == "posix" and Path("/bin/sh").is_file(), "POSIX shell required")
    def test_print_summary_custom_config_with_inherited_openclaw_home(self):
        bin_dir = self._make_openclaw_stub()
        home = self.root / "user-home"
        home.mkdir()
        selected = self.root / "my profile's dir" / "openclaw.json"
        shell_env = {
            "HOME": str(home),
            "PATH": os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]),
            CONFIG_ENV: str(self.root / "stale" / "openclaw.json"),
            STATE_DIR_ENV: str(self.root / "stale-state"),
            HOME_ENV: str(self.root / "stale-home"),
            "OPENCLAW_GATEWAY_PORT": "19999",
            "OPENCLAW_GATEWAY_URL": "ws://127.0.0.1:19998",
        }
        for env_label, print_env in (
            ("inherited_openclaw_home", shell_env),
            ("clean_installer_env", {"HOME": str(home)}),
        ):
            for extra_flags, expect_gateway_port, expect_gateway_url in (
                ([], "19137", None),
                (["--skip-gateway"], "19999", "ws://127.0.0.1:19998"),
            ):
                with self.subTest(env=env_label, extra_flags=extra_flags):
                    buf = io.StringIO()
                    with patch.dict(os.environ, print_env, clear=True), contextlib.redirect_stdout(buf):
                        args = _make_args(
                            "--config",
                            str(selected),
                            "--gateway-port",
                            "19137",
                            "--dingtalk-client-id",
                            "ding-id",
                            "--dingtalk-client-secret",
                            "ding-secret",
                            *extra_flags,
                        )
                        installer.print_summary(SYNTHETIC_METADATA, args)

                    commands = [
                        line.strip()
                        for line in buf.getvalue().splitlines()
                        if "openclaw " in line and not line.strip().startswith("#")
                    ]
                    self.assertEqual(len(commands), 6, commands)
                    for command in commands:
                        result = subprocess.run(
                            ["/bin/sh", "-c", command],
                            env=shell_env,
                            capture_output=True,
                            text=True,
                            check=True,
                            timeout=6,
                        )
                        record = json.loads(result.stdout)
                        self.assertEqual(record["config"], str(selected), command)
                        self.assertEqual(record["state_dir"], str(selected.parent), command)
                        self.assertIsNone(record["openclaw_home"], command)
                        if record["argv"][0] in ("agent", "gateway", "status", "channels"):
                            self.assertEqual(record["gateway_port"], expect_gateway_port, command)
                            self.assertEqual(record["gateway_url"], expect_gateway_url, command)

    @unittest.skipUnless(os.name == "posix" and Path("/bin/sh").is_file(), "POSIX shell required")
    def test_print_summary_default_config_clears_inherited_openclaw_home_and_stale_state(self):
        bin_dir = self._make_openclaw_stub()
        home = self.root / "user-home"
        home.mkdir()
        default_state = home / ".openclaw"
        for label, extra in (
            ("inherited_openclaw_home", {HOME_ENV: str(self.root / "stale-home")}),
            ("inherited_stale_state_dir", {STATE_DIR_ENV: str(self.root / "stale-state")}),
        ):
            with self.subTest(case=label):
                shell_env = {
                    "HOME": str(home),
                    "PATH": os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]),
                    **extra,
                }
                buf = io.StringIO()
                with patch.dict(os.environ, shell_env, clear=True), contextlib.redirect_stdout(buf):
                    args = _make_args()
                    installer.print_summary(SYNTHETIC_METADATA, args)
                models_cmd = next(
                    line.strip()
                    for line in buf.getvalue().splitlines()
                    if line.rstrip().endswith("openclaw models list")
                )
                result = subprocess.run(
                    ["/bin/sh", "-c", models_cmd],
                    env=shell_env,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=6,
                )
                record = json.loads(result.stdout)
                self.assertEqual(record["state_dir"], str(default_state), models_cmd)
                self.assertIsNone(record["openclaw_home"], models_cmd)


if __name__ == "__main__":
    unittest.main()
