# SPDX-License-Identifier: Apache-2.0
"""Offline checks for the config passed to OpenClaw version probes."""

import argparse
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import chdir, contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "install-openclaw"
    / "scripts"
    / "install_openclaw.py"
)
SPEC = importlib.util.spec_from_file_location("install_openclaw", SCRIPT)
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)

CONFIG = "OPENCLAW_CONFIG_PATH"
STATE_DIR = "OPENCLAW_STATE_DIR"
VERSION = ["openclaw", "--version"]
STAGES = (
    (("--skip-install-openclaw", "--precheck-only"), "Dependency precheck failed"),
    ((), "Cannot reuse OpenClaw"),
    (("--force-install-openclaw",), "Cannot verify OpenClaw after npm install"),
)


class ConfigProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.enterContext(redirect_stdout(io.StringIO()))
        env = {"HOME": str(self.root), "PATH": "bin", CONFIG: "stale.json"}
        self.enterContext(patch.dict(os.environ, env, clear=True))
        self.tools = {"openclaw": "openclaw", "ps": "ps", "sudo": "sudo"}

        def find(name: str, *, path_env: str | None = None) -> str:
            return self.tools.get(name, "")

        self.enterContext(patch.object(installer, "find_command", find))
        self.npm = self.enterContext(patch.object(installer, "npm_install_openclaw"))

    def args(self, *options: str) -> argparse.Namespace:
        with patch.object(sys, "argv", [str(SCRIPT), *options]):
            return installer.parse_args()

    def run_stage(self, *options: str) -> None:
        args = self.args(*options)
        if args.precheck_only:
            installer.dependency_precheck(args)
        else:
            with patch.dict(self.tools, npm="npm"):
                installer.ensure_openclaw(args)

    @contextmanager
    def version_probe(self, selected: Path, outcome: object) -> Iterator[None]:
        parent = dict(os.environ)
        calls = []

        def probe(cmd, **kwargs):
            env = kwargs.get("env")
            effective = os.environ if env is None else env
            calls.append((list(cmd), dict(effective)))
            if list(cmd) == VERSION:
                if isinstance(outcome, BaseException):
                    raise outcome
                return outcome
            if list(cmd) == ["npm", "--version"]:
                return subprocess.CompletedProcess(cmd, 0, "10.0.0", "")
            return subprocess.CompletedProcess(cmd, 0, "22", "")

        with patch.object(subprocess, "run", side_effect=probe):
            yield
        openclaw_calls = [call for call in calls if call[0] == VERSION]
        self.assertEqual(len(openclaw_calls), 1)
        self.assertEqual(
            openclaw_calls[0][1],
            {**parent, CONFIG: str(selected), STATE_DIR: str(selected.parent)},
        )
        self.assertEqual(dict(os.environ), parent)

    def test_each_stage_uses_the_selected_config(self) -> None:
        version = subprocess.CompletedProcess(VERSION, 0, "1.2", "")
        for options, selected in (
            (("--config", "my config.json"), self.root / "my config.json"),
            ((), self.root / ".openclaw" / "openclaw.json"),
        ):
            for inherited in ("stale.json", None, str(selected)):
                os.environ.pop(CONFIG, None)
                if inherited is not None:
                    os.environ[CONFIG] = inherited
                for flags, _ in STAGES:
                    with (
                        self.subTest(config=options, parent=inherited, flags=flags),
                        self.version_probe(selected, version),
                    ):
                        self.npm.reset_mock()
                        self.run_stage(*options, *flags)
                        forced = "--force-install-openclaw" in flags
                        self.assertEqual(self.npm.call_count, int(forced))

    def test_force_install_retries_only_openclaw_with_the_selected_config(self) -> None:
        self.tools.update(node="node", npm="npm")
        args = self.args("--config", "~/chosen.json", "--force-install-openclaw")
        calls = []

        def probe(
            cmd: list[str], *, env: dict | None, **kwargs: object
        ) -> subprocess.CompletedProcess:
            child = os.environ if env is None else env
            calls.append((cmd[0], child.get(CONFIG)))
            if cmd == VERSION and not self.npm.called:
                return subprocess.CompletedProcess(cmd, 1, "", "broken launcher")
            if cmd == VERSION:
                return subprocess.CompletedProcess(cmd, 0, "2026.12", "")
            return subprocess.CompletedProcess(cmd, 0, "22", "")

        with patch.object(subprocess, "run", side_effect=probe):
            installer.dependency_precheck(args)
            installer.ensure_openclaw(args)
        self.npm.assert_called_once_with(args)
        selected = str(self.root / "chosen.json")
        expected = [
            ("node", "stale.json"),
            ("npm", "stale.json"),
            ("node", "stale.json"),
            ("openclaw", selected),
            ("npm", "stale.json"),
            ("openclaw", selected),
        ]
        self.assertEqual(calls, expected)

    @unittest.skipUnless(os.name == "posix", "Requires executable shell fixtures")
    def test_real_child_keeps_config_when_node_is_outside_path(self) -> None:
        target = self.root / "target"
        (target / "nested").mkdir(parents=True)
        (self.root / "link").symlink_to(target / "nested", target_is_directory=True)
        selected = target / "chosen.json"
        selected.symlink_to(target / "actual.json")
        selected.write_text("{}", encoding="utf-8")
        for name, body in (
            ("openclaw", 'test "$1" = --version && node >/dev/null && echo 2026.12'),
            ("node", 'test "$OPENCLAW_CONFIG_PATH" = "$EXPECTED" && echo 22'),
        ):
            tool = self.root / f"{name}-bin" / name
            tool.parent.mkdir()
            tool.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
            tool.chmod(0o700)
            self.tools[name] = str(tool)
        os.environ["EXPECTED"] = str(selected)
        installer.ensure_openclaw(self.args("--config", "link/../chosen.json"))
        self.assertEqual(os.environ["PATH"], "bin")
        self.assertEqual(os.environ[CONFIG], "stale.json")

    def test_invalid_config_stops_before_any_probe_or_write(self) -> None:
        original = {"chosen.json": b"{}", "chosen.json.bak": b"backup"}
        for name, content in original.items():
            (self.root / name).write_bytes(content)
        for value in ("", " \t", "bad\0name", "dir/", ".", "missing/../chosen.json"):
            with (
                self.subTest(value=value),
                patch.object(sys, "argv", [str(SCRIPT), "--config", value]),
                patch.object(subprocess, "run") as run,
            ):
                with self.assertRaisesRegex(SystemExit, "Invalid --config path"):
                    installer.main()
                run.assert_not_called()
                after = {p.name: p.read_bytes() for p in self.root.iterdir()}
                self.assertEqual(after, original)

    def test_required_probes_reject_failed_or_empty_versions(self) -> None:
        for flags, message in STAGES:
            for failure in (
                subprocess.CompletedProcess(VERSION, 1, "1.2", ""),
                subprocess.CompletedProcess(VERSION, 1, "", "broken launcher"),
                subprocess.CompletedProcess(VERSION, 0, "", "warning"),
                subprocess.CompletedProcess(VERSION, 0, " \n", ""),
                subprocess.TimeoutExpired(VERSION, 8),
            ):
                with (
                    self.subTest(flags=flags, failure=failure),
                    self.version_probe(self.root / "chosen.json", failure),
                    self.assertRaisesRegex(SystemExit, message),
                ):
                    self.run_stage("--config", "chosen.json", *flags)

    def test_config_only_skips_probes_and_preview_tolerates_failure(self) -> None:
        with patch.object(subprocess, "run") as run:
            args = self.args("--skip-install-openclaw", "--skip-gateway")
            installer.dependency_precheck(args)
            run.assert_not_called()
        failure = subprocess.CompletedProcess(VERSION, 1, "", "broken")
        with self.version_probe(self.root / ".openclaw" / "openclaw.json", failure):
            args = self.args("--skip-install-openclaw", "--dry-run")
            installer.dependency_precheck(args)


if __name__ == "__main__":
    unittest.main()
