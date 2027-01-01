#!/usr/bin/env python3
"""Regression tests for OpenClaw provider and model ID validation.

Previously ``build_config()`` accepted whitespace-only ``--provider-id``,
slash-containing ``--provider-id``, and malformed ``--model-id`` /
``--extra-model`` values whose stripped model segment was empty or blank,
writing corrupt provider keys and primary references into ``openclaw.json``
or silently dropping invalid ``--extra-model`` entries via ``ordered_unique()``.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

SCRIPT = Path(__file__).resolve().parents[1] / "ai" / "install-openclaw" / "scripts" / "install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_model_ids", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _make_args(installer, *extra_argv):
    argv = ["install_openclaw.py", "--api-key", "sk-test-placeholder", "--skip-preflight", *extra_argv]
    with mock.patch.object(sys, "argv", argv):
        return installer.parse_args()


class OpenClawModelIdValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def test_rejects_whitespace_only_provider_id_before_api_key_lookup(self) -> None:
        for bad in ("   ", "\t\n"):
            with self.subTest(provider_id=bad):
                args = _make_args(self.installer, "--provider-id", bad)
                with mock.patch.object(self.installer, "resolve_api_key", side_effect=AssertionError("validation must run before resolve_api_key")):
                    with self.assertRaises(SystemExit) as ctx:
                        self.installer.build_config(args)
                self.assertIn("--provider-id", str(ctx.exception))
                self.assertIn("empty or whitespace-only", str(ctx.exception))

    def test_rejects_provider_id_containing_slash(self) -> None:
        for bad in ("bailian/custom", "a/b", "/", "custom/", "/custom"):
            with self.subTest(provider_id=bad):
                args = _make_args(self.installer, "--provider-id", bad)
                with self.assertRaises(SystemExit) as ctx:
                    self.installer.build_config(args)
                self.assertIn("--provider-id", str(ctx.exception))
                self.assertIn("'/'", str(ctx.exception))

    def test_rejects_empty_or_whitespace_model_segments(self) -> None:
        model_cases = ("   ", "\t", "/", " / ", "bailian/", "bailian/   ", "  bailian/  ")
        for flag, cases in (("--model-id", model_cases), ("--extra-model", ("", *model_cases))):
            for bad in cases:
                with self.subTest(flag=flag, value=bad):
                    args = _make_args(self.installer, flag, bad)
                    with self.assertRaises(SystemExit) as ctx:
                        self.installer.build_config(args)
                    self.assertIn(flag, str(ctx.exception))
                    self.assertIn("<provider>/<model>", str(ctx.exception))

    def test_rejects_non_string_identifiers(self) -> None:
        for attr, value, flag in (("provider_id", 123, "--provider-id"), ("model_id", 456, "--model-id"), ("extra_model", [None], "--extra-model")):
            with self.subTest(attr=attr, value=value):
                args = _make_args(self.installer)
                setattr(args, attr, value)
                with self.assertRaises(SystemExit) as ctx:
                    self.installer.build_config(args)
                self.assertIn(flag, str(ctx.exception))

    def test_strips_and_deduplicates_valid_identifiers(self) -> None:
        args = _make_args(
            self.installer,
            "--provider-id", "  custom-provider  ",
            "--model-id", "  custom-provider/ qwen3.6-plus  ",
            "--extra-model", "  bailian/ glm-5  ",
            "--extra-model", "  lab-x ",
            "--extra-model", "other/lab-x",
        )
        config, metadata = self.installer.build_config(args)
        self.assertEqual(metadata["provider_id"], "custom-provider")
        self.assertEqual(metadata["model_id"], "qwen3.6-plus")
        self.assertEqual(metadata["primary_model"], "custom-provider/qwen3.6-plus")
        provider = config["models"]["providers"]["custom-provider"]
        ids = [entry["id"] for entry in provider["models"]]
        self.assertEqual((ids.count("glm-5"), ids.count("lab-x")), (1, 1))
        self.assertEqual(provider["models"][0]["input"], ["text", "image"])
        self.assertIn("custom-provider/lab-x", config["agents"]["defaults"]["models"])

    def test_omitted_flags_use_billing_plan_defaults(self) -> None:
        for billing, expected_provider, expected_model in (
            ("payg", "bailian", "qwen3.6-plus"),
            ("coding", "bailian-coding-plan", "qwen3.6-plus"),
            ("token", "bailian-token-plan", "qwen3.6-plus"),
        ):
            with self.subTest(billing=billing):
                key = "sk-sp-test-placeholder" if billing == "coding" else "sk-test-placeholder"
                args = _make_args(self.installer, "--billing", billing, "--api-key", key)
                config, metadata = self.installer.build_config(args)
                self.assertEqual(metadata["provider_id"], expected_provider)
                self.assertEqual(metadata["model_id"], expected_model)
                self.assertIn(expected_provider, config["models"]["providers"])

    def test_rejects_control_characters_whitespace_and_empty_prefix_in_ids(self) -> None:
        for bad_provider in (
            "my provider", "bailian\nfoo", "bailian\rbar", "bailian\t1", "bailian\x00x", "\x1bbailian",
            "bailian\x80", "bailian\x9f", "bailian\x85", "\x85bailian",
            "bailian\udc80", "bailian\udc9f", "\udc85bailian",
        ):
            with self.subTest(flag="--provider-id", value=bad_provider):
                args = _make_args(self.installer, "--provider-id", bad_provider)
                with self.assertRaises(SystemExit) as ctx:
                    self.installer.build_config(args)
                self.assertIn("--provider-id", str(ctx.exception))
                self.assertIn("whitespace or control characters", str(ctx.exception))

        for flag in ("--model-id", "--extra-model"):
            for bad_model in (
                "qwen 3.6",
                "qwen\t3.6",
                "qwen\n3.6",
                "qwen\r3.6",
                "qwen\x003.6",
                "qwen\x7f3.6",
                "bailian\nfoo/qwen3.6-plus",
                "my provider/qwen3.6-plus",
                "qwen\x803.6",
                "qwen\x9f3.6",
                "qwen\x853.6",
                "qwen3.6\x85",
                "\x85qwen3.6",
                "qwen\udc803.6",
                "qwen3.6\udc9f",
            ):
                with self.subTest(flag=flag, value=bad_model):
                    args = _make_args(self.installer, flag, bad_model)
                    with self.assertRaises(SystemExit) as ctx:
                        self.installer.build_config(args)
                    self.assertIn(flag, str(ctx.exception))
                    self.assertIn("whitespace or control characters", str(ctx.exception))

            for empty_prefix in ("/qwen3.6-plus", "  / qwen3.6-plus"):
                with self.subTest(flag=flag, value=empty_prefix):
                    args = _make_args(self.installer, flag, empty_prefix)
                    with self.assertRaises(SystemExit) as ctx:
                        self.installer.build_config(args)
                    self.assertIn(flag, str(ctx.exception))
                    self.assertIn("provider prefix before '/' must not be empty", str(ctx.exception))

    def test_cli_rejects_malformed_ids_without_modifying_existing_config(self) -> None:
        with tempfile.TemporaryDirectory(prefix="openclaw-model-ids-") as tmp:
            config_path = Path(tmp) / "openclaw.json"
            original = '{"gateway": {"mode": "local"}}\n'
            config_path.write_text(original, encoding="utf-8")
            env = {"HOME": tmp, "PATH": os.defpath, "PYTHONUTF8": "1"}
            for flags in (("--provider-id", "bailian/bad"), ("--model-id", "bailian/   "), ("--extra-model", "")):
                with self.subTest(flags=flags):
                    cmd = [sys.executable, "-B", str(SCRIPT), "--config", str(config_path), "--api-key", "sk-test-placeholder", "--skip-preflight", "--skip-install-openclaw", "--skip-gateway", *flags]
                    result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn(flags[0], result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(config_path.read_text(encoding="utf-8"), original)
                    self.assertFalse(config_path.with_name("openclaw.json.bak").exists())

    def test_preserves_namespaced_model_ids_without_double_stripping(self) -> None:
        args = _make_args(
            self.installer,
            "--provider-id", "openrouter",
            "--model-id", "openrouter/anthropic/claude-sonnet-4",
            "--extra-model", "openrouter/Qwen/Qwen3-Coder",
        )
        config, metadata = self.installer.build_config(args)
        self.assertEqual(metadata["provider_id"], "openrouter")
        self.assertEqual(metadata["model_id"], "anthropic/claude-sonnet-4")
        self.assertEqual(
            metadata["primary_model"], "openrouter/anthropic/claude-sonnet-4"
        )
        self.assertEqual(
            config["agents"]["defaults"]["model"]["primary"],
            "openrouter/anthropic/claude-sonnet-4",
        )
        provider_models = config["models"]["providers"]["openrouter"]["models"]
        provider_ids = [entry["id"] for entry in provider_models]
        self.assertEqual(provider_ids[0], "anthropic/claude-sonnet-4")
        self.assertEqual(provider_ids[1], "Qwen/Qwen3-Coder")
        self.assertEqual(
            {f"openrouter/{model_id}" for model_id in provider_ids},
            set(config["agents"]["defaults"]["models"]),
        )

    def test_namespaced_model_does_not_collide_with_builtin_defaults_or_bypass_bounds(
        self,
    ) -> None:
        bad_args = _make_args(
            self.installer,
            "--model-id", "bailian/org/qwen3.6-plus",
            "--context-window", "4096",
            "--max-tokens", "8192",
        )
        with self.assertRaises(SystemExit) as ctx:
            self.installer.build_config(bad_args)
        self.assertIn("org/qwen3.6-plus", str(ctx.exception))
        self.assertIn("--max-tokens (8192)", str(ctx.exception))

        ok_args = _make_args(
            self.installer,
            "--model-id", "bailian/org/qwen3.6-plus",
            "--context-window", "8192",
            "--max-tokens", "4096",
        )
        config, metadata = self.installer.build_config(ok_args)
        self.assertEqual(metadata["model_id"], "org/qwen3.6-plus")
        provider_models = config["models"]["providers"]["bailian"]["models"]
        ids = [entry["id"] for entry in provider_models]
        self.assertEqual(ids[0], "org/qwen3.6-plus")
        self.assertEqual(ids.count("qwen3.6-plus"), 1)
        self.assertEqual(provider_models[0]["contextWindow"], 8192)
        self.assertEqual(provider_models[0]["maxTokens"], 4096)

        trailing_args = _make_args(self.installer, "--model-id", "bailian/org/")
        trailing_config, trailing_meta = self.installer.build_config(trailing_args)
        self.assertEqual(trailing_meta["model_id"], "org/")
        self.assertEqual(
            trailing_config["models"]["providers"]["bailian"]["models"][0]["id"],
            "org/",
        )


if __name__ == "__main__":
    unittest.main()
