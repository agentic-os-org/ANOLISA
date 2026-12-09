"""Shared lifecycle ingress preserves UTF-8 without reconfiguring host streams.

The ingress cases isolate Core. The transport cases drive real subprocesses,
including the built Tokenless CLI for the BeforeModel hook when available.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "adapters/tokenless/common/hooks"
DEBUG_CLI = (
    ROOT / "target/debug" / ("tokenless.exe" if os.name == "nt" else "tokenless")
)
CORE = Path(os.environ.get("TOKENLESS_TEST_BIN", str(DEBUG_CLI))).resolve()
TEXT = "\u4e2d\u6587 \U0001f680 caf\u00e9"
CODECS = ("cp1252", "cp936", "ascii")

DRIVER = """
import importlib.util, io, json, sys
from pathlib import Path
hooks = Path(sys.argv[1])
sys.path.insert(0, str(hooks))
import hook_runtime, schema_runtime
spec = importlib.util.spec_from_file_location('host_adapter',
    hooks.parents[1] / 'qwencode/hook_adapter.py')
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
options = json.loads(sys.stdin.buffer.read().decode('utf-8'))
raw = bytes.fromhex(options['raw'])
if options['text_only']:
    stream = io.StringIO(raw.decode('utf-8'))
else:
    stream = io.TextIOWrapper(io.BytesIO(raw), encoding=options['codec'], errors='strict')
sys.stdin = stream
requests = []
def core(binary, request, timeout, operation):
    requests.append(request)
    if operation == 'pre_tool':
        return {'action': 'replace_arguments', 'output_optimization': 'rtk',
                'arguments': dict(request['input']['arguments'], command='rewritten')}
    if operation == 'before_model':
        return {'tools': request['input']['tools']}
    if options['legacy_output']:
        return {'disposition': 'passthrough', 'additional_context': 'caf' + chr(233) + ' ' + chr(0x1f680)}
    return {'disposition': 'applied', 'output': 'short output'}
for module in (hook_runtime, schema_runtime):
    module.resolve_binary = lambda *args: 'isolated-core'
    module.run_compress = core
hook_runtime.mark_rtk_optimized = lambda *args: None
hook_runtime.consume_output_optimization = lambda *args: 'none'
schema_runtime._should_warn_no_tools = lambda *args: False
output_bytes = io.BytesIO()
output = (io.TextIOWrapper(output_bytes, encoding='ascii', errors='strict')
          if options['legacy_output'] else io.StringIO())
sys.stdout = output
try:
    hook_runtime.run_hook(options['operation'], adapter, 'qwencode')
except SystemExit as error:
    if error.code not in (0, None):
        raise
finally:
    sys.stdout = sys.__stdout__
assert sys.stdin is stream, 'input stream was replaced'
if not options['text_only']:
    assert stream.encoding == options['codec'], 'input stream was reconfigured'
output.flush()
rendered = output_bytes.getvalue() if options['legacy_output'] else output.getvalue()
print(json.dumps({'requests': requests, 'output': json.loads(rendered)}))
"""

PIPE_DRIVER = """
import json, sys
sys.path.insert(0, sys.argv[1])
from hook_utils import run
child = "import sys; text = sys.stdin.buffer.read().decode('utf-8'); " \\
        "sys.stdout.buffer.write(text.encode('utf-8') if sys.argv[1] == 'valid' else b'\\\\xff'); " \\
        "sys.stderr.buffer.write(text.encode('utf-8'))"
result = run([sys.executable, '-B', '-c', child, sys.argv[3]],
             sys.stdin.buffer.read().decode('utf-8'), 10, isolated=sys.argv[2] == 'isolated')
print(json.dumps(None if result is None else [result.returncode, result.stdout, result.stderr]))
"""


def legacy_environment(directory: str, locale_name: str = "C") -> dict[str, str]:
    env = {
        **os.environ,
        "LC_ALL": locale_name,
        "PYTHONCOERCECLOCALE": "0",
        "PYTHONUTF8": "0",
        "TOKENLESS_DATA_DIR": directory,
    }
    env.pop("PYTHONIOENCODING", None)
    return env


class CorePipeEncodingTests(unittest.TestCase):
    def test_shared_pipes_round_trip_utf8_and_reject_invalid_bytes(self) -> None:
        # A real child consumes and emits bytes, including stderr, in both paths.
        for mode in ("normal", "isolated") if os.name == "posix" else ("normal",):
            for response in ("valid", "invalid"):
                with self.subTest(
                    mode=mode, response=response
                ), tempfile.TemporaryDirectory() as directory:
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-X",
                            "utf8=0",
                            "-c",
                            PIPE_DRIVER,
                            str(HOOKS),
                            mode,
                            response,
                        ],
                        input=TEXT.encode("utf-8"),
                        env=legacy_environment(directory),
                        capture_output=True,
                        timeout=15,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(
                        json.loads(result.stdout),
                        [0, TEXT, TEXT] if response == "valid" else None,
                    )

    @unittest.skipUnless(
        CORE.is_file(), "Tokenless CLI not built; use make test-integration"
    )
    def test_before_model_reaches_real_core_under_non_utf8_locale(self) -> None:
        payload = {
            "session_id": "caf\u00e9",
            "llm_request": {
                "config": {
                    "tools": [{"name": "lookup", "description": "Look up a word"}]
                }
            },
        }
        # The C locale is always available on Linux. Run the reviewer's exact
        # Latin-1 variant as well on machines where that locale is installed.
        locales = (
            ("C", "en_US.iso88591") if sys.platform.startswith("linux") else ("C",)
        )
        with tempfile.TemporaryDirectory() as directory:
            for locale_name in locales:
                with self.subTest(locale=locale_name):
                    env = legacy_environment(directory, locale_name)
                    if locale_name != "C":
                        probe = subprocess.run(
                            [
                                sys.executable,
                                "-c",
                                "import locale; print(locale.getpreferredencoding(False))",
                            ],
                            env=env,
                            capture_output=True,
                            check=True,
                            timeout=10,
                        )
                        if probe.stdout.strip().lower() != b"iso-8859-1":
                            continue
                    env["PATH"] = os.pathsep.join(
                        (str(CORE.parent), env.get("PATH", ""))
                    )
                    env["TOKENLESS_AGENT_ID"] = "qwencode"
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-X",
                            "utf8=0",
                            str(HOOKS / "compress_schema_hook.py"),
                        ],
                        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                        env=env,
                        cwd=directory,
                        capture_output=True,
                        timeout=20,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    envelope = json.loads(result.stdout)
                    self.assertIn("hookSpecificOutput", envelope, result.stderr)
                    tools = envelope["hookSpecificOutput"]["llm_request"]["config"][
                        "tools"
                    ]
                    self.assertEqual([tool["name"] for tool in tools], ["lookup"])


class HookStdinEncodingTests(unittest.TestCase):
    def invoke(
        self,
        operation: str,
        raw: bytes,
        codec: str,
        text_only: bool = False,
        *,
        legacy_output: bool = False
    ) -> dict:
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8=0", "-c", DRIVER, str(HOOKS)],
            input=json.dumps(
                {
                    "operation": operation,
                    "codec": codec,
                    "raw": raw.hex(),
                    "text_only": text_only,
                    "legacy_output": legacy_output,
                }
            ).encode("ascii"),
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("ascii", "replace"))
        self.assertNotIn(b"Traceback", result.stderr)
        return json.loads(result.stdout)

    def payload(self, operation: str, text: str = TEXT) -> dict:
        data = {
            "tool_name": "Bash",
            "session_id": text,
            "tool_use_id": "call-1",
            "tool_input": {"command": text, "metadata": {"path": text}},
            "tool_response": text * 20,
        }
        if operation == "before_model":
            data["llm_request"] = {
                "messages": [{"role": "user", "content": text}],
                "config": {"tools": [{"name": "lookup", "description": text}]},
            }
        return data

    def check_request(self, operation: str, result: dict, payload: dict) -> None:
        self.assertEqual(len(result["requests"]), 1, result)
        request = result["requests"][0]
        self.assertEqual(request["attribution"]["session_id"], payload["session_id"])
        if operation == "pre_tool":
            self.assertEqual(request["input"]["arguments"], payload["tool_input"])
            updated = result["output"]["hookSpecificOutput"]["updatedInput"]
            self.assertEqual(
                updated,
                {"command": "rewritten", "metadata": payload["tool_input"]["metadata"]},
            )
        elif operation == "post_tool":
            self.assertEqual(request["input"]["content"], payload["tool_response"])
            self.assertEqual(
                request["input"]["command"], payload["tool_input"]["command"]
            )
        else:
            expected = payload["llm_request"]["config"]["tools"]
            self.assertEqual(request["input"]["tools"], expected)
            self.assertEqual(
                result["output"]["hookSpecificOutput"]["llm_request"]["config"][
                    "tools"
                ],
                expected,
            )

    def test_raw_utf8_preserves_all_three_lifecycle_requests(self) -> None:
        for operation in ("pre_tool", "post_tool", "before_model"):
            for codec in CODECS:
                with self.subTest(operation=operation, codec=codec):
                    payload = self.payload(operation)
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    self.check_request(
                        operation, self.invoke(operation, raw, codec), payload
                    )

    def test_ascii_escaped_host_json_retains_existing_behavior(self) -> None:
        for operation in ("pre_tool", "post_tool", "before_model"):
            with self.subTest(operation=operation):
                payload = self.payload(operation)
                raw = json.dumps(payload).encode("ascii")
                self.check_request(
                    operation, self.invoke(operation, raw, "ascii"), payload
                )

    def test_text_only_host_streams_remain_supported(self) -> None:
        for operation in ("pre_tool", "post_tool", "before_model"):
            with self.subTest(operation=operation):
                payload = self.payload(operation)
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                result = self.invoke(operation, raw, "ascii", text_only=True)
                self.check_request(operation, result, payload)

    def test_post_tool_writes_unicode_result_through_ascii_stdout(self) -> None:
        raw = json.dumps(self.payload("post_tool")).encode("ascii")
        result = self.invoke("post_tool", raw, "ascii", legacy_output=True)
        self.assertEqual(
            result["output"]["hookSpecificOutput"]["additionalContext"],
            "caf\u00e9 \U0001f680",
        )

    def test_invalid_utf8_does_not_reach_core(self) -> None:
        for operation in ("pre_tool", "post_tool", "before_model"):
            for codec in CODECS:
                with self.subTest(operation=operation, codec=codec):
                    raw = json.dumps(self.payload(operation, "INVALID")).encode("ascii")
                    raw = raw.replace(b"INVALID", b"\xff")
                    result = self.invoke(operation, raw, codec)
                    self.assertEqual(result["requests"], [])
                    self.assertEqual(result["output"], {})

    def test_empty_malformed_and_non_object_json_still_pass_through(self) -> None:
        for operation in ("pre_tool", "post_tool", "before_model"):
            for raw in (b"", b"{", b"[]", b"null"):
                with self.subTest(operation=operation, raw=raw):
                    result = self.invoke(operation, raw, "cp1252")
                    self.assertEqual(result["requests"], [])
                    self.assertEqual(result["output"], {})


if __name__ == "__main__":
    unittest.main()
