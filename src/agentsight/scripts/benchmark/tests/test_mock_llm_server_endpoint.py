"""Validation tests for the AgentSight mock LLM server listen endpoint."""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "single_run"
    / "mock_llm_server.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("mock_llm_server_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MOD = _load_module()


class ListenEndpointValidationTests(unittest.TestCase):
    def test_valid_endpoints(self) -> None:
        for host in ("127.0.0.1", "localhost", "::1", "0.0.0.0"):
            for port in (1, 443, 8443, 65535):
                with self.subTest(host=host, port=port):
                    MOD.validate_listen_endpoint(host, port)

    def test_rejects_invalid_ports(self) -> None:
        for port in (0, -1, 65536, 70000):
            with self.subTest(port=port):
                with self.assertRaisesRegex(ValueError, "--port"):
                    MOD.validate_listen_endpoint("127.0.0.1", port)

    def test_rejects_invalid_hosts(self) -> None:
        for host in (
            "",
            " 127.0.0.1 ",
            "127.0.0.1\t",
            "127.0.0.1\n",
            "bad\x01host",
            "bad\x7fhost",
        ):
            with self.subTest(host=repr(host)):
                with self.assertRaisesRegex(ValueError, "--host"):
                    MOD.validate_listen_endpoint(host, 8443)

    def test_cli_rejects_endpoint_before_creating_recorder(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            logs = Path(temporary) / "request-logs"
            base = [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--cert",
                str(Path(temporary) / "missing-cert.pem"),
                "--key",
                str(Path(temporary) / "missing-key.pem"),
                "--request-log-dir",
                str(logs),
            ]
            cases = [
                (["--port", "0"], "--port"),
                (["--port", "70000"], "--port"),
                (["--host", " 127.0.0.1 ", "--port", "8443"], "--host"),
                (["--host", "127.0.0.1\t", "--port", "8443"], "--host"),
            ]
            for arguments, expected in cases:
                with self.subTest(arguments=arguments):
                    result = subprocess.run(
                        [*base, *arguments],
                        capture_output=True,
                        text=True,
                        timeout=30,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn(expected, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertFalse(logs.exists())


if __name__ == "__main__":
    unittest.main()
