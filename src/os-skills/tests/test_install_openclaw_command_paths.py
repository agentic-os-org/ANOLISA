#!/usr/bin/env python3
"""Regression tests for resolved command execution in install_openclaw.py.

`find_command()` / `command_exists()` searches `PATH` plus standard fallback
directories (`/usr/local/bin`, `/usr/bin`, `/bin`, `/usr/sbin`, `/sbin`).
When a binary such as `node`, `npm`, `openclaw`, `ps`, or `sh` is found only
via those fallback directories (not on `PATH`), `command_output()`,
`run_command()`, `process_command()`, `sudo_command()`, and
`npm_install_openclaw()` must invoke the resolved executable path rather than
passing a bare command name that fails with `FileNotFoundError`.
"""

from __future__ import annotations

import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_cmd_paths", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(os.name == "posix", "POSIX command resolution is required")
class OpenClawCommandResolutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.installer = _load_installer()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.empty_path = self.root / "empty-bin"
        self.empty_path.mkdir()
        self.fallback_bin = self.root / "fallback-bin"
        self.fallback_bin.mkdir()

    def _write_exe(self, directory: Path, name: str, body: str) -> Path:
        path = directory / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_real_fallback_binary_executes_when_omitted_from_path(self) -> None:
        # /bin/sh is always in find_command()'s fallback dirs, even when PATH
        # contains only an empty directory.
        with mock.patch.dict(os.environ, {"PATH": str(self.empty_path)}):
            self.assertTrue(self.installer.command_exists("sh"))
            self.assertEqual(
                self.installer.command_output(["sh", "-c", "printf ok"]),
                "ok",
            )
            with redirect_stdout(io.StringIO()):
                proc = self.installer.run_command(
                    ["sh", "-c", "printf ran"],
                    capture_output=True,
                )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "ran")

    def test_node_npm_openclaw_and_ps_execute_from_fallback_dir(self) -> None:
        node_bin = self._write_exe(
            self.fallback_bin,
            "node",
            "#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then echo v22.14.0; else echo 22; fi\n",
        )
        openclaw_bin = self._write_exe(
            self.fallback_bin,
            "openclaw",
            "#!/bin/sh\necho openclaw-1.2.3\n",
        )
        ps_bin = self._write_exe(
            self.fallback_bin,
            "ps",
            "#!/bin/sh\necho openclaw-gateway --port 18789\n",
        )
        mapping = {
            "node": str(node_bin),
            "openclaw": str(openclaw_bin),
            "ps": str(ps_bin),
        }

        def fake_find(name, *args, **kwargs):
            return mapping.get(name, "")

        with (
            mock.patch.dict(os.environ, {"PATH": str(self.empty_path)}),
            mock.patch.object(self.installer, "find_command", side_effect=fake_find),
        ):
            self.assertEqual(self.installer.node_major(), 22)
            self.assertEqual(
                self.installer.command_output(["openclaw", "--version"]),
                "openclaw-1.2.3",
            )
            self.assertEqual(
                self.installer.process_command(4242),
                "openclaw-gateway --port 18789",
            )
            with redirect_stdout(io.StringIO()):
                proc = self.installer.run_command(
                    ["openclaw", "--version"],
                    capture_output=True,
                )
            self.assertEqual(proc.stdout.strip(), "openclaw-1.2.3")

    def test_sudo_and_npm_install_openclaw_resolve_fallback_binaries(self) -> None:
        sudo_bin = self._write_exe(self.fallback_bin, "sudo", "#!/bin/sh\nexit 0\n")
        env_bin = self._write_exe(self.fallback_bin, "env", "#!/bin/sh\nexit 0\n")
        npm_bin = self._write_exe(self.fallback_bin, "npm", "#!/bin/sh\nexit 0\n")
        node_dir = self.root / "node-bin"
        node_dir.mkdir()
        node_bin = self._write_exe(node_dir, "node", "#!/bin/sh\nexit 0\n")
        dnf_bin = self._write_exe(self.fallback_bin, "dnf", "#!/bin/sh\nexit 0\n")
        mapping = {
            "sudo": str(sudo_bin),
            "env": str(env_bin),
            "npm": str(npm_bin),
            "node": str(node_bin),
            "dnf": str(dnf_bin),
        }

        def fake_find(name, *args, **kwargs):
            return mapping.get(name, "")

        recorded = []

        def fake_run(cmd, **kwargs):
            recorded.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        args = types.SimpleNamespace(
            npm_registry="https://registry.example.invalid",
            openclaw_package="openclaw@latest",
            dry_run=False,
        )

        with (
            mock.patch.dict(os.environ, {"PATH": str(self.empty_path)}, clear=True),
            mock.patch.object(self.installer, "find_command", side_effect=fake_find),
            mock.patch.object(self.installer.os, "geteuid", return_value=1000),
            mock.patch.object(self.installer.subprocess, "run", side_effect=fake_run),
            redirect_stdout(io.StringIO()),
        ):
            sudo_cmd = self.installer.sudo_command(["dnf", "install", "-y", "nodejs"])
            self.assertEqual(sudo_cmd[:2], [str(sudo_bin), str(dnf_bin)])

            self.installer.npm_install_openclaw(args)

        self.assertEqual(len(recorded), 1)
        cmd = recorded[0]
        self.assertEqual(cmd[0], str(sudo_bin))
        self.assertEqual(cmd[1:3], ["--preserve-env=NPM_CONFIG_REGISTRY", str(env_bin)])
        self.assertIn(str(npm_bin), cmd)
        self.assertNotIn("npm", cmd)
        path_args = [arg for arg in cmd if arg.startswith("PATH=")]
        self.assertEqual(len(path_args), 1, msg=cmd)
        path_parts = path_args[0].split("=", 1)[1].split(os.pathsep)
        self.assertEqual(path_parts[0], str(self.empty_path))
        self.assertIn(str(self.fallback_bin), path_parts)
        self.assertIn(str(node_dir), path_parts)

    def test_env_node_shebang_scripts_run_under_minimal_path(self) -> None:
        node_dir = self.root / "node-bin"
        node_dir.mkdir()
        # Stub `node` interprets `#!/usr/bin/env node` scripts by printing the
        # script basename, args, and key env vars.
        node_bin = self._write_exe(
            node_dir,
            "node",
            "#!/bin/sh\n"
            "script=\"$1\"\n"
            "shift\n"
            "printf 'node-ran:%s:%s:%s\\n' \"${script##*/}\" \"$*\" \"${OPENCLAW_CONFIG_PATH:-}\"\n",
        )
        openclaw_bin = self._write_exe(
            self.fallback_bin,
            "openclaw",
            "#!/usr/bin/env node\nconsole.log('openclaw');\n",
        )
        npm_bin = self._write_exe(
            self.fallback_bin,
            "npm",
            "#!/usr/bin/env node\nconsole.log('npm');\n",
        )
        mapping = {
            "node": str(node_bin),
            "openclaw": str(openclaw_bin),
            "npm": str(npm_bin),
        }

        def fake_find(name, *args, **kwargs):
            return mapping.get(name, "")

        caller_env = {
            "PATH": str(self.empty_path),
            "OPENCLAW_CONFIG_PATH": "/tmp/selected-openclaw.json",
        }
        caller_env_before = dict(caller_env)

        with (
            mock.patch.dict(os.environ, {"PATH": str(self.empty_path)}),
            mock.patch.object(self.installer, "find_command", side_effect=fake_find),
        ):
            self.assertEqual(
                self.installer.command_output(["openclaw", "--version"]),
                "node-ran:openclaw:--version:",
            )
            with redirect_stdout(io.StringIO()):
                proc = self.installer.run_command(
                    ["openclaw", "gateway", "status"],
                    env=caller_env,
                    capture_output=True,
                )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(
                proc.stdout.strip(),
                "node-ran:openclaw:gateway status:/tmp/selected-openclaw.json",
            )
            self.assertEqual(caller_env, caller_env_before)
            self.assertEqual(
                self.installer.command_output(["npm", "--version"]),
                "node-ran:npm:--version:",
            )

    def test_npm_install_openclaw_sudo_secure_path_runs_env_node_script(self) -> None:
        real_env = shutil.which("env")
        self.assertTrue(real_env, "POSIX env binary is required")
        node_dir = self.root / "node-bin"
        node_dir.mkdir()
        run_log = self.root / "npm_sudo_run.log"
        node_bin = self._write_exe(
            node_dir,
            "node",
            "#!/bin/sh\n"
            f"printf '%s|%s\\n' \"$*\" \"${{NPM_CONFIG_REGISTRY:-}}\" > \"{run_log}\"\n"
            "exit 0\n",
        )
        npm_bin = self._write_exe(
            self.fallback_bin,
            "npm",
            "#!/usr/bin/env node\nconsole.log('npm');\n",
        )
        # Stub `sudo` mimics sudoers `secure_path` by resetting PATH to an
        # empty directory before exec'ing its arguments.
        sudo_bin = self._write_exe(
            self.fallback_bin,
            "sudo",
            "#!/bin/sh\n"
            '[ "$1" = --preserve-env=NPM_CONFIG_REGISTRY ] || exit 1\n'
            f'shift\nexport PATH="{self.empty_path}"\nexec "$@"\n',
        )
        mapping = {
            "sudo": str(sudo_bin),
            "env": real_env,
            "npm": str(npm_bin),
            "node": str(node_bin),
        }

        def fake_find(name, *args, **kwargs):
            return mapping.get(name, "")

        args = types.SimpleNamespace(
            npm_registry="https://registry.example.invalid",
            openclaw_package="openclaw@latest",
            dry_run=False,
        )

        with (
            mock.patch.dict(os.environ, {"PATH": str(self.empty_path)}, clear=True),
            mock.patch.object(self.installer, "find_command", side_effect=fake_find),
            mock.patch.object(self.installer.os, "geteuid", return_value=1000),
            redirect_stdout(io.StringIO()),
        ):
            self.installer.npm_install_openclaw(args)

        self.assertTrue(run_log.is_file(), "sudo env did not execute #!/usr/bin/env node npm")
        recorded = run_log.read_text(encoding="utf-8").strip()
        self.assertEqual(
            recorded,
            f"{npm_bin} install -g openclaw@latest|https://registry.example.invalid",
        )

    def test_run_command_respects_custom_env_path(self) -> None:
        custom_bin = self.root / "custom-bin"
        custom_bin.mkdir()
        custom_tool = self._write_exe(
            custom_bin,
            "my-openclaw-tool",
            "#!/bin/sh\nprintf from-custom-env\n",
        )
        custom_env = {**os.environ, "PATH": str(custom_bin)}
        with (
            mock.patch.dict(os.environ, {"PATH": str(self.empty_path)}),
            redirect_stdout(io.StringIO()),
        ):
            proc = self.installer.run_command(
                ["my-openclaw-tool"],
                env=custom_env,
                capture_output=True,
            )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "from-custom-env")
        self.assertTrue(custom_tool.is_file())

    def test_fallback_commands_replace_invalid_utf8_output(self) -> None:
        """Fallback-resolved ps and openclaw binaries must survive non-UTF-8 stdout/stderr."""
        ps_bin = self._write_exe(self.fallback_bin, "ps", "#!/bin/sh\nprintf 'openclaw-gateway --label \\377\\376\\n'\n")
        openclaw_bin = self._write_exe(
            self.fallback_bin,
            "openclaw",
            "#!/bin/sh\nprintf 'status-\\377\\376\\n'\nprintf 'warn-\\377\\376\\n' >&2\n",
        )
        mapping = {"ps": str(ps_bin), "openclaw": str(openclaw_bin)}
        with (
            mock.patch.dict(os.environ, {"PATH": str(self.empty_path)}),
            mock.patch.object(self.installer, "find_command", side_effect=lambda name, *a, **kw: mapping.get(name, "")),
        ):
            self.assertEqual(
                self.installer.process_command(4242),
                "openclaw-gateway --label \ufffd\ufffd",
                "process_command() must decode non-UTF-8 ps command lines with U+FFFD",
            )
            with redirect_stdout(io.StringIO()):
                proc = self.installer.run_command(["openclaw", "gateway", "status"], check=False, capture_output=True)
            self.assertEqual(proc.returncode, 0, "captured run_command() must preserve exit status")
            self.assertEqual(proc.stdout, "status-\ufffd\ufffd\n", "captured stdout must replace invalid UTF-8 bytes")
            self.assertEqual(proc.stderr, "warn-\ufffd\ufffd\n", "captured stderr must replace invalid UTF-8 bytes")

    def test_run_command_and_command_output_skip_unsearchable_and_invalid_path_entries(self) -> None:
        """Command discovery must skip inaccessible, overlong, and NUL PATH entries before valid bins."""
        blocked_bin, custom_bin = self.root / "blocked-custom-bin", self.root / "valid-custom-bin"
        blocked_bin.mkdir()
        custom_bin.mkdir()
        custom_tool = self._write_exe(custom_bin, "openclaw-resilient-tool", "#!/bin/sh\nprintf resilient-ok\n")
        blocked_candidate, real_is_file = str(blocked_bin / "openclaw-resilient-tool"), Path.is_file
        def flaky_is_file(path_obj: Path) -> bool:
            if str(path_obj) == blocked_candidate:
                raise PermissionError(13, "Permission denied", blocked_candidate)
            return real_is_file(path_obj)
        os_path = os.pathsep.join(["/" + ("pathseg-" * 600), str(blocked_bin), str(custom_bin)])
        nul_path = os.pathsep.join([f"{self.root}/bad\x00dir", str(blocked_bin), str(custom_bin)])
        custom_env = {**os.environ, "PATH": os_path}
        with mock.patch.object(Path, "is_file", autospec=True, side_effect=flaky_is_file), \
                mock.patch.dict(os.environ, {"PATH": os_path}), redirect_stdout(io.StringIO()):
            self.assertTrue(self.installer.command_exists("openclaw-resilient-tool"), "command_exists() must skip overlong and blocked PATH entries")
            self.assertEqual(self.installer.resolve_command(["openclaw-resilient-tool", "--probe"], env={"PATH": nul_path}), [str(custom_tool), "--probe"])
            self.assertEqual(self.installer.command_output(["openclaw-resilient-tool"]), "resilient-ok")
            proc = self.installer.run_command(["openclaw-resilient-tool"], env=custom_env, capture_output=True)
        self.assertEqual(proc.returncode, 0, "run_command() must execute the resolved binary after skipping blocked PATH entries")
        self.assertEqual(proc.stdout, "resilient-ok", "run_command() must capture stdout from the later PATH binary")

    def test_find_command_falls_back_to_system_bin_when_path_entries_raise_oserror(self) -> None:
        """System fallback directories remain reachable even if every PATH entry fails probing."""
        blocked_bin = self.root / "only-blocked-bin"
        blocked_bin.mkdir()
        blocked_candidate, real_is_file = str(blocked_bin / "sh"), Path.is_file
        def flaky_is_file(path_obj: Path) -> bool:
            if str(path_obj) == blocked_candidate:
                raise PermissionError(13, "Permission denied", blocked_candidate)
            return real_is_file(path_obj)
        bad_os_path = os.pathsep.join(["/" + ("fallback-" * 600), str(blocked_bin)])
        with mock.patch.object(Path, "is_file", autospec=True, side_effect=flaky_is_file), \
                mock.patch.dict(os.environ, {"PATH": bad_os_path}):
            resolved_sh = self.installer.find_command("sh")
            self.assertTrue(resolved_sh.endswith("/sh"), f"expected fallback /bin/sh resolution, got {resolved_sh!r}")
            self.assertEqual(self.installer.command_output(["sh", "-c", "printf fallback-ok"]), "fallback-ok")


if __name__ == "__main__":
    unittest.main()
