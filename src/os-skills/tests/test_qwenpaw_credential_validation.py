#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""End-to-end regression tests for QwenPaw setup.sh help and argument validation."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
SETUP_SCRIPT = Path(__file__).resolve().parents[1] / "ai/install-qwenpaw/scripts/setup.sh"


def _setup_fixture(root: Path, seed: bool = True) -> tuple[Path, Path, Path, dict[Path, bytes]]:
    home, stubs, started = root / "home", root / "stubs", root / "started"
    stubs.mkdir(parents=True, exist_ok=True)
    for name, body in (
        ("uv", "echo 'uv 0.6.0-stub'"),
        ("sleep", "exit 0"),
        ("curl", "printf '200'"),
        ("qwenpaw", f'[ "${{1:-}}" = "--version" ] && {{ echo "qwenpaw 0.1.0"; exit 0; }}\n[ "${{1:-}}" = "app" ] && : > "{started}"\nexit 0'),
    ):
        tool = stubs / name
        tool.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
        tool.chmod(0o755)
    seeded: dict[Path, bytes] = {}
    if seed:
        providers = home / ".qwenpaw.secret/providers"
        seeded = {
            home / ".qwenpaw/config.json": b'{"channels":{"dingtalk":{"client_id":"keep-id"}}}\n',
            providers / "builtin/dashscope.json": b'{"api_key":"sk-keep-existing"}\n',
            providers / "active_model.json": b'{"model":"keep-model"}\n',
            home / ".qwenpaw/qwenpaw.pid": b"999999\n",
        }
        for path, payload in seeded.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
            path.chmod(0o600)
    return home, stubs, started, seeded


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
class QwenPawCredentialValidationTests(unittest.TestCase):
    def _run_setup(self, home: Path, stubs: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(home), "PATH": f"{stubs}:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        return subprocess.run(
            ["bash", str(SETUP_SCRIPT), *args],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )

    def test_trims_surrounding_ascii_whitespace_before_writing_configs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home, stubs, _, _ = _setup_fixture(Path(td), seed=False)
            res = self._run_setup(home, stubs, ["  sk-trimmed-key\r\n", "\tding-trimmed ", " sec-trimmed\r", " qwen3-plus \n"])
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            cfg = json.loads((home / ".qwenpaw/config.json").read_text(encoding="utf-8"))
            ds = json.loads((home / ".qwenpaw.secret/providers/builtin/dashscope.json").read_text(encoding="utf-8"))
            model = json.loads((home / ".qwenpaw.secret/providers/active_model.json").read_text(encoding="utf-8"))
            self.assertEqual((cfg["channels"]["dingtalk"]["client_id"], cfg["channels"]["dingtalk"]["client_secret"]), ("ding-trimmed", "sec-trimmed"))
            self.assertEqual((ds["api_key"], model["model"]), ("sk-trimmed-key", "qwen3-plus"))

    def test_empty_fourth_arg_defaults_while_whitespace_only_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home_ok, stubs_ok, _, _ = _setup_fixture(Path(td) / "ok", seed=False)
            ok = self._run_setup(home_ok, stubs_ok, ["sk-valid", "ding-id", "ding-sec", ""])
            self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
            model = json.loads((home_ok / ".qwenpaw.secret/providers/active_model.json").read_text(encoding="utf-8"))
            self.assertEqual(model["model"], "qwen3-max")

            home_bad, stubs_bad, started_bad, seeded = _setup_fixture(Path(td) / "bad")
            bad = self._run_setup(home_bad, stubs_bad, ["sk-valid", "ding-id", "ding-sec", "   \t"])
            self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
            self.assertIn("模型名称", bad.stderr)
            self.assertFalse(started_bad.exists())
            for path, original in seeded.items():
                self.assertEqual(path.read_bytes(), original)

    def test_rejects_malformed_args_preserving_state_and_secrets(self) -> None:
        cases = (
            ("bare-sk-prefix", ["sk-", "ding-id", "secret-val"], "secret-val"),
            ("internal-space-key", ["sk-secret part", "ding-id", "secret-val"], "sk-secret part"),
            ("internal-newline-key", ["sk-secret\nline", "ding-id", "secret-val"], "sk-secret\nline"),
            ("trailing-del-key", ["sk-secret\x7f", "ding-id", "secret-val"], "sk-secret\x7f"),
            ("whitespace-only-id", ["sk-valid", " \t\r ", "secret-val"], "sk-valid"),
            ("tab-in-id", ["sk-valid", "ding\tid", "secret-val"], "ding\tid"),
            ("whitespace-only-secret", ["sk-valid", "ding-id", "   "], "sk-valid"),
            ("ctrl-in-secret", ["sk-valid", "ding-id", "sec\x01ret"], "sec\x01ret"),
            ("newline-in-model", ["sk-valid", "ding-id", "secret-val", "qwen3\nmax"], "qwen3\nmax"),
            ("vtab-in-model", ["sk-valid", "ding-id", "secret-val", "qwen3\x0bmax"], "qwen3\x0bmax"),
        )
        for label, args, secret_token in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                home, stubs, started, seeded = _setup_fixture(Path(td))
                res = self._run_setup(home, stubs, args)
                self.assertEqual((res.returncode, res.stdout), (1, ""), res.stdout + res.stderr)
                self.assertTrue(res.stderr.strip())
                self.assertNotIn(secret_token, res.stdout + res.stderr)
                self.assertFalse(started.exists())
                for path, original in seeded.items():
                    self.assertEqual((path.read_bytes(), stat.S_IMODE(path.stat().st_mode)), (original, 0o600))

    def test_help_flag_exits_zero_and_preserves_existing_state(self) -> None:
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag), tempfile.TemporaryDirectory() as td:
                home, stubs, started, seeded = _setup_fixture(Path(td))
                res = self._run_setup(home, stubs, [flag])
                self.assertEqual((res.returncode, res.stderr), (0, ""), res.stderr)
                self.assertIn("用法:", res.stdout)
                self.assertFalse(started.exists())
                for path, original in seeded.items():
                    self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
