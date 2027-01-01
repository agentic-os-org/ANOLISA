#!/usr/bin/env python3
"""Regression tests for the OpenClaw installer ``--config`` override (#6558).

``install_openclaw.py --config <path>`` writes that file, but every OpenClaw
child it launches (``gateway stop``/``install``/``restart``/``status --deep``,
``doctor --fix``, ``plugins install``, the ``agent --message`` write-scope smoke
test, and the tokenless plugin install script) inherited the ambient
environment, so they read the default config or an unrelated inherited
override. The installer could then report a passing smoke check against a
different configuration from the one it had just written.

These tests load the real installer module and capture the environment handed to
each child. Nothing reaches the network, no OpenClaw package is installed and no
gateway is started: most tests replace ``run_command`` and the dependency
precheck, and the last one executes a stub ``openclaw`` from a temporary PATH
that records which config file it actually read.

Baseline on unchanged main: 13 of the 14 tests fail - ``OPENCLAW_CONFIG_PATH``
is absent from every child environment, so the helper assertions, the
per-command-site assertions and the end-to-end flow assertions all fail, and the
executable reproduction shows every child reading the fixture's old default
config (``<home>/.openclaw/openclaw.json``) instead of the selected file. Only
``test_state_paths_follow_the_selected_config`` passes, since the
device-auth/pairing paths already derived from ``--config``.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)

CONFIG_ENV_VAR = "OPENCLAW_CONFIG_PATH"
STATE_DIR_ENV_VAR = "OPENCLAW_STATE_DIR"
HOME_ENV_VAR = "OPENCLAW_HOME"


def load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = load_installer()


def make_args(*extra_argv, **overrides):
    """Parse the real CLI, then apply test-only overrides."""
    argv = [
        "install_openclaw.py",
        "--api-key",
        "test-placeholder-key",
        "--skip-preflight",
        *extra_argv,
    ]
    with patch.object(sys, "argv", argv):
        args = installer.parse_args()
    for name, value in overrides.items():
        setattr(args, name.replace("-", "_"), value)
    return args


class ChildCallRecorder:
    """Stand-in for run_command/subprocess.run that records each child env."""

    def __init__(self, returncode=0, stdout="ok", stderr=""):
        self.calls = []
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs.get("env")))
        return subprocess.CompletedProcess(
            list(cmd), self.returncode, stdout=self.stdout, stderr=self.stderr
        )

    def env_of(self, *needle):
        """Return the env of the first recorded command containing all needles."""
        for cmd, env in self.calls:
            joined = " ".join(str(part) for part in cmd)
            if all(part in joined for part in needle):
                return env
        raise AssertionError(
            "no child command matched %r; recorded: %r"
            % (needle, [" ".join(map(str, cmd)) for cmd, _ in self.calls])
        )

    def openclaw_children(self):
        return [
            (cmd, env)
            for cmd, env in self.calls
            if cmd and str(cmd[0]).endswith("openclaw")
        ]


OPENCLAW_STUB = r"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

cfg = os.environ.get("OPENCLAW_CONFIG_PATH") or str(
    Path.home() / ".openclaw" / "openclaw.json"
)
primary = None
try:
    data = json.loads(Path(cfg).read_text(encoding="utf-8"))
except (OSError, ValueError):
    data = None
if isinstance(data, dict):
    agents = data.get("agents") or {}
    defaults = agents.get("defaults") or {}
    model = defaults.get("model") or {}
    primary = model.get("primary")

log = os.environ.get("OPENCLAW_STUB_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "argv": sys.argv[1:],
                    "config": cfg,
                    "primary": primary,
                    "gateway_port": os.environ.get("OPENCLAW_GATEWAY_PORT"),
                    "has_gateway_url": "OPENCLAW_GATEWAY_URL" in os.environ,
                }
            )
            + "\n"
        )
print("ok")
"""


def primary_model(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data["agents"]["defaults"]["model"]["primary"]


class ConfigEnvTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmpdir = Path(self.tmp.name)
        self.selected = self.tmpdir / "selected" / "openclaw.json"

    def test_env_stamps_the_selected_config_path(self):
        args = make_args("--config", str(self.selected))
        env = installer.openclaw_env(args)
        self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))

    def test_relative_config_survives_a_different_gateway_directory(self):
        launch = self.tmpdir / "install dir"
        launch.mkdir()
        service = self.tmpdir / "home"
        service.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(launch)
        args = make_args("--config", "settings.json")
        installer.apply_config(
            {"gateway": {"port": 19200}}, installer.resolved_config_path(args)
        )
        env = installer.openclaw_env(args)

        os.chdir(service)
        Path("settings.json").write_text('{"gateway":{"port":18200}}', encoding="utf-8")
        selected = Path(env[CONFIG_ENV_VAR])
        gateway = json.loads(selected.read_text(encoding="utf-8"))["gateway"]
        self.assertEqual(gateway["port"], 19200)

    @unittest.skipIf(os.name == "nt", "POSIX symlink traversal")
    def test_relative_config_follows_symlink_before_parent_traversal(self):
        child = self.tmpdir / "real" / "child"
        child.mkdir(parents=True)
        (self.tmpdir / "alias").symlink_to(child, target_is_directory=True)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.tmpdir)

        args = make_args("--config", "alias/../settings.json")
        selected = installer.resolved_config_path(args)
        selected.write_text("{}", encoding="utf-8")
        Path("settings.json").write_text("{}", encoding="utf-8")
        # OpenClaw normalizes the override before opening it.
        normalized = Path(os.path.abspath(installer.openclaw_env(args)[CONFIG_ENV_VAR]))
        self.assertTrue(normalized.samefile(selected))

    @unittest.skipIf(os.name == "nt", "POSIX symlink traversal")
    def test_config_preserves_a_directory_link_after_parent_traversal(self):
        launch = self.tmpdir / "launch"
        launch.mkdir()
        (self.tmpdir / "real").mkdir()
        (self.tmpdir / "alias").symlink_to("real", target_is_directory=True)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(launch)
        args = make_args("--config", "../alias/settings.json")
        self.assertEqual(
            installer.openclaw_env(args)[CONFIG_ENV_VAR],
            str(Path.cwd().parent / "alias" / "settings.json"),
        )

    def test_env_expands_a_home_relative_config_path(self):
        home = self.tmpdir / "home"
        home.mkdir()
        args = make_args("--config", "~/.openclaw/openclaw.json")
        with patch.dict(os.environ, {"HOME": str(home)}):
            env = installer.openclaw_env(args)
        self.assertEqual(env[CONFIG_ENV_VAR], str(home / ".openclaw" / "openclaw.json"))

    def test_tilde_prefers_absolute_home_over_userprofile(self):
        home = self.tmpdir / "isolated home"
        profile = self.tmpdir / "profile"
        home.mkdir()
        profile.mkdir()
        env = {"HOME": str(home), "USERPROFILE": str(profile)}
        with patch.dict(os.environ, env):
            selected = make_args("--config", "~/.openclaw/openclaw.json")
            default = make_args()
            log_args = make_args()
            self.assertEqual(
                installer.openclaw_env(selected)[CONFIG_ENV_VAR],
                str(home / ".openclaw" / "openclaw.json"),
            )
            self.assertEqual(
                str(installer.resolved_config_path(default)),
                str(home / ".openclaw" / "openclaw.json"),
            )
            self.assertEqual(
                str(installer.expand_config_path(log_args.gateway_log)),
                str(home / ".openclaw" / "setup-gateway-start.log"),
            )
            adapter = home / ".local" / "share" / "anolisa" / "adapters" / "tokenless"
            self.assertEqual(
                installer.expand_config_path(
                    "~/.local/share/anolisa/adapters/tokenless"
                ),
                adapter,
            )
            adapter.mkdir(parents=True)
            (adapter / "manifest.json").write_text("{}", encoding="utf-8")
            os.environ.pop("ANOLISA_TOKENLESS_ADAPTER_DIR", None)
            self.assertEqual(installer.find_tokenless_adapter_dir(), adapter)

    def test_missing_or_relative_home_keeps_platform_expansion(self):
        profile = self.tmpdir / "profile"
        profile.mkdir()
        samples = (
            "~/.openclaw/openclaw.json",
            "~/.openclaw/setup-gateway-start.log",
            "~/.local/share/anolisa/adapters/tokenless",
            "~",
        )

        def assert_platform():
            for sample in samples:
                self.assertEqual(
                    installer.expand_config_path(sample),
                    Path(os.path.expanduser(sample)),
                    sample,
                )

        with patch.dict(os.environ, {"USERPROFILE": str(profile)}, clear=False):
            os.environ.pop("HOME", None)
            assert_platform()
            if os.name == "nt":
                self.assertEqual(
                    installer.expand_config_path("~/.openclaw/openclaw.json"),
                    profile / ".openclaw" / "openclaw.json",
                )

        with patch.dict(
            os.environ,
            {"HOME": "relative-home", "USERPROFILE": str(profile)},
            clear=False,
        ):
            assert_platform()
            if os.name == "nt":
                selected = installer.expand_config_path("~/.openclaw/openclaw.json")
                self.assertNotEqual(
                    selected, Path("relative-home") / ".openclaw" / "openclaw.json"
                )
                self.assertEqual(selected, profile / ".openclaw" / "openclaw.json")

        if os.name != "nt":
            return
        drive = profile.drive
        tail = str(profile)[len(drive):]
        with patch.dict(
            os.environ, {"HOMEDRIVE": drive, "HOMEPATH": tail}, clear=False
        ):
            os.environ.pop("HOME", None)
            os.environ.pop("USERPROFILE", None)
            assert_platform()
            self.assertEqual(
                installer.expand_config_path("~/.openclaw/openclaw.json"),
                profile / ".openclaw" / "openclaw.json",
            )
            self.assertEqual(
                installer.expand_config_path("~/.openclaw/setup-gateway-start.log"),
                profile / ".openclaw" / "setup-gateway-start.log",
            )
            self.assertEqual(
                installer.expand_config_path(
                    "~/.local/share/anolisa/adapters/tokenless"
                ),
                profile / ".local" / "share" / "anolisa" / "adapters" / "tokenless",
            )

    def test_other_user_tilde_is_not_rewritten_to_home(self):
        home = self.tmpdir / "isolated home"
        profile = self.tmpdir / "alice"
        home.mkdir()
        profile.mkdir()
        samples = ("~bob/openclaw.json", "~otheruser/openclaw.json")

        def assert_not_home():
            for sample in samples:
                result = installer.expand_config_path(sample)
                self.assertEqual(result, Path(os.path.expanduser(sample)), sample)
                self.assertFalse(str(result).startswith(str(home)), sample)

        with patch.dict(
            os.environ,
            {
                "HOME": str(home),
                "USERPROFILE": str(profile),
                "USERNAME": "alice",
            },
            clear=False,
        ):
            assert_not_home()
            if os.name == "nt":
                self.assertEqual(
                    installer.expand_config_path("~bob/openclaw.json"),
                    profile.parent / "bob" / "openclaw.json",
                )

        with patch.dict(
            os.environ,
            {
                "HOME": str(home),
                "USERPROFILE": str(profile),
                "USERNAME": "not-alice",
            },
            clear=False,
        ):
            assert_not_home()
            if os.name == "nt":
                self.assertEqual(
                    installer.expand_config_path("~otheruser/openclaw.json"),
                    Path("~otheruser/openclaw.json"),
                )

    def test_env_keeps_the_symlink_spelling_of_the_config_path(self):
        real = self.tmpdir / "real-openclaw.json"
        real.write_text("{}", encoding="utf-8")
        link = self.tmpdir / "linked-openclaw.json"
        link.symlink_to(real)

        args = make_args("--config", str(link))
        self.assertEqual(installer.openclaw_env(args)[CONFIG_ENV_VAR], str(link))
        self.assertEqual(str(installer.resolved_config_path(args)), str(link))

    def test_env_replaces_an_inherited_override_without_touching_os_environ(self):
        stale = self.tmpdir / "stale-openclaw.json"
        stale_state = self.tmpdir / "stale-state"
        stale_home = self.tmpdir / "stale-home"
        args = make_args("--config", str(self.selected))
        dirty = {
            CONFIG_ENV_VAR: str(stale),
            STATE_DIR_ENV_VAR: str(stale_state),
            HOME_ENV_VAR: str(stale_home),
        }
        with patch.dict(os.environ, dirty):
            env = installer.openclaw_env(args)
            self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))
            self.assertEqual(env[STATE_DIR_ENV_VAR], str(self.selected.parent))
            self.assertNotIn(HOME_ENV_VAR, env)
            for key, value in dirty.items():
                self.assertEqual(os.environ[key], value)

    def test_env_keeps_extra_variables_from_a_base_environment(self):
        args = make_args("--config", str(self.selected))
        base = {
            "NPM_CONFIG_REGISTRY": "https://registry.example.invalid",
            "PATH": "/bin",
            STATE_DIR_ENV_VAR: "/stale/state",
            HOME_ENV_VAR: "/stale/home",
        }
        env = installer.openclaw_env(args, base=base)
        self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))
        self.assertEqual(env[STATE_DIR_ENV_VAR], str(self.selected.parent))
        self.assertNotIn(HOME_ENV_VAR, env)
        self.assertEqual(
            env["NPM_CONFIG_REGISTRY"], "https://registry.example.invalid"
        )
        self.assertEqual(env["PATH"], "/bin")
        self.assertEqual(base[STATE_DIR_ENV_VAR], "/stale/state")
        self.assertEqual(base[HOME_ENV_VAR], "/stale/home")

    def test_start_gateway_children_receive_the_selected_config(self):
        args = make_args("--config", str(self.selected), doctor_fix=True)
        recorder = ChildCallRecorder()
        dirty = {
            STATE_DIR_ENV_VAR: str(self.tmpdir / "stale-state"),
            HOME_ENV_VAR: str(self.tmpdir / "stale-home"),
        }
        with patch.dict(os.environ, dirty), patch.object(
            installer, "run_command", recorder
        ), patch.object(
            installer, "clear_openclaw_gateway_port", lambda *_: None
        ), patch.object(installer, "wait_gateway_ready", lambda *_: None), patch.object(
            installer, "ensure_gateway_write_scope", lambda *_: None
        ):
            installer.start_gateway(args)

        commands = [" ".join(map(str, cmd)) for cmd, _ in recorder.calls]
        self.assertEqual(len(commands), 4, commands)
        for _, env in recorder.calls:
            self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))
            self.assertEqual(env[STATE_DIR_ENV_VAR], str(self.selected.parent))
            self.assertNotIn(HOME_ENV_VAR, env)
        for needle in (
            "doctor --fix",
            "gateway stop",
            "gateway install",
            "gateway restart",
        ):
            self.assertIn(needle, " | ".join(commands))

    def test_start_gateway_strips_inherited_url_and_pins_port_without_mutating_parent(self):
        args = make_args(
            "--config",
            str(self.selected),
            "--gateway-port",
            "19137",
            doctor_fix=True,
        )
        stale = {
            "OPENCLAW_GATEWAY_PORT": "19138",
            "OPENCLAW_GATEWAY_URL": "ws://127.0.0.1:19139",
        }
        recorder = ChildCallRecorder()
        with patch.dict(os.environ, stale), patch.object(
            installer, "run_command", recorder
        ), patch.object(
            installer, "clear_openclaw_gateway_port", lambda *_: None
        ), patch.object(installer, "wait_gateway_ready", lambda *_: True), patch.object(
            installer, "ensure_gateway_write_scope", lambda *_: None
        ):
            installer.start_gateway(args)
            for key, value in stale.items():
                self.assertEqual(os.environ[key], value)

        expected = (
            "doctor --fix",
            "gateway stop",
            "gateway install --port 19137",
            "gateway restart",
        )
        self.assertEqual(len(recorder.calls), len(expected))
        for command in expected:
            with self.subTest(command=command):
                env = recorder.env_of(command)
                self.assertNotIn("OPENCLAW_GATEWAY_URL", env)
                self.assertEqual(env.get("OPENCLAW_GATEWAY_PORT"), "19137")
                self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))

    def test_start_gateway_pins_default_port_when_gateway_env_vars_are_absent(self):
        args = make_args("--config", str(self.selected), doctor_fix=True)
        recorder = ChildCallRecorder()
        clean_env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("OPENCLAW_GATEWAY_URL", "OPENCLAW_GATEWAY_PORT")
        }
        with patch.dict(os.environ, clean_env, clear=True), patch.object(
            installer, "run_command", recorder
        ), patch.object(
            installer, "clear_openclaw_gateway_port", lambda *_: None
        ), patch.object(installer, "wait_gateway_ready", lambda *_: True), patch.object(
            installer, "ensure_gateway_write_scope", lambda *_: None
        ):
            installer.start_gateway(args)
            self.assertNotIn("OPENCLAW_GATEWAY_URL", os.environ)
            self.assertNotIn("OPENCLAW_GATEWAY_PORT", os.environ)

        for command in (
            "doctor --fix",
            "gateway stop",
            "gateway install --port 18789",
            "gateway restart",
        ):
            with self.subTest(command=command):
                env = recorder.env_of(command)
                self.assertNotIn("OPENCLAW_GATEWAY_URL", env)
                self.assertEqual(env.get("OPENCLAW_GATEWAY_PORT"), str(args.gateway_port))
                self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))

    def test_gateway_check_env_copies_openclaw_env_without_mutating_returned_dict(self):
        args = make_args("--config", str(self.selected), "--gateway-port", "19137")
        mocked = {
            CONFIG_ENV_VAR: str(self.selected),
            "OPENCLAW_GATEWAY_URL": "wss://remote.example:19999",
            "OPENCLAW_GATEWAY_PORT": "19998",
            "PATH": "/usr/bin",
        }
        original = dict(mocked)
        with patch.object(installer, "openclaw_env", return_value=mocked):
            env = installer.gateway_check_env(args)

        self.assertIsNot(env, mocked)
        self.assertEqual(mocked, original)
        self.assertNotIn("OPENCLAW_GATEWAY_URL", env)
        self.assertEqual(env.get("OPENCLAW_GATEWAY_PORT"), "19137")
        self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_write_scope_smoke_test_receives_the_selected_config(self):
        args = make_args("--config", str(self.selected))
        recorder = ChildCallRecorder()
        with patch.object(installer, "run_command", recorder):
            result = installer.run_gateway_write_smoke(args, timeout=5)
        self.assertEqual(result.returncode, 0)
        env = recorder.env_of("openclaw", "agent", "--message")
        self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))

    def test_agent_check_uses_the_installed_port(self):
        args = make_args("--config", str(self.selected), "--gateway-port", "19137")
        recorder = ChildCallRecorder()
        with patch.dict(os.environ, {}, clear=True), patch.object(
            installer, "run_command", recorder
        ):
            installer.run_gateway_write_smoke(args, timeout=5)
        env = recorder.env_of("openclaw", "agent", "--message")
        self.assertEqual(env.get("OPENCLAW_GATEWAY_PORT"), "19137")

    def test_local_checks_ignore_inherited_endpoints_without_changing_the_parent(self):
        args = make_args("--config", str(self.selected), gateway_ready_timeout=0)
        stale = {
            "OPENCLAW_GATEWAY_PORT": "19138",
            "OPENCLAW_GATEWAY_URL": "ws://127.0.0.1:19139",
            STATE_DIR_ENV_VAR: str(self.tmpdir / "stale-state"),
            HOME_ENV_VAR: str(self.tmpdir / "stale-home"),
        }
        recorder = ChildCallRecorder()
        with patch.dict(os.environ, stale), patch.object(
            installer, "run_command", recorder
        ), patch.object(installer, "print_gateway_logs", lambda *_: None):
            installer.wait_gateway_ready(args)
            installer.run_gateway_write_smoke(args, timeout=5)
            for key, value in stale.items():
                self.assertEqual(os.environ[key], value)

        for command in ("gateway status --deep", "agent --message"):
            with self.subTest(command=command):
                env = recorder.env_of(command)
                self.assertIsNone(env.get("OPENCLAW_GATEWAY_URL"))
                self.assertEqual(env.get("OPENCLAW_GATEWAY_PORT"), str(args.gateway_port))
                self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))
                self.assertEqual(env[STATE_DIR_ENV_VAR], str(self.selected.parent))
                self.assertNotIn(HOME_ENV_VAR, env)

    def test_deep_gateway_status_receives_the_selected_config(self):
        args = make_args("--config", str(self.selected), gateway_ready_timeout=0)
        recorder = ChildCallRecorder()
        with patch.object(installer, "run_command", recorder), patch.object(
            installer, "print_gateway_logs", lambda *_: None
        ), patch.object(
            installer.socket, "create_connection", side_effect=OSError("refused")
        ):
            installer.wait_gateway_ready(args)
        env = recorder.env_of("openclaw", "gateway", "status", "--deep")
        self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))

    def test_dingtalk_plugin_install_receives_the_selected_config(self):
        args = make_args("--config", str(self.selected), npm_registry="https://registry.example.invalid")
        recorder = ChildCallRecorder()
        dirty = {
            STATE_DIR_ENV_VAR: str(self.tmpdir / "stale-state"),
            HOME_ENV_VAR: str(self.tmpdir / "stale-home"),
        }
        with patch.dict(os.environ, dirty), patch.object(installer, "run_command", recorder):
            installer.install_dingtalk_plugin(args)
        env = recorder.env_of("openclaw", "plugins", "install")
        self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))
        self.assertEqual(env[STATE_DIR_ENV_VAR], str(self.selected.parent))
        self.assertNotIn(HOME_ENV_VAR, env)
        self.assertEqual(env["NPM_CONFIG_REGISTRY"], "https://registry.example.invalid")

    def test_tokenless_plugin_install_receives_the_selected_config(self):
        adapter = self.tmpdir / "adapter"
        (adapter / "openclaw" / "scripts").mkdir(parents=True)
        (adapter / "manifest.json").write_text("{}", encoding="utf-8")
        install_script = adapter / "openclaw" / "scripts" / "install.sh"
        install_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

        args = make_args("--config", str(self.selected))
        recorder = ChildCallRecorder()
        dirty = {
            STATE_DIR_ENV_VAR: str(self.tmpdir / "stale-state"),
            HOME_ENV_VAR: str(self.tmpdir / "stale-home"),
        }
        with patch.dict(os.environ, dirty), patch.object(
            installer, "run_command", recorder
        ), patch.object(
            installer, "find_tokenless_adapter_dir", lambda: adapter
        ):
            installer.install_tokenless_plugin(args)

        cmd, env = recorder.calls[0]
        self.assertEqual(cmd[:2], ["bash", str(install_script)])
        self.assertEqual(env[CONFIG_ENV_VAR], str(self.selected))
        self.assertEqual(env[STATE_DIR_ENV_VAR], str(self.selected.parent))
        self.assertNotIn(HOME_ENV_VAR, env)
        self.assertEqual(env["ANOLISA_TARGET"], "openclaw")

    def test_tokenless_plugin_falls_through_inaccessible_env_adapter_to_home(self):
        home = self.tmpdir / "home-with-adapter"
        home_adapter = home / ".local" / "share" / "anolisa" / "adapters" / "tokenless"
        (home_adapter / "openclaw" / "scripts").mkdir(parents=True)
        (home_adapter / "manifest.json").write_text("{}", encoding="utf-8")
        install_script = home_adapter / "openclaw" / "scripts" / "install.sh"
        install_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        blocked, orig_is_dir = self.tmpdir / "blocked-adapter", Path.is_dir

        def fake_is_dir(path_obj):
            if path_obj == blocked:
                raise PermissionError(13, "Permission denied", str(path_obj))
            return False if path_obj == Path("/usr/share/anolisa/adapters/tokenless") else orig_is_dir(path_obj)

        args, recorder = make_args("--config", str(self.selected)), ChildCallRecorder()
        env_patch = {"HOME": str(home), "ANOLISA_TOKENLESS_ADAPTER_DIR": str(blocked)}
        with patch.dict(os.environ, env_patch, clear=False), patch.object(Path, "is_dir", autospec=True, side_effect=fake_is_dir), patch.object(installer, "run_command", recorder):
            installer.install_tokenless_plugin(args)
        cmd, env = recorder.calls[0]
        self.assertEqual((cmd[:2], env["ANOLISA_ADAPTER_DIR"], env[CONFIG_ENV_VAR]), (["bash", str(install_script)], str(home_adapter), str(self.selected)))

    def test_state_paths_follow_the_selected_config(self):
        args = make_args("--config", str(self.selected))
        self.assertEqual(
            installer.device_auth_path(args),
            self.selected.parent / "identity" / "device-auth.json",
        )
        self.assertEqual(
            installer.paired_devices_path(args),
            self.selected.parent / "devices" / "paired.json",
        )

    def run_main(self, *extra_argv):
        recorder = ChildCallRecorder()
        argv = [
            "install_openclaw.py",
            "--api-key",
            "test-placeholder-key",
            "--skip-preflight",
            "--skip-install-openclaw",
            *extra_argv,
        ]
        with patch.object(sys, "argv", argv), patch.object(
            installer, "dependency_precheck", lambda *_: None
        ), patch.object(
            installer, "clear_openclaw_gateway_port", lambda *_: None
        ), patch.object(
            installer, "wait_gateway_ready", lambda *_: None
        ), patch.object(
            subprocess, "run", side_effect=recorder
        ):
            installer.main()
        return recorder

    def test_full_flow_stamps_every_openclaw_child(self):
        """The reproduction from the report: no child may see a missing override."""
        with tempfile.TemporaryDirectory() as tmp:
            selected = Path(tmp) / "selected.json"
            recorder = self.run_main("--config", str(selected))

            children = recorder.openclaw_children()
            self.assertGreaterEqual(len(children), 4)
            for cmd, env in children:
                self.assertIsNotNone(env, "no env passed to %r" % (cmd,))
                self.assertEqual(env.get(CONFIG_ENV_VAR), str(selected), cmd)
            self.assertTrue(selected.is_file())

            commands = " | ".join(" ".join(map(str, cmd)) for cmd, _ in children)
            for needle in ("gateway stop", "gateway install", "gateway restart", "agent --message"):
                self.assertIn(needle, commands)

    def test_full_flow_overrides_an_inherited_config_and_writes_the_same_file(self):
        stale = self.tmpdir / "stale-openclaw.json"
        stale.write_text(json.dumps({"models": {"mode": "merge"}}), encoding="utf-8")
        selected = self.tmpdir / "selected-openclaw.json"

        dirty = {
            CONFIG_ENV_VAR: str(stale),
            STATE_DIR_ENV_VAR: str(self.tmpdir / "stale-state"),
            HOME_ENV_VAR: str(self.tmpdir / "stale-home"),
        }
        with patch.dict(os.environ, dirty):
            recorder = self.run_main("--config", str(selected))
            for key, value in dirty.items():
                self.assertEqual(os.environ[key], value)

        for cmd, env in recorder.openclaw_children():
            self.assertEqual(env.get(CONFIG_ENV_VAR), str(selected), cmd)
            self.assertEqual(env.get(STATE_DIR_ENV_VAR), str(selected.parent), cmd)
            self.assertNotIn(HOME_ENV_VAR, env, cmd)
        self.assertEqual(stale.read_text(encoding="utf-8"), json.dumps({"models": {"mode": "merge"}}))
        written = json.loads(selected.read_text(encoding="utf-8"))
        self.assertIn("models", written)

    def test_rerun_appends_new_extra_skill_dirs_in_order(self) -> None:
        selected = self.tmpdir / "existing-openclaw.json"
        original = json.dumps({
            "skills": {"load": {"extraDirs": ["/fixture/first", "/fixture/second"], "watch": False}}
        })
        selected.write_text(original, encoding="utf-8")
        argv = (
            "--config", str(selected), "--skip-gateway",
            "--skills-extra-dir", "/fixture/new",
            "--skills-extra-dir", "/fixture/second",
            "--skills-extra-dir", "/fixture/new",
            "--skills-extra-dir", "/fixture/last",
        )
        expected = {
            "extraDirs": ["/fixture/first", "/fixture/second", "/fixture/new", "/fixture/last"],
            "watch": False,
        }

        self.run_main(*argv)

        written = json.loads(selected.read_text(encoding="utf-8"))
        self.assertEqual(written["skills"]["load"], expected)
        self.assertEqual(selected.with_suffix(".json.bak").read_text(encoding="utf-8"), original)

        self.run_main(*argv)
        self.run_main("--config", str(selected), "--skip-gateway")

        written = json.loads(selected.read_text(encoding="utf-8"))
        self.assertEqual(written["skills"]["load"], expected)

    def test_rerun_with_empty_skills_extra_dir_preserves_existing_dirs(self) -> None:
        selected = self.tmpdir / "empty-extra-dir-openclaw.json"
        original = json.dumps({
            "skills": {"load": {"extraDirs": ["/fixture/first", "/fixture/second"], "watch": False}}
        })
        selected.write_text(original, encoding="utf-8")
        expected = {"extraDirs": ["/fixture/first", "/fixture/second"], "watch": False}

        self.run_main("--config", str(selected), "--skip-gateway", "--skills-extra-dir", "")
        self.assertEqual(json.loads(selected.read_text(encoding="utf-8"))["skills"]["load"], expected)
        self.assertEqual(selected.with_suffix(".json.bak").read_text(encoding="utf-8"), original)

        self.run_main(
            "--config", str(selected), "--skip-gateway",
            "--skills-extra-dir", "", "--skills-extra-dir", "",
        )
        self.assertEqual(json.loads(selected.read_text(encoding="utf-8"))["skills"]["load"], expected)

    def test_rerun_with_mixed_empty_and_new_skills_extra_dir_appends_only_real_dirs(self) -> None:
        selected = self.tmpdir / "mixed-extra-dir-openclaw.json"
        original = json.dumps({
            "skills": {"load": {"extraDirs": ["/fixture/first", "/fixture/second"], "watch": False}}
        })
        selected.write_text(original, encoding="utf-8")

        self.run_main(
            "--config", str(selected), "--skip-gateway",
            "--skills-extra-dir", "",
            "--skills-extra-dir", "/fixture/added",
            "--skills-extra-dir", "/fixture/first",
            "--skills-extra-dir", "",
        )
        self.assertEqual(
            json.loads(selected.read_text(encoding="utf-8"))["skills"]["load"],
            {"extraDirs": ["/fixture/first", "/fixture/second", "/fixture/added"], "watch": False},
        )
        self.assertEqual(selected.with_suffix(".json.bak").read_text(encoding="utf-8"), original)

    def test_children_really_read_the_selected_config_not_the_default_fixture(self):
        """Executable reproduction: a stub `openclaw` reports which config it read."""
        home = self.tmpdir / "home"
        (home / ".openclaw").mkdir(parents=True)
        stale_default = home / ".openclaw" / "openclaw.json"
        stale_default.write_text(
            json.dumps(
                {"agents": {"defaults": {"model": {"primary": "fixture-old/old-model"}}}}
            ),
            encoding="utf-8",
        )

        bin_dir = self.tmpdir / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "openclaw"
        stub.write_text(OPENCLAW_STUB, encoding="utf-8")
        stub.chmod(0o755)

        selected = self.tmpdir / "selected-openclaw.json"
        child_log = self.tmpdir / "children.jsonl"

        argv = [
            "install_openclaw.py",
            "--config",
            str(selected),
            "--api-key",
            "test-placeholder-key",
            "--skip-preflight",
            "--skip-install-openclaw",
            "--gateway-ready-timeout",
            "1",
        ]
        with patch.object(sys, "argv", argv), patch.dict(
            os.environ,
            {
                "HOME": str(home),
                "PATH": os.pathsep.join([str(bin_dir), os.environ.get("PATH", "")]),
                "OPENCLAW_STUB_LOG": str(child_log),
            },
        ), patch.object(installer, "dependency_precheck", lambda *_: None), patch.object(
            installer, "clear_openclaw_gateway_port", lambda *_: None
        ), patch.object(installer, "print_gateway_logs", lambda *_: None), patch.object(
            installer, "wait_gateway_ready", lambda *_: True
        ):
            installer.main()

        records = [
            json.loads(line)
            for line in child_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertGreaterEqual(len(records), 4)
        joined = " | ".join(" ".join(r["argv"]) for r in records)
        for needle in ("gateway stop", "gateway install", "gateway restart", "agent --message"):
            self.assertIn(needle, joined)

        written_primary = primary_model(selected)
        self.assertNotEqual(written_primary, "fixture-old/old-model")
        for record in records:
            self.assertEqual(record["config"], str(selected), record["argv"])
            self.assertEqual(record["primary"], written_primary, record["argv"])
        self.assertEqual(primary_model(stale_default), "fixture-old/old-model")

    def test_start_gateway_children_really_see_pinned_port_and_no_inherited_url(self):
        """Executable reproduction: stub `openclaw` records real gateway child env."""
        home = self.tmpdir / "home-gw-env"
        home.mkdir()
        bin_dir = self.tmpdir / "bin-gw-env"
        bin_dir.mkdir()
        stub = bin_dir / "openclaw"
        stub.write_text(OPENCLAW_STUB, encoding="utf-8")
        stub.chmod(0o755)

        selected = self.tmpdir / "selected-gw-env.json"
        child_log = self.tmpdir / "children-gw-env.jsonl"
        stale = {
            "OPENCLAW_GATEWAY_PORT": "19138",
            "OPENCLAW_GATEWAY_URL": "ws://127.0.0.1:19139",
        }
        argv = [
            "install_openclaw.py",
            "--config",
            str(selected),
            "--gateway-port",
            "19137",
            "--doctor-fix",
            "--api-key",
            "test-placeholder-key",
            "--skip-preflight",
            "--skip-install-openclaw",
            "--gateway-ready-timeout",
            "0",
        ]
        with patch.object(sys, "argv", argv), patch.dict(
            os.environ,
            {
                "HOME": str(home),
                "PATH": os.pathsep.join([str(bin_dir), os.environ.get("PATH", "")]),
                "OPENCLAW_STUB_LOG": str(child_log),
                **stale,
            },
        ), patch.object(installer, "dependency_precheck", lambda *_: None), patch.object(
            installer, "clear_openclaw_gateway_port", lambda *_: None
        ), patch.object(installer, "print_gateway_logs", lambda *_: None), patch.object(
            installer, "wait_gateway_ready", lambda *_: True
        ):
            installer.main()
            for key, value in stale.items():
                self.assertEqual(os.environ[key], value)

        records = [
            json.loads(line)
            for line in child_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        joined = " | ".join(" ".join(r["argv"]) for r in records)
        for needle in (
            "doctor --fix",
            "gateway stop",
            "gateway install --port 19137",
            "gateway restart",
            "agent --message",
        ):
            self.assertIn(needle, joined)

        for record in records:
            with self.subTest(argv=record["argv"]):
                self.assertFalse(record["has_gateway_url"])
                self.assertEqual(record["gateway_port"], "19137")
                self.assertEqual(record["config"], str(selected))

    def test_full_flow_writes_stripped_api_key_from_fallback_env(self):
        selected = self.tmpdir / "trimmed-openclaw.json"
        recorder = ChildCallRecorder()
        argv = ["install_openclaw.py", "--config", str(selected), "--api-key", "  \t\r\n  ",
                "--skip-preflight", "--skip-install-openclaw", "--skip-gateway"]
        with patch.object(sys, "argv", argv), patch.dict(os.environ, {"BAILIAN_API_KEY": "  env-key-fixture \r\n"}, clear=True), patch.object(
            installer, "dependency_precheck", lambda *_: None
        ), patch.object(subprocess, "run", side_effect=recorder):
            installer.main()
        written = json.loads(selected.read_text(encoding="utf-8"))
        self.assertEqual(written["models"]["providers"]["bailian"]["apiKey"], "env-key-fixture")
        self.assertEqual(recorder.calls, [])

    def test_full_flow_rejects_multiline_api_key_before_writing_config(self):
        selected = self.tmpdir / "rejected-openclaw.json"
        recorder = ChildCallRecorder()
        argv = ["install_openclaw.py", "--config", str(selected), "--api-key",
                "tok-alpha\r\nX-Injected: 1", "--skip-preflight", "--skip-install-openclaw"]
        with patch.object(sys, "argv", argv), patch.dict(os.environ, {}, clear=True), patch.object(
            installer, "dependency_precheck", lambda *_: None
        ), patch.object(subprocess, "run", side_effect=recorder), self.assertRaises(SystemExit) as raised:
            installer.main()
        message = str(raised.exception)
        self.assertIn("whitespace or control characters", message)
        self.assertTrue("tok-alpha" not in message and "X-Injected" not in message)
        self.assertFalse(selected.exists())
        self.assertEqual(recorder.calls, [])


if __name__ == "__main__":
    unittest.main()
