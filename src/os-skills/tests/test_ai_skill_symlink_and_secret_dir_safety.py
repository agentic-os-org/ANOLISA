# Copyright 2026 Alibaba Cloud
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Regression tests for symlink and private secret-directory safety in AI skills.

Covers four AI skill installers/helpers:
1. setup-mcp/scripts/validate_mcp.py: dangling symlinks (single and chained),
   valid symlink write-through, and empty --merge "" rejection before mkstemp.
2. install-hermes/scripts/install.sh: private atomic staging of config.yaml and
   SOUL.md without following dangling symlinks while preserving valid symlinks.
3. install-qwenpaw/scripts/setup.sh: secret directories created 0700 from birth
   under umask 077 and symlinked secret paths rejected before mkdir/chmod.
4. install-claude-code/scripts/install-claude-code.sh: preserving valid dotfile
   symlinks with original mode and 0600 backup while atomically replacing
   dangling symlinks without creating external targets.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SKILLS_ROOT = Path(__file__).resolve().parents[1]
VALIDATE_MCP_SCRIPT = SKILLS_ROOT / "ai" / "setup-mcp" / "scripts" / "validate_mcp.py"
HERMES_INSTALL_SCRIPT = SKILLS_ROOT / "ai" / "install-hermes" / "scripts" / "install.sh"
QWENPAW_SETUP_SCRIPT = SKILLS_ROOT / "ai" / "install-qwenpaw" / "scripts" / "setup.sh"
CLAUDE_CODE_INSTALL_SCRIPT = (
    SKILLS_ROOT / "ai" / "install-claude-code" / "scripts" / "install-claude-code.sh"
)

VALID_MCP_PAYLOAD = json.dumps({"mcpServers": {"fresh": {"command": "uvx"}}})
CLAUDE_MAIN_CALL = '\nmain "$@"\n'
CLAUDE_NEW_KEY = "test-new-placeholder-token"
CLAUDE_OLD_KEY = "test-old-placeholder-token"
OPENCLAW_INSTALL_SCRIPT = SKILLS_ROOT / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"
BASH = shutil.which("bash")
BLOCK = ': > "$READY_FILE"\nsleep 30\n'
PROLOGUE = "import os, signal, time\ndef _block(src, dst):\n    os.kill(os.getpid(), signal.SIGTERM)\n    time.sleep(5)\nos.replace = _block\n"


def _mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _umask_022() -> None:
    os.umask(0o022)


def _can_create_symlinks(directory: Path) -> bool:
    probe_target = directory / "_symlink_probe_target"
    probe_link = directory / "_symlink_probe_link"
    probe_target.write_text("probe", encoding="utf-8")
    try:
        probe_link.symlink_to(probe_target)
        return True
    except OSError:
        return False
    finally:
        for path in (probe_link, probe_target):
            try:
                path.unlink()
            except OSError:
                pass


def _load_validate_mcp() -> types.ModuleType:
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(
            "validate_mcp_symlink_safety", VALIDATE_MCP_SCRIPT
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = prev


def _write_noop_chmod(stub_dir: Path, log_path: Path | None = None) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    if log_path is not None:
        content = (
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$*\" >> '{log_path}'\n"
            "exit 0\n"
        )
    else:
        content = "#!/usr/bin/env bash\nexit 0\n"
    chmod_stub = stub_dir / "chmod"
    chmod_stub.write_text(content, encoding="utf-8")
    chmod_stub.chmod(0o755)


def _run_hermes_copy_config_templates(
    root: Path,
    hermes_home: Path,
    install_dir: Path,
    *,
    extra_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    body = HERMES_INSTALL_SCRIPT.read_text(encoding="utf-8").rstrip()
    assert body.endswith("main"), "install.sh must end in a bare main invocation"
    body = body[: -len("main")]
    harness = root / "run_copy_config_templates.sh"
    harness.write_text(
        body
        + f'\nHERMES_HOME="{hermes_home}"\n'
        + f'INSTALL_DIR="{install_dir}"\n'
        + "copy_config_templates\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    if extra_path is not None:
        env["PATH"] = f"{extra_path}:{env.get('PATH', os.defpath)}"
    return subprocess.run(
        ["bash", str(harness)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        preexec_fn=_umask_022,
        timeout=30,
    )


def _create_qwenpaw_stubs(
    stub_dir: Path,
    *,
    noop_chmod: bool = False,
    chmod_log: Path | None = None,
) -> None:
    stub_dir.mkdir(parents=True, exist_ok=True)
    stubs = {
        "uv": "#!/usr/bin/env bash\necho 'uv 0.6.0-stub'\n",
        "qwenpaw": (
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "--version" ]; then\n'
            "  echo 'qwenpaw 0.1.0-stub'\n"
            "  exit 0\n"
            "fi\n"
            "exit 0\n"
        ),
        "pgrep": "#!/usr/bin/env bash\nexit 1\n",
        "sleep": "#!/usr/bin/env bash\nexit 0\n",
        "curl": "#!/usr/bin/env bash\nprintf '200'\n",
    }
    for name, content in stubs.items():
        path = stub_dir / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)
    if noop_chmod:
        _write_noop_chmod(stub_dir, log_path=chmod_log)


def _run_qwenpaw_setup(
    home_dir: Path,
    stub_dir: Path,
) -> subprocess.CompletedProcess[str]:
    py_dir = str(Path(sys.executable).resolve().parent)
    env = {
        "HOME": str(home_dir),
        "PATH": f"{stub_dir}:{py_dir}:/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
    }
    return subprocess.run(
        [
            "bash",
            str(QWENPAW_SETUP_SCRIPT),
            "sk-" + "test-qwenpaw-token",
            "ding-test-id",
            "ding-test-secret",
            "qwen3-max",
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        preexec_fn=_umask_022,
        timeout=30,
    )


def _run_claude_write_config(
    root: Path,
    home_dir: Path,
    api_key: str,
) -> subprocess.CompletedProcess[str]:
    body = CLAUDE_CODE_INSTALL_SCRIPT.read_text(encoding="utf-8")
    assert CLAUDE_MAIN_CALL in body, 'install-claude-code.sh must end with main "$@"'
    lib_path = root / "claude-installer-lib.sh"
    lib_path.write_text(body.replace(CLAUDE_MAIN_CALL, "\n"), encoding="utf-8")
    driver_path = root / "claude-write-config.sh"
    driver_path.write_text(
        f'set -euo pipefail\nsource "{lib_path}"\nwrite_config\n',
        encoding="utf-8",
    )
    py_dir = str(Path(sys.executable).resolve().parent)
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_API_KEY", "CLAUDE_CONFIG_DIR")}
    env["HOME"] = str(home_dir)
    env["PATH"] = f"{py_dir}:{os.environ.get('PATH', os.defpath)}"
    env["CLAUDE_API_KEY"] = api_key
    return subprocess.run(
        ["bash", str(driver_path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        preexec_fn=_umask_022,
        timeout=30,
    )


class TestValidateMcpSymlinkAndEmptyPathSafety(unittest.TestCase):
    def _run_validate_mcp(
        self, *args: str, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        kwargs = {}
        if os.name == "posix":
            kwargs["preexec_fn"] = _umask_022
        return subprocess.run(
            [sys.executable, "-B", str(VALIDATE_MCP_SCRIPT), *args],
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            **kwargs,
        )

    def test_dangling_symlink_is_replaced_without_creating_target_or_parents(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if not _can_create_symlinks(root):
                self.skipTest("symlinks unavailable in this environment")

            outside_root = root / "outside-missing"
            outside_target = outside_root / "nested" / "victim.json"
            config = root / "mcp.json"
            config.symlink_to(outside_target)

            res = self._run_validate_mcp(VALID_MCP_PAYLOAD, "--merge", str(config))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(
                outside_root.exists(),
                "dangling symlink target parent directory must not be created",
            )
            self.assertFalse(outside_target.exists())
            self.assertFalse(config.is_symlink())
            self.assertTrue(config.is_file())
            self.assertEqual(
                json.loads(config.read_text(encoding="utf-8")),
                {"mcpServers": {"fresh": {"command": "uvx"}}},
            )
            if os.name == "posix":
                self.assertEqual(_mode_of(config), 0o600)
            self.assertEqual(list(root.glob(".mcp.json.*.tmp")), [])

    def test_chained_dangling_symlink_is_replaced_without_creating_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if not _can_create_symlinks(root):
                self.skipTest("symlinks unavailable in this environment")

            outside_root = root / "chain-missing"
            outside_target = outside_root / "deep" / "victim.json"
            hop = root / "hop.json"
            hop.symlink_to(outside_target)
            config = root / "mcp.json"
            config.symlink_to(hop)

            res = self._run_validate_mcp(VALID_MCP_PAYLOAD, "--merge", str(config))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(outside_root.exists())
            self.assertFalse(outside_target.exists())
            self.assertTrue(hop.is_symlink())
            self.assertFalse(config.is_symlink())
            self.assertTrue(config.is_file())
            self.assertEqual(
                json.loads(config.read_text(encoding="utf-8")),
                {"mcpServers": {"fresh": {"command": "uvx"}}},
            )
            if os.name == "posix":
                self.assertEqual(_mode_of(config), 0o600)

    def test_valid_symlink_writes_through_and_preserves_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if not _can_create_symlinks(root):
                self.skipTest("symlinks unavailable in this environment")

            dotfiles = root / "dotfiles"
            dotfiles.mkdir()
            real_target = dotfiles / "mcp.json"
            real_target.write_text(
                json.dumps({"theme": "dark", "mcpServers": {"old": {"command": "npx"}}})
                + "\n",
                encoding="utf-8",
            )
            if os.name == "posix":
                real_target.chmod(0o640)
            link = root / "mcp.json"
            link.symlink_to(real_target)

            res = self._run_validate_mcp(VALID_MCP_PAYLOAD, "--merge", str(link))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), real_target.resolve())
            merged = json.loads(real_target.read_text(encoding="utf-8"))
            self.assertEqual(merged["theme"], "dark")
            self.assertEqual(sorted(merged["mcpServers"]), ["fresh", "old"])
            if os.name == "posix":
                self.assertEqual(_mode_of(real_target), 0o640)
            self.assertEqual(list(dotfiles.glob("*.tmp")), [])

    def test_empty_merge_path_exits_1_before_mkstemp(self) -> None:
        module = _load_validate_mcp()
        stderr = io.StringIO()
        with mock.patch.object(
            module.tempfile,
            "mkstemp",
            side_effect=AssertionError("mkstemp must not be called for empty path"),
        ):
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as raised:
                    module.merge(VALID_MCP_PAYLOAD, "")
        self.assertEqual(raised.exception.code, 1)
        self.assertIn("ERROR: Config path is required", stderr.getvalue())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            res = self._run_validate_mcp(VALID_MCP_PAYLOAD, "--merge", "", cwd=root)
            self.assertEqual(res.returncode, 1)
            self.assertIn("ERROR: Config path is required", res.stderr)
            self.assertNotIn("Traceback", res.stderr)
            self.assertEqual(list(root.iterdir()), [])


@unittest.skipUnless(os.name == "posix", "POSIX bash and file modes are required")
@unittest.skipUnless(shutil.which("bash"), "bash is required")
class TestHermesConfigTemplatesSymlinkSafety(unittest.TestCase):
    def test_dangling_config_yaml_and_soul_md_symlinks_are_replaced_privately(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / "cli-config.yaml.example").write_text(
                "model: default\n", encoding="utf-8"
            )

            outside_config = root / "victim-config.yaml"
            outside_soul = root / "victim-soul.md"
            config_link = hermes_home / "config.yaml"
            soul_link = hermes_home / "SOUL.md"
            config_link.symlink_to(outside_config)
            soul_link.symlink_to(outside_soul)

            res = _run_hermes_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertFalse(outside_config.exists())
            self.assertFalse(outside_soul.exists())
            self.assertFalse(config_link.is_symlink())
            self.assertFalse(soul_link.is_symlink())
            self.assertEqual(
                config_link.read_text(encoding="utf-8"), "model: default\n"
            )
            self.assertIn(
                "# Hermes Agent Persona", soul_link.read_text(encoding="utf-8")
            )
            self.assertEqual(_mode_of(config_link), 0o600)
            self.assertEqual(_mode_of(soul_link), 0o600)
            self.assertEqual(list(hermes_home.glob(".config.yaml.*")), [])
            self.assertEqual(list(hermes_home.glob(".SOUL.md.*")), [])

    def test_fresh_config_yaml_and_soul_md_are_0600_even_with_noop_chmod(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            install_dir = root / "install-dir"
            install_dir.mkdir()
            template = install_dir / "cli-config.yaml.example"
            template.write_text("model: private\n", encoding="utf-8")
            template.chmod(0o644)

            stub_dir = root / "stubs"
            chmod_log = root / "chmod.log"
            _write_noop_chmod(stub_dir, log_path=chmod_log)

            res = _run_hermes_copy_config_templates(
                root, hermes_home, install_dir, extra_path=stub_dir
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue(chmod_log.exists(), "no-op chmod stub should be exercised")

            config_file = hermes_home / "config.yaml"
            soul_file = hermes_home / "SOUL.md"
            self.assertEqual(_mode_of(config_file), 0o600)
            self.assertEqual(_mode_of(soul_file), 0o600)
            self.assertEqual(
                config_file.read_text(encoding="utf-8"), "model: private\n"
            )
            self.assertIn(
                "# Hermes Agent Persona", soul_file.read_text(encoding="utf-8")
            )
            self.assertEqual(list(hermes_home.glob(".config.yaml.*")), [])
            self.assertEqual(list(hermes_home.glob(".SOUL.md.*")), [])

    def test_valid_config_yaml_and_soul_md_symlinks_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / "cli-config.yaml.example").write_text(
                "model: template\n", encoding="utf-8"
            )

            dotfiles_config = root / "dotfiles-config.yaml"
            dotfiles_config.write_text("model: user-custom\n", encoding="utf-8")
            dotfiles_soul = root / "dotfiles-soul.md"
            dotfiles_soul.write_text("# User Custom Persona\n", encoding="utf-8")

            config_link = hermes_home / "config.yaml"
            soul_link = hermes_home / "SOUL.md"
            config_link.symlink_to(dotfiles_config)
            soul_link.symlink_to(dotfiles_soul)

            res = _run_hermes_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertTrue(config_link.is_symlink())
            self.assertTrue(soul_link.is_symlink())
            self.assertEqual(
                dotfiles_config.read_text(encoding="utf-8"), "model: user-custom\n"
            )
            self.assertEqual(
                dotfiles_soul.read_text(encoding="utf-8"), "# User Custom Persona\n"
            )

    def test_directory_symlinks_for_config_yaml_and_soul_md_are_replaced_atomically(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            (install_dir / "cli-config.yaml.example").write_text(
                "model: replaced\n", encoding="utf-8"
            )

            config_target = root / "config-dir-target"
            soul_target = root / "soul-dir-target"
            config_target.mkdir()
            soul_target.mkdir()
            config_link = hermes_home / "config.yaml"
            soul_link = hermes_home / "SOUL.md"
            config_link.symlink_to(config_target, target_is_directory=True)
            soul_link.symlink_to(soul_target, target_is_directory=True)

            res = _run_hermes_copy_config_templates(root, hermes_home, install_dir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertEqual(list(config_target.iterdir()), [])
            self.assertEqual(list(soul_target.iterdir()), [])
            self.assertTrue(config_link.is_file() and not config_link.is_symlink())
            self.assertTrue(soul_link.is_file() and not soul_link.is_symlink())
            self.assertEqual(config_link.read_text(encoding="utf-8"), "model: replaced\n")
            self.assertIn("# Hermes Agent Persona", soul_link.read_text(encoding="utf-8"))
            self.assertEqual(_mode_of(config_link), 0o600)
            self.assertEqual(_mode_of(soul_link), 0o600)
            self.assertEqual(list(hermes_home.glob(".config.yaml.*")), [])
            self.assertEqual(list(hermes_home.glob(".SOUL.md.*")), [])

    def test_non_regular_config_yaml_and_soul_md_targets_are_rejected(self) -> None:
        for filename in ("config.yaml", "SOUL.md"):
            for kind in ("dir", "fifo"):
                with self.subTest(filename=filename, kind=kind), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    hermes_home = root / "hermes-home"
                    hermes_home.mkdir()
                    install_dir = root / "install-dir"
                    install_dir.mkdir()
                    (install_dir / "cli-config.yaml.example").write_text(
                        "model: template\n", encoding="utf-8"
                    )
                    target = hermes_home / filename
                    if kind == "dir":
                        target.mkdir()
                        sentinel = target / "keep.txt"
                        sentinel.write_text("keep\n", encoding="utf-8")
                    else:
                        os.mkfifo(target)

                    res = _run_hermes_copy_config_templates(root, hermes_home, install_dir)
                    self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                    self.assertIn("expected a regular file", res.stdout + res.stderr)
                    self.assertIn(filename, res.stdout + res.stderr)
                    if kind == "dir":
                        self.assertTrue(target.is_dir())
                        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")
                    else:
                        self.assertTrue(stat.S_ISFIFO(target.lstat().st_mode))
                    self.assertEqual(list(hermes_home.glob(f".{filename}.*")), [])

    def test_directory_symlink_config_yaml_without_template_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hermes_home = root / "hermes-home"
            hermes_home.mkdir()
            install_dir = root / "install-dir"
            install_dir.mkdir()
            target_dir = root / "dir-target"
            target_dir.mkdir()
            config_link = hermes_home / "config.yaml"
            config_link.symlink_to(target_dir, target_is_directory=True)

            res = _run_hermes_copy_config_templates(root, hermes_home, install_dir)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("expected a regular file", res.stdout + res.stderr)
            self.assertTrue(config_link.is_symlink())
            self.assertEqual(list(target_dir.iterdir()), [])


@unittest.skipUnless(os.name == "posix", "POSIX bash and file modes are required")
@unittest.skipUnless(shutil.which("bash"), "bash is required")
class TestQwenPawSecretDirSymlinkSafety(unittest.TestCase):
    def test_secret_dirs_are_0700_from_birth_with_noop_chmod(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            stubs = root / "stubs"
            chmod_log = root / "chmod.log"
            _create_qwenpaw_stubs(stubs, noop_chmod=True, chmod_log=chmod_log)

            res = _run_qwenpaw_setup(home, stubs)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue(chmod_log.exists(), "no-op chmod stub should be exercised")

            secret_dir = home / ".qwenpaw.secret"
            for directory in (
                secret_dir,
                secret_dir / "providers",
                secret_dir / "providers" / "builtin",
                secret_dir / "providers" / "custom",
            ):
                self.assertTrue(directory.is_dir())
                self.assertFalse(directory.is_symlink())
                self.assertEqual(
                    _mode_of(directory), 0o700, f"{directory} must be 0700"
                )

            self.assertEqual(
                _mode_of(secret_dir / "providers" / "builtin" / "dashscope.json"), 0o600
            )
            self.assertEqual(
                _mode_of(secret_dir / "providers" / "active_model.json"), 0o600
            )
            self.assertEqual(_mode_of(home / ".qwenpaw" / "config.json"), 0o600)

    def test_symlinked_secret_root_is_rejected_and_target_stays_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            stubs = root / "stubs"
            _create_qwenpaw_stubs(stubs)

            external = root / "external-secret"
            external.mkdir()
            external.chmod(0o755)
            (home / ".qwenpaw.secret").symlink_to(external)

            res = _run_qwenpaw_setup(home, stubs)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue(res.stderr.strip(), "expected error diagnostic on stderr")
            self.assertEqual(_mode_of(external), 0o755)
            self.assertEqual(list(external.iterdir()), [])

    def test_symlinked_config_dir_is_rejected_before_bashrc_or_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            stubs = root / "stubs"
            _create_qwenpaw_stubs(stubs)
            (stubs / "qwenpaw").unlink()
            bashrc = home / ".bashrc"
            bashrc.write_text("# user config\n", encoding="utf-8")

            external = root / "external-qwenpaw"
            external.mkdir()
            (home / ".qwenpaw").symlink_to(external)

            res = _run_qwenpaw_setup(home, stubs)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("配置目录不能是符号链接", res.stderr)
            self.assertEqual(bashrc.read_text(encoding="utf-8"), "# user config\n")
            self.assertNotIn("[1/6]", res.stdout)
            self.assertEqual(list(external.iterdir()), [])

    def test_symlinked_providers_builtin_is_rejected_and_target_stays_untouched(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            providers_dir = home / ".qwenpaw.secret" / "providers"
            providers_dir.mkdir(parents=True)
            stubs = root / "stubs"
            _create_qwenpaw_stubs(stubs)

            external = root / "external-builtin"
            external.mkdir()
            external.chmod(0o755)
            (providers_dir / "builtin").symlink_to(external)

            res = _run_qwenpaw_setup(home, stubs)
            self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue(res.stderr.strip(), "expected error diagnostic on stderr")
            self.assertEqual(_mode_of(external), 0o755)
            self.assertEqual(list(external.iterdir()), [])


@unittest.skipUnless(os.name == "posix", "POSIX bash and file modes are required")
@unittest.skipUnless(shutil.which("bash"), "bash is required")
class TestClaudeCodeSymlinkSafety(unittest.TestCase):
    def test_valid_dotfile_symlink_is_preserved_with_mode_and_0600_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            claude_dir = home / ".claude"
            claude_dir.mkdir(parents=True)

            dotfiles = root / "dotfiles"
            dotfiles.mkdir()
            real_settings = dotfiles / "settings.json"
            real_settings.write_text(
                json.dumps(
                    {
                        "theme": "dark",
                        "env": {"ANTHROPIC_AUTH_TOKEN": CLAUDE_OLD_KEY},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            real_settings.chmod(0o640)

            settings_link = claude_dir / "settings.json"
            settings_link.symlink_to(real_settings)

            res = _run_claude_write_config(root, home, CLAUDE_NEW_KEY)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertTrue(
                settings_link.is_symlink(),
                "valid dotfile symlink at ~/.claude/settings.json must be preserved",
            )
            self.assertEqual(settings_link.resolve(), real_settings.resolve())
            self.assertEqual(_mode_of(real_settings), 0o640)

            updated = json.loads(real_settings.read_text(encoding="utf-8"))
            self.assertEqual(updated["theme"], "dark")
            self.assertEqual(updated["env"]["ANTHROPIC_AUTH_TOKEN"], CLAUDE_NEW_KEY)

            backups = sorted(claude_dir.glob("settings.json.bak.*"))
            self.assertEqual(len(backups), 1, f"expected 1 backup, found {backups}")
            self.assertFalse(backups[0].is_symlink())
            self.assertEqual(_mode_of(backups[0]), 0o600)
            self.assertIn(CLAUDE_OLD_KEY, backups[0].read_text(encoding="utf-8"))
            self.assertEqual(list(dotfiles.glob("*.tmp")), [])
            self.assertEqual(list(claude_dir.glob("*.tmp")), [])

    def test_dangling_settings_symlink_is_replaced_privately_without_creating_target(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            claude_dir = home / ".claude"
            claude_dir.mkdir(parents=True)

            outside_target = root / "victim-settings.json"
            settings_link = claude_dir / "settings.json"
            settings_link.symlink_to(outside_target)

            res = _run_claude_write_config(root, home, CLAUDE_NEW_KEY)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            self.assertFalse(
                outside_target.exists(),
                "dangling settings.json symlink must not create its external target",
            )
            self.assertFalse(settings_link.is_symlink())
            self.assertTrue(settings_link.is_file())
            self.assertEqual(_mode_of(settings_link), 0o600)
            written = json.loads(settings_link.read_text(encoding="utf-8"))
            self.assertEqual(written["env"]["ANTHROPIC_AUTH_TOKEN"], CLAUDE_NEW_KEY)
            self.assertEqual(list(claude_dir.glob("*.tmp")), [])


def _stub(bin_dir: Path, name: str, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
    path.chmod(0o755)


def _spawn(argv: list[str], env: dict) -> subprocess.Popen:
    return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)


def _signal(self, proc, ready: Path, sig: signal.Signals, want: int, check=None) -> None:
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline and proc.poll() is None:
            time.sleep(0.02)
        self.assertTrue(ready.exists(), f"blocking stub never ran: rc={proc.poll()}")
        if check is not None:
            check()
        os.killpg(proc.pid, sig)
        out, err = proc.communicate(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill(); proc.wait(timeout=5)
    self.assertEqual(proc.returncode, want, out + err)


@unittest.skipUnless(os.name == "posix" and BASH, "requires POSIX and Bash")
class InstallerStageSignalCleanupTests(unittest.TestCase):
    def _claude(self, root: Path, stub: str, stub_body: str, tail: str, prep, extra: dict | None = None):
        home = root / "home"
        home.mkdir(); prep(home)
        bins = root / "bin"; _stub(bins, stub, stub_body)
        for tool in ("bash", "cat", "chmod", "dirname", "ln", "mkdir", "mktemp", "mv", "readlink", "rm", "sed", "sleep"):
            src = shutil.which(tool)
            if src and not (bins / tool).exists():
                (bins / tool).symlink_to(src)
        ready, driver = root / "ready", root / "driver.sh"
        driver.write_text(CLAUDE_CODE_INSTALL_SCRIPT.read_text(encoding="utf-8").replace(CLAUDE_MAIN_CALL, "\n") + tail, encoding="utf-8")
        env = {"HOME": str(home), "PATH": str(bins), "READY_FILE": str(ready), "LC_ALL": "C", **(extra or {})}
        return _spawn([BASH, str(driver)], env), ready, home

    def test_claude_npmrc_and_settings_stages_removed_on_signals(self) -> None:
        def npmrc(home):
            (home / ".npmrc").write_text("//registry.npmjs.org/:_authToken=npm_secret\nprefix=/opt/old\n", encoding="utf-8")
            (home / ".npmrc").chmod(0o600)
        for sig, want in ((signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)):
            with self.subTest(signal=sig.name, stage="npmrc"), tempfile.TemporaryDirectory() as tmp:
                proc, ready, home = self._claude(
                    Path(tmp), "grep", 'case "$1" in -iEv) : > "$READY_FILE"; sleep 30 ;; *) exit 0 ;; esac\n',
                    "\nclear_nvm_conflicting_npm_prefix\n", npmrc)
                _signal(self, proc, ready, sig, want, lambda: self.assertEqual(len(list(home.glob(".npmrc.tmp.*"))), 1))
                self.assertEqual(list(home.glob(".npmrc.tmp.*")), [])
                self.assertIn("_authToken", (home / ".npmrc").read_text(encoding="utf-8"))
            with self.subTest(signal=sig.name, stage="settings"), tempfile.TemporaryDirectory() as tmp:
                proc, ready, home = self._claude(
                    Path(tmp), "mv", BLOCK, "\nwrite_config\n", lambda home: None,
                    {"CLAUDE_API_KEY": "sk-test-placeholder-key", "CONFIG_WRITE_FAILED": "false"})
                _signal(self, proc, ready, sig, want, lambda: self.assertEqual(len(list((home / ".claude").glob(".settings.json.*"))), 1))
                self.assertEqual(list((home / ".claude").glob(".settings.json.*")), [])
                self.assertFalse((home / ".claude" / "settings.json").exists())

    def test_claude_embedded_merge_helper_removes_stage_on_sigterm(self) -> None:
        code = re.search(r"<<'PYEOF'[^\n]*\n(.*?)\nPYEOF", CLAUDE_CODE_INSTALL_SCRIPT.read_text(encoding="utf-8"), re.S).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            root, settings = Path(tmp), Path(tmp) / "settings.json"
            res = subprocess.run([sys.executable, "-c", PROLOGUE + code, str(settings)],
                                 env={"CLAUDE_SETTINGS_API_KEY": "sk-test-placeholder-key", "PATH": "/usr/bin:/bin"},
                                 capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 143, res.stdout + res.stderr)
            self.assertEqual(list(root.glob(".settings.json.*")), [])
            self.assertFalse(settings.exists())

    def test_hermes_node_tmpdir_and_env_stage_removed_on_sigterm(self) -> None:
        body = HERMES_INSTALL_SCRIPT.read_text(encoding="utf-8").rstrip()
        self.assertTrue(body.endswith("main"))
        body = body[:-len("main")]
        for site in ("node", "env"):
            with self.subTest(site=site), tempfile.TemporaryDirectory() as tmp:
                root, home, bins, tmpdir, ready = Path(tmp), Path(tmp) / "home", Path(tmp) / "bin", Path(tmp) / "tmp", Path(tmp) / "ready"
                home.mkdir(); bins.mkdir(); tmpdir.mkdir()
                env = {"HOME": str(home), "PATH": f"{bins}:/usr/local/bin:/usr/bin:/bin", "TMPDIR": str(tmpdir), "READY_FILE": str(ready)}
                if site == "node":
                    _stub(bins, "uname", "echo x86_64\n")
                    _stub(bins, "curl", 'case "$*" in *" -o "*) out=""; while [ $# -gt 0 ]; do [ "$1" = "-o" ] && out="$2"; shift; done; printf x > "$out"; : > "$READY_FILE"; sleep 30 ;; *) printf "node-v22.1.0-linux-x64.tar.xz\\n" ;; esac\n')
                    tail, target = f'\nDISTRO=linux\nOS=linux\nNODE_VERSION=22\nHAS_NODE=true\nHERMES_HOME="{home}/.hermes"\ninstall_node\n', tmpdir
                else:
                    install_dir = root / "install"
                    install_dir.mkdir()
                    (install_dir / ".env.example").write_text("OPENAI_API_KEY=\n", encoding="utf-8")
                    _stub(bins, "cat", f'case "$1" in *.env.example) : > "$READY_FILE"; sleep 30 ;; esac\nexec {shutil.which("cat")} "$@"\n')
                    tail, target = f'\nHERMES_HOME="{home}/.hermes"\nINSTALL_DIR="{install_dir}"\ncopy_config_templates\n', home / ".hermes"
                harness = root / "run.sh"
                harness.write_text(body + tail, encoding="utf-8")
                proc = _spawn([BASH, str(harness)], env)
                _signal(self, proc, ready, signal.SIGTERM, 143)
                self.assertEqual(list(tmpdir.iterdir()), [])
                self.assertEqual(list(target.glob(".*")) if target.exists() else [], [])
                if site == "env":
                    self.assertFalse((target / ".env").exists())

    def test_qwenpaw_config_stage_and_markdown_stage_removed(self) -> None:
        code = re.search(r'python3 - "\$SKILL_DIR/reference".*?<<\'PY\'\n(.*?)\nPY\n', QWENPAW_SETUP_SCRIPT.read_text(encoding="utf-8"), re.S).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            qdir, providers = home / ".qwenpaw", home / ".qwenpaw.secret" / "providers"
            (providers / "builtin").mkdir(parents=True); qdir.mkdir()
            env = {"PATH": "/usr/bin:/bin", "QP_DINGTALK_CLIENT_ID": "ding-id", "QP_DINGTALK_CLIENT_SECRET": "ding-secret",
                   "QP_DASHSCOPE_API_KEY": "sk-placeholder-key", "QP_MODEL_NAME": "qwen3-max"}
            res = subprocess.run(
                [sys.executable, "-c", PROLOGUE + code, str(SKILLS_ROOT / "ai/install-qwenpaw/reference"), str(qdir), str(providers)],
                env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 143, res.stdout + res.stderr)
            self.assertEqual(list(qdir.iterdir()), [])
            self.assertEqual([p.name for p in providers.rglob("*") if p.name.startswith(".")], [])
        with tempfile.TemporaryDirectory() as tmp:
            root, home, bins, ready = Path(tmp), Path(tmp) / "home", Path(tmp) / "bin", Path(tmp) / "ready"
            home.mkdir()
            for name, body in {"uv": "echo 'uv 0.6.0-stub'\n", "pgrep": "exit 1\n", "sleep": "exit 0\n", "curl": "printf 200\n",
                               "qwenpaw": 'if [ "${1:-}" = --version ]; then echo qwenpaw-stub; exit 0; fi\nexit 0\n'}.items():
                _stub(bins, name, body)
            _stub(bins, "cp", f'case "$2" in *"/.qwenpaw/."*) : > "$READY_FILE"; sleep 30 ;; esac\nexec {shutil.which("cp")} "$@"\n')
            victim = root / "victim"
            victim.write_text("keep", encoding="utf-8")
            env = {"HOME": str(home), "PATH": f"{bins}:/usr/local/bin:/usr/bin:/bin", "READY_FILE": str(ready), "LANG": "C.UTF-8", "tmp_pid": str(victim)}
            proc = _spawn([BASH, str(QWENPAW_SETUP_SCRIPT), "sk-newkey", "ding-id", "ding-secret", "qwen3-max"], env)
            _signal(self, proc, ready, signal.SIGTERM, 143)
            self.assertEqual(list((home / ".qwenpaw").glob(".*.md.*")), [])
            self.assertTrue(victim.exists())

    def test_python_config_writers_remove_stage_on_sigterm(self) -> None:
        for name, script in (("openclaw", OPENCLAW_INSTALL_SCRIPT), ("mcp", VALIDATE_MCP_SCRIPT)):
            with self.subTest(writer=name), tempfile.TemporaryDirectory() as tmp:
                root, config = Path(tmp), Path(tmp) / ("openclaw.json" if name == "openclaw" else "settings.json")
                if name == "openclaw":
                    argv = [str(script), "--api-key", "test-placeholder-key", "--skip-preflight", "--skip-install-openclaw", "--skip-gateway", "--config", str(config)]
                else:
                    config.write_text(json.dumps({"mcpServers": {"old": {"command": "echo", "env": {"TOKEN": "secret"}}}}), encoding="utf-8")
                    argv = [str(script), json.dumps({"mcpServers": {"new": {"command": "echo"}}}), "--merge", str(config)]
                driver = PROLOGUE + f"import runpy, sys\nsys.argv = {argv!r}\nrunpy.run_path({str(script)!r}, run_name='__main__')\n"
                res = subprocess.run([sys.executable, "-c", driver], env={"HOME": str(root), "PATH": "/usr/bin:/bin"},
                                     capture_output=True, text=True, timeout=20)
                self.assertEqual(res.returncode, 143, res.stdout + res.stderr)
                self.assertEqual([p.name for p in root.iterdir()], ["settings.json"] if name == "mcp" else [])
                if name == "mcp":
                    self.assertIn("TOKEN", config.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
