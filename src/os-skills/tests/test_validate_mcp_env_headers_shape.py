import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "setup-mcp"
    / "scripts"
    / "validate_mcp.py"
)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


class ValidateMcpEnvHeadersShapeTests(unittest.TestCase):
    def test_merge_rejects_non_object_env_and_headers_without_touching_config(self) -> None:
        bad_payloads = [
            {"mcpServers": {"s": {"command": "npx", "env": ["FOO=bar"]}}},
            {"mcpServers": {"s": {"command": "npx", "env": "FOO=bar"}}},
            {"mcpServers": {"s": {"command": "npx", "env": None}}},
            {"mcpServers": {"s": {"httpUrl": "https://mcp.example/v1", "headers": ["Auth: x"]}}},
            {"mcpServers": {"s": {"httpUrl": "https://mcp.example/v1", "headers": None}}},
            {"mcpServers": {"s": {"command": "npx", "env": {"PORT": 8080}}}},
            {"mcpServers": {"s": {"httpUrl": "https://mcp.example/v1", "headers": {"X": "a\x00b"}}}},
        ]
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            original = '{"mcpServers":{"keep":{"command":"echo"}}}\n'
            cfg.write_text(original, encoding="utf-8")
            for payload in bad_payloads:
                res = _run(json.dumps(payload), "--merge", str(cfg))
                self.assertEqual(res.returncode, 1, msg=payload)
                self.assertIn("ERROR:", res.stderr)
                self.assertEqual(cfg.read_text(encoding="utf-8"), original)

    def test_check_rejects_non_object_and_non_string_env_or_headers(self) -> None:
        bad_docs = [
            {"mcpServers": {"s": {"command": "npx", "env": ["A=1"]}}},
            {"mcpServers": {"s": {"httpUrl": "https://mcp.example/v1", "headers": 42}}},
            {"mcpServers": {"s": {"command": "npx", "env": {"FLAG": True}}}},
        ]
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            for doc in bad_docs:
                cfg.write_text(json.dumps(doc), encoding="utf-8")
                res = _run("--check", str(cfg))
                self.assertEqual(res.returncode, 1, msg=doc)
                self.assertIn("ERROR:", res.stderr)

    def test_merge_and_check_accept_valid_string_env_and_headers_objects(self) -> None:
        good = {
            "mcpServers": {
                "fs": {"command": "npx", "args": ["-y", "srv"], "env": {"TOKEN": "$TOK"}},
                "api": {"httpUrl": "https://mcp.example/v1", "headers": {"Authorization": "Bearer $TOK"}},
            }
        }
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "settings.json"
            res_merge = _run(json.dumps(good), "--merge", str(cfg))
            self.assertEqual(res_merge.returncode, 0, res_merge.stderr)
            res_check = _run("--check", str(cfg))
            self.assertEqual(res_check.returncode, 0, res_check.stderr)
            saved = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(saved["mcpServers"]["fs"]["env"], {"TOKEN": "$TOK"})
            self.assertEqual(saved["mcpServers"]["api"]["headers"], {"Authorization": "Bearer $TOK"})


if __name__ == "__main__":
    unittest.main()
