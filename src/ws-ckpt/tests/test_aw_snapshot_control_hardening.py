"""Check the AW controller's subprocess, registration and provider boundaries."""

import importlib.util
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "src/skills/ws-ckpt/scripts/auto-snapshot-aw.py"
)
spec = importlib.util.spec_from_file_location("snapshot", SCRIPT)
assert spec and spec.loader
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)

STATUS = {"workspace": "/work space", "target": "agent", "enabled": False}
ENV = {"WS_CKPT_AW_PROVIDER": "provider", "WS_CKPT_AW_TARGET": "agent"}


class SnapshotControlHardening(unittest.TestCase):
    def test_script_keeps_interpreter_header(self) -> None:
        self.assertEqual(SCRIPT.read_bytes().splitlines()[0], b"#!/usr/bin/env python3")

    def run_in_c_locale(
        self, action: str, script: str
    ) -> subprocess.CompletedProcess[bytes]:
        with TemporaryDirectory() as temp:
            provider = Path(temp) / "provider"
            provider.write_text("#!/bin/sh\n" + script, encoding="utf-8")
            provider.chmod(0o700)
            return subprocess.run(
                [sys.executable, "-X", "utf8=0", str(SCRIPT), action],
                env={
                    **ENV,
                    "WS_CKPT_AW_PROVIDER": str(provider),
                    "LC_ALL": "C",
                    "PYTHONCOERCECLOCALE": "0",
                    "PYTHONUTF8": "0",
                    "PYTHONIOENCODING": "ascii",
                },
                capture_output=True,
                check=False,
                timeout=10,
            )

    def test_disable_keeps_utf8_write_error_on_both_readback_paths(self) -> None:
        message = "写入失败，状态未保存"
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                status = json.dumps({**STATUS, "enabled": enabled})
                result = self.run_in_c_locale(
                    "disable",
                    f"if [ \"$2\" = status ]; then printf '%s' '{status}'; exit 0; fi\n"
                    f"printf '%s' '{message}' >&2\nexit 1\n",
                )
                if enabled:
                    self.assertEqual(result.returncode, 1)
                    self.assertFalse(result.stdout)
                    self.assertIn(message, result.stderr.decode("utf-8"))
                    self.assertNotIn(b"Traceback", result.stderr)
                else:
                    self.assertEqual(result.returncode, 0)
                    self.assertFalse(result.stderr)
                    data = json.loads(result.stdout)
                    self.assertIs(data["enabled"], False)
                    self.assertIs(data["persistence_confirmed"], False)
                    self.assertEqual(data["write_error"], message)
                    self.assertIn(message.encode(), result.stdout)

    def test_run_decodes_utf8_independently_of_locale(self) -> None:
        probe = r"""
import runpy, sys
run = runpy.run_path(sys.argv[1])["run"]
data = run(sys.executable, "-c", r"import os; os.write(1, b'\xe5\xb7\xa5\xff')")
assert data == "\u5de5\ufffd", ascii(data)
"""
        subprocess.run(
            [sys.executable, "-X", "utf8=0", "-c", probe, str(SCRIPT)],
            env={**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"},
            check=True,
            timeout=10,
        )

    def test_status_emits_utf8_in_c_locale(self) -> None:
        data = {**STATUS, "workspace": "/工作 区"}
        result = self.run_in_c_locale(
            "status", f"printf '%s' '{json.dumps(data, ensure_ascii=False)}'\n"
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout), data)
        self.assertFalse(result.stderr)

    def test_only_managed_links_to_live_directories_are_confirmed(self) -> None:
        for kind in ("missing", "file", "directory"):
            with self.subTest(kind=kind), TemporaryDirectory() as temp:
                target = Path(temp) / "target"
                path = Path(temp) / "managed"
                if kind == "file":
                    target.touch()
                if kind == "directory":
                    path.mkdir()
                else:
                    path.symlink_to(target)
                entry = {"ws_id": "id", "path": str(path)}
                with (
                    patch.object(
                        snapshot, "workspace_registration", return_value=entry
                    ),
                    self.assertRaises(RuntimeError),
                ):
                    snapshot.confirmed_workspace(str(path))

    def test_registration_identity_comes_from_link(self) -> None:
        with TemporaryDirectory() as temp:
            target = Path(temp) / "data"
            target.mkdir()
            link = Path(temp) / "workspace"
            link.symlink_to(target)
            info = link.lstat()
            entry = {"ws_id": "id", "path": str(link)}
            report = "\ufeff" + json.dumps({"workspaces": [entry]})
            with patch.object(snapshot, "run", return_value=report):
                self.assertEqual(
                    snapshot.confirmed_workspace(str(link)),
                    {
                        "ws_id": "id",
                        "registered_path": str(link),
                        "device": info.st_dev,
                        "inode": info.st_ino,
                        "change_time": divmod(info.st_ctime_ns, 10**9),
                    },
                )

    def test_colored_not_found_is_unregistered(self) -> None:
        for code in ("1;31", "0;31", "", "38;5;160"):
            error = RuntimeError(
                f"\x1b[{code}mError [WorkspaceNotFound]: missing\x1b[0m"
            )
            with (
                self.subTest(code=code),
                patch.object(snapshot, "run", side_effect=error),
            ):
                self.assertIsNone(snapshot.workspace_registration("/ws"))

    def test_other_registration_failures_are_not_swallowed(self) -> None:
        message = "Provider failed: Error [WorkspaceNotFound]: nested"
        with (
            patch.object(snapshot, "run", side_effect=RuntimeError(message)),
            self.assertRaisesRegex(RuntimeError, "Provider failed"),
        ):
            snapshot.workspace_registration("/ws")

    def test_bom_status_keeps_valid_binding(self) -> None:
        for enabled in (True, False):
            data = {**STATUS, "enabled": enabled, "workspace": "/工作 区"}
            with (
                self.subTest(enabled=enabled),
                patch.object(snapshot, "run", return_value="\ufeff" + json.dumps(data)),
            ):
                self.assertEqual(snapshot.status("provider"), data)

    def test_invalid_binding_is_rejected(self) -> None:
        invalid = ("", "  ", "/a\x00b", "/a\nb", "/a\rb", "/a\tb", 1, None)
        for field, value, enabled in product(
            ("workspace", "target"), invalid, (True, False)
        ):
            data = {**STATUS, "enabled": enabled, field: value}
            with (
                self.subTest(field=field, value=value, enabled=enabled),
                patch.object(snapshot, "run", return_value=json.dumps(data)),
                self.assertRaises(RuntimeError),
            ):
                snapshot.status("provider")

    def test_status_requires_boolean_and_absolute_path(self) -> None:
        for changes in (
            {"enabled": 1},
            {"enabled": "false"},
            {"workspace": "relative"},
        ):
            with (
                self.subTest(changes=changes),
                patch.object(
                    snapshot, "run", return_value=json.dumps({**STATUS, **changes})
                ),
                self.assertRaises(RuntimeError),
            ):
                snapshot.status("provider")

    def test_json_limits_apply_to_both_commands(self) -> None:
        report = {**STATUS, "workspaces": [{"path": "/ws", "ws_id": "id"}]}
        invalid = ("NaN", "Infinity", "-Infinity", "1e999", "[" * 256 + "]" * 256)
        for reader, value in product(
            (snapshot.status, snapshot.workspace_registration), invalid
        ):
            raw = json.dumps(report)[:-1] + ', "extra":' + value + "}"
            with (
                self.subTest(reader=reader.__name__, value=value),
                patch.object(snapshot, "run", return_value=raw),
                self.assertRaisesRegex(RuntimeError, "JSON") as failure,
            ):
                reader("arg")
            self.assertNotIsInstance(failure.exception, RecursionError)

    def test_json_depth_counts_containers_only(self) -> None:
        for start, end in (("[", "]"), ('{"item":', "}")):
            with self.subTest(container=start):
                for depth in (16, 128):
                    raw = start * depth + '"[[{string}]]"' + end * depth
                    self.assertEqual(snapshot._load_json(raw), json.loads(raw))
                with self.assertRaisesRegex(RuntimeError, "JSON"):
                    snapshot._load_json(start * 129 + "0" + end * 129)

    def test_decoder_recursion_error_is_normalized(self) -> None:
        with (
            patch.object(json, "loads", side_effect=RecursionError),
            self.assertRaisesRegex(RuntimeError, "JSON") as failure,
        ):
            snapshot._load_json("{}")
        self.assertNotIsInstance(failure.exception, RecursionError)

    def test_deep_provider_metadata_fails_cleanly(self) -> None:
        raw = json.dumps(STATUS)[:-1] + ',"extra":' + "[" * 256 + "]" * 256 + "}"
        with (
            patch.dict(os.environ, ENV),
            patch.object(sys, "argv", ["aw", "status"]),
            patch.object(snapshot, "run", side_effect=["aw_bound", raw]),
            patch.object(snapshot, "write_and_readback") as write,
            redirect_stdout(StringIO()) as out,
            redirect_stderr(StringIO()) as err,
        ):
            self.assertEqual(snapshot.main(), 1)
        write.assert_not_called()
        self.assertFalse(out.getvalue())
        self.assertIn("JSON", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_bad_arguments_stop_before_provider(self) -> None:
        fields = ("WS_CKPT_AW_PROVIDER", "WS_CKPT_AW_TARGET", "--workspace")
        for field, bad in product(
            fields, ("  ", "/bad\npath", "/bad\rpath", "/bad\tpath")
        ):
            env = ENV.copy()
            workspace = "/work space"
            if field == "--workspace":
                workspace = bad
            else:
                env[field] = bad
            with (
                self.subTest(field=field, bad=bad),
                patch.dict(os.environ, env),
                patch.object(sys, "argv", ["aw", "bind", "--workspace", workspace]),
                patch.object(snapshot, "run", return_value="aw_bound") as run,
                redirect_stderr(StringIO()),
            ):
                self.assertEqual(snapshot.main(), 1)
                run.assert_not_called()

    def test_nonfinite_output_cannot_escape_on_stdout(self) -> None:
        for invalid in (float("nan"), float("inf")):
            with (
                self.subTest(invalid=invalid),
                patch.dict(os.environ, ENV),
                patch.object(sys, "argv", ["aw", "status"]),
                patch.object(snapshot, "run", return_value="aw_bound"),
                patch.object(
                    snapshot, "status", return_value={**STATUS, "score": invalid}
                ),
                redirect_stdout(StringIO()) as out,
                redirect_stderr(StringIO()),
            ):
                self.assertEqual(snapshot.main(), 1)
                self.assertFalse(out.getvalue())


if __name__ == "__main__":
    unittest.main()
