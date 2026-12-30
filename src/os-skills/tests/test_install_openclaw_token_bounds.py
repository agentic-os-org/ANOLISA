#!/usr/bin/env python3
"""Regression tests for OpenClaw --context-window and --max-tokens bounds.

Verifies that `validate_positive_int`, `build_config`, `build_model`, and the
installer CLI reject non-positive or boolean token limits, reject custom models
whose `--max-tokens` exceeds `--context-window`, and keep built-in catalog
models in `MODEL_DEFAULTS` unaffected by CLI fallback flags.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_token_bounds_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawModelTokenBounds(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="openclaw-token-bounds-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_path = self.root / "openclaw.json"
        self.backup_path = self.config_path.with_name("openclaw.json.bak")

    def _parse_args(self, *extra_argv):
        argv = ["install_openclaw.py", "--api-key", "test-placeholder-key", "--skip-preflight", *extra_argv]
        with patch.object(sys, "argv", argv), patch.dict(os.environ, {}, clear=True):
            return self.installer.parse_args()

    def _models_by_id(self, config, provider="bailian"):
        return {entry["id"]: entry for entry in config["models"]["providers"][provider]["models"]}

    def _run_cli(self, *extra_argv):
        cmd = [
            sys.executable, "-B", str(SCRIPT), "--config", str(self.config_path),
            "--api-key", "test-placeholder-key", "--skip-preflight",
            "--skip-install-openclaw", "--skip-gateway", *extra_argv,
        ]
        env = {"HOME": str(self.root), "PATH": os.defpath, "PYTHONUTF8": "1"}
        return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False, timeout=30)

    def test_validate_positive_int_accepts_positive_and_rejects_invalid_values(self) -> None:
        for valid in (1, 1024, 65536, 1000000):
            self.assertEqual(self.installer.validate_positive_int(valid, "--context-window"), valid)
        for bad_value in (0, -1, -65536, True, False, None, "32768", 32768.0):
            for flag in ("--context-window", "--max-tokens"):
                with self.subTest(flag=flag, bad_value=bad_value), self.assertRaises(SystemExit) as raised:
                    self.installer.validate_positive_int(bad_value, flag)
                msg = str(raised.exception)
                self.assertTrue(flag in msg and "positive integer" in msg and repr(bad_value) in msg)

    def test_build_config_rejects_non_positive_and_boolean_limits_across_plans(self) -> None:
        cli_cases = (
            (["--context-window", "0"], "--context-window"), (["--context-window", "-1"], "--context-window"),
            (["--context-window", "-32768"], "--context-window"), (["--max-tokens", "0"], "--max-tokens"),
            (["--max-tokens", "-1"], "--max-tokens"), (["--max-tokens", "-4096"], "--max-tokens"),
        )
        for billing in ("payg", "coding", "token"):
            for extra_flags, expected_flag in cli_cases:
                with self.subTest(billing=billing, extra_flags=extra_flags), patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as raised:
                    self.installer.build_config(self._parse_args("--billing", billing, *extra_flags))
                self.assertTrue(expected_flag in str(raised.exception) and "positive integer" in str(raised.exception))
        for attr, flag in (("context_window", "--context-window"), ("max_tokens", "--max-tokens")):
            for bad_value in (True, False, None, "4096"):
                args = self._parse_args()
                setattr(args, attr, bad_value)
                with self.subTest(attr=attr, bad_value=bad_value), patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as raised:
                    self.installer.build_config(args)
                self.assertIn(flag, str(raised.exception))

    def test_build_model_validates_custom_models_and_keeps_builtins_unaffected(self) -> None:
        small_window_args = SimpleNamespace(context_window=32768, max_tokens=65536, reasoning=False)
        for builtin_ref in ("qwen3.6-plus", "bailian/qwen3.6-plus", "MiniMax-M2.5", "glm-5"):
            expected = self.installer.MODEL_DEFAULTS[self.installer.strip_provider_prefix(builtin_ref)]
            built = self.installer.build_model(builtin_ref, small_window_args)
            self.assertEqual((built["contextWindow"], built["maxTokens"]), (expected["contextWindow"], expected["maxTokens"]))
        for custom_ref in ("custom-lab", "bailian/custom-lab"):
            with self.subTest(custom_ref=custom_ref), self.assertRaises(SystemExit) as raised:
                self.installer.build_model(custom_ref, small_window_args)
            message = str(raised.exception)
            self.assertTrue("custom-lab" in message and "--max-tokens (65536)" in message and "--context-window (32768)" in message)
        for bad_ctx, bad_max, expected_flag in (
            (0, 1024, "--context-window"), (-8, 1024, "--context-window"), (True, 1024, "--context-window"),
            (32768, 0, "--max-tokens"), (32768, -1, "--max-tokens"), (32768, False, "--max-tokens"),
        ):
            with self.subTest(bad_ctx=bad_ctx, bad_max=bad_max), self.assertRaises(SystemExit) as raised:
                self.installer.build_model("custom-direct", SimpleNamespace(context_window=bad_ctx, max_tokens=bad_max, reasoning=False))
            self.assertIn(expected_flag, str(raised.exception))
        for ctx, max_tok in ((1, 1), (32768, 32768), (32768, 8192)):
            built = self.installer.build_model("bailian/custom-ok", SimpleNamespace(context_window=ctx, max_tokens=max_tok, reasoning=True))
            self.assertEqual((built["id"], built["contextWindow"], built["maxTokens"], built["reasoning"]), ("custom-ok", ctx, max_tok, True))

    def test_build_config_custom_models_enforce_max_tokens_le_context_window(self) -> None:
        for billing, provider in (("payg", "bailian"), ("coding", "bailian-coding-plan"), ("token", "bailian-token-plan")):
            with patch.dict(os.environ, {}, clear=True):
                config, _metadata = self.installer.build_config(self._parse_args("--billing", billing, "--context-window", "32768"))
            models = self._models_by_id(config, provider=provider)
            self.assertEqual((models["qwen3.6-plus"]["contextWindow"], models["qwen3.6-plus"]["maxTokens"]), (1000000, 65536))
        for flags in (
            ("--model-id", "custom-primary", "--context-window", "32768"),
            ("--model-id", "bailian/custom-primary", "--context-window", "8192", "--max-tokens", "8193"),
            ("--extra-model", "custom-extra", "--context-window", "32768"),
            ("--extra-model", "bailian/custom-extra", "--context-window", "16384", "--max-tokens", "32768"),
        ):
            with self.subTest(flags=flags), patch.dict(os.environ, {}, clear=True), self.assertRaises(SystemExit) as raised:
                self.installer.build_config(self._parse_args(*flags))
            self.assertTrue("--max-tokens" in str(raised.exception) and "--context-window" in str(raised.exception))
        ok_args = self._parse_args("--model-id", "custom-primary", "--extra-model", "bailian/custom-extra", "--context-window", "32768", "--max-tokens", "16384")
        with patch.dict(os.environ, {}, clear=True):
            config, _metadata = self.installer.build_config(ok_args)
        models = self._models_by_id(config)
        self.assertEqual((models["custom-primary"]["contextWindow"], models["custom-primary"]["maxTokens"]), (32768, 16384))
        self.assertEqual((models["custom-extra"]["contextWindow"], models["custom-extra"]["maxTokens"]), (32768, 16384))
        self.assertEqual((models["qwen3.6-plus"]["contextWindow"], models["qwen3.6-plus"]["maxTokens"]), (1000000, 65536))

    def test_cli_rejects_invalid_token_bounds_and_writes_valid_custom_and_builtin_configs(self) -> None:
        original = '{"gateway": {"port": 18789}}\n'
        self.config_path.write_text(original, encoding="utf-8")
        for extra_flags, expected_text in (
            (("--context-window", "0"), "--context-window"), (("--max-tokens", "-1"), "--max-tokens"),
            (("--model-id", "custom-cli", "--context-window", "32768"), "--max-tokens"),
        ):
            with self.subTest(extra_flags=extra_flags):
                result = self._run_cli(*extra_flags)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected_text, result.stderr)
                self.assertEqual(self.config_path.read_text(encoding="utf-8"), original)
                self.assertFalse(self.backup_path.exists())
        for extra_flags, expected_model, expected_bounds in (
            (("--context-window", "32768"), "qwen3.6-plus", (1000000, 65536)),
            (("--model-id", "custom-cli", "--context-window", "32768", "--max-tokens", "8192"), "custom-cli", (32768, 8192)),
        ):
            result = self._run_cli(*extra_flags)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            models = self._models_by_id(json.loads(self.config_path.read_text(encoding="utf-8")))
            self.assertEqual((models[expected_model]["contextWindow"], models[expected_model]["maxTokens"]), expected_bounds)
            self.assertEqual(models["qwen3.6-plus"]["contextWindow"], 1000000)


if __name__ == "__main__":
    unittest.main()
