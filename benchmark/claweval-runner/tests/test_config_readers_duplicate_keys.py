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

"""Regression tests for repeated YAML keys in read-only config readers."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType
from unittest import mock

import yaml

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
SECRET = "fixture-secret-key"

DUPLICATES = {
    "judge-section": (
        "judge:\n"
        "  api_key: sk-first\n"
        "  base_url: https://first.example/v1\n"
        "  model_id: judge-first\n"
        "judge:\n"
        "  api_key: sk-second\n"
        "  base_url: https://second.example/v1\n"
        "  model_id: judge-second\n",
        5,
        1,
        1,
    ),
    "role-field": (
        "judge:\n"
        "  api_key: sk-1\n"
        "  api_key: sk-2\n",
        3,
        3,
        2,
    ),
    "unrelated-secret": (
        f"other:\n  {SECRET}: a\n  {SECRET}: b\n",
        3,
        3,
        2,
    ),
    "quoted-and-plain": (
        'other:\n  key: 1\n  "key": 2\n',
        3,
        3,
        2,
    ),
    "same-number": (
        "other:\n  1: a\n  0x1: b\n",
        3,
        3,
        2,
    ),
    "equals-sign": (
        "other:\n  =: a\n  '=': b\n",
        3,
        3,
        2,
    ),
    "beside-merge": (
        "base: &b {api_key: sk-base}\n"
        "judge:\n"
        "  <<: *b\n"
        "  api_key: sk-1\n"
        "  api_key: sk-2\n",
        5,
        3,
        4,
    ),
}

MERGE_OVERRIDE_CONFIG = (
    "base: &base\n"
    "  api_key: sk-base\n"
    "  base_url: https://base.example/v1\n"
    "  model_id: base-model\n"
    "model: *base\n"
    "judge:\n"
    "  <<: *base\n"
    "  model_id: judge-override\n"
)


def _load_script(name: str) -> ModuleType:
    scripts_str = str(SCRIPTS_DIR)
    if scripts_str not in sys.path:
        sys.path.insert(0, scripts_str)
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"test_dup_yaml_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestConfigReadersDuplicateKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.check_api_key = _load_script("check_api_key")
        cls.check_judge_multimodal = _load_script("check_judge_multimodal")
        cls.setup_env = _load_script("setup_env")

    def test_check_api_key_rejects_duplicate_keys(self) -> None:
        for name, (content, line, col, first) in DUPLICATES.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as td:
                cfg = Path(td) / "config.yaml"
                cfg.write_text(content, encoding="utf-8")
                with self.assertRaises(yaml.YAMLError) as raised:
                    self.check_api_key.collect_targets_from_config(cfg)
                msg = str(raised.exception)
                self.assertIn(
                    f"duplicate key at line {line}, column {col} (first used at line {first})",
                    msg,
                )
                self.assertNotIn(SECRET, msg)

                stderr = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                    rc = self.check_api_key.main(["--config", str(cfg)])
                self.assertEqual(rc, 2)
                self.assertIn(f"duplicate key at line {line}, column {col}", stderr.getvalue())
                self.assertNotIn(SECRET, stderr.getvalue())

    def test_check_api_key_accepts_anchors_aliases_and_merge_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.yaml"
            cfg.write_text(MERGE_OVERRIDE_CONFIG, encoding="utf-8")
            targets = self.check_api_key.collect_targets_from_config(cfg)
            self.assertEqual(
                targets,
                [
                    {
                        "role": "model",
                        "api_key": "sk-base",
                        "base_url": "https://base.example/v1",
                        "model_id": "base-model",
                    },
                    {
                        "role": "judge",
                        "api_key": "sk-base",
                        "base_url": "https://base.example/v1",
                        "model_id": "judge-override",
                    },
                ],
            )

    def test_check_judge_multimodal_rejects_duplicate_keys(self) -> None:
        for name, (content, line, col, first) in DUPLICATES.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as td:
                cfg = Path(td) / "config.yaml"
                cfg.write_text(content, encoding="utf-8")
                stdout = io.StringIO()
                with redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        self.check_judge_multimodal._load_config_yaml(str(cfg))
                self.assertEqual(raised.exception.code, 1)
                output = stdout.getvalue()
                self.assertIn(
                    f"duplicate key at line {line}, column {col} (first used at line {first})",
                    output,
                )
                self.assertNotIn(SECRET, output)

    def test_check_judge_multimodal_accepts_anchors_aliases_and_merge_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.yaml"
            cfg.write_text(MERGE_OVERRIDE_CONFIG, encoding="utf-8")
            loaded = self.check_judge_multimodal._load_config_yaml(str(cfg))
            self.assertEqual(
                loaded,
                {
                    "model": "judge-override",
                    "base_url": "https://base.example/v1",
                    "api_key": "sk-base",
                },
            )

    def test_setup_env_load_unique_yaml_rejects_duplicates_and_allows_merge(self) -> None:
        for name, (content, line, col, first) in DUPLICATES.items():
            with self.subTest(case=name):
                with self.assertRaises(yaml.YAMLError) as raised:
                    self.setup_env._load_unique_yaml(io.StringIO(content), yaml)
                msg = str(raised.exception)
                self.assertIn(
                    f"duplicate key at line {line}, column {col} (first used at line {first})",
                    msg,
                )
                self.assertNotIn(SECRET, msg)

        loaded = self.setup_env._load_unique_yaml(io.StringIO(MERGE_OVERRIDE_CONFIG), yaml)
        self.assertEqual(loaded, yaml.safe_load(MERGE_OVERRIDE_CONFIG))

    def _run_setup_check_with_config(self, yaml_text: str) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            claw_eval_dir = root / "claw-eval"
            (claw_eval_dir / "tasks" / "t1").mkdir(parents=True)
            (claw_eval_dir / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
            (claw_eval_dir / "tasks" / "t1" / "task.yaml").write_text("id: t1\n", encoding="utf-8")
            (claw_eval_dir / "config.yaml").write_text(yaml_text, encoding="utf-8")

            oc_cfg = root / "openclaw.json"
            oc_cfg.write_text(
                json.dumps(
                    {
                        "gateway": {
                            "port": 18789,
                            "auth": {"token": "tok"},
                            "http": {"endpoints": {"chatCompletions": {"enabled": True}}},
                        }
                    }
                ),
                encoding="utf-8",
            )

            stdout = io.StringIO()
            with (
                mock.patch.object(self.setup_env, "CLAW_EVAL_DIR", claw_eval_dir),
                mock.patch.object(self.setup_env, "CLAW_EVAL_TASKS_DIR", claw_eval_dir / "tasks"),
                mock.patch.object(self.setup_env, "check_prerequisites", return_value=([], [])),
                mock.patch.object(self.setup_env, "_scan_missing_fixtures", return_value={}),
                mock.patch.object(self.setup_env.shutil, "which", return_value="/usr/bin/tool"),
                mock.patch.object(
                    self.setup_env.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=0, stdout="", stderr=""),
                ),
                redirect_stdout(stdout),
                redirect_stderr(io.StringIO()),
            ):
                try:
                    self.setup_env.run_check_mode(config_path=oc_cfg)
                    rc = 0
                except SystemExit as exc:
                    rc = exc.code if isinstance(exc.code, int) else 1
            return rc, stdout.getvalue()

    def test_setup_env_check_mode_reports_duplicate_key_error(self) -> None:
        content, line, col, first = DUPLICATES["judge-section"]
        rc, output = self._run_setup_check_with_config(content)
        self.assertEqual(rc, 1)
        self.assertIn(
            f"duplicate key at line {line}, column {col} (first used at line {first})",
            output,
        )
        self.assertNotIn("Model + judge config complete", output)

        secret_content, _, _, _ = DUPLICATES["unrelated-secret"]
        rc_secret, output_secret = self._run_setup_check_with_config(secret_content)
        self.assertEqual(rc_secret, 1)
        self.assertIn("duplicate key at line 3, column 3 (first used at line 2)", output_secret)
        self.assertNotIn(SECRET, output_secret)

    def test_setup_env_check_mode_accepts_merge_override_config(self) -> None:
        _rc, output = self._run_setup_check_with_config(MERGE_OVERRIDE_CONFIG)
        self.assertIn("Model + judge config complete", output)
        self.assertNotIn("duplicate key", output)


if __name__ == "__main__":
    unittest.main()
