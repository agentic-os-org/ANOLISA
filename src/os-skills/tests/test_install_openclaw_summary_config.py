"""Validate copied model-check commands with a fake OpenClaw executable."""
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

INSTALLER = (
    Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"
)


@unittest.skipUnless(os.name == "posix" and Path("/bin/sh").is_file(), "POSIX shell required")
class OpenClawSummaryConfigTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("installer", INSTALLER)
        self.installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.installer)

    def simulate_check(self, config, inherited=""):
        with tempfile.TemporaryDirectory(prefix="claw-summary-") as tmp:
            root = Path(tmp)
            for directory in ("home", "bin", "tmp", "cache"):
                (root / directory).mkdir()
            fake = root / "bin" / "openclaw"
            fake.write_text(
                '#!/bin/sh\n[ "$*" = "models list" ] || exit 43\n'
                'printf "%s\\n" "${OPENCLAW_CONFIG_PATH:-DEFAULT}"\n',
                encoding="utf-8",
            )
            fake.chmod(0o755)
            env = {
                "HOME": str(root / "home"),
                "PATH": f"{root / 'bin'}:/usr/bin:/bin",
                "TMPDIR": str(root / "tmp"),
                "XDG_CACHE_HOME": str(root / "cache"),
            }
            if inherited:
                env["OPENCLAW_CONFIG_PATH"] = inherited
            flags = [] if config is None else ["--config", str(root / config)]
            metadata = {
                key: "synthetic" for key in (
                    "billing", "region", "provider_id", "api", "base_url",
                    "primary_model", "api_key_url", "model_catalog_url",
                )
            }
            output = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(sys, "argv", [str(INSTALLER), *flags]),
                contextlib.redirect_stdout(output),
            ):
                args = self.installer.parse_args()
                self.installer.print_summary(metadata, args)
                expected = self.installer.openclaw_env(args, base={})["OPENCLAW_CONFIG_PATH"]
            command = next(
                line.strip() for line in output.getvalue().splitlines()
                if line.endswith("openclaw models list")
            )
            result = subprocess.run(
                ["/bin/sh", "-c", command], cwd=root, env=env,
                capture_output=True, text=True, check=True, timeout=6,
            )
            self.assertFalse(
                (root / config).exists() if config else (root / "home" / ".openclaw").exists()
            )
            return command, result.stdout.strip(), expected

    def test_custom_config_command_carries_the_selected_path(self):
        for config, inherited in (("my config.json", ""), ("Pat's config.json", "fallback.json")):
            with self.subTest(config=config):
                _, actual, expected = self.simulate_check(config, inherited)
                self.assertEqual(actual, expected)

    def test_default_config_does_not_inherit_different_override(self):
        _, actual, expected = self.simulate_check(None, "other config.json")
        self.assertEqual(actual, expected)

    def test_default_example_stays_plain(self):
        command, actual, _ = self.simulate_check(None)
        self.assertEqual(command, "openclaw models list")
        self.assertEqual(actual, "DEFAULT")

    def test_gateway_checks_pin_selected_port_and_drop_stale_url(self):
        metadata = {
            key: "synthetic" for key in (
                "billing", "region", "provider_id", "api", "base_url",
                "primary_model", "api_key_url", "model_catalog_url",
            )
        }
        cases = (
            ([], "19137", ""),
            (["--skip-gateway"], "19138", "ws://127.0.0.1:19139"),
        )
        with tempfile.TemporaryDirectory(prefix="claw-summary-") as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            fake = root / "bin" / "openclaw"
            fake.write_text(
                '#!/bin/sh\nprintf "%s|%s\\n" "$OPENCLAW_GATEWAY_PORT" '
                '"${OPENCLAW_GATEWAY_URL:-}"\n',
                encoding="utf-8",
            )
            fake.chmod(0o755)
            env = {
                "HOME": str(root),
                "PATH": f"{root / 'bin'}:/usr/bin:/bin",
                "OPENCLAW_GATEWAY_PORT": "19138",
                "OPENCLAW_GATEWAY_URL": "ws://127.0.0.1:19139",
            }
            for extra, port, url in cases:
                with self.subTest(extra=extra):
                    output = io.StringIO()
                    argv = [
                        str(INSTALLER), "--gateway-port", "19137",
                        "--config", "test config.json",
                        "--dingtalk-client-id", "synthetic",
                        "--dingtalk-client-secret", "synthetic", *extra,
                    ]
                    with (
                        patch.dict(os.environ, {}, clear=True),
                        patch.object(sys, "argv", argv),
                        contextlib.redirect_stdout(output),
                    ):
                        args = self.installer.parse_args()
                        self.installer.print_summary(metadata, args)
                    commands = [
                        line.strip() for line in output.getvalue().splitlines()
                        if "openclaw agent " in line
                        or line.rstrip().endswith("openclaw gateway health")
                        or line.rstrip().endswith("openclaw status")
                        or line.rstrip().endswith("openclaw channels status --probe")
                    ]
                    self.assertEqual(len(commands), 4)
                    for command in commands:
                        result = subprocess.run(
                            ["/bin/sh", "-c", command], cwd=root, env=env,
                            capture_output=True, text=True, check=True, timeout=6,
                        )
                        self.assertEqual(result.stdout.strip(), f"{port}|{url}")

    def test_summary_prints_trimmed_provider_and_primary_model(self):
        output = io.StringIO()
        argv = [str(INSTALLER), "--api-key", "sk-test-placeholder", "--skip-preflight",
                "--provider-id", "  custom-provider  ", "--model-id", "  custom-provider/ qwen3.6-plus  ",
                "--extra-model", "  bailian/ glm-5  "]
        with patch.object(sys, "argv", argv):
            args = self.installer.parse_args()
            _, metadata = self.installer.build_config(args)
            with contextlib.redirect_stdout(output):
                self.installer.print_summary(metadata, args)
        text = output.getvalue()
        self.assertIn("  provider: custom-provider\n", text)
        self.assertIn("  primary: custom-provider/qwen3.6-plus\n", text)


if __name__ == "__main__":
    unittest.main()
