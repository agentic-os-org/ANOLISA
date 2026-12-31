#!/usr/bin/env python3
"""Tests for Cosh-NG compatibility of the tokenless hooks.

Covers the Cosh-NG hook contract (issue #1615 acceptance criteria) against
the unified-entry architecture (roadmap §5.4):

- Runtime detection from the ``COSH_NG_VERSION`` / ``COSH_RUNTIME``
  environment variables the host injects into hook processes, including
  unknown-version sentinels and whitespace-padded version strings.
- Stats attribution resolves to the ``cosh-ng`` agent ID and overrides the
  manifest-declared ``TOKENLESS_AGENT_ID``.
- PostToolUse: only the wrapper's ``llmContent`` (model-visible content) is
  compressed — ``returnDisplay`` never reaches the compressor nor the output
  envelope — and the replacement is delivered through
  ``hookSpecificOutput.updatedToolResponse``, the key Cosh-NG's
  ``pick_updated_tool_response`` reads.
- PostToolUse shell framing: the status lines of an incomplete capture, the
  ``[stderr]`` section, exit-status lines and the host's output-truncation
  notice stay out of the stream sent to Core and come back verbatim. The exit
  status the host printed is forwarded, and the peeled stream is never read
  as a host envelope, even when the command printed JSON with shell-shaped
  keys.
- Unknown/unsupported Cosh-NG versions fail open (compression disabled) so
  hosts that cannot replace the response never receive a duplicate payload.
- Attribution-only paths emit exactly one JSON document.
- PreToolUse: the rewritten command is emitted both as the ``tool_input``
  partial patch Cosh-NG merges and the legacy ``updatedInput`` full
  replacement, unchanged when running under Cosh-NG env markers.
- Cross-host regression: the string-envelope error classification in
  compress_response_hook.py is deliberately not Cosh-NG gated — it restores
  the v1 hook-side classification for every host — so copilot-shell string
  envelopes keep their error attribution, and envelope-shaped output of a
  successful command is not misclassified as an error.

Uses subprocesses with mock ``tokenless`` binaries, following the pattern of
test_compress_response_hook.py and test_rewrite_hook.py.  The three
integration classes run through one shared harness
(:class:`HookIntegrationTestCase`) so env scrubbing, PATH layout, timeouts
and output parsing are defined exactly once.
"""

from __future__ import annotations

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

_HOOKS_DIR = (
    Path(__file__).resolve().parent.parent
    / "adapters"
    / "tokenless"
    / "common"
    / "hooks"
)

sys.path.insert(0, str(_HOOKS_DIR))
sys.path.insert(0, str(_HOOKS_DIR.parent.parent))
import hook_dispatch
import result_utils

cosh_adapter = hook_dispatch.load_adapter("cosh-ng")


COMPRESS_HOOK = _HOOKS_DIR / "compress_response_hook.py"
REWRITE_HOOK = _HOOKS_DIR / "rewrite_hook.py"
# Canonical Protocol v2 transport mock shared with the contract suite: Core
# owns the PreTool rewrite decision, so the hook is exercised against the
# same mock `tokenless` the contract goldens use.
MOCK_TOKENLESS = Path(__file__).resolve().parent / "contract" / "mock_tokenless.py"

# Status lines of the Cosh-NG ``shell`` tool (``format_shell_output``) and the
# notice of ``OutputTruncator::truncate``, as cosh-core emits them.
_SHELL_TRUNCATION_NOTICE = (
    "the process group was killed and only the beginning of the output is "
    "shown. Rerun the command with a narrower filter (for example "
    "`... | tail -c 20000`) or redirect output to a file and read it in "
    "chunks."
)


def _shell_truncation_banner(pipes: str) -> str:
    return f"[{pipes} exceeded the 33554432-byte limit; {_SHELL_TRUNCATION_NOTICE}]\n\n"


_SHELL_STDOUT_BANNER = _shell_truncation_banner("shell stdout")
_SHELL_DRAIN_BANNER = "[command output drain timed out; showing the collected head]\n"
_PIPE_BANNER = "command output exceeded the 32 MiB pipe limit; the session was killed\n"
_PUBLIC_DRAIN_BANNER = "command output drain timed out; showing the collected head\n"
_ENGINE_NOTICE = "\n\n[output truncated: 30272 bytes / 4 lines → 25000 bytes]"


def _write_exec(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_large_llm_content(char_target: int = 500) -> str:
    """Return a JSON object string above the mock's 200-char compress gate."""
    return json.dumps({"stdout": "x" * char_target, "exit_code": 0})


def _create_mock_tokenless(tmpdir: Path, behavior: str = "compress") -> Path:
    """Create a mock `tokenless` speaking the Protocol v2 PostTool operation.

    Protocol v2 lifecycle (roadmap §5.4): the hook sends one request —
    ``protocol_version`` 2, ``operation`` "post_tool", ``attribution`` and
    an ``input`` object carrying ``content`` / ``status`` /
    ``content_origin`` / ``capabilities`` — and reads the replacement from
    ``result.output`` plus optional ``result.additional_context`` in the
    response.  Core owns the policy the v1 entry point ran itself: error
    results are diagnosed (never compressed) and sub-threshold content
    passes through unchanged.

    Behaviors:
      - "compress": truncate strings longer than 20 chars to their first 20
        (JSON object content field-by-field, plain text as a whole) and
        respond "applied".
      - "compress-replaceable": like "compress", but an error that declares
        ``replace_output`` is compressed like any other content instead of
        being diagnosed.
      - "no-savings": return the content unchanged with disposition
        "no_savings".
      - "passthrough": echo stdin for any subcommand (existence probe for
        hooks that only check the binary is installed).

    The last request is kept in ``request.json`` beside the mock, for tests
    that assert on what reached Core.
    """
    mock_script = tmpdir / "tokenless"

    prologue = textwrap.dedent("""\
        #!/usr/bin/env python3
        import json, os, sys
        if len(sys.argv) < 2 or sys.argv[1] != "compress":
            sys.exit(2)
        request = json.loads(sys.stdin.read())
        with open(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "request.json"),
            "w",
        ) as handle:
            json.dump(request, handle)
        operation_input = request.get("input", {})
        if (request.get("protocol_version") != 2
                or request.get("operation") != "post_tool"
                or "capabilities" not in operation_input):
            sys.exit(2)
        content = operation_input["content"]

        def respond(output, disposition, additional_context=None):
            result = {
                "output": output,
                "disposition": disposition,
                "content_type": "json",
                "applied_operations": ["json_cleanup"] if disposition == "applied" else [],
                "recoverability": "lossless",
                "before_tokens": 100,
                "after_tokens": 50 if disposition == "applied" else 100,
                "stash_keys": [],
                "tokenizer_id": "heuristic-v1",
            }
            if additional_context:
                result["additional_context"] = additional_context
            print(json.dumps({
                "protocol_version": 2,
                "operation": "post_tool",
                "attribution": request["attribution"],
                "result": result,
            }))

        if operation_input.get("status") == "error":
            context = None
            if "command not found" in content.lower():
                context = (
                    "[tokenless:env] %s failed: ENV_DEPENDENCY_MISSING "
                    "(Install the missing dependency or ask the user for "
                    "guidance.)." % operation_input.get("tool_name", "tool")
                )
            respond(content, "tool_error", context)
            sys.exit(0)
        if (not operation_input["capabilities"]["replace_output"]
                or operation_input.get("content_origin") == "file_content"
                or len(content) < 200):
            respond(content, "passthrough")
            sys.exit(0)
    """)

    if behavior == "passthrough":
        script = textwrap.dedent("""\
            #!/usr/bin/env python3
            import sys
            print(sys.stdin.read())
        """)
    elif behavior == "no-savings":
        script = prologue + 'respond(content, "no_savings")\n'
    elif behavior in ("compress", "compress-replaceable"):
        if behavior == "compress-replaceable":
            error_route = 'if operation_input.get("status") == "error":\n'
            assert prologue.count(error_route) == 1
            prologue = prologue.replace(
                error_route,
                "if (\n"
                '    operation_input.get("status") == "error"\n'
                '    and not operation_input["capabilities"]["replace_output"]\n'
                "):\n",
            )
        script = prologue + textwrap.dedent("""\
            try:
                data = json.loads(content)
                if isinstance(data, str):
                    data = json.loads(data)
            except (TypeError, ValueError):
                data = None
            if isinstance(data, dict):
                compressed = {
                    k: (v[:20] if isinstance(v, str) and len(v) > 20 else v)
                    for k, v in data.items()
                }
                respond(json.dumps(compressed, separators=(",", ":")), "applied")
            else:
                # Plain-text content: truncate as a whole string.
                truncated = content[:20] if len(content) > 20 else content
                respond(truncated, "applied")
        """)
    else:
        raise ValueError(f"Unknown behavior: {behavior}")

    _write_exec(mock_script, script)
    return mock_script


class CoshNGEnvTestCase(unittest.TestCase):
    """Base class that scrubs Cosh-NG markers from the process environment."""

    def setUp(self) -> None:
        self._saved_env = os.environ.copy()
        os.environ.pop("COSH_NG_VERSION", None)
        os.environ.pop("COSH_RUNTIME", None)
        os.environ.pop("TOKENLESS_AGENT_ID", None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._saved_env)


class HookIntegrationTestCase(CoshNGEnvTestCase):
    """Shared harness for the hook subprocess integration tests.

    Owns the temp sandbox, the scrubbed Cosh-NG environment (inherited from
    :class:`CoshNGEnvTestCase`) and the one ``_run_hook`` implementation, so
    env handling, timeouts and output parsing cannot drift between the
    integration classes — the rewrite-marker leak caught in the first review
    round was exactly such a drift.  Subclasses describe their sandbox with
    ``_prepare_sandbox`` / ``_path_entries``, pick the hook under test via
    ``hook_script`` and add class-wide env vars through ``extra_env``.
    """

    hook_script: Path = COMPRESS_HOOK

    def setUp(self) -> None:
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.extra_env: dict[str, str] = {}
        self._prepare_sandbox()

    def tearDown(self) -> None:
        self.tmp.cleanup()
        super().tearDown()

    def _prepare_sandbox(self) -> None:
        """Lay out the sandbox and set ``self.home`` (subclass hook)."""
        raise NotImplementedError

    def _path_entries(self, env: dict[str, str]) -> str:
        """Return the ``PATH`` the hook subprocess runs with (subclass hook)."""
        raise NotImplementedError

    def _run_hook(self, stdin_data: dict, env_overrides: dict | None = None) -> dict:
        env = os.environ.copy()
        env.pop("COSH_NG_VERSION", None)
        env.pop("COSH_RUNTIME", None)
        env["HOME"] = str(self.home)
        env["PATH"] = self._path_entries(env)
        env["TOKENLESS_AGENT_ID"] = "copilot-shell"
        env.update(self.extra_env)
        if env_overrides:
            env.update(env_overrides)
        proc = subprocess.run(
            [sys.executable, str(self.hook_script)],
            input=json.dumps(stdin_data),
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stdout = proc.stdout.strip()
        if not stdout or stdout == "{}":
            return {}
        return json.loads(stdout)


class CompressHookTestCase(HookIntegrationTestCase):
    """Sandbox for compress_response_hook.py: mock ``tokenless`` inside HOME."""

    def _prepare_sandbox(self) -> None:
        self.home = self.root
        self.mock_tokenless = _create_mock_tokenless(self.home)

    def _path_entries(self, env: dict[str, str]) -> str:
        return str(self.mock_tokenless.parent) + ":" + env.get("PATH", "")


class TestCoshNGRuntimeDetection(CoshNGEnvTestCase):
    """Cosh-NG detection from the host-injected environment variables."""

    def test_detect_version_from_cosh_ng_version(self):
        """COSH_NG_VERSION yields the parsed version tuple."""
        os.environ["COSH_NG_VERSION"] = "0.21.0"
        self.assertEqual(cosh_adapter.detect_cosh_ng_runtime(), (0, 21, 0))

    def test_detect_version_tolerates_surrounding_whitespace(self):
        """A padded version string still parses (regex search, not match)."""
        os.environ["COSH_NG_VERSION"] = "  0.6.0 "
        self.assertEqual(cosh_adapter.detect_cosh_ng_runtime(), (0, 6, 0))

    def test_unparseable_version_is_unknown_sentinel(self):
        """Detected but unparseable version maps to the (0, 0, 0) sentinel."""
        os.environ["COSH_NG_VERSION"] = "not-a-version"
        self.assertEqual(cosh_adapter.detect_cosh_ng_runtime(), (0, 0, 0))

    def test_whitespace_only_version_is_unknown_sentinel(self):
        """A whitespace-only version is detected but unsupported, not a crash."""
        os.environ["COSH_NG_VERSION"] = "   "
        self.assertEqual(cosh_adapter.detect_cosh_ng_runtime(), (0, 0, 0))

    def test_runtime_marker_without_version_is_unknown_sentinel(self):
        """COSH_RUNTIME=cosh-ng without a version maps to (0, 0, 0)."""
        os.environ["COSH_RUNTIME"] = "cosh-ng"
        self.assertEqual(cosh_adapter.detect_cosh_ng_runtime(), (0, 0, 0))

    def test_version_wins_over_runtime_marker(self):
        """When both markers are present the version string is authoritative."""
        os.environ["COSH_NG_VERSION"] = "0.7.1"
        os.environ["COSH_RUNTIME"] = "cosh-ng"
        self.assertEqual(cosh_adapter.detect_cosh_ng_runtime(), (0, 7, 1))

    def test_not_cosh_ng_when_markers_absent(self):
        """No markers means the hook is not running under Cosh-NG."""
        self.assertIsNone(cosh_adapter.detect_cosh_ng_runtime())

    def test_other_runtime_marker_is_not_cosh_ng(self):
        """COSH_RUNTIME values other than cosh-ng are ignored."""
        os.environ["COSH_RUNTIME"] = "copilot-shell"
        self.assertIsNone(cosh_adapter.detect_cosh_ng_runtime())


class TestCoshNGAgentAttribution(CoshNGEnvTestCase):
    """Stats attribution resolves to the cosh-ng agent ID."""

    def test_dispatch_and_capability_detection_agree(self):
        for version, runtime in (
            ("not-a-version", ""), ("", "cosh-ng"), ("", ""),
            ("   ", ""), ("0.21.0", "copilot-shell"),
        ):
            with self.subTest(version=version, runtime=runtime):
                os.environ["COSH_NG_VERSION"] = version
                os.environ["COSH_RUNTIME"] = runtime
                self.assertEqual(
                    hook_dispatch.resolve_agent_id(argv=[]) == "cosh-ng",
                    cosh_adapter.detect_cosh_ng_runtime() is not None,
                )

    def test_cosh_ng_version_overrides_declared_agent_id(self):
        """The host env beats the manifest-declared TOKENLESS_AGENT_ID."""
        os.environ["TOKENLESS_AGENT_ID"] = "copilot-shell"
        os.environ["COSH_NG_VERSION"] = "0.21.0"
        self.assertEqual(hook_dispatch.resolve_agent_id(), "cosh-ng")

    def test_runtime_marker_overrides_declared_agent_id(self):
        """COSH_RUNTIME alone is enough to re-attribute to cosh-ng."""
        os.environ["TOKENLESS_AGENT_ID"] = "copilot-shell"
        os.environ["COSH_RUNTIME"] = "cosh-ng"
        self.assertEqual(hook_dispatch.resolve_agent_id(), "cosh-ng")

    def test_unknown_version_still_attributes_to_cosh_ng(self):
        """Even the fail-open sentinel keeps stats attribution correct."""
        os.environ["COSH_RUNTIME"] = "cosh-ng"
        self.assertEqual(hook_dispatch.resolve_agent_id(), "cosh-ng")

    def test_declared_agent_id_used_outside_cosh_ng(self):
        """Without Cosh-NG markers the declared agent ID is kept."""
        os.environ["TOKENLESS_AGENT_ID"] = "copilot-shell"
        self.assertEqual(hook_dispatch.resolve_agent_id(), "copilot-shell")

    def test_default_used_when_nothing_declared(self):
        """No markers and no declaration fall back to the visible default."""
        self.assertEqual(hook_dispatch.resolve_agent_id(), "unknown")


class TestCoshNGShellFraming(CoshNGEnvTestCase):
    """Cosh-NG shell framing is detached from the stream sent to Core.

    The texts are what cosh-core hands a PostToolUse hook: ``shell`` output
    from ``format_shell_output`` and ``run_command`` output from
    ``format_public_command_output``, each cut by ``OutputTruncator::truncate``
    once it exceeds the context budget. For every shape the stream sent to
    Core must carry no status line, and recomposing it must rebuild the host
    text byte for byte.
    """

    def _unwrap(
        self,
        text: str,
        tool_name: str = "shell",
        is_error: bool = False,
        host_exit: int | None = None,
    ):
        """Return ``(content, exit_code, replace_output, result)`` for a shell result.

        The first three are the PostTool fields built for Core.
        """
        os.environ["COSH_NG_VERSION"] = "0.21.0"
        payload = {
            "tool_name": tool_name,
            "is_error": is_error,
            "tool_response": {"llmContent": text},
        }
        if host_exit is not None:
            payload["exit_code"] = host_exit
        result = cosh_adapter.response(payload)
        content, exit_code, replace_output = result_utils.post_tool_payload_fields(
            result, payload
        )
        return content, exit_code, replace_output, result

    def test_shell_framing_round_trips_and_stays_out_of_the_stream(self):
        """Framing is restored byte for byte and never reaches Core.

        The exit status is the one the host printed, when it printed one, and
        the peeled stream stays replaceable.
        """
        out = "o" * 500 + "\n"
        err = "e" * 300
        head = "h" * 500
        cut = _ENGINE_NOTICE
        killed = "[exit code: 137]\n"
        exited = "[exit code: 0]\n"
        framed = f"{out}\n[stderr]\n{err}"
        stdout_banner = f"{_SHELL_STDOUT_BANNER}{killed}"
        stderr_banner = _shell_truncation_banner("shell stderr")
        both_banner = _shell_truncation_banner("shell stdout and stderr")
        cases = (
            ("stdout and stderr", "shell", framed, out, None),
            ("stderr only", "shell", f"[stderr]\n{err}", err, None),
            ("budget cut", "shell", f"{head}{cut}", head, None),
            ("budget cut inside stderr", "shell", f"{framed}{cut}", out, None),
            ("truncated stdout", "shell", f"{stdout_banner}{head}{cut}", head, 137),
            (
                "truncated stderr",
                "shell",
                f"{stderr_banner}{killed}\n[stderr]\n{err}",
                err,
                137,
            ),
            ("drained", "shell", f"{_SHELL_DRAIN_BANNER}{exited}{head}", head, 0),
            (
                "drained and truncated",
                "shell",
                f"{_SHELL_DRAIN_BANNER}{both_banner}{exited}{framed}",
                out,
                0,
            ),
            (
                "run_command",
                "run_command",
                f"{_PIPE_BANNER}{framed}\n[exit code: 0]\n",
                out,
                0,
            ),
            (
                "run_command budget cut",
                "run_command",
                f"{_PIPE_BANNER}{head}{cut}",
                head,
                None,
            ),
            # The pipe limit is the host's constant, not part of the wording.
            (
                "run_command with another pipe limit",
                "run_command",
                f'{_PIPE_BANNER.replace("32 MiB", "64 MiB")}{framed}\n[exit code: 0]\n',
                out,
                0,
            ),
            # The host adds its exit-status line behind the notice of a cut
            # ``run_command`` result whose full output it retained.
            (
                "run_command budget cut with exit status",
                "run_command",
                f"{_PIPE_BANNER}{head}{cut}\n[exit code: 3]",
                head,
                3,
            ),
            (
                "run_command retained tail",
                "run_command",
                f"{_PIPE_BANNER}{head}{cut}\n[exit code: 3]\n"
                "[Retained output result_id: r-1. Use read_tool_result "
                "with tail=true for the end.]",
                head,
                3,
            ),
            (
                "run_command retained redacted tail",
                "run_command",
                f"{_PIPE_BANNER}{head}{cut}\n[exit code: 3]\n"
                "[Retained output result_id: r-1. Use read_tool_result "
                "with tail=true for the end.]\n"
                "[Retained output contains redacted text]",
                head,
                3,
            ),
            (
                "run_command not-retained tail",
                "run_command",
                f"{_PIPE_BANNER}{head}{cut}\n[exit code: 3]\n"
                "[Command output not retained: command output was not captured completely]",
                head,
                3,
            ),
        )
        for label, tool_name, text, stream, exit_code in cases:
            with self.subTest(shape=label):
                content, parsed_exit, replace_output, result = self._unwrap(
                    text, tool_name
                )
                self.assertTrue(result.text_slot)
                self.assertEqual(result.origin, "command_output")
                self.assertEqual(content, stream)
                self.assertEqual(parsed_exit, exit_code)
                self.assertTrue(replace_output)
                for framing in (
                    "[stderr]",
                    "[exit code",
                    "exceeded the",
                    "drain timed out",
                    "[output truncated",
                ):
                    self.assertNotIn(framing, content)
                start = text.index(stream)
                self.assertEqual(result.recompose(content), text)
                self.assertEqual(
                    result.recompose("<C>"),
                    f"{text[:start]}<C>{text[start + len(stream) :]}",
                )

    def test_unframed_shell_text_is_sent_whole(self):
        """Text without shell framing keeps the plain-text route."""
        for text in (
            "x" * 500,
            "x" * 500 + "\n[stderr]",
            "(exit code: 1)",
            # Without a status banner or a failure, an exit-status line is
            # what the command printed.
            "[exit code: 0]\n" + "x" * 500,
            "[exit code: 3]\n" + "x" * 500,
        ):
            with self.subTest(text=text[-12:]):
                content, exit_code, _, result = self._unwrap(text)
                self.assertEqual(content, text)
                self.assertIsNone(result.recompose)
                self.assertFalse(result.text_slot)
                self.assertIsNone(exit_code)

    def test_failed_shell_starts_with_the_host_exit_status(self):
        """A failed ``shell`` command has its exit status without a banner."""
        out = "o" * 500 + "\n"
        err = "e" * 300
        status = "[exit code: 3]\n"
        for label, body, stream in (
            ("stdout", out, out),
            ("stdout and stderr", f"{out}\n[stderr]\n{err}", out),
            ("stderr only", f"[stderr]\n{err}", err),
            ("budget cut", f"{out}{_ENGINE_NOTICE}", out),
            # Only the first line is the host's.
            ("command prints one too", f"{status}{out}", f"{status}{out}"),
        ):
            text = f"{status}{body}"
            with self.subTest(shape=label):
                content, exit_code, replace_output, result = self._unwrap(
                    text, is_error=True, host_exit=3
                )
                self.assertEqual(content, stream)
                self.assertEqual(exit_code, 3)
                self.assertTrue(replace_output)
                start = text.rindex(stream)
                self.assertEqual(
                    result.recompose("<C>"),
                    f"{text[:start]}<C>{text[start + len(stream) :]}",
                )

        # A signal death has no exit code; the host prints -1.
        _, exit_code, _, _ = self._unwrap(f"[exit code: -1]\n{out}", is_error=True)
        self.assertEqual(exit_code, -1)
        # ``run_command`` puts its status last, so this line is its output.
        content, exit_code, _, _ = self._unwrap(
            f"{status}{out}\n[exit code: 1]\n",
            "run_command",
            is_error=True,
            host_exit=1,
        )
        self.assertEqual((content, exit_code), (f"{status}{out}", 1))

    def test_status_line_that_is_not_the_host_status_stays_in_the_output(self):
        """``is_error`` alone does not make a leading status line framing."""
        out = "o" * 500 + "\n"
        for label, line, host_exit in (
            # A redacted credential sets ``is_error`` on a successful command.
            ("redacted success", "[exit code: 3]\n", 0),
            ("redacted success, same number", "[exit code: 0]\n", 0),
            ("another number", "[exit code: 3]\n", 1),
            ("signal", "[exit code: 3]\n", None),
            # Longer than Python converts to an integer.
            ("huge number", f"[exit code: {'9' * 5000}]\n", 1),
        ):
            text = f"{line}{out}"
            with self.subTest(case=label):
                content, _, _, result = self._unwrap(
                    text, is_error=True, host_exit=host_exit
                )
                self.assertEqual(content, text)
                self.assertIsNone(result.recompose)
                self.assertIsNone(result.exit_code)

    def test_shell_command_exit_line_is_not_host_framing(self):
        """The shell tool does not append a trailing host exit-status line."""
        text = "build finished\n[exit code: 7]\n"

        content, exit_code, _, result = self._unwrap(text, "shell")

        self.assertEqual(content, text)
        self.assertIsNone(exit_code)
        self.assertIsNone(result.recompose)
        self.assertFalse(result.text_slot)

    def test_json_stream_with_shell_keys_is_not_read_as_a_host_envelope(self):
        """JSON the command printed is stream content, never a host envelope.

        Peeling the framing makes such a document parseable, which the framed
        text never was. Its own ``exit_code`` must not be reported as the exit
        status, and the error path must not swap the document for its
        ``stderr`` member.
        """
        document = json.dumps(
            {"stdout": "o" * 300, "stderr": "e" * 300, "exit_code": 3}
        )
        cut = _ENGINE_NOTICE
        for label, text, host_exit in (
            ("run_command", f"{document}\n[exit code: 1]\n", 1),
            ("stderr section", f"{document}\n[stderr]\ninner stderr\n", None),
            ("budget cut", f"{document}{cut}", None),
            ("budget cut with exit status", f"{document}{cut}\n[exit code: 1]", 1),
        ):
            for is_error in (False, True):
                with self.subTest(shape=label, is_error=is_error):
                    content, exit_code, replace_output, result = self._unwrap(
                        text, "run_command", is_error
                    )
                    self.assertTrue(result.text_slot)
                    self.assertEqual(content, document)
                    self.assertEqual(exit_code, host_exit)
                    # Without a host exit status an error is only diagnosed.
                    self.assertEqual(
                        replace_output, not is_error or host_exit is not None
                    )
                    self.assertEqual(result.recompose(content), text)


class TestCoshNGCompressResponseIntegration(CompressHookTestCase):
    """Integration tests for compress_response_hook.py under Cosh-NG.

    The unified-entry hook (roadmap §5.4) detects Cosh-NG from the
    ``COSH_NG_VERSION`` / ``COSH_RUNTIME`` environment variables injected
    by the host, extracts only ``llmContent`` from the wrapped response,
    and emits the replacement through ``updatedToolResponse``.
    """

    def test_cosh_ng_replacement_field_emitted(self):
        """Cosh-NG path emits updatedToolResponse with compressed llmContent."""
        llm_content = _make_large_llm_content(500)
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": {
                "llmContent": llm_content,
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        self.assertTrue(out.get("suppressOutput"))
        specific = out.get("hookSpecificOutput", {})
        self.assertEqual(specific.get("hookEventName"), "PostToolUse")
        self.assertIn("updatedToolResponse", specific)
        # returnDisplay must never leak into the replacement output.
        self.assertNotIn("returnDisplay", json.dumps(specific))
        self.assertNotIn("Bash completed", specific["updatedToolResponse"])

    def test_cosh_ng_pre_060_version_still_replaces(self):
        """Pre-0.6.0 versions still receive the replacement field.

        The unified-entry envelope carries the replacement exclusively in
        ``updatedToolResponse``; hosts that do not read it keep the
        original output unchanged (cosh-core falls back to the original
        when the field is absent), so no duplicate injection is possible
        and no version gate is needed beyond the unknown-version sentinel.
        """
        llm_content = _make_large_llm_content(500)
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": {
                "llmContent": llm_content,
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.5.0"},
        )
        specific = out.get("hookSpecificOutput", {})
        self.assertIn("updatedToolResponse", specific)

    def test_cosh_ng_fail_open_unknown_runtime_version(self):
        """Cosh-NG detected without a parseable version disables compression."""
        llm_content = _make_large_llm_content(500)
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": {
                "llmContent": llm_content,
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_RUNTIME": "cosh-ng"},
        )
        self.assertEqual(out, {})

    def test_cosh_ng_fail_open_unparseable_version(self):
        """Unparseable COSH_NG_VERSION disables compression (fail open)."""
        llm_content = _make_large_llm_content(500)
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": {
                "llmContent": llm_content,
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "not-a-version"},
        )
        self.assertEqual(out, {})

    def test_cosh_ng_small_response_skipped(self):
        """Small Cosh-NG responses are skipped."""
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": {
                "llmContent": '{"stdout":"hi"}',
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        self.assertEqual(out, {})

    def test_cosh_ng_env_attribution_only(self):
        """Cosh-NG env attribution is emitted even when response is skipped."""
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": {
                "llmContent": '{"stderr":"command not found: foobar","exit_code":127}',
                "returnDisplay": "Bash failed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        specific = out.get("hookSpecificOutput", {})
        self.assertNotIn("updatedToolResponse", specific)
        self.assertIn("additionalContext", specific)
        self.assertIn("ENV_DEPENDENCY_MISSING", specific["additionalContext"])

    def test_cosh_ng_plain_text_llm_content(self):
        """Plain text llmContent is compressed as text."""
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": {
                "llmContent": "x" * 500,
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        specific = out.get("hookSpecificOutput", {})
        self.assertIn("updatedToolResponse", specific)
        self.assertEqual(specific["updatedToolResponse"], "x" * 20)

    def test_cosh_ng_framed_shell_text_preserves_stderr_and_exit_code(self):
        """Real shell framing is detached before Core and re-attached after."""
        stdout = "x" * 500
        stderr = "warning: skipped 2 entries"
        framed = f"{stdout}\n[stderr]\n{stderr}\n[exit code: 0]\n"
        stdin_data = {
            "tool_name": "run_command",
            "tool_response": {
                "llmContent": framed,
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        specific = out.get("hookSpecificOutput", {})
        self.assertEqual(
            specific.get("updatedToolResponse"),
            f"{stdout[:20]}\n[stderr]\n{stderr}\n[exit code: 0]\n",
        )

    def test_cosh_ng_framed_shell_text_preserves_exit_code_without_stderr(self):
        """Trailing exit code framing survives primary-stream compression."""
        stdout = "y" * 500
        framed = f"{stdout}\n[exit code: 0]\n"
        stdin_data = {
            "tool_name": "run_command",
            "tool_response": {
                "llmContent": framed,
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        specific = out.get("hookSpecificOutput", {})
        self.assertEqual(
            specific.get("updatedToolResponse"),
            f"{stdout[:20]}\n[exit code: 0]\n",
        )

    def test_cosh_ng_framed_stderr_only_text_is_compressed_and_reframed(self):
        """A framed stderr-only shell result keeps its leading section marker."""
        stderr = "warning: " + "z" * 500
        framed = f"\n[stderr]\n{stderr}\n[exit code: 1]\n"
        stdin_data = {
            "tool_name": "run_command",
            "tool_response": {
                "llmContent": framed,
                "returnDisplay": "Bash failed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        specific = out.get("hookSpecificOutput", {})
        self.assertEqual(
            specific.get("updatedToolResponse"),
            f"\n[stderr]\n{stderr[:20]}\n[exit code: 1]\n",
        )

    def test_cosh_ng_framed_json_error_with_exit_status_is_compressed_whole(self):
        """JSON a failed command printed is neither diagnosed in part nor misreported.

        The document carries shell-shaped keys and its own ``exit_code``. Once
        the framing is peeled it parses as JSON, so the hook must still send
        the whole stream with the exit status the host printed, and the
        replacement must rebuild the document around the shortened stream.
        """
        self.mock_tokenless = _create_mock_tokenless(
            self.home, behavior="compress-replaceable"
        )
        document = json.dumps(
            {"stdout": "o" * 300, "stderr": "e" * 300, "exit_code": 3}
        )
        stdin_data = {
            "tool_name": "run_command",
            "is_error": True,
            "tool_response": {
                "llmContent": f"{document}\n[exit code: 1]\n",
                "returnDisplay": "Bash failed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.21.0"},
        )
        request = json.loads((self.home / "request.json").read_text())
        self.assertEqual(request["input"]["content"], document)
        self.assertEqual(request["input"]["status"], "error")
        self.assertEqual(request["input"]["exit_code"], 1)
        self.assertTrue(request["input"]["capabilities"]["replace_output"])
        shortened = json.dumps(
            {"stdout": "o" * 20, "stderr": "e" * 20, "exit_code": 3},
            separators=(",", ":"),
        )
        self.assertEqual(
            out["hookSpecificOutput"]["updatedToolResponse"],
            f"{shortened}\n[exit code: 1]\n",
        )

    def test_cosh_ng_framed_json_error_without_exit_status_is_diagnosed_whole(self):
        """Without a host exit status an error is only diagnosed, from the whole stream.

        The document's own ``stderr`` member is not what Core sees.
        """
        document = json.dumps(
            {"stdout": "o" * 300, "stderr": "e" * 300, "exit_code": 3}
        )
        stdin_data = {
            "tool_name": "shell",
            "is_error": True,
            "tool_response": {
                "llmContent": f"{document}\n[stderr]\ninner stderr\n",
                "returnDisplay": "shell",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.21.0"},
        )
        request = json.loads((self.home / "request.json").read_text())
        self.assertEqual(request["input"]["content"], document)
        self.assertNotIn("exit_code", request["input"])
        self.assertFalse(request["input"]["capabilities"]["replace_output"])
        self.assertEqual(out, {})

    def test_cosh_ng_capture_banner_is_kept_out_of_the_compressed_stream(self):
        """A capture status banner is framing and never reaches Core."""
        stdout = "x" * 500
        stderr = "warning: " + "z" * 500
        ok = "\n[exit code: 0]\n"
        failed = "\n[exit code: 1]\n"
        shapes = (
            ("stdout only", f"{stdout}\n{ok}", f"{stdout}\n"),
            ("stdout and stderr", f"{stdout}\n[stderr]\n{stderr}{ok}", stdout),
            ("stderr only", f"\n[stderr]\n{stderr}{failed}", stderr),
            ("leading stderr marker", f"[stderr]\n{stderr}{failed}", stderr),
        )
        for banner in (_PIPE_BANNER, _PUBLIC_DRAIN_BANNER):
            for label, framed, stream in shapes:
                with self.subTest(banner=banner.split(";")[0], shape=label):
                    stdin_data = {
                        "tool_name": "run_command",
                        "tool_response": {
                            "llmContent": f"{banner}{framed}",
                            "returnDisplay": "Bash completed",
                        },
                    }
                    out = self._run_hook(
                        stdin_data,
                        env_overrides={"COSH_NG_VERSION": "0.6.0"},
                    )
                    specific = out.get("hookSpecificOutput", {})
                    # Only the stream was shortened; the banner and the other
                    # framing came back unchanged.
                    self.assertEqual(
                        specific.get("updatedToolResponse"),
                        f"{banner}{framed.replace(stream, stream[:20], 1)}",
                    )

    def test_longer_stderr_is_compressed_without_losing_short_stdout(self):
        """A short stdout must not hide a compressible stderr stream from Core."""
        stdout = "ok\n"
        stderr = "build log: " + "e" * 500
        framed = f"{stdout}\n[stderr]\n{stderr}"
        stdin_data = {
            "tool_name": "shell",
            "tool_response": {
                "llmContent": framed,
                "returnDisplay": "shell",
            },
        }

        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.21.0"},
        )

        request = json.loads((self.home / "request.json").read_text())
        self.assertEqual(request["input"]["content"], stderr)
        self.assertEqual(
            out["hookSpecificOutput"]["updatedToolResponse"],
            f"{stdout}\n[stderr]\n{stderr[:20]}",
        )

    def test_cosh_ng_stderr_marker_inside_stdout_splits_at_the_last_one(self):
        """The last ``[stderr]`` marker opens the stderr section, even in stdout.

        Stdout that prints the marker itself is cut at its last occurrence:
        everything before it is the primary stream and the remainder travels
        verbatim in the stderr position, so the text survives with only the
        compression opportunity reduced.
        """
        head = "y" * 500
        framed = f"{head}\n[stderr]\nfirst\n[stderr]\nsecond\n[exit code: 0]\n"
        stdin_data = {
            "tool_name": "run_command",
            "tool_response": {
                "llmContent": framed,
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        specific = out.get("hookSpecificOutput", {})
        self.assertEqual(
            specific.get("updatedToolResponse"),
            f"{head[:20]}\n[stderr]\nsecond\n[exit code: 0]\n",
        )

    def test_cosh_ng_shell_status_lines_and_budget_notice_stay_verbatim(self):
        """The ``shell`` tool's framing comes back unchanged around the stream.

        ``format_shell_output`` prepends bracketed status lines for an
        incomplete capture, and ``OutputTruncator::truncate`` appends its
        notice once a result exceeds the context budget.
        """
        head = "h" * 500
        warning = "w" * 300
        truncated = f"{_SHELL_STDOUT_BANNER}[exit code: 137]\n"
        cases = (
            ("stdout and stderr", f"{head}\n[stderr]\n{warning}", head),
            (
                "newline-terminated stdout",
                f"{head}\n\n[stderr]\n{warning}\n",
                f"{head}\n",
            ),
            ("stderr only", f"[stderr]\n{warning}", warning),
            ("budget cut", f"{head}{_ENGINE_NOTICE}", head),
            ("truncated capture", f"{truncated}{head}{_ENGINE_NOTICE}", head),
        )
        for label, framed, stream in cases:
            with self.subTest(shape=label):
                stdin_data = {
                    "tool_name": "shell",
                    "tool_response": {
                        "llmContent": framed,
                        "returnDisplay": "shell",
                    },
                }
                out = self._run_hook(
                    stdin_data,
                    env_overrides={"COSH_NG_VERSION": "0.21.0"},
                )
                specific = out.get("hookSpecificOutput", {})
                self.assertEqual(
                    specific.get("updatedToolResponse"),
                    framed.replace(stream, stream[:20], 1),
                )

    def test_cosh_ng_wrapped_string_response(self):
        """A JSON-string wrapper is unwrapped; only llmContent is compressed."""
        llm_content = _make_large_llm_content(500)
        wrapper = json.dumps(
            {"llmContent": llm_content, "returnDisplay": "Bash completed"}
        )
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": wrapper,
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        specific = out.get("hookSpecificOutput", {})
        self.assertIn("updatedToolResponse", specific)
        self.assertNotIn("Bash completed", specific["updatedToolResponse"])

    def test_cosh_ng_no_savings_passes_through(self):
        """When compression yields no savings the original passes through."""
        self.mock_tokenless = _create_mock_tokenless(self.home, behavior="no-savings")
        llm_content = _make_large_llm_content(500)
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": {
                "llmContent": llm_content,
                "returnDisplay": "Bash completed",
            },
        }
        out = self._run_hook(
            stdin_data,
            env_overrides={"COSH_NG_VERSION": "0.6.0"},
        )
        self.assertEqual(out, {})


class TestCopilotShellEnvelopeClassification(CompressHookTestCase):
    """Cross-host regression for string-envelope error classification.

    Protocol v2 moved environment diagnosis into Core, gated on the
    hook-supplied status, so compress_response_hook.py parses string shell
    envelopes (``try_parse_json``, double-unwrap) without a Cosh-NG gate —
    restoring the host-agnostic classification the v1 hook ran hook-side.
    copilot-shell delivers shell output as a plain string envelope, so it
    must keep working through the same parse, and envelope-shaped text
    without error markers must not be misclassified.
    """

    def test_copilot_shell_string_envelope_error_keeps_attribution(self):
        """A failing copilot-shell string envelope is classified as error."""
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": json.dumps(
                {"stderr": "command not found: foobar", "exit_code": 127}
            ),
        }
        out = self._run_hook(stdin_data)
        specific = out.get("hookSpecificOutput", {})
        self.assertNotIn("updatedToolOutput", specific)
        self.assertIn("additionalContext", specific)
        self.assertIn("ENV_DEPENDENCY_MISSING", specific["additionalContext"])

    def test_copilot_shell_envelope_shaped_success_not_misclassified(self):
        """Envelope-shaped output of a successful command stays success."""
        stdin_data = {
            "tool_name": "Bash",
            "tool_response": json.dumps(
                {
                    "exit_code": 0,
                    "stdout": "s" * 300,
                    "stderr": "warning: skipped 2 entries",
                }
            ),
        }
        self.assertEqual(self._run_hook(stdin_data), {})


class TestCoshNGRewriteIntegration(HookIntegrationTestCase):
    """Integration tests for rewrite_hook.py under Cosh-NG."""

    hook_script = REWRITE_HOOK

    def _prepare_sandbox(self) -> None:
        self.home = self.root / "home"
        self.bin_dir = self.root / "bin"
        self.home.mkdir()
        self.bin_dir.mkdir()
        tokenless = self.bin_dir / "tokenless"
        shutil.copy(MOCK_TOKENLESS, tokenless)
        tokenless.chmod(
            tokenless.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        # The mock's shebang resolves through PATH: pin it to this interpreter.
        (self.bin_dir / "python3").symlink_to(sys.executable)
        self.request_log = self.root / "requests.jsonl"
        # Keep the run hermetic: no stats/SLS side channels.
        self.extra_env.update(
            {
                "TOKENLESS_STATS_ENABLED": "0",
                "TOKENLESS_SLS_ENABLED": "0",
                "TOKENLESS_MOCK_BEHAVIOR": "applied",
                "TOKENLESS_MOCK_REQUEST_LOG": str(self.request_log),
            }
        )

    def _path_entries(self, env: dict[str, str]) -> str:
        return f"{self.bin_dir}:/usr/bin:/bin"

    def _requests(self) -> list[dict]:
        with self.request_log.open(encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def test_cosh_ng_pre_tool_emits_tool_input(self):
        """Cosh-NG PreToolUse output uses tool_input patch field."""
        stdin_data = {
            "session_id": "session-1",
            "tool_use_id": "call-1",
            "tool_name": "Bash",
            "hook_event_name": "PreToolUse",
            "tool_input": {"command": "git status"},
        }
        out = self._run_hook(stdin_data, env_overrides={"COSH_NG_VERSION": "0.6.0"})
        specific = out.get("hookSpecificOutput", {})
        self.assertEqual(specific.get("hookEventName"), "PreToolUse")
        self.assertIn("tool_input", specific)
        self.assertIn("updatedInput", specific)
        self.assertEqual(
            specific["tool_input"]["command"],
            specific["updatedInput"]["command"],
        )
        self.assertTrue(
            specific["tool_input"]["command"].endswith("git status")
        )
        # The Cosh-NG runtime markers still win over the manifest-declared
        # agent ID on the PreTool request Core receives.
        requests = self._requests()
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["operation"], "pre_tool")
        self.assertEqual(requests[0]["attribution"]["agent_id"], "cosh-ng")

if __name__ == "__main__":
    unittest.main(verbosity=2)
