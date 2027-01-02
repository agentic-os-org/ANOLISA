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

SCRIPT = Path(__file__).resolve().parents[1] / "assets" / "scripts" / "gen_scenarios.py"
SPEC = importlib.util.spec_from_file_location("tokenless_gen_scenarios", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
gen_scenarios = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gen_scenarios)


def _completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=["git"], returncode=returncode, stdout=stdout, stderr=""
    )


def _write_reference(root: Path) -> None:
    files = {
        "benchmarks/__init__.py": "",
        "benchmarks/scenarios/__init__.py": "",
        "benchmarks/scenarios/conversations.py": (
            "def generate_agentic_conversation(turns=1, tool_calls_per_turn=1, "
            "items_per_tool_response=1):\n"
            "    return [{'role': 'user', 'content': f'agentic {turns}'}]\n"
            "\n\n"
            "def generate_rag_conversation(context_tokens=1, num_queries=1):\n"
            "    return [{'role': 'user', 'content': f'rag {context_tokens}'}]\n"
        ),
        "benchmarks/scenarios/tool_outputs.py": (
            "def generate_search_results(n):\n"
            "    return [{'id': 0}]\n"
            "\n\n"
            "def generate_api_responses(n):\n"
            "    return [{'id': 0}]\n"
            "\n\n"
            "def generate_database_rows(n, table_type='metrics'):\n"
            "    return [{'id': 0, 'table_type': table_type}]\n"
            "\n\n"
            "def generate_log_entries(n):\n"
            "    return [{'level': 'INFO'}]\n"
        ),
        "benchmarks/bench_latency.py": (
            "def generate_python_code(lines):\n"
            "    return \"print('ok')\\n\"\n"
            "\n\n"
            "def generate_plain_text(tokens):\n"
            "    return 'text ' * 2\n"
            "\n\n"
            "def generate_agentic_conversation(*args, **kwargs):\n"
            "    raise AssertionError('conversation override missing')\n"
            "\n\n"
            "def generate_rag_conversation(*args, **kwargs):\n"
            "    raise AssertionError('conversation override missing')\n"
        ),
    }
    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))


class FakeMod:
    @staticmethod
    def generate_agentic_conversation(
        turns=1, tool_calls_per_turn=1, items_per_tool_response=1
    ):
        return [{"role": "user", "content": f"agentic-{turns}"}]

    @staticmethod
    def generate_rag_conversation(context_tokens=1, num_queries=1):
        return [{"role": "user", "content": f"rag-{context_tokens}"}]

    @staticmethod
    def generate_python_code(lines):
        return "print('ok')\n"

    @staticmethod
    def generate_plain_text(tokens):
        return "text"


class FakeSc:
    @staticmethod
    def generate_search_results(n):
        return [{"id": 0}]

    @staticmethod
    def generate_api_responses(n):
        return [{"id": 0}]

    @staticmethod
    def generate_database_rows(n, table_type="metrics"):
        return [{"id": 0, "table_type": table_type}]

    @staticmethod
    def generate_log_entries(n):
        return [{"level": "INFO"}]


class HeadroomRevisionTests(unittest.TestCase):
    def test_keeps_revision_when_status_times_out(self):
        with mock.patch(
            "subprocess.run",
            side_effect=[_completed("abc1234\n"), subprocess.TimeoutExpired("git", 10)],
        ):
            self.assertEqual(
                gen_scenarios.headroom_revision(Path("/reference")), ("abc1234", None)
            )

    def test_keeps_revision_when_status_fails(self):
        with mock.patch(
            "subprocess.run",
            side_effect=[_completed("abc1234\n"), _completed("", returncode=128)],
        ):
            self.assertEqual(
                gen_scenarios.headroom_revision(Path("/reference")), ("abc1234", None)
            )

    def test_reports_dirty_and_clean_status(self):
        for status_stdout, expected_dirty in [("", False), (" M file.py\n", True)]:
            with self.subTest(status_stdout=status_stdout):
                with mock.patch(
                    "subprocess.run",
                    side_effect=[_completed("abc1234\n"), _completed(status_stdout)],
                ):
                    self.assertEqual(
                        gen_scenarios.headroom_revision(Path("/reference")),
                        ("abc1234", expected_dirty),
                    )

    def test_missing_git_returns_unknown(self):
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("git")):
            self.assertEqual(
                gen_scenarios.headroom_revision(Path("/reference")), (None, None)
            )

    def test_failed_or_malformed_revision_returns_unknown(self):
        cases = [
            _completed("", returncode=128),
            _completed("\n"),
            _completed("not-a-revision\n"),
            _completed("deadbeef\nwarning line\n"),
            _completed("deadbeef extra\n"),
        ]
        for result in cases:
            with self.subTest(result=result):
                with mock.patch("subprocess.run", return_value=result):
                    self.assertEqual(
                        gen_scenarios.headroom_revision(Path("/reference")),
                        (None, None),
                    )

    def test_git_commands_decode_utf8_without_crashing(self):
        with mock.patch(
            "subprocess.run",
            side_effect=[_completed("abc1234\n"), _completed("")],
        ) as run:
            gen_scenarios.headroom_revision(Path("/reference"))
            self.assertEqual(run.call_count, 2)
            for call in run.call_args_list:
                kwargs = call.kwargs
                self.assertTrue(kwargs["capture_output"])
                self.assertTrue(kwargs["text"])
                self.assertEqual(kwargs["timeout"], 10)
                self.assertEqual(kwargs["encoding"], "utf-8")
                self.assertEqual(kwargs["errors"], "replace")


class WriteJsonTests(unittest.TestCase):
    def test_writes_unicode_lf_and_creates_parents(self):
        payload = {"text": "中文", "items": [1, 2]}
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "data.json"
            gen_scenarios.write_json(target, payload)
            data = target.read_bytes()
            self.assertEqual(
                data,
                (
                    json.dumps(payload, ensure_ascii=False, indent=1) + "\n"
                ).encode("utf-8"),
            )
            self.assertNotIn(b"\r\n", data)
            self.assertEqual([path.name for path in target.parent.iterdir()], ["data.json"])

    def test_keeps_target_and_removes_temp_when_replace_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "data.json"
            target.write_bytes(b"previous\n")
            with mock.patch("os.replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    gen_scenarios.write_json(target, {"new": True})
            self.assertEqual(target.read_bytes(), b"previous\n")
            self.assertEqual([path.name for path in target.parent.iterdir()], ["data.json"])

    @unittest.skipUnless(os.name == "posix", "POSIX mode bits")
    def test_preserves_existing_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "data.json"
            target.write_bytes(b"previous\n")
            target.chmod(0o640)
            gen_scenarios.write_json(target, {"fresh": True})
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
            self.assertEqual([path.name for path in target.parent.iterdir()], ["data.json"])

    def test_cleanup_failure_does_not_mask_replace_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "data.json"
            target.write_bytes(b"previous\n")
            with mock.patch("os.replace", side_effect=OSError("replace failed")):
                with mock.patch.object(
                    Path, "unlink", side_effect=PermissionError("unlink failed")
                ):
                    with self.assertRaisesRegex(OSError, "replace failed"):
                        gen_scenarios.write_json(target, {"new": True})
            self.assertEqual(target.read_bytes(), b"previous\n")


class GeneratorTests(unittest.TestCase):
    def test_build_tool_schemas_has_twenty_distinct_tools(self):
        tools = gen_scenarios.build_tool_schemas()
        self.assertEqual(len(tools), 20)
        names = [tool["function"]["name"] for tool in tools]
        self.assertEqual(len(set(names)), 20)
        for tool in tools:
            params = tool["function"]["parameters"]
            required = params["required"]
            self.assertEqual(required, list(params["properties"])[:1])
            for prop in params["properties"].values():
                self.assertEqual(prop["type"], "string")
                self.assertIn("examples", prop)

    def test_wrap_as_tool_message_shape(self):
        messages = gen_scenarios.wrap_as_tool_message("payload")
        self.assertEqual(
            [message["role"] for message in messages],
            ["system", "user", "assistant", "tool"],
        )
        self.assertEqual(messages[-1]["content"], "payload")
        self.assertEqual(messages[-1]["tool_call_id"], "call_bench_1")

    def test_build_pipeline_and_scenario_shapes(self):
        pipeline = gen_scenarios.build_pipeline(FakeMod)
        self.assertEqual(set(pipeline), {"simple", "agentic", "rag"})
        for name, messages in pipeline.items():
            self.assertIsInstance(messages, list)
            self.assertTrue(messages)
        points = gen_scenarios.build_scenario(FakeMod, FakeSc)
        self.assertEqual(len(points), 33)
        for point in points:
            self.assertEqual(len(point), 6)
            ctype, slug, _name, _label, messages, limit = point
            self.assertIn(
                ctype, {"json", "code", "text", "logs", "agentic", "rag"}
            )
            self.assertTrue(slug)
            self.assertIsInstance(messages, list)
            if ctype == "agentic":
                self.assertIsNotNone(limit)
            else:
                self.assertIsNone(limit)

    def test_main_rejects_non_reference_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            with mock.patch.object(
                sys,
                "argv",
                ["gen_scenarios.py", "--headroom", tmp, "--out", str(out)],
            ):
                with redirect_stderr(io.StringIO()) as stderr:
                    result = gen_scenarios.main()
            self.assertEqual(result, 1)
            self.assertIn("not a reference checkout", stderr.getvalue())
            self.assertFalse(out.exists())

    def test_main_generates_lf_assets_and_keeps_revision_on_status_timeout(self):
        saved_path = list(sys.path)
        saved_modules = {
            name: sys.modules.get(name)
            for name in (
                "benchmarks",
                "benchmarks.bench_latency",
                "benchmarks.scenarios",
                "benchmarks.scenarios.conversations",
                "benchmarks.scenarios.tool_outputs",
            )
        }
        for name in list(sys.modules):
            if name == "benchmarks" or name.startswith("benchmarks."):
                del sys.modules[name]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "reference"
                out = Path(tmp) / "out"
                _write_reference(root)
                argv = [
                    "gen_scenarios.py",
                    "--headroom",
                    str(root),
                    "--out",
                    str(out),
                ]
                with mock.patch.object(sys, "argv", argv):
                    with mock.patch(
                        "subprocess.run",
                        side_effect=[
                            _completed("deadbeef\n"),
                            subprocess.TimeoutExpired("git", 10),
                        ],
                    ):
                        with redirect_stdout(io.StringIO()) as stdout:
                            result = gen_scenarios.main()
                self.assertEqual(result, 0)
                self.assertIn("deadbeef", stdout.getvalue())
                generated = sorted(out.rglob("*.json"))
                self.assertEqual(len(generated), 37)
                self.assertEqual(list(out.rglob("*.tmp")), [])
                for path in generated:
                    data = path.read_bytes()
                    self.assertNotIn(b"\r\n", data)
                    self.assertTrue(data.endswith(b"\n"))
                    json.loads(data.decode("utf-8"))
                simple = json.loads(
                    (out / "pipeline" / "simple.json").read_text(encoding="utf-8")
                )
                self.assertEqual(simple["source"]["headroom_revision"], "deadbeef")
                self.assertIsNone(simple["source"]["headroom_dirty"])
                tools = json.loads(
                    (out / "scenario" / "schema" / "tools_20.json").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(tools["tool_count"], 20)
        finally:
            sys.path[:] = saved_path
            for name, module in saved_modules.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module


if __name__ == "__main__":
    unittest.main()
