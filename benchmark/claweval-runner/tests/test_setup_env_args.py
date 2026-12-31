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

"""CLI argument handling for ``scripts/setup_env.py``.

Regression: the script matched flags with ``"--check" in sys.argv``, so a typo
such as ``--chek`` fell through to the full setup path, which rewrites the
host's OpenClaw config, installs global npm packages and builds Docker images
while the caller believed it had asked for a read-only check.
"""

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup_env.py"


def _load_setup_env(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SetupEnvArgsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.empty_bin = self.root / "bin"
        self.empty_bin.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()

    def run_setup(
        self, *args: str, extra_env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": str(self.empty_bin),
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if os.environ.get("SYSTEMROOT"):
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )

    def test_unknown_flag_is_rejected_before_setup_runs(self):
        result = self.run_setup("--chek")
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 2, output)
        self.assertIn("unrecognized arguments: --chek", output)
        self.assertNotIn("Checking prerequisites", output)

    def test_check_flag_still_reaches_the_read_only_path(self):
        result = self.run_setup("--check")
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 1, output)
        self.assertIn("Checking prerequisites", output)

    def test_help_prints_usage(self):
        result = self.run_setup("--help")
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 0, output)
        self.assertIn("Usage:", output)

    def test_startup_succeeds_with_only_home_env_set(self):
        env = {
            "PATH": str(self.empty_bin),
            "HOME": str(self.home),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if os.environ.get("SYSTEMROOT"):
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

        help_result = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        help_output = help_result.stdout + help_result.stderr
        self.assertEqual(help_result.returncode, 0, help_output)
        self.assertIn("Usage:", help_output)

        check_result = subprocess.run(
            [sys.executable, str(SCRIPT), "--check"],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        check_output = check_result.stdout + check_result.stderr
        self.assertEqual(check_result.returncode, 1, check_output)
        self.assertIn("Checking prerequisites", check_output)

    def test_blank_config_flag_is_rejected_before_setup_or_check_runs(self):
        default_cfg = self.home / ".openclaw" / "openclaw.json"
        default_cfg.parent.mkdir(parents=True)
        original = '{"gateway": {"port": 18789}}\n'
        default_cfg.write_text(original, encoding="utf-8")

        env_cfg = self.root / "env-openclaw.json"
        env_cfg.write_text(original, encoding="utf-8")

        cases = (
            (("--config", ""), "--config must not be empty"),
            (("--config", "   "), "--config must not be empty"),
            (("--config=",), "--config must not be empty"),
            (("-c", ""), "--config must not be empty"),
            (("-c", "\t "), "control characters"),
            (("--check", "--config", ""), "--config must not be empty"),
            (("--check", "--config", "   "), "--config must not be empty"),
            (("--check", "-c", ""), "--config must not be empty"),
        )
        for cli_args, expected_msg in cases:
            with self.subTest(args=cli_args):
                result = self.run_setup(
                    *cli_args,
                    extra_env={"OPENCLAW_CONFIG": str(env_cfg)},
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 2, output)
                self.assertIn(expected_msg, output)
                self.assertNotIn("Checking prerequisites", output)
                self.assertEqual(default_cfg.read_text(encoding="utf-8"), original)
                self.assertEqual(env_cfg.read_text(encoding="utf-8"), original)

    def test_parse_cli_args_rejects_nul_and_preserves_nonblank_spaces(self):
        setup_env = _load_setup_env("setup_env_args_validation")
        spaced = f"  {self.root / 'profile dir' / 'openclaw.json'}  "
        parsed = setup_env.parse_cli_args(["--config", spaced])
        self.assertEqual(parsed.config, spaced)

        with self.assertRaises(SystemExit) as nul_exc:
            setup_env.parse_cli_args(["--config", "bad\x00openclaw.json"])
        self.assertEqual(nul_exc.exception.code, 2)

    def test_resolve_openclaw_config_path_rejects_explicit_blank_or_nul(self):
        setup_env = _load_setup_env("setup_env_resolve_validation")
        for bad in ("", "   "):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "--config must not be empty"):
                    setup_env.resolve_openclaw_config_path(bad)

        with self.assertRaisesRegex(ValueError, "control characters"):
            setup_env.resolve_openclaw_config_path("\t\n")

        with self.assertRaisesRegex(ValueError, "NUL"):
            setup_env.resolve_openclaw_config_path("bad\x00path.json")

        spaced = str(self.root / "state " / "openclaw.json")
        self.assertEqual(setup_env.resolve_openclaw_config_path(spaced), Path(spaced))

    def test_unavailable_or_blank_home_rejected_before_setup_or_check(self):
        for home_val in ("", "   "):
            for cli_args in ((), ("--check",), ("--config", "~/openclaw.json")):
                with self.subTest(home=home_val, args=cli_args):
                    res = self.run_setup(*cli_args, extra_env={"HOME": home_val, "USERPROFILE": home_val})
                    out = res.stdout + res.stderr
                    self.assertEqual(res.returncode, 2, out)
                    self.assertIn("home directory is unavailable or blank", out)
                    self.assertNotIn("Checking prerequisites", out)

        res_ok = self.run_setup(
            "--check", "--config", str(self.root / "explicit-openclaw.json"),
            extra_env={"HOME": "", "USERPROFILE": ""},
        )
        self.assertIn("Checking prerequisites", res_ok.stdout + res_ok.stderr)

    def test_literal_dot_tilde_and_spaced_env_and_directory_config(self):
        setup_env = _load_setup_env("setup_env_dot_tilde")
        work_dir = self.root / "work"
        work_dir.mkdir()
        old_cwd, old_env = os.getcwd(), os.environ.copy()
        try:
            os.chdir(work_dir)
            os.environ.update({"HOME": str(self.home), "USERPROFILE": str(self.home)})
            resolved = setup_env.resolve_openclaw_config_path("./~/openclaw.json")
            self.assertEqual(resolved.resolve(), (work_dir / "~" / "openclaw.json").resolve())
            self.assertEqual(setup_env.resolve_openclaw_config_path(resolved), resolved)
            self.assertEqual(setup_env._gateway_env(resolved)["OPENCLAW_CONFIG"], str(resolved))
            spaced_env = f" {self.root / 'env dir' / 'openclaw.json'} "
            os.environ["OPENCLAW_CONFIG"] = spaced_env
            self.assertEqual(setup_env.resolve_openclaw_config_path(), Path(spaced_env))
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)

        cfg_dir = self.root / "not-a-file"
        cfg_dir.mkdir()
        res = self.run_setup("--config", str(cfg_dir))
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("directory", res.stdout + res.stderr)
        self.assertNotIn("Checking prerequisites", res.stdout + res.stderr)


if __name__ == "__main__":
    unittest.main()
