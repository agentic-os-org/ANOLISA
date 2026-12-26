#!/usr/bin/env python3
"""Regression tests for OpenClaw --base-url whitespace stripping and validation.

Verifies `validate_base_url`, `resolve_base_url`, `build_config`, and the CLI
entrypoint strip surrounding whitespace from valid `http://`/`https://` URLs
and reject blank, control-character, non-HTTP(S), hostless, malformed-IPv6,
and invalid-port overrides before preflight or writing `openclaw.json`.
"""

from __future__ import annotations

import contextlib, importlib.util, io, json, os, subprocess, sys, tempfile, unittest, urllib.error
from pathlib import Path
from unittest.mock import patch

sys.dont_write_bytecode = True
SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-openclaw/scripts/install_openclaw.py"


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_openclaw_base_url_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestOpenClawBaseUrlValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ioc = _load_installer()

    def _parse_args(self, *extra_argv: str):
        with patch.object(sys, "argv", ["install_openclaw.py", *extra_argv]):
            return self.ioc.parse_args()

    def test_validate_base_url_trims_edges_and_preserves_valid_http_urls(self) -> None:
        valid_cases = (
            ("https://dashscope.aliyuncs.com/apps/anthropic", "https://dashscope.aliyuncs.com/apps/anthropic"),
            ("  https://dashscope.aliyuncs.com/apps/anthropic \r\n\t ", "https://dashscope.aliyuncs.com/apps/anthropic"),
            ("\u00a0http://127.0.0.1:8080/proxy/?region=sg#docs\u00a0", "http://127.0.0.1:8080/proxy/?region=sg#docs"),
            ("  HTTP://localhost:8080/v1  ", "HTTP://localhost:8080/v1"),
            (" https://[::1]:8443/apps/anthropic ", "https://[::1]:8443/apps/anthropic"),
            ("http://[2001:db8::1]/apps/anthropic", "http://[2001:db8::1]/apps/anthropic"),
            ("https://proxy.example.invalid:8443/apps/anthropic", "https://proxy.example.invalid:8443/apps/anthropic"),
        )
        for raw, expected in valid_cases:
            with self.subTest(raw=raw):
                self.assertEqual(self.ioc.validate_base_url(raw), expected)

    def test_validate_base_url_rejects_non_string_blank_and_control_chars(self) -> None:
        for bad_type in (None, 123, ["https://example.invalid"]):
            with self.subTest(bad_type=bad_type), self.assertRaises(SystemExit) as raised:
                self.ioc.validate_base_url(bad_type, flag="--custom-url")
            self.assertTrue("--custom-url" in str(raised.exception) and "expected a non-empty http:// or https:// URL" in str(raised.exception))
        for blank in ("", "   ", "\t\r\n", "\u00a0"):
            with self.subTest(blank=blank), self.assertRaises(SystemExit) as raised:
                self.ioc.validate_base_url(blank)
            self.assertTrue("--base-url" in str(raised.exception) and "empty or whitespace-only" in str(raised.exception))
        bad_char_cases = (
            "https://example.invalid/apps anthropic", "https://example.invalid/apps\tanthropic", "https://example.invalid/apps\nanthropic",
            "https://example.invalid/apps\r\nanthropic", "https://example.invalid/apps\ranthropic", "https://example.invalid/apps\u00a0anthropic",
            "https://example.invalid/apps\x00anthropic", "\x00https://example.invalid/apps/anthropic", "https://example.invalid/apps/anthropic\x00",
            "https://example.invalid/apps\x1banthropic", "https://example.invalid/apps/anthropic\x7f", "  \x00  ",
            "https://example.invalid/apps\x80anthropic", "https://example.invalid/apps\x9fanthropic",
            "https://example.invalid/apps\x85anthropic", "https://example.invalid/apps\udc80anthropic",
            "https://example.invalid/apps\udc9fanthropic",
        )
        for bad_chars in bad_char_cases:
            with self.subTest(bad_chars=bad_chars), self.assertRaises(SystemExit) as raised:
                self.ioc.validate_base_url(bad_chars)
            self.assertTrue("--base-url" in str(raised.exception) and "internal whitespace or control characters" in str(raised.exception))

    def test_validate_base_url_rejects_non_http_hostless_ipv6_and_port_errors(self) -> None:
        scheme_or_host_cases = (
            "file:///etc/passwd", "ftp://127.0.0.1/apps/anthropic", "javascript:alert(1)",
            "ws://127.0.0.1:8080/apps/anthropic", "example.invalid/apps/anthropic", "//example.invalid/apps/anthropic",
            "http://", "https:///apps/anthropic", "http://:8080/apps/anthropic",
            "http://user@/apps/anthropic", "http://user@:8080/apps/anthropic",
        )
        for bad_url in scheme_or_host_cases:
            with self.subTest(bad_url=bad_url), self.assertRaises(SystemExit) as raised:
                self.ioc.validate_base_url(bad_url)
            self.assertTrue("--base-url" in str(raised.exception) and "http:// or https:// with a non-empty host" in str(raised.exception))
        parse_or_port_cases = (
            "http://[::1/apps/anthropic", "http://[::1]extra/apps/anthropic", "http://[]/apps/anthropic",
            "http://[not-an-ipv6]/apps/anthropic", "http://[127.0.0.1]/apps/anthropic",
            "http://foo]bar/apps/anthropic", "http://foo[bar/apps/anthropic",
            "http://u[1]@127.0.0.1/apps/anthropic", "http://u]1@127.0.0.1/apps/anthropic",
            "http://127.0.0.1:notaport/apps/anthropic", "http://127.0.0.1:65536/apps/anthropic",
            "http://127.0.0.1:-1/apps/anthropic", "http://127.0.0.1:80:80/apps/anthropic",
            "http://[::1]:99999/apps/anthropic",
        )
        for bad_url in parse_or_port_cases:
            with self.subTest(bad_url=bad_url), self.assertRaises(SystemExit) as raised:
                self.ioc.validate_base_url(bad_url)
            msg = str(raised.exception)
            self.assertTrue("--base-url" in msg and ("could not parse URL" in msg or "invalid port" in msg), msg)

    def test_resolve_base_url_and_build_config_preserve_defaults_and_strip_override(self) -> None:
        coding_plan = self.ioc.BILLING_PLANS["coding"]
        default_args = self._parse_args("--billing", "coding", "--region", "china")
        self.assertEqual(self.ioc.resolve_base_url(default_args, coding_plan, "china"), "https://coding.dashscope.aliyuncs.com/apps/anthropic")
        unsupported = self._parse_args("--billing", "coding", "--region", "singapore", "--base-url", "")
        with self.assertRaises(SystemExit) as raised:
            self.ioc.resolve_base_url(unsupported, coding_plan, "singapore")
        self.assertIn("does not define region singapore", str(raised.exception))
        padded = self._parse_args(
            "--billing", "coding", "--region", "singapore", "--skip-preflight",
            "--base-url", "  https://custom.example.invalid/apps/anthropic \n", "--api-key", "test-placeholder-key",
        )
        with patch.dict(os.environ, {}, clear=True):
            config, metadata = self.ioc.build_config(padded)
        self.assertEqual(config["models"]["providers"]["bailian-coding-plan"]["baseUrl"], "https://custom.example.invalid/apps/anthropic")
        self.assertEqual(metadata["base_url"], "https://custom.example.invalid/apps/anthropic")
        self.assertEqual(self.ioc.anthropic_messages_url(metadata["base_url"]), "https://custom.example.invalid/apps/anthropic/v1/messages")

    def test_cli_validates_base_url_under_skip_preflight_and_non_anthropic_api(self) -> None:
        with tempfile.TemporaryDirectory(prefix="openclaw-baseurl-cli-") as td:
            root = Path(td)
            config_path, backup_path = root / "openclaw.json", root / "openclaw.json.bak"
            original = json.dumps({"gateway": {"port": 18789}}, indent=2) + "\n"
            config_path.write_text(original, encoding="utf-8")
            env = {"HOME": str(root), "PATH": os.defpath, "PYTHONUTF8": "1"}
            base_cmd = [sys.executable, "-B", str(SCRIPT), "--config", str(config_path), "--api-key", "test-placeholder-key", "--skip-install-openclaw", "--skip-gateway"]
            bad_invocations = (
                ("--skip-preflight", "--base-url", "   "), ("--skip-preflight", "--base-url", "file:///etc/passwd"),
                ("--skip-preflight", "--base-url", "http://:8080/apps/anthropic"),
                ("--skip-preflight", "--base-url", "http://[::1]extra/apps/anthropic"),
                ("--skip-preflight", "--base-url", "http://foo]bar/apps/anthropic"),
                ("--skip-preflight", "--base-url", "http://u[1]@127.0.0.1/apps/anthropic"),
                ("--skip-preflight", "--base-url", "http://127.0.0.1:99999/apps/anthropic"),
                ("--provider-api", "openai-completions", "--base-url", "https://example.invalid/v1\nX-Injected: 1"),
            )
            for extra_flags in bad_invocations:
                with self.subTest(extra_flags=extra_flags):
                    result = subprocess.run(base_cmd + list(extra_flags), env=env, capture_output=True, text=True, check=False, timeout=30)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("--base-url", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(config_path.read_text(encoding="utf-8"), original)
                    self.assertFalse(backup_path.exists())
            good_run = subprocess.run(base_cmd + ["--skip-preflight", "--base-url", " \t https://custom.example.invalid/apps/anthropic \r\n"], env=env, capture_output=True, text=True, check=False, timeout=30)
            self.assertEqual(good_run.returncode, 0, good_run.stdout + good_run.stderr)
            self.assertEqual(json.loads(config_path.read_text(encoding="utf-8"))["models"]["providers"]["bailian"]["baseUrl"], "https://custom.example.invalid/apps/anthropic")
            self.assertIn("baseUrl: https://custom.example.invalid/apps/anthropic", good_run.stdout)

    def test_preflight_trimmed_base_url_falls_back_on_http_error_json_failures(self) -> None:
        args = self._parse_args(
            "--billing", "payg", "--base-url", "  https://custom.example.invalid/apps/anthropic \n",
            "--api-key", "test-placeholder-key",
        )
        with patch.dict(os.environ, {}, clear=True):
            _config, metadata = self.ioc.build_config(args)
        endpoint = self.ioc.anthropic_messages_url(metadata["base_url"])
        real_dumps = json.dumps
        def _fail_error_dumps(obj, *dump_args, **dump_kwargs):
            if dump_kwargs.get("ensure_ascii") is False:
                raise TypeError("unserializable error payload")
            return real_dumps(obj, *dump_args, **dump_kwargs)
        oversized_body = '{"error": ' + ("9" * 5000) + "}"
        fallback_cases = [
            (400, oversized_body, None if hasattr(sys, "set_int_max_str_digits") else patch.object(self.ioc.json, "loads", side_effect=ValueError("digit limit"))),
            (429, "[" * 600 + "]" * 600, patch.object(self.ioc.json, "loads", side_effect=RecursionError("depth"))),
            (500, '{"detail": "' + ("x" * 600) + '"}', patch.object(self.ioc.json, "dumps", side_effect=_fail_error_dumps)),
        ]
        for status, body_text, extra_patch in fallback_cases:
            with self.subTest(status=status):
                http_err = urllib.error.HTTPError(endpoint, status, "Error", hdrs=None, fp=io.BytesIO(body_text.encode("utf-8")))
                with contextlib.ExitStack() as stack:
                    stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    stack.enter_context(patch.object(self.ioc.urllib.request.OpenerDirector, "open", side_effect=http_err))
                    if extra_patch is not None:
                        stack.enter_context(extra_patch)
                    with self.assertRaises(SystemExit) as raised:
                        self.ioc.preflight_model_call(args, metadata)
                msg = str(raised.exception)
                self.assertIn(f"HTTP {status} from {endpoint}", msg)
                self.assertIn(f"provider message: {body_text.strip()[:500]}", msg)
                self.assertIn(self.ioc.preflight_hint(status, metadata), msg)


if __name__ == "__main__":
    unittest.main()
