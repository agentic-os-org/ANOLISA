# SPDX-License-Identifier: Apache-2.0
"""Regression tests for redacting --base-url userinfo in OpenClaw outputs.

Verifies that `validate_base_url()`, `anthropic_messages_url()`,
`preflight_hint()`, `preflight_model_call()`, `print_summary()`, and the CLI
entrypoint redact embedded URL userinfo (`user:pass@`) in stdout, stderr, and
error messages while preserving the unmodified `baseUrl` written to the private
`openclaw.json` config file and leaving non-credential `@` path/query/fragment
segments intact.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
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

USER = "gwuser"
SECRET = "s3cr3tpass"
CREDENTIALED_URL = f"https://{USER}:{SECRET}@gateway.example.invalid:8443/apps/anthropic"
REDACTED_URL = "https://***@gateway.example.invalid:8443/apps/anthropic"
REDACTED_ENDPOINT = "https://***@gateway.example.invalid:8443/apps/anthropic/v1/messages"


def _load_installer():
    spec = importlib.util.spec_from_file_location(
        "install_openclaw_base_url_redaction", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _metadata(base_url: str) -> dict[str, str]:
    return {
        "billing": "payg",
        "region": "china",
        "provider_id": "bailian",
        "api": "anthropic-messages",
        "base_url": base_url,
        "primary_model": "bailian/qwen3.6-plus",
        "model_id": "qwen3.6-plus",
        "api_key": "sk-test-placeholder",
        "api_key_url": "https://example.invalid/key",
        "model_catalog_url": "https://example.invalid/models",
    }


class OpenClawBaseUrlRedactionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.installer = _load_installer()

    def _assert_no_credentials(self, text: str) -> None:
        self.assertNotIn(USER, text)
        self.assertNotIn(SECRET, text)

    def test_validate_base_url_preserves_valid_value_and_redacts_errors(self) -> None:
        self.assertEqual(
            self.installer.validate_base_url(f"  {CREDENTIALED_URL}  "),
            CREDENTIALED_URL,
        )

        invalid_cases = (
            f"ftp://{USER}:{SECRET}@gateway.example.invalid/apps/anthropic",
            f"http://{USER}:{SECRET}@/apps/anthropic",
            f"http://{USER}:{SECRET}@:8080/apps/anthropic",
            f"https://{USER}[1]:{SECRET}@gateway.example.invalid/apps/anthropic",
            f"https://{USER}:{SECRET}@[::1/apps/anthropic",
            f"https://{USER}:{SECRET}@[::1]extra/apps/anthropic",
            f"https://{USER}:{SECRET}@[not-an-ipv6]/apps/anthropic",
            f"https://{USER}:{SECRET}@foo]bar/apps/anthropic",
            f"https://{USER}:{SECRET}@gateway.example.invalid:99999/apps/anthropic",
            f"https://{USER}:{SECRET}@gateway.example.invalid:notaport/apps/anthropic",
            f"https://{USER}:p@{SECRET}@gateway.example.invalid:99999/apps/anthropic",
        )
        for bad_url in invalid_cases:
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(SystemExit) as raised:
                    self.installer.validate_base_url(bad_url)
                msg = str(raised.exception)
                self._assert_no_credentials(msg)
                self.assertIn("//***@", msg)

    def test_anthropic_messages_url_redacts_userinfo_in_value_error(self) -> None:
        with self.assertRaises(ValueError) as raised:
            self.installer.anthropic_messages_url(
                f"ftp://{USER}:{SECRET}@gateway.example.invalid/apps/anthropic"
            )
        msg = str(raised.exception)
        self._assert_no_credentials(msg)
        self.assertIn("ftp://***@gateway.example.invalid/apps/anthropic", msg)

    def test_preflight_hint_redacts_userinfo_on_auth_errors(self) -> None:
        for status in (401, 403):
            with self.subTest(status=status):
                hint = self.installer.preflight_hint(status, _metadata(CREDENTIALED_URL))
                self._assert_no_credentials(hint)
                self.assertIn(REDACTED_URL, hint)

    def test_preflight_model_call_redacts_userinfo_on_success_http_and_transport_errors(
        self,
    ) -> None:
        args = argparse.Namespace(skip_preflight=False, preflight_timeout=5)
        metadata = _metadata(CREDENTIALED_URL)

        fake_resp = mock.MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.__exit__.return_value = False
        fake_resp.read.return_value = b"{}"
        out = io.StringIO()
        with (
            mock.patch.object(
                self.installer.urllib.request.OpenerDirector,
                "open",
                return_value=fake_resp,
            ),
            contextlib.redirect_stdout(out),
        ):
            self.installer.preflight_model_call(args, metadata)
        stdout_text = out.getvalue()
        self._assert_no_credentials(stdout_text)
        self.assertIn(f"endpoint={REDACTED_ENDPOINT}", stdout_text)

        http_err = urllib.error.HTTPError(
            f"{CREDENTIALED_URL}/v1/messages",
            401,
            "Unauthorized",
            hdrs=None,
            fp=io.BytesIO(b'{"error":{"message":"bad key"}}'),
        )
        out = io.StringIO()
        with (
            contextlib.closing(http_err),
            mock.patch.object(
                self.installer.urllib.request.OpenerDirector,
                "open",
                side_effect=http_err,
            ),
            contextlib.redirect_stdout(out),
            self.assertRaises(SystemExit) as raised,
        ):
            self.installer.preflight_model_call(args, metadata)
        combined = out.getvalue() + "\n" + str(raised.exception)
        self._assert_no_credentials(combined)
        self.assertIn(f"HTTP 401 from {REDACTED_ENDPOINT}", str(raised.exception))
        self.assertIn(REDACTED_URL, str(raised.exception))

        url_err = urllib.error.URLError(f"cannot reach {CREDENTIALED_URL}/v1/messages")
        out = io.StringIO()
        with (
            mock.patch.object(
                self.installer.urllib.request.OpenerDirector,
                "open",
                side_effect=url_err,
            ),
            contextlib.redirect_stdout(out),
            self.assertRaises(SystemExit) as raised,
        ):
            self.installer.preflight_model_call(args, metadata)
        combined = out.getvalue() + "\n" + str(raised.exception)
        self._assert_no_credentials(combined)
        self.assertIn(f"endpoint: {REDACTED_ENDPOINT}", str(raised.exception))
        self.assertIn(f"error: cannot reach {REDACTED_ENDPOINT}", str(raised.exception))

        bad_scheme_out = io.StringIO()
        with (
            contextlib.redirect_stdout(bad_scheme_out),
            self.assertRaises(SystemExit) as raised,
        ):
            self.installer.preflight_model_call(
                args, _metadata(f"ftp://{USER}:{SECRET}@gateway.example.invalid/apps")
            )
        combined = bad_scheme_out.getvalue() + "\n" + str(raised.exception)
        self._assert_no_credentials(combined)
        self.assertIn("ftp://***@gateway.example.invalid/apps", str(raised.exception))

    def test_print_summary_redacts_userinfo_and_preserves_non_userinfo_at_signs(
        self,
    ) -> None:
        with mock.patch.object(sys, "argv", [str(SCRIPT)]):
            args = self.installer.parse_args()

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.installer.print_summary(_metadata(CREDENTIALED_URL), args)
        text = out.getvalue()
        self._assert_no_credentials(text)
        self.assertIn(f"  baseUrl: {REDACTED_URL}\n", text)

        at_in_path = "https://gateway.example.invalid/@org/apps/anthropic?contact=a@b.invalid#team@v1"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.installer.print_summary(_metadata(at_in_path), args)
        self.assertIn(f"  baseUrl: {at_in_path}\n", out.getvalue())

    def test_cli_keeps_real_base_url_in_config_while_redacting_stdout_and_stderr(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="openclaw-baseurl-redact-") as td:
            root = Path(td)
            config_path = root / "openclaw.json"
            env = {
                "HOME": str(root),
                "PATH": os.defpath,
                "PYTHONUTF8": "1",
            }
            base_cmd = [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--config",
                str(config_path),
                "--api-key",
                "sk-test-placeholder",
                "--skip-install-openclaw",
                "--skip-gateway",
                "--skip-preflight",
            ]

            dry_run = subprocess.run(
                [*base_cmd, "--dry-run", "--base-url", CREDENTIALED_URL],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(dry_run.returncode, 0, dry_run.stdout + dry_run.stderr)
            self._assert_no_credentials(dry_run.stdout + dry_run.stderr)
            self.assertIn(f"  baseUrl: {REDACTED_URL}", dry_run.stdout)
            self.assertFalse(config_path.exists())

            ok_run = subprocess.run(
                [*base_cmd, "--base-url", CREDENTIALED_URL],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(ok_run.returncode, 0, ok_run.stdout + ok_run.stderr)
            self._assert_no_credentials(ok_run.stdout + ok_run.stderr)
            self.assertIn(f"  baseUrl: {REDACTED_URL}", ok_run.stdout)

            written = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                written["models"]["providers"]["bailian"]["baseUrl"],
                CREDENTIALED_URL,
            )

            bad_run = subprocess.run(
                [
                    *base_cmd,
                    "--base-url",
                    f"https://{USER}:{SECRET}@gateway.example.invalid:99999/apps/anthropic",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(bad_run.returncode, 1, bad_run.stdout + bad_run.stderr)
            self._assert_no_credentials(bad_run.stdout + bad_run.stderr)
            self.assertIn("//***@gateway.example.invalid:99999", bad_run.stderr)


if __name__ == "__main__":
    unittest.main()
