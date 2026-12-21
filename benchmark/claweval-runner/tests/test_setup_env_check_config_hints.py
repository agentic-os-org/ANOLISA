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

"""Repair hints from setup_env.py --check must keep an explicit --config."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

RUNNER_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = RUNNER_ROOT / "scripts" / "setup_env.py"


def _load_setup_env():
    spec = importlib.util.spec_from_file_location(
        "setup_env_check_config_hints", SCRIPT
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SetupEnvCheckConfigHintsTests(unittest.TestCase):
    def test_check_hints_keep_explicit_config_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "isolated profile" / "openclaw.json"
            config.parent.mkdir(parents=True)
            config.write_text(
                json.dumps(
                    {
                        "gateway": {
                            "port": 18789,
                            "auth": {"token": "fixture"},
                            "http": {"endpoints": {}},
                        },
                        "agents": {"list": [{"id": "claweval-fixture"}]},
                        "mcp": {"servers": {"claw-eval-fixture": {"command": "x"}}},
                    }
                ),
                encoding="utf-8",
            )
            (config.parent / "workspace-claweval-fixture").mkdir()

            claw_eval = root / "claw-eval"
            (claw_eval / "tasks" / "T001").mkdir(parents=True)
            (claw_eval / "pyproject.toml").write_text(
                "[project]\nname = 'fixture'\n", encoding="utf-8"
            )
            (claw_eval / "tasks" / "T001" / "task.yaml").write_text(
                "task_id: T001\n", encoding="utf-8"
            )
            (claw_eval / "config.yaml").write_text(
                "model:\n  api_key: k\n  base_url: u\n  model_id: m\n"
                "judge:\n  api_key: k\n  base_url: u\n  model_id: m\n",
                encoding="utf-8",
            )

            setup_env = _load_setup_env()
            preflight = types.ModuleType("ce_runner.preflight")
            preflight.check_openclaw_plugins = list
            preflight.check_docker = list
            ce_runner = types.ModuleType("ce_runner")
            ce_runner.preflight = preflight

            output = io.StringIO()
            with (
                patch.object(setup_env, "check_prerequisites", return_value=([], [])),
                patch.object(setup_env, "_scan_missing_fixtures", return_value={}),
                patch.object(setup_env, "CLAW_EVAL_DIR", claw_eval),
                patch.object(setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval / "tasks"),
                patch("importlib.import_module", return_value=object()),
                patch.object(shutil, "which", return_value="/usr/bin/fake"),
                patch.object(
                    subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        [], 0, stdout="", stderr=""
                    ),
                ),
                patch.object(
                    httpx, "get", return_value=types.SimpleNamespace(status_code=200)
                ),
                patch.dict(
                    sys.modules,
                    {"ce_runner": ce_runner, "ce_runner.preflight": preflight},
                ),
                contextlib.redirect_stdout(output),
                self.assertRaises(SystemExit) as raised,
            ):
                setup_env.run_check_mode(config_path=config)

            self.assertEqual(raised.exception.code, 1)
            text = output.getvalue()
            quoted = shlex.quote(str(config))
            self.assertIn(
                f"Fix: python scripts/configure_openclaw.py --config {quoted}",
                text,
            )
            self.assertIn(
                f"Fix: python scripts/check_openclaw_env.py --config {quoted} --fix",
                text,
            )
            self.assertIn(
                f"re-run: python scripts/setup_env.py --check --config {quoted}",
                text,
            )


if __name__ == "__main__":
    unittest.main()
