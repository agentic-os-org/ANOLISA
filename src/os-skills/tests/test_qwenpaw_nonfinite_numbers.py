#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Check that QwenPaw setup never publishes a config that lost template content."""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

SKILL_DIR = Path(__file__).resolve().parents[1] / "ai" / "install-qwenpaw"
TEMPLATES = ("config.json.example", "dashscope.json", "active_model.json")
LOSSY_NUMBERS = (
    "1e-400",
    "-1e-400",
    "0.1234567890123456789",
    "9007199254740993.0",
    "0e99999999999999999999",
)
# The last two repeat a name only after decoding, or in the assigned section.
REPEATED_KEYS = (
    '"private-key": {"enabled": false}, "private-key": {"limit": 3}',
    '"nested": {"private-key": 1, "private-key": 1}',
    '"nested": [0, [{"private-key": 1, "x": 0, "private-key": 2}]]',
    '"nested": {"private-key": 1, "private\\u002dkey": 2}',
    '"channels": {}, "api_key": "x", "model": "x"',
)
ARGS = ("sk-private-key", "private-id", "private-secret", "private-model")


def _reject(token):
    raise AssertionError(f"not standard JSON: {token}")


@unittest.skipUnless(os.name == "posix", "POSIX bash is required")
class QwenPawNonfiniteNumbersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="qwenpaw-numbers-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.reference = self.root / "skill" / "reference"
        shutil.copytree(SKILL_DIR, self.root / "skill")
        self.stubs = self.root / "bin"
        self.stubs.mkdir()
        self.started = self.root / "service-started"
        for name, body in (
            ("uv", "echo 'uv 0.6.0-stub'"),
            ("sleep", "exit 0"),
            ("curl", "printf 200"),
            (
                "qwenpaw",
                'if [ "$1" = --version ]; then\n'
                '  echo "qwenpaw 0.1.0-stub"\n'
                '  exit 0\n'
                'fi\n'
                f'[ "$1" = app ] && : > "{self.started}"\n'
                'exit 0',
            ),
        ):
            stub = self.stubs / name
            stub.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
            stub.chmod(0o755)
        providers = self.home / ".qwenpaw.secret" / "providers"
        self.configs = (
            self.home / ".qwenpaw" / "config.json",
            providers / "builtin" / "dashscope.json",
            providers / "active_model.json",
        )
        for path, mode in zip(self.configs, (0o644, 0o600, 0o640)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{"previous": "private-value"}\n', encoding="utf-8")
            path.chmod(mode)

    def run_setup(self, **extra_env) -> subprocess.CompletedProcess:
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.stubs}:/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            **extra_env,
        }
        return subprocess.run(
            ["bash", str(self.root / "skill" / "scripts" / "setup.sh"), *ARGS],
            env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
        )

    def files(self) -> dict:
        return {
            str(path.relative_to(self.home)): (
                path.read_bytes(), stat.S_IMODE(path.stat().st_mode)
            )
            for path in self.home.rglob("*") if path.is_file()
        }

    def add_member(self, name: str, member: str, encoding: str = "utf-8") -> None:
        text = (SKILL_DIR / "reference" / name).read_text(encoding="utf-8")
        text = text.replace("{", "{" + member + ",", 1)
        (self.reference / name).write_text(text, encoding=encoding)

    def test_nonfinite_template_number_keeps_every_config(self) -> None:
        before = self.files()
        for name in TEMPLATES:
            for number in ("NaN", "Infinity", "-Infinity", "1e400", "-1e400"):
                for member, encoding in (
                    (f'"private-key": {number}', "utf-8"),
                    (f'"nested": [{{"private-key": [1, {number}]}}]', "utf-8-sig"),
                ):
                    with self.subTest(name=name, number=number, encoding=encoding):
                        self.add_member(name, member, encoding)
                        result = self.run_setup()
                        output = result.stdout + result.stderr
                        self.assertEqual(result.returncode, 1, output)
                        self.assertIn(f"{name}: non-finite JSON number", result.stderr)
                        self.assertNotIn("Traceback", result.stderr)
                        for private in ("private-key", "private-value", "private-secret", number):
                            self.assertNotIn(private, result.stderr)
                        self.assertNotIn("JSON OK", result.stdout)
                        # Same names, bytes and modes: no staging, log or PID file.
                        self.assertEqual(self.files(), before)
                        self.assertFalse(self.started.exists())
            shutil.copy(SKILL_DIR / "reference" / name, self.reference / name)

    def assert_rejected(self, name: str, reason: str, before: dict, *private: str) -> None:
        result = self.run_setup()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn(f"{name}: {reason}", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        for text in ("private-key", "private-value", "private-secret", *private):
            self.assertNotIn(text, result.stderr)
        self.assertNotIn("JSON OK", result.stdout)
        # Same names, bytes and modes: no staging, log or PID file.
        self.assertEqual(self.files(), before)
        self.assertFalse(self.started.exists())

    def test_lossy_template_number_keeps_every_config(self) -> None:
        before = self.files()
        reason = "JSON number would change when written back"
        for name in TEMPLATES:
            for index, number in enumerate(LOSSY_NUMBERS):
                member, encoding = (
                    (f'"private-key": {number}', "utf-8"),
                    (f'"nested": [{{"private-key": [1, {number}]}}]', "utf-8-sig"),
                )[index % 2]
                with self.subTest(name=name, number=number):
                    self.add_member(name, member, encoding)
                    self.assert_rejected(name, reason, before, number)
            shutil.copy(SKILL_DIR / "reference" / name, self.reference / name)

    def test_repeated_template_key_keeps_every_config(self) -> None:
        before = self.files()
        for name in TEMPLATES:
            for index, member in enumerate(REPEATED_KEYS):
                with self.subTest(name=name, member=member):
                    self.add_member(name, member, ("utf-8", "utf-8-sig")[index % 2])
                    self.assert_rejected(name, "duplicate JSON key", before)
            shutil.copy(SKILL_DIR / "reference" / name, self.reference / name)

    def test_equal_names_in_different_objects_are_kept(self) -> None:
        extra = '{"a": {"k": 1, "K": 2}, "k": [{"k": 3}, {"k": 4}], "\\u00e9": 5, "e\\u0301": 6}'
        for name in TEMPLATES:
            self.add_member(name, f'"extra": {extra}')
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for path in self.configs:
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["extra"], json.loads(extra))

    def test_shipped_templates_change_only_the_assigned_values(self) -> None:
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.started.exists())
        for name, path in zip(TEMPLATES, self.configs):
            expected = json.loads((SKILL_DIR / "reference" / name).read_text(encoding="utf-8"))
            if name == "config.json.example":
                expected["channels"]["dingtalk"].update(client_id=ARGS[1], client_secret=ARGS[2])
            elif name == "dashscope.json":
                expected["api_key"] = ARGS[0]
            else:
                expected["model"] = ARGS[3]
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), expected)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_finite_template_numbers_are_kept(self) -> None:
        numbers = (
            "[0, -1, 0.5, 1.10, -0.0, 0e5, 1e-3, 1.5E+3, 1e308, 5e-324,"
            " 0.30000000000000004, 12345678901234567890]"
        )
        for encoding in ("utf-8", "utf-8-sig"):
            for name in TEMPLATES:
                self.add_member(name, f'"numbers": {numbers}, "text": ["NaN", "1e400"]', encoding)
            with self.subTest(encoding=encoding):
                result = self.run_setup()
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(result.stdout.count("JSON OK"), 3)
                for path in self.configs:
                    saved = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject)
                    # repr keeps the sign of -0.0 and the int/float distinction.
                    self.assertEqual(repr(saved["numbers"]), repr(json.loads(numbers)))
                    self.assertEqual(saved["text"], ["NaN", "1e400"])

    def test_final_check_follows_the_template_rules(self) -> None:
        # Another writer changes a published file before the final check.
        hook = self.root / "hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            "import os\n"
            "_replace = os.replace\n"
            "def replace(src, dst, **kw):\n"
            "    _replace(src, dst, **kw)\n"
            "    if str(dst).endswith('active_model.json'):\n"
            "        with open(dst, 'w') as fh:\n"
            "            fh.write(os.environ['TEST_CONTENT'])\n"
            "os.replace = replace\n",
            encoding="utf-8",
        )
        for content, code in (
            ('{"value": NaN}', 1),
            ('{"value": 1e400}', 1),
            ('{"value": 1e-400}', 1),
            ('{"value": 0.1234567890123456789}', 1),
            ('{"value": 0e99999999999999999999}', 1),
            ('{"value": 1, "value": 2}', 1),
            ('{"value": {"k": 1, "\\u006b": 1}}', 1),
            ('{"value": 1e-3, "other": {"value": 1.10}}', 0),
        ):
            with self.subTest(content=content):
                self.started.unlink(missing_ok=True)
                result = self.run_setup(PYTHONPATH=str(hook), TEST_CONTENT=content)
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                label = "ERROR" if code else "OK"
                self.assertIn(f"JSON {label}: {self.configs[2]}", result.stdout)
                if code:
                    self.assertFalse(self.started.exists())


if __name__ == "__main__":
    unittest.main()
