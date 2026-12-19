#!/usr/bin/env python3
"""Payload-shape contract tests for the stdin-JSON hooks.

Every hook that parses a JSON payload from stdin promises to fail open:
an error path must exit 0 with empty stdout so the agent session is never
blocked (see each hook's docstring). A payload that decodes to valid JSON
but is not an object carries no hook fields, so it belongs on that same
silent path rather than raising ``AttributeError`` and exiting 1.

``compress_schema_hook.py`` (warn + pass-through) and the codex
``response-diagnostics`` hook already handle this input class; these
tests pin the same behaviour for the remaining JSON-reading hooks.

Each test drives the real script through subprocess with a stub binary
where the hook's binary gate would otherwise skip before the parse, so
the payload-shape path itself is what is under test.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
ADAPTERS = TESTS_DIR.parent / "adapters" / "tokenless"
CODEX_SCRIPTS = ADAPTERS / "codex" / "scripts"
COMMON_HOOKS = ADAPTERS / "common" / "hooks"

TOOL_READY_SCRIPT = CODEX_SCRIPTS / "tool-ready"
CODEX_REWRITE_SCRIPT = CODEX_SCRIPTS / "rewrite-hook"
COMPRESS_RESPONSE_SCRIPT = COMMON_HOOKS / "compress_response_hook.py"
COMMON_REWRITE_SCRIPT = COMMON_HOOKS / "rewrite_hook.py"

NON_OBJECT_PAYLOADS = (
    '[{"tool_name": "Bash", "tool_input": {"command": "ls"}}]',
    '"PreToolUse"',
    "123",
    "true",
)

# Environment probes that could redirect a hook away from the code under
# test (runtime detection, agent attribution, explicit binary override).
STRIP_ENV_KEYS = (
    "TOKENLESS_BIN",
    "TOKENLESS_AGENT_ID",
    "COSH_NG_VERSION",
    "COSH_RUNTIME",
)


class HookPayloadShapeMixin:
    """Shared harness: run one hook script with a raw stdin payload.

    A mixin rather than a TestCase so pytest only collects the concrete
    per-hook classes below.
    """

    script: Path

    # The pass-through output differs by protocol: the codex hooks exit
    # with empty stdout, the common hooks print a no-op ``{}`` response
    # (hook_utils.skip) before exiting.
    expected_stdout = ""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory(prefix="payload_shape_")
        self.addCleanup(self.tmpdir.cleanup)

    def build_env(self, path_dir: Path | None = None) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV_KEYS}
        if path_dir is not None:
            env["PATH"] = f"{path_dir}{os.pathsep}{env.get('PATH', '')}"
        return env

    def write_stub(self, name: str, body: str) -> Path:
        stub = Path(self.tmpdir.name) / name
        stub.write_text(body)
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return stub

    def hook_env(self) -> dict:
        return self.build_env()

    def run_hook(self, payload: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(self.script)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=self.hook_env(),
        )

    def test_non_object_payload_passes_through_silently(self) -> None:
        for payload in NON_OBJECT_PAYLOADS:
            with self.subTest(payload=payload):
                proc = self.run_hook(payload)
                self.assertEqual(
                    proc.returncode, 0, msg=f"stderr:\n{proc.stderr}"
                )
                self.assertEqual(
                    proc.stdout,
                    self.expected_stdout,
                    msg=f"stdout:\n{proc.stdout}",
                )


class CodexToolReadyPayloadShapeTest(HookPayloadShapeMixin, unittest.TestCase):
    """codex tool-ready must skip non-object payloads (fail-open)."""

    script = TOOL_READY_SCRIPT

    def hook_env(self) -> dict:
        # The adapter skips before reading stdin when no tokenless binary
        # resolves, so point TOKENLESS_BIN at a stub to reach the parse.
        stub = self.write_stub("tokenless", "#!/bin/sh\nexit 0\n")
        env = self.build_env()
        env["TOKENLESS_BIN"] = str(stub)
        return env


class CodexRewriteHookPayloadShapeTest(HookPayloadShapeMixin, unittest.TestCase):
    """codex rewrite-hook must skip non-object payloads (fail-open)."""

    script = CODEX_REWRITE_SCRIPT

    def hook_env(self) -> dict:
        # The hook skips before reading stdin when no tokenless binary
        # resolves; a PATH stub keeps the parse reachable.
        self.write_stub("tokenless", "#!/bin/sh\nexit 1\n")
        return self.build_env(path_dir=Path(self.tmpdir.name))


class CompressResponsePayloadShapeTest(HookPayloadShapeMixin, unittest.TestCase):
    """common compress_response_hook must pass non-objects through."""

    script = COMPRESS_RESPONSE_SCRIPT
    expected_stdout = "{}\n"
    # No stub needed: the payload parse runs before any binary resolution.


class CommonRewritePayloadShapeTest(HookPayloadShapeMixin, unittest.TestCase):
    """common rewrite_hook must skip non-object payloads (fail-open)."""

    script = COMMON_REWRITE_SCRIPT
    expected_stdout = "{}\n"

    def hook_env(self) -> dict:
        # resolve_binary() skips the hook when tokenless is missing; a PATH
        # stub keeps the parse reachable without invoking the binary.
        self.write_stub("tokenless", "#!/bin/sh\nexit 0\n")
        return self.build_env(path_dir=Path(self.tmpdir.name))


SCHEMA_HOOK = COMMON_HOOKS / "compress_schema_hook.py"
HERMES_PLUGIN = ADAPTERS / "hermes" / "__init__.py"

ALL_HOSTS = (
    "opencode", "qwencode", "claude-code", "qoder-cli", "qwenwork",
    "copilot-shell", "cosh-ng", "codex", "unknown",
)
META_STRIP_ENV_KEYS = (
    "COSH_RUNTIME", "COSH_NG_VERSION", "QODER_PLUGIN_ROOT", "TOKENLESS_AGENT_ID",
    "TOKENLESS_BIN", "TOKENLESS_DATA_DIR", "TOKENLESS_HERMES_PRETOOL_RTK", "TOKENLESS_SESSION_ID",
)
_SAMPLE_TOOLS = [
    {
        "name": "shell",
        "description": "Run a shell command. " * 20,
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
    }
]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load module {name} from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_isolated(name: str, path: Path):
    saved = sys.modules.pop("hook_utils", None)
    pre_path = sys.path[:]
    try:
        return _load_module(name, path)
    finally:
        sys.path[:] = pre_path
        if saved is not None:
            sys.modules["hook_utils"] = saved
        else:
            sys.modules.pop("hook_utils", None)


_MOCK_TOKENLESS_BODY = """\
import json, os, sys

def valid_attr(a):
    return isinstance(a, dict) and isinstance(a.get("agent_id"), str) and all(
        isinstance(a[k], str) and a[k] for k in ("session_id", "tool_use_id") if k in a
    )

def main():
    if sys.argv[1:] not in (["compress"], ["compress", "--rewrite-child"]):
        return 2
    req = json.loads(sys.stdin.read())
    if log := os.environ.get("TOKENLESS_MOCK_REQUEST_LOG"):
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(req) + "\\n")
    attr, op, inp = req.get("attribution"), req.get("operation"), req.get("input")
    if req.get("protocol_version") != 2 or not valid_attr(attr) or not isinstance(inp, dict):
        return 3
    if op == "pre_tool":
        if not (isinstance(inp.get("tool_name"), str) and isinstance(inp.get("arguments"), dict)
                and isinstance(inp.get("command_field"), str)):
            return 3
        args = dict(inp["arguments"])
        cmd = args.get(inp["command_field"])
        if not isinstance(cmd, str):
            return 3
        args[inp["command_field"]] = "/mock/rtk " + cmd
        res = {"arguments": args, "action": "replace_arguments", "output_optimization": "rtk"}
    elif op == "post_tool":
        if not (isinstance(inp.get("tool_name"), str) and isinstance(inp.get("content"), str)
                and isinstance(inp.get("capabilities"), dict)):
            return 3
        c = inp["content"]
        pt = (inp.get("output_optimization") == "rtk" or inp.get("result_kind") == "retrieve"
              or inp.get("content_origin") == "file_content"
              or inp["capabilities"].get("replace_output") is not True)
        res = {"output": c, "disposition": "passthrough"} if pt else {
            "output": c[:20], "disposition": "applied"
        }
    elif op == "before_model":
        tools = inp.get("tools")
        if not isinstance(tools, list):
            return 3
        res = {
            "tools": [({**t, "description": "compressed"} if isinstance(t, dict) else t)
                      for t in tools],
            "visible_markers": [],
        }
    else:
        return 3
    print(json.dumps({"protocol_version": 2, "operation": op, "attribution": attr, "result": res}))
    return 0

sys.exit(main())
"""


def _write_mock_tokenless(bin_dir: Path) -> Path:
    """Create a temporary mock `tokenless` executable logging Protocol v2 requests."""
    shebang = (
        f"#!{sys.executable}"
        if sys.executable and " " not in sys.executable
        else "#!/usr/bin/env python3"
    )
    binary = bin_dir / "tokenless"
    binary.write_text(f"{shebang}\n{_MOCK_TOKENLESS_BODY}", encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return binary


def _write_mock_claude(bin_dir: Path, version: str = "2.1.121") -> Path:
    binary = bin_dir / "claude"
    binary.write_text(f"#!/bin/sh\necho '{version}'\n", encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return binary


class HookUtilsMetadataNormalizationTest(unittest.TestCase):
    """Direct unit tests for shared metadata helpers in hook_utils."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.hook_utils = _load_module("hook_utils_metadata_test", COMMON_HOOKS / "hook_utils.py")

    def test_optional_str_accepts_only_strings(self) -> None:
        hu = self.hook_utils
        self.assertEqual((hu.optional_str("abc"), hu.optional_str("")), ("abc", ""))
        for value in (None, 0, 123, True, False, ["Bash"], {"name": "Bash"}):
            with self.subTest(value=value):
                self.assertEqual(hu.optional_str(value), "")

    def test_is_tokenless_retrieve_command_guards_invalid_tool_names(self) -> None:
        marker = "<<tokenless:0123456789abcdef01234567>>"
        args = {"command": f"tokenless retrieve '{marker}'"}
        self.assertTrue(self.hook_utils.is_tokenless_retrieve_command("Bash", args))
        for bad_tool in (None, 123, True, ["Bash"], {"name": "Bash"}):
            with self.subTest(tool_name=bad_tool):
                self.assertFalse(self.hook_utils.is_tokenless_retrieve_command(bad_tool, args))

    def test_get_thresholds_guards_invalid_tool_names(self) -> None:
        shell_thr = self.hook_utils.get_thresholds("Bash")
        api_thr = self.hook_utils.get_thresholds("web_search")
        self.assertNotEqual(shell_thr, api_thr)
        for bad_tool in (None, 123, True, ["Bash"], {"name": "Bash"}):
            with self.subTest(tool_name=bad_tool):
                self.assertEqual(self.hook_utils.get_thresholds(bad_tool), api_thr)

    def test_optimization_state_roundtrip_normalizes_session_and_call_ids(self) -> None:
        hu = self.hook_utils
        with tempfile.TemporaryDirectory(prefix="tokenless-state-") as tmp:
            state_dir = Path(tmp) / "hook-state"
            with mock.patch.object(hu, "_OPTIMIZATION_STATE_DIR", str(state_dir)):
                p_none = hu._optimization_state_path("opencode", None, "call-1")
                self.assertEqual(p_none, hu._optimization_state_path("opencode", "", "call-1"))
                self.assertEqual(p_none, hu._optimization_state_path("opencode", 42, "call-1"))
                hu.mark_rtk_optimized("opencode", None, "call-1")
                self.assertEqual(hu.consume_output_optimization("opencode", None, "call-1"), "rtk")
                self.assertEqual(hu.consume_output_optimization("opencode", None, "call-1"), "none")
                for bad_call in (None, "", 123, ["call-1"], {"id": "call-1"}):
                    with self.subTest(tool_use_id=bad_call):
                        hu.mark_rtk_optimized("opencode", "s1", bad_call)
                        self.assertEqual(
                            hu.consume_output_optimization("opencode", "s1", bad_call), "none"
                        )
                self.assertEqual(list(state_dir.iterdir()) if state_dir.exists() else [], [])

    def test_request_builders_normalize_attribution_and_tool_name(self) -> None:
        hu = self.hook_utils
        for bad in (None, "", 123, True, ["x"], {"k": "v"}):
            with self.subTest(bad=bad):
                before_req = hu.build_before_model_request(
                    _SAMPLE_TOOLS, {}, "qwencode", session_id=bad, tool_use_id=bad
                )
                self.assertEqual(before_req["attribution"], {"agent_id": "qwencode"})
                pre_req = hu.build_pre_tool_request(
                    {"command": "git status"}, "opencode", bad, "command",
                    session_id=bad, tool_use_id=bad,
                )
                self.assertEqual(pre_req["attribution"], {"agent_id": "opencode"})
                self.assertEqual(pre_req["input"]["tool_name"], "")
                post_req = hu.build_post_tool_request(
                    "output", "opencode", bad, "success", "api_response", "none",
                    result_kind="tool", recovery={"kind": "none"},
                    session_id=bad, tool_use_id=bad,
                )
                self.assertEqual(post_req["attribution"], {"agent_id": "opencode"})
                self.assertEqual(post_req["input"]["tool_name"], "" if bad == "" else "unknown")

        valid_post = hu.build_post_tool_request(
            "output", "opencode", "Bash", "success", "command_output", "none",
            result_kind="tool", recovery={"kind": "none"},
            session_id="sess-1", tool_use_id="call-1",
        )
        self.assertEqual(
            valid_post["attribution"],
            {"agent_id": "opencode", "session_id": "sess-1", "tool_use_id": "call-1"},
        )
        self.assertEqual(valid_post["input"]["tool_name"], "Bash")


class HookSubprocessHarness(unittest.TestCase):
    """Shared isolated subprocess fixture with a request-logging mock tokenless binary."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="tokenless-meta-hook-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home, self.bin_dir = root / "home", root / "bin"
        self.request_log = root / "requests.jsonl"
        self.home.mkdir()
        self.bin_dir.mkdir()
        _write_mock_tokenless(self.bin_dir)
        _write_mock_claude(self.bin_dir)

    def _run_hook(
        self, hook_script: Path, payload: dict, agent_id: str
    ) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in META_STRIP_ENV_KEYS}
        env.update(
            HOME=str(self.home), PATH=f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}",
            PYTHONDONTWRITEBYTECODE="1", TOKENLESS_AGENT_ID=agent_id,
            TOKENLESS_MOCK_REQUEST_LOG=str(self.request_log),
            TOKENLESS_STATS_ENABLED="0", TOKENLESS_SLS_ENABLED="0",
        )
        if agent_id == "cosh-ng":
            env["COSH_NG_VERSION"] = "0.21.0"
        return subprocess.run(
            [sys.executable, "-B", str(hook_script), "--agent-id", agent_id],
            input=json.dumps(payload), capture_output=True, text=True,
            env=env, timeout=15, check=False,
        )

    def _requests(self) -> list[dict]:
        if not self.request_log.exists():
            return []
        with self.request_log.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def _clear_requests(self) -> None:
        self.request_log.unlink(missing_ok=True)

    def _run_ok(
        self, hook_script: Path, payload: dict, agent_id: str, *, clear: bool = False
    ) -> subprocess.CompletedProcess[str]:
        if clear:
            self._clear_requests()
        proc = self._run_hook(hook_script, payload, agent_id)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def _assert_silent_skip(self, proc: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        self.assertEqual(json.loads(proc.stdout), {})


class HookRuntimeMetadataNormalizationTest(HookSubprocessHarness):
    """End-to-end PreTool and PostTool hook tests for malformed metadata."""

    def test_null_session_id_rtk_roundtrip_across_opencode_and_qwencode(self) -> None:
        for agent_id, id_field in (("opencode", "tool_use_id"), ("qwencode", "tool_call_id")):
            with self.subTest(agent_id=agent_id, id_field=id_field):
                call_id = f"call-{agent_id}-null"
                pre_proc = self._run_ok(
                    COMMON_REWRITE_SCRIPT,
                    {"session_id": None, id_field: call_id, "tool_name": "Bash",
                     "tool_input": {"command": "git status"}},
                    agent_id,
                    clear=True,
                )
                self.assertEqual(
                    json.loads(pre_proc.stdout)["hookSpecificOutput"]["updatedInput"]["command"],
                    "/mock/rtk git status",
                )
                post_payload = {
                    "session_id": None, id_field: call_id, "tool_name": "Bash",
                    "tool_response": {"stdout": "x" * 350, "stderr": "", "exit_code": 0},
                }
                first = self._run_ok(COMPRESS_RESPONSE_SCRIPT, post_payload, agent_id)
                self._run_ok(COMPRESS_RESPONSE_SCRIPT, post_payload, agent_id)
                self.assertEqual(json.loads(first.stdout), {})
                logged = self._requests()
                self.assertEqual(len(logged), 3)
                for req in logged:
                    self.assertEqual(
                        req["attribution"], {"agent_id": agent_id, "tool_use_id": call_id}
                    )
                self.assertEqual(logged[1]["input"]["output_optimization"], "rtk")
                self.assertEqual(logged[2]["input"]["output_optimization"], "none")

    def test_non_string_session_and_call_ids_in_pre_and_post_tool(self) -> None:
        for bad_call in (None, 123, ["call-1"], {"id": "call-1"}):
            with self.subTest(phase="pre_tool_bad_call", bad_call=bad_call):
                proc = self._run_ok(
                    COMMON_REWRITE_SCRIPT,
                    {"session_id": "s1", "tool_use_id": bad_call, "tool_name": "Bash",
                     "tool_input": {"command": "git status"}},
                    "opencode",
                    clear=True,
                )
                self.assertEqual(json.loads(proc.stdout), {})
                self.assertEqual(self._requests(), [])

        for bad_session in (123, ["sess"], {"id": "sess"}):
            with self.subTest(phase="pre_post_bad_session", bad_session=bad_session):
                call_id = f"call-sess-{type(bad_session).__name__}"
                self._run_ok(
                    COMMON_REWRITE_SCRIPT,
                    {"session_id": bad_session, "tool_use_id": call_id, "tool_name": "Bash",
                     "tool_input": {"command": "git status"}},
                    "opencode",
                    clear=True,
                )
                self._run_ok(
                    COMPRESS_RESPONSE_SCRIPT,
                    {"session_id": None, "tool_use_id": call_id, "tool_name": "Bash",
                     "tool_response": {"stdout": "x" * 350, "stderr": "", "exit_code": 0}},
                    "opencode",
                )
                logged = self._requests()
                self.assertEqual(len(logged), 2)
                self.assertEqual(
                    logged[0]["attribution"], {"agent_id": "opencode", "tool_use_id": call_id}
                )
                self.assertEqual(logged[1]["input"]["output_optimization"], "rtk")

        self._run_ok(
            COMPRESS_RESPONSE_SCRIPT,
            {"session_id": {"bad": True}, "tool_use_id": ["not-a-str"],
             "tool_name": "web_search", "tool_response": {"body": "x" * 350}},
            "opencode",
            clear=True,
        )
        logged = self._requests()
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0]["attribution"], {"agent_id": "opencode"})
        self.assertEqual(logged[0]["input"]["output_optimization"], "none")

    def test_null_and_unhashable_tool_name_across_adapters(self) -> None:
        for host in ALL_HOSTS:
            for bad_tool in (None, ["Bash"], {"name": "Bash"}):
                with self.subTest(phase="pre_tool", host=host, tool_name=bad_tool):
                    self._run_ok(
                        COMMON_REWRITE_SCRIPT,
                        {"session_id": "s1", "tool_use_id": f"pre-{host}",
                         "tool_name": bad_tool, "tool_input": {"command": "git status"}},
                        host,
                        clear=True,
                    )
                    self.assertEqual(self._requests()[-1]["input"]["tool_name"], "")

                with self.subTest(phase="post_tool", host=host, tool_name=bad_tool):
                    self._run_ok(
                        COMPRESS_RESPONSE_SCRIPT,
                        {"session_id": "s1", "tool_use_id": f"post-{host}",
                         "tool_name": bad_tool, "tool_response": {"body": "x" * 350}},
                        host,
                        clear=True,
                    )
                    req = self._requests()[-1]["input"]
                    self.assertEqual(req["tool_name"], "unknown")
                    self.assertEqual(req["content_origin"], "api_response")

    def test_post_tool_preserves_valid_empty_string_tool_name(self) -> None:
        for host in ("opencode", "qwencode"):
            with self.subTest(host=host):
                self._run_ok(
                    COMPRESS_RESPONSE_SCRIPT,
                    {"session_id": "s1", "tool_use_id": "call-empty",
                     "tool_name": "", "tool_response": {"body": "x" * 350}},
                    host,
                    clear=True,
                )
                self.assertEqual(self._requests()[-1]["input"]["tool_name"], "")


class BeforeModelMetadataNormalizationTest(HookSubprocessHarness):
    """End-to-end BeforeModel tests for null/multiline session IDs and tools shape."""

    def _marker_path(self) -> Path:
        return self.home / ".tokenless" / ".schema-hook-nowarn-session"

    def test_null_session_id_uses_no_session_key_and_dedups(self) -> None:
        empty_req = {"model": "m", "messages": []}
        first = self._run_ok(
            SCHEMA_HOOK, {"session_id": None, "llm_request": empty_req}, "qwencode"
        )
        self.assertIn("no tool declarations", first.stderr)
        self.assertEqual(self._requests(), [])
        marker_lines = self._marker_path().read_text(encoding="utf-8").splitlines()
        self.assertEqual(marker_lines, ["<no-session>"])
        for repeat in (
            {"session_id": None, "llm_request": empty_req},
            {"session_id": "", "llm_request": empty_req},
            {"llm_request": empty_req},
        ):
            with self.subTest(repeat=repeat):
                self._assert_silent_skip(self._run_hook(SCHEMA_HOOK, repeat, "qwencode"))

    def test_non_string_session_and_call_ids_omitted_from_attribution(self) -> None:
        for session_id, call_id in ((None, None), (99, ["call-1"])):
            with self.subTest(session_id=session_id, call_id=call_id):
                proc = self._run_ok(
                    SCHEMA_HOOK,
                    {"session_id": session_id, "tool_use_id": call_id,
                     "llm_request": {"config": {"tools": _SAMPLE_TOOLS}}},
                    "qwencode",
                    clear=True,
                )
                out = json.loads(proc.stdout)
                self.assertEqual(
                    out["hookSpecificOutput"]["llm_request"]["config"]["tools"][0]["description"],
                    "compressed",
                )
                self.assertEqual(self._requests()[-1]["attribution"], {"agent_id": "qwencode"})

    def test_multiline_session_id_is_escaped_and_does_not_poison_other_sessions(self) -> None:
        empty_req = {"model": "m", "messages": []}
        for multiline_id, expected_key, innocent_id in (
            ("s1\ns2", "s1\\ns2", "s2"),
            ("s3\r\ns4", "s3\\r\\ns4", "s4"),
        ):
            with self.subTest(multiline_id=multiline_id):
                self._marker_path().unlink(missing_ok=True)
                payload = {"session_id": multiline_id, "llm_request": empty_req}
                first = self._run_ok(SCHEMA_HOOK, payload, "qwencode")
                self.assertIn("no tool declarations", first.stderr)
                self.assertEqual(
                    self._marker_path().read_text(encoding="utf-8").splitlines(), [expected_key]
                )
                self._assert_silent_skip(self._run_hook(SCHEMA_HOOK, payload, "qwencode"))
                innocent = self._run_ok(
                    SCHEMA_HOOK, {"session_id": innocent_id, "llm_request": empty_req}, "qwencode"
                )
                self.assertIn("no tool declarations", innocent.stderr)

    def test_whitespace_newline_only_session_id_normalizes_to_no_session(self) -> None:
        schema_runtime = _load_isolated(
            "schema_runtime_meta_test", COMMON_HOOKS / "schema_runtime.py"
        )
        for value in ("\n\r  ", None, 123):
            self.assertEqual(schema_runtime._session_warn_key(value), "<no-session>")

    def test_non_list_tools_warns_once_without_spawning_tokenless(self) -> None:
        expected_msg = (
            "BeforeModel tool declarations are not a JSON array. "
            "Passing through unchanged (warned once per session)."
        )
        for idx, bad_tools in enumerate(({"not": "list"}, "bad", 123, {}, "")):
            with self.subTest(bad_tools=bad_tools):
                payload = {
                    "session_id": f"bad-tools-{idx}",
                    "llm_request": {"config": {"tools": bad_tools}},
                }
                first = self._run_ok(SCHEMA_HOOK, payload, "qwencode", clear=True)
                self.assertIn(expected_msg, first.stderr)
                self.assertEqual(json.loads(first.stdout), {"systemMessage": expected_msg})
                self._assert_silent_skip(self._run_hook(SCHEMA_HOOK, payload, "qwencode"))
                self.assertEqual(self._requests(), [])

    def test_explicit_null_tools_skips_silently_without_spawning(self) -> None:
        for payload in (
            {"session_id": "s-null-cfg", "llm_request": {"config": {"tools": None}}},
            {"session_id": "s-null-top", "llm_request": {"tools": None}},
        ):
            with self.subTest(payload=payload):
                self._clear_requests()
                self._assert_silent_skip(self._run_hook(SCHEMA_HOOK, payload, "qwencode"))
                self.assertFalse(self._marker_path().exists())
                self.assertEqual(self._requests(), [])


class HermesMetadataNormalizationTest(unittest.TestCase):
    """Regression tests for Hermes plugin metadata normalization and stub compatibility."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.plugin = _load_isolated("hermes_plugin_meta_test", HERMES_PLUGIN)

    def setUp(self) -> None:
        self.requests: list[tuple[str, dict, int | float, str]] = []
        self.response: dict | None = {"output": "compact", "disposition": "applied"}
        for attr, fake in (
            ("_resolve_binary", lambda name, _fallback: f"/mock/{name}"),
            ("run_compress", self._capture_compress),
            ("tokenless_retrieve_command_available", lambda: True),
        ):
            patcher = mock.patch.object(self.plugin, attr, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _capture_compress(self, tokenless_bin, request, timeout, operation):
        self.requests.append((tokenless_bin, request, timeout, operation))
        return self.response

    def test_hermes_loads_against_minimal_hook_utils_stub_without_optional_str(self) -> None:
        with tempfile.TemporaryDirectory(prefix="hermes-minimal-stub-") as tmp:
            root = Path(tmp)
            plugin_dir, hooks_dir = root / "hermes", root / "common" / "hooks"
            plugin_dir.mkdir(parents=True, mode=0o755)
            hooks_dir.mkdir(parents=True, mode=0o755)
            plugin_copy = plugin_dir / "__init__.py"
            shutil.copy2(HERMES_PLUGIN, plugin_copy)
            (hooks_dir / "hook_utils.py").write_text(
                textwrap.dedent("""\
                    SHELL_TOOLS = {"terminal", "shell"}
                    SKIP_TOOLS = {"read_file"}
                    _TOKENLESS_FALLBACK = _TOKENLESS_LOCAL_LIB = _TOKENLESS_LOCAL_SHARE = ""
                    def resolve_binary(name, *fallbacks): return None
                    def build_pre_tool_request(*args, **kwargs): return {}
                    def build_post_tool_request(
                        content, agent_id, tool_name, status, content_origin, output_optimization,
                        *, result_kind, recovery, session_id="", tool_use_id="",
                        replace_output=False, replace_with_text=False, command=None, exit_code=None,
                    ): return {}
                    def run_compress(*args, **kwargs): return None
                    def is_tokenless_retrieve_command(*args, **kwargs): return False
                    def tokenless_retrieve_command_available(): return False
                """),
                encoding="utf-8",
            )
            loaded = _load_isolated("hermes_minimal_stub_plugin", plugin_copy)
            self.assertEqual(loaded._HOOK_UTILS_RESOLVED, os.path.realpath(str(hooks_dir)))
            self.assertFalse(hasattr(loaded, "optional_str"))

    def test_on_session_start_ignores_non_string_session_ids(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TOKENLESS_SESSION_ID", None)
            for bad_session in (None, "", 123, True, ["sess"]):
                with self.subTest(session_id=bad_session):
                    self.plugin.on_session_start(session_id=bad_session)
                    self.assertNotIn("TOKENLESS_SESSION_ID", os.environ)
            self.plugin.on_session_start(session_id="hermes-s1")
            self.assertEqual(os.environ.get("TOKENLESS_SESSION_ID"), "hermes-s1")

    def test_on_pre_tool_call_guards_tool_name_and_normalizes_attribution(self) -> None:
        with mock.patch.dict(os.environ, {"TOKENLESS_HERMES_PRETOOL_RTK": "1"}):
            for bad_tool in (None, 123, ["terminal"], {"name": "terminal"}):
                with self.subTest(tool_name=bad_tool):
                    self.requests.clear()
                    self.assertIsNone(
                        self.plugin.on_pre_tool_call(
                            tool_name=bad_tool, args={"command": "git status"},
                            session_id=None, tool_call_id=None,
                        )
                    )
                    self.assertEqual(self.requests, [])

            self.response = {
                "arguments": {"command": "/mock/tokenless rtk git status"},
                "action": "block_and_suggest",
                "output_optimization": "rtk",
            }
            for sess, cid in ((None, None), (42, ["c"])):
                with self.subTest(session_id=sess, tool_call_id=cid):
                    self.requests.clear()
                    res = self.plugin.on_pre_tool_call(
                        tool_name="terminal", args={"command": "git status"},
                        session_id=sess, tool_call_id=cid,
                    )
                    self.assertIsNotNone(res)
                    req = self.requests[-1][1]
                    self.assertEqual(req["attribution"], {"agent_id": "hermes-agent"})
                    self.assertEqual(req["input"]["tool_name"], "terminal")

    def test_on_transform_tool_result_guards_tool_name_and_normalizes_metadata(self) -> None:
        for bad_tool in (None, 123, ["terminal"], {"name": "terminal"}):
            with self.subTest(tool_name=bad_tool):
                self.requests.clear()
                out = self.plugin.on_transform_tool_result(
                    tool_name=bad_tool, args={"command": "git status"},
                    result="plain result payload", session_id=None, tool_call_id=None, status="ok",
                )
                self.assertEqual(out, "compact")
                req = self.requests[-1][1]
                self.assertEqual(req["attribution"], {"agent_id": "hermes-agent"})
                self.assertEqual(req["input"]["tool_name"], "unknown")
                self.assertEqual(req["input"]["content_origin"], "api_response")

        self.requests.clear()
        self.plugin.on_transform_tool_result(
            tool_name="", args={}, result="plain result payload",
            session_id=123, tool_call_id=["c"], status="ok",
        )
        self.assertEqual(self.requests[-1][1]["attribution"], {"agent_id": "hermes-agent"})
        self.assertEqual(self.requests[-1][1]["input"]["tool_name"], "")

        self.requests.clear()
        self.plugin.on_transform_tool_result(
            tool_name="terminal", args={"command": "git status"},
            result=json.dumps({"output": "ok output", "exit_code": 0}),
            session_id=None, tool_call_id="call-9", status="ok",
        )
        req_shell = self.requests[-1][1]
        self.assertEqual(
            req_shell["attribution"], {"agent_id": "hermes-agent", "tool_use_id": "call-9"}
        )
        self.assertEqual(req_shell["input"]["tool_name"], "terminal")
        self.assertEqual(req_shell["input"]["content_origin"], "command_output")


if __name__ == "__main__":
    unittest.main()
