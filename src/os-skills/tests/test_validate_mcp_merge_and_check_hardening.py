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

"""Regression tests for validate_mcp.py merge/check robustness and private staging.

Covers three defects in src/os-skills/ai/setup-mcp/scripts/validate_mcp.py:
1. merge() crashed with AttributeError when an existing config had a non-object
   `mcp` field (e.g. null, list, string) and the input JSON also carried `mcp`.
2. check() raised an unhandled OSError traceback when given a directory or
   unreadable path instead of emitting a clean `ERROR:` diagnostic and exit 1.
3. merge() wrote secrets to a predictable `<target>.tmp` path with umask-default
   permissions before calling chmod, exposing a pre-chmod window and following a
   pre-existing `<target>.tmp` file/symlink.
"""

import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "ai"
    / "setup-mcp"
    / "scripts"
    / "validate_mcp.py"
)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def _load_module():
    spec = importlib.util.spec_from_file_location("validate_mcp_hardening", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class TestValidateMcpHardening(unittest.TestCase):
    def test_merge_resets_non_object_existing_mcp_without_traceback(self) -> None:
        payload = json.dumps(
            {
                "mcpServers": {"fresh": {"command": "npx"}},
                "mcp": {"timeout": 30},
            }
        )
        for bad_mcp in (None, ["corrupt"], "invalid", 42, True):
            with self.subTest(bad_mcp=bad_mcp):
                with tempfile.TemporaryDirectory() as tmp:
                    target = Path(tmp) / "mcp.json"
                    target.write_text(
                        json.dumps({"theme": "dark", "mcp": bad_mcp}),
                        encoding="utf-8",
                    )
                    res = _run(payload, "--merge", str(target))
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertNotIn("Traceback", res.stderr)
                    self.assertIn("WARNING:", res.stderr)
                    merged = json.loads(target.read_text(encoding="utf-8"))
                    self.assertEqual(merged["theme"], "dark")
                    self.assertEqual(merged["mcp"], {"timeout": 30})
                    self.assertEqual(
                        merged["mcpServers"], {"fresh": {"command": "npx"}}
                    )

    def test_merge_keeps_one_original_when_resetting_non_object_sections(self) -> None:
        incoming = {"mcpServers": {"demo": {"command": "node"}}, "mcp": {"allowed": ["demo"]}}
        for sections in (
            {"mcpServers": [{"name": "old"}]},
            {"mcp": "previous settings"},
            {"mcpServers": ["old"], "mcp": ["custom"]},
        ):
            with self.subTest(sections=sections), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "settings.json"
                backup = path.with_name("settings.json.bak")
                original = json.dumps({"theme": "dark", **sections}).encode("utf-8-sig") + b"\r\n"
                path.write_bytes(original)

                result = _run(json.dumps(incoming), "--merge", str(path))

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Original kept at", result.stderr)
                self.assertEqual(backup.read_bytes(), original)
                if os.name == "posix":
                    self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
                merged = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(merged, {"theme": "dark", **incoming})
                self.assertEqual(set(path.parent.iterdir()), {path, backup})

    def test_reset_does_not_overwrite_an_earlier_recovery_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            backup = path.with_name("settings.json.bak")
            original = b'{"mcpServers": ["old"]}\n'
            path.write_bytes(original)
            backup.write_bytes(b"prior copy\n")
            update = '{"mcpServers":{"demo":{"command":"node"}}}'

            result = _run(update, "--merge", str(path))

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("backup already exists", result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(backup.read_bytes(), b"prior copy\n")
            self.assertEqual(set(path.parent.iterdir()), {path, backup})

    def test_ordinary_merge_does_not_require_a_free_backup_slot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            backup = path.with_name("settings.json.bak")
            path.write_bytes(b'{"mcp": null, "mcpServers": {"legacy": {}}}')
            backup.write_bytes(b"prior copy\n")
            update = {"mcpServers": {"demo": {"command": "node"}}, "mcp": {"allowed": ["demo"]}}

            result = _run(json.dumps(update), "--merge", str(path))

            self.assertEqual(result.returncode, 0, result.stderr)
            merged = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(merged["mcpServers"], {"legacy": {}, **update["mcpServers"]})
            self.assertEqual(merged["mcp"], update["mcp"])
            self.assertEqual(backup.read_bytes(), b"prior copy\n")

    @unittest.skipUnless(os.name == "posix", "POSIX symlinks are required")
    def test_reset_restores_a_backup_link_used_to_reach_the_config(self) -> None:
        update = '{"mcpServers":{"demo":{"command":"node"}}}'
        for directory_link in (False, True):
            with self.subTest(directory_link=directory_link), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / "settings.json"
                backup = root / "settings.json.bak"
                folder = root / "profiles"
                folder.mkdir()
                target = folder / "active.json"
                original = b'{"mcpServers": ["legacy"]}\n'
                target.write_bytes(original)
                destination = folder if directory_link else target
                backup.symlink_to(destination, target_is_directory=directory_link)
                path.symlink_to(Path(backup.name) / target.name if directory_link else backup.name)

                result = _run(update, "--merge", str(path))

                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(os.readlink(backup), str(destination))
                self.assertTrue(path.is_symlink())
                self.assertTrue(path.samefile(target))
                self.assertEqual(target.read_bytes(), original)
                self.assertEqual(set(root.iterdir()), {path, backup, folder})
                self.assertEqual(list(folder.iterdir()), [target])

    def test_merge_reports_an_unusable_parent_without_a_traceback(self) -> None:
        payload = json.dumps({"mcpServers": {"demo": {"command": "npx"}}})
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "settings"
            blocker.write_text("keep me", encoding="utf-8")
            for parent in (blocker, blocker / "nested"):
                with self.subTest(parent=parent):
                    target = parent / "mcp.json"
                    result = _run(payload, "--merge", str(target))

                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(f"ERROR: Cannot write {target}", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(blocker.read_text(encoding="utf-8"), "keep me")

    def test_check_stdio_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            local = {"command": "node"}
            servers = {
                "local": local,
                "http": {"httpUrl": "https://example.org", "args": None},
                "sse": {"url": "https://example.org", "args": "ignored"},
            }

            def check() -> subprocess.CompletedProcess:
                target.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
                return _run("--check", str(target))

            self.assertEqual(check().returncode, 0)
            for args in ([], [""], ["one argument"], ["server.js"]):
                with self.subTest(args=args):
                    local["args"] = args
                    self.assertEqual(check().returncode, 0)

            for args in ("private.js", ["private.js", 2], None, {"private.js": 1}):
                with self.subTest(args=args):
                    local["args"] = args
                    result = check()
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("[local]", result.stderr)
                    self.assertIn("args", result.stderr)
                    self.assertNotIn("private.js", result.stdout + result.stderr)

            servers["second"] = {"command": "node", "args": False}
            result = check()
            self.assertIn("[local]", result.stderr)
            self.assertIn("[second]", result.stderr)

    def test_check_reports_clean_error_on_directory_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = _run("--check", tmp)
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertIn("ERROR: Cannot read", res.stderr)
            self.assertNotIn("Traceback", res.stderr)

    def test_merge_ignores_preexisting_fixed_tmp_file_and_uses_unique_staging(
        self,
    ) -> None:
        payload = json.dumps({"mcpServers": {"s": {"command": "npx"}}})
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp.json"
            decoy_tmp = Path(tmp) / "mcp.json.tmp"
            decoy_tmp.write_text("unrelated-content", encoding="utf-8")

            res = _run(payload, "--merge", str(target))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(
                json.loads(target.read_text(encoding="utf-8")),
                {"mcpServers": {"s": {"command": "npx"}}},
            )
            # Predictable `<target>.tmp` must neither be overwritten nor deleted.
            self.assertTrue(decoy_tmp.exists())
            self.assertEqual(
                decoy_tmp.read_text(encoding="utf-8"), "unrelated-content"
            )

    @unittest.skipUnless(os.name == "posix", "POSIX file modes are required")
    def test_merge_creates_staging_file_private_before_writing_secrets(self) -> None:
        module = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp.json"
            observed_modes: list[int] = []
            real_dump = module.json.dump

            def spy_dump(obj, fp, *args, **kwargs):
                observed_modes.append(stat.S_IMODE(os.fstat(fp.fileno()).st_mode))
                return real_dump(obj, fp, *args, **kwargs)

            old_umask = os.umask(0o022)
            try:
                with mock.patch.object(module.json, "dump", side_effect=spy_dump):
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        module.merge(
                            '{"mcpServers": {"s": {"command": "npx", "env": {"TOKEN": "secret"}}}}',
                            str(target),
                        )
            finally:
                os.umask(old_umask)

            self.assertEqual(observed_modes, [0o600])
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_merge_rejects_invalid_stdio_args_before_writing(self) -> None:
        original = json.dumps({"mcpServers": {"keep": {"command": "node"}}})
        for bad_args in ("oops", ["ok", 2], None, {"a": 1}, False):
            with self.subTest(bad_args=bad_args), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "mcp.json"
                target.write_text(original, encoding="utf-8")
                payload = json.dumps(
                    {"mcpServers": {"bad": {"command": "node", "args": bad_args}}}
                )
                res = _run(payload, "--merge", str(target))
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("args must be an array of strings", res.stderr)
                self.assertEqual(target.read_text(encoding="utf-8"), original)
                self.assertEqual(list(Path(tmp).glob("mcp.json.bak*")), [])

    def _run_with_recursion_limit(self, limit: int, *args: str) -> subprocess.CompletedProcess:
        code = (
            "import runpy, sys\n"
            f"sys.setrecursionlimit({limit})\n"
            f"sys.argv = [{str(SCRIPT)!r}, *{list(args)!r}]\n"
            f"runpy.run_path({str(SCRIPT)!r}, run_name='__main__')\n"
        )
        return subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def test_deeply_nested_json_exits_cleanly_without_traceback(self) -> None:
        # Use an explicit recursion limit so parsing reliably hits RecursionError
        # across Python 3.10-3.15 instead of depending on the default limit.
        deep = "[" * 500 + "]" * 500
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp.json"
            res_merge = self._run_with_recursion_limit(150, deep, "--merge", str(target))
            self.assertEqual(res_merge.returncode, 1, res_merge.stdout + res_merge.stderr)
            self.assertIn("ERROR:", res_merge.stderr)
            self.assertNotIn("Traceback", res_merge.stderr)
            self.assertFalse(target.exists())

            target.write_text(deep, encoding="utf-8")
            res_check = self._run_with_recursion_limit(150, "--check", str(target))
            self.assertEqual(res_check.returncode, 1, res_check.stdout + res_check.stderr)
            self.assertIn("ERROR:", res_check.stderr)
            self.assertNotIn("Traceback", res_check.stderr)

            payload = json.dumps({"mcpServers": {"s": {"command": "node"}}})
            res_merge_existing = self._run_with_recursion_limit(
                150, payload, "--merge", str(target)
            )
            self.assertEqual(
                res_merge_existing.returncode,
                1,
                res_merge_existing.stdout + res_merge_existing.stderr,
            )
            self.assertIn("ERROR:", res_merge_existing.stderr)
            self.assertNotIn("Traceback", res_merge_existing.stderr)
            self.assertEqual(target.read_text(encoding="utf-8"), deep)
            self.assertEqual(list(Path(tmp).iterdir()), [target])

    def test_merge_serialization_recursion_error_leaves_config_untouched(self) -> None:
        # Simulate a parsable-but-too-deep structure (as occurs on Python 3.13/3.15
        # at ~1000 levels) for both incoming input and an existing config file.
        def build_nested(depth: int):
            value = 1
            for _ in range(depth):
                value = [value]
            return value

        module = _load_module()
        original = '{"mcpServers":{"keep":{"command":"node"}}}\n'
        for mode in ("input", "existing"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "mcp.json"
                target.write_text(original, encoding="utf-8")
                nested = build_nested(300)
                stderr = io.StringIO()
                old_limit = sys.getrecursionlimit()
                try:
                    sys.setrecursionlimit(150)
                    if mode == "input":
                        incoming = {"mcpServers": {"s": {"command": "node", "extra": nested}}}
                        with (
                            mock.patch.object(module.json, "loads", return_value=incoming),
                            redirect_stdout(io.StringIO()),
                            redirect_stderr(stderr),
                        ):
                            with self.assertRaises(SystemExit) as ctx:
                                module.merge("{}", str(target))
                    else:
                        existing = {"mcpServers": {"keep": {"command": "node"}}, "deep": nested}
                        with (
                            mock.patch.object(module.json, "load", return_value=existing),
                            redirect_stdout(io.StringIO()),
                            redirect_stderr(stderr),
                        ):
                            with self.assertRaises(SystemExit) as ctx:
                                module.merge(
                                    '{"mcpServers":{"s":{"command":"node"}}}',
                                    str(target),
                                )
                finally:
                    sys.setrecursionlimit(old_limit)

                self.assertEqual(ctx.exception.code, 1)
                self.assertIn("ERROR:", stderr.getvalue())
                self.assertNotIn("Traceback", stderr.getvalue())
                self.assertEqual(target.read_text(encoding="utf-8"), original)
                self.assertEqual(list(Path(tmp).iterdir()), [target])

        # Also cover the post-write json.dumps() guard in merge().
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp.json"
            stderr = io.StringIO()
            real_dumps = module.json.dumps
            calls = {"n": 0}

            def fail_second_dumps(*args, **kwargs):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RecursionError("simulated depth limit")
                return real_dumps(*args, **kwargs)

            with (
                mock.patch.object(module.json, "dumps", side_effect=fail_second_dumps),
                redirect_stdout(io.StringIO()),
                redirect_stderr(stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    module.merge('{"mcpServers":{"s":{"command":"node"}}}', str(target))

            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("ERROR:", stderr.getvalue())
            self.assertNotIn("Traceback", stderr.getvalue())

    def test_oversized_json_integer_exits_cleanly_without_traceback_or_leftovers(self) -> None:
        limit = sys.get_int_max_str_digits() if hasattr(sys, "get_int_max_str_digits") else 4300
        oversized = "9" * (limit + 1)
        bad_doc = '{"mcpServers":{"s":{"command":"node","timeout":' + oversized + "}}}"
        valid_doc = json.dumps({"mcpServers": {"s": {"command": "node"}}})
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp.json"
            res_input = _run(bad_doc, "--merge", str(target))
            self.assertEqual(res_input.returncode, 1, res_input.stdout + res_input.stderr)
            self.assertIn("ERROR:", res_input.stderr)
            self.assertIn("JSON integer is out of range", res_input.stderr)
            self.assertNotIn("Traceback", res_input.stderr)
            self.assertFalse(target.exists())

            target.write_text(bad_doc, encoding="utf-8")
            for args in (("--check", str(target)), (valid_doc, "--merge", str(target))):
                res = _run(*args)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                self.assertIn("ERROR:", res.stderr)
                self.assertIn("JSON integer is out of range", res.stderr)
                self.assertNotIn("Traceback", res.stderr)
                self.assertEqual(target.read_text(encoding="utf-8"), bad_doc)
                self.assertEqual(list(Path(tmp).iterdir()), [target])


if __name__ == "__main__":
    unittest.main()
