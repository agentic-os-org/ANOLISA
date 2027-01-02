#!/usr/bin/env python3
"""Integration tests for compress_response_hook.py.

Validates the PostToolUse hook output contract:
- Replacement semantics: updatedToolOutput replaces (not appends to) original.
- Additivity: additionalContext is reserved for env-attribution diagnostics.
- No duplicate content in the model-visible output.
- Pass-through when compression yields no size reduction.
- Legacy path for non-replacement adapters.
- Hardened permissions on the cached `claude --version` probe.
- A `claude --version` probe that cannot answer fails open.
- A corrupt or incomplete cached probe reads as a miss and is rebuilt.
- A version string that cannot be a version parses as none, never raises.

Uses subprocess to invoke the hook with a mock tokenless binary,
avoiding Python version issues with the hook_utils module.
"""

import ast
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import shutil
import select
import tempfile
import textwrap
import time
import types
import unittest
from unittest import mock

# ``fcntl``, ``pty`` and ``termios`` are POSIX-only, and so is ``select.poll``.
# Only the pty-based host-classification tests need them, and each of those is
# guarded by ``skipIf(os.name == "nt" or pty is None, ...)``. Import them
# defensively: an unconditional top-level import would make module collection
# itself fail on a non-POSIX host, which defeats every skipIf guard below
# (the whole file errors out instead of skipping).
try:
    import fcntl
    import pty
    import termios
except ImportError:  # non-POSIX
    fcntl = None
    pty = None
    termios = None


def _make_large_json_payload(char_target: int = 500) -> dict:
    """Build a JSON payload larger than _MIN_RESPONSE_CHARS (200)."""
    return {
        "stdout": "x" * char_target,
        "stderr": "",
        "exit_code": 0,
        "interrupted": False,
    }


def _create_mock_tokenless(tmpdir: str, behavior: str = "compress") -> str:
    """Create a mock `tokenless` speaking the Protocol v2 PostTool operation.

    Every invocation appends its argv to a `spawn_log` file next to the
    binary, so tests can assert the one-subprocess contract (§5.6). The
    mock also overwrites `request.json` with the latest PostTool input. The
    mock validates the request shape: a malformed request from the
    hook exits non-zero, which the hook fails open on — surfacing
    request-construction bugs as envelope mismatches.

    Behaviors: "compress" applies string-truncation (>20 chars → first 20)
    to the content and responds applied; "no-savings" and "passthrough"
    return the original content under the matching disposition.
    """
    mock_script = os.path.join(tmpdir, "tokenless")

    prologue = textwrap.dedent("""\
        #!/usr/bin/env python3
        import json, os, sys
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "spawn_log"), "a") as log:
            log.write(" ".join(sys.argv[1:]) + "\\n")
        if sys.argv[1:] != ["compress"]:
            sys.exit(2)
        request = json.loads(sys.stdin.read())
        if (request.get("protocol_version") != 2
                or request.get("operation") != "post_tool"
                or "capabilities" not in request.get("input", {})):
            sys.exit(2)
        operation_input = request["input"]
        content = operation_input["content"]
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "request.json"), "w") as captured:
            json.dump(operation_input, captured)

        def respond(output, disposition, additional_context=None, protocol_version=2):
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
                "protocol_version": protocol_version,
                "operation": "post_tool",
                "attribution": request["attribution"],
                "result": result,
            }))

        if operation_input["status"] == "error":
            context = None
            diag_text = (content + "\\n" + operation_input.get("stderr", "")).lower()
            if "command not found" in diag_text:
                context = "[tokenless:env] tool failed: ENV_DEPENDENCY_MISSING."
            respond(content, "tool_error", context)
            sys.exit(0)
        if (not operation_input["capabilities"]["replace_output"]
                or operation_input["content_origin"] == "file_content"
                or len(content) < 200):
            respond(content, "passthrough")
            sys.exit(0)
    """)

    if behavior == "compress":
        script = prologue + textwrap.dedent("""\
            if operation_input["capabilities"].get("replace_with_text"):
                try:
                    json.loads(content)
                except json.JSONDecodeError:
                    respond(content[:20], "applied")
                    sys.exit(0)
            data = json.loads(content)
            if isinstance(data, str):
                data = json.loads(data)
            def truncate_strings(val):
                if isinstance(val, str):
                    return val[:20] if len(val) > 20 else val
                if isinstance(val, dict):
                    return {k: truncate_strings(v) for k, v in val.items()}
                if isinstance(val, list):
                    return [truncate_strings(v) for v in val]
                return val
            compressed = truncate_strings(data)
            respond(json.dumps(compressed, separators=(",", ":")), "applied")
        """)
    elif behavior == "compress-text":
        # Text-slot path: the hook must have declared replace_with_text for
        # the unwrapped shell field; the deterministic head-truncation lets
        # tests assert exactly which field's text was sent.
        script = prologue + textwrap.dedent("""\
            if operation_input["capabilities"].get("replace_with_text") is not True:
                sys.exit(2)
            respond(content[:40], "applied")
        """)
    elif behavior == "no-savings":
        script = prologue + 'respond(content, "no_savings")\n'
    elif behavior == "passthrough":
        script = prologue + 'respond(content, "passthrough")\n'
    elif behavior in ("wrong-protocol-version", "future-protocol-version"):
        version = 1 if behavior == "wrong-protocol-version" else 3
        script = prologue + f'respond(content[:40], "applied", protocol_version={version})\n'
    elif behavior == "error-applied":
        # Variant that returns an applied error-log candidate without additive
        # additional_context (matching retired env attribution in Core).
        script = textwrap.dedent("""\
            #!/usr/bin/env python3
            import json, os, sys
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "spawn_log"), "a") as log:
                log.write(" ".join(sys.argv[1:]) + "\\n")
            request = json.loads(sys.stdin.read())
            operation_input = request["input"]
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "request.json"), "w") as captured:
                json.dump(operation_input, captured)
            content = operation_input["content"]
            result = {
                "output": content[:40],
                "disposition": "applied",
                "content_type": "build_log",
                "applied_operations": ["build_log_reduction"],
                "recoverability": "retrievable",
                "before_tokens": 100,
                "after_tokens": 20,
                "stash_keys": [],
                "tokenizer_id": "heuristic-v1",
            }
            print(json.dumps({
                "protocol_version": 2,
                "operation": "post_tool",
                "attribution": request["attribution"],
                "result": result,
            }))
        """)
    elif behavior == "force-applied":
        script = textwrap.dedent("""\
            #!/usr/bin/env python3
            import json, sys
            json.load(sys.stdin)
            print(json.dumps({
                "protocol_version": 2,
                "operation": "post_tool",
                "result": {
                    "disposition": "applied",
                    "output": json.dumps({"stdout": None, "stderr": "changed"}),
                },
            }))
        """)
    else:
        raise ValueError(f"Unknown behavior: {behavior}")

    with open(mock_script, "w") as f:
        f.write(script)
    os.chmod(mock_script, os.stat(mock_script).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return mock_script


def _spawn_log_lines(mock_tokenless_path: str) -> list:
    """The argv lines the mock recorded, one per tokenless invocation."""
    log_path = os.path.join(os.path.dirname(mock_tokenless_path), "spawn_log")
    try:
        with open(log_path) as f:
            return [line.strip() for line in f if line.strip()]
    except OSError:
        return []


def _create_mock_claude(tmpdir: str, version: str = "2.1.121") -> str:
    """Create a mock claude binary that reports a specific version."""
    mock_script = os.path.join(tmpdir, "claude")
    script = textwrap.dedent(f"""\
        #!/usr/bin/env python3
        import sys
        if "--version" in sys.argv:
            print("{version}")
    """)
    with open(mock_script, "w") as f:
        f.write(script)
    os.chmod(mock_script, os.stat(mock_script).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return mock_script


def _create_broken_mock_claude(tmpdir: str, mode: str) -> str:
    """Create a mock claude whose `--version` probe cannot yield a version.

    Mirrors the three failure branches of `_cached_claude_version`:
    ``exit-nonzero`` (the CLI exits non-zero), ``unparseable`` (it prints
    something with no ``x.y.z`` in it) and ``unspawnable`` (a PATH entry
    that `shutil.which` resolves but `execve` rejects, so `subprocess.run`
    raises). A hanging probe lands in the same `except Exception` branch as
    ``unspawnable``, so it is not exercised separately here.

    ``exit-nonzero`` answers with a *supported* version before failing, so the
    exit status alone has to void an otherwise parseable probe. With an empty
    stdout instead, dropping the ``proc.returncode != 0`` guard would still
    parse to ``None`` and the mode would pass vacuously.
    """
    mock_script = os.path.join(tmpdir, "claude")
    if mode == "unspawnable":
        # Executable bit set so the resolver finds it, but not a valid
        # executable image: execve fails with ENOEXEC.
        with open(mock_script, "wb") as f:
            f.write(b"\x00\x01not-an-executable-image\n")
    elif mode in ("exit-nonzero", "unparseable"):
        body = ('print("2.1.210"); sys.exit(1)' if mode == "exit-nonzero"
                else 'print("Claude Code (no version)")')
        script = textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import sys
            if "--version" in sys.argv:
                {body}
        """)
        with open(mock_script, "w") as f:
            f.write(script)
    else:
        raise ValueError(f"Unknown mode: {mode}")
    os.chmod(mock_script, os.stat(mock_script).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return mock_script


def _claude_cache_key(claude_bin: str) -> str:
    """The key `_cached_claude_version` derives from the claude binary."""
    st = os.stat(claude_bin)
    return f"{claude_bin}:{int(st.st_mtime)}:{st.st_size}"


def _write_version_cache(isolated_home: str, data: bytes) -> str:
    """Stage ~/.tokenless/.claude-version with exact bytes, bypassing the hook.

    Lets a test reproduce the state an interrupted `secure_write_text` leaves
    behind: half a record, or bytes that are not UTF-8 at all.
    """
    cache_dir = os.path.join(isolated_home, ".tokenless")
    os.makedirs(cache_dir, mode=0o700, exist_ok=True)
    cache = os.path.join(cache_dir, ".claude-version")
    with open(cache, "wb") as f:
        f.write(data)
    os.chmod(cache, 0o600)
    return cache


def _read_version_cache(cache: str) -> bytes:
    """The cache file's exact bytes."""
    with open(cache, "rb") as f:
        return f.read()


def _hook_script_path() -> str:
    hooks_dir = os.path.normpath(os.path.join(
        os.path.dirname(__file__),
        os.pardir, "adapters", "tokenless", "common", "hooks",
    ))
    return os.path.join(hooks_dir, "compress_response_hook.py")


def _build_hook_env(agent_id: str, mock_tokenless_path: str,
                    isolated_home: str = None, extra_env: dict = None,
                    cosh_runtime: bool = False) -> dict:
    """Build the environment for a hook subprocess (shared with pty runs).

    ``cosh_runtime`` simulates Cosh runtime detection independently of the
    declared agent ID.
    """
    env = os.environ.copy()
    env.pop("COSH_NG_VERSION", None)
    env.pop("COSH_RUNTIME", None)
    env["TOKENLESS_AGENT_ID"] = agent_id
    if agent_id == "cosh-ng" or cosh_runtime:
        env["COSH_NG_VERSION"] = "0.5.0"
    env["PATH"] = os.path.dirname(mock_tokenless_path) + ":" + env.get("PATH", "")
    # Isolate HOME so hook doesn't read/write ~/.tokenless/.claude-version
    if isolated_home:
        env["HOME"] = isolated_home
    for key, value in (extra_env or {}).items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def _run_hook(stdin_data: dict, agent_id: str, mock_tokenless_path: str,
              isolated_home: str = None, extra_env: dict = None,
              ancestor_cmd: str = None, ancestor_args: list = None,
              stderr_sink: list = None, cosh_runtime: bool = False) -> dict:
    """Run the hook as a subprocess with mocked tokenless binary.

    Args:
        stdin_data: JSON payload to feed to the hook via stdin.
        agent_id: The adapter agent ID (e.g. "claude-code").
        mock_tokenless_path: Path to the mock tokenless binary.
        isolated_home: Temporary HOME directory for the subprocess to avoid
            touching the caller's ~/.tokenless state.
        extra_env: Extra environment variables for the hook subprocess; a
            None value removes the variable from the inherited environment.
        ancestor_cmd: Optional executable that runs the hook as its child,
            placing itself in the hook's process ancestry (used to exercise
            the WorkBuddy CLI host discriminator).
        ancestor_args: Extra argv entries handed to ancestor_cmd before the
            hook command (e.g. hosted-mode flags such as ``--serve``).
        stderr_sink: Optional list; when given, the hook's stderr is appended
            to it so callers can assert on `warn()` diagnostics.
        cosh_runtime: Simulate Cosh runtime detection independently of the
            declared agent ID.

    Returns:
        Parsed JSON output dict from the hook, or a dict with ``_subprocess_error``
        key when the hook exits non-zero.
    """
    hook_path = _hook_script_path()
    env = _build_hook_env(agent_id, mock_tokenless_path, isolated_home,
                          extra_env, cosh_runtime)

    cmd = [sys.executable, hook_path]
    if ancestor_cmd:
        cmd = [ancestor_cmd] + list(ancestor_args or []) + cmd

    proc = subprocess.run(
        cmd,
        input=json.dumps(stdin_data),
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )

    if stderr_sink is not None:
        stderr_sink.append(proc.stderr)

    # Check returncode first — a non-zero exit indicates a real failure
    # (import error, runtime crash, etc.) that should not be silently
    # swallowed as an empty result.
    if proc.returncode != 0:
        return {
            "_subprocess_error": True,
            "_returncode": proc.returncode,
            "_stderr": proc.stderr,
            "_stdout": proc.stdout,
        }

    stdout = proc.stdout.strip()
    if not stdout or stdout == "{}":
        return {}
    try:
        return json.loads(stdout)
    except json.JSONDecodeError:
        return {"_raw_stdout": stdout, "_stderr": proc.stderr}


def _run_hook_in_pty(stdin_data: dict, env: dict, cmd: list) -> dict:
    """Run the hook pipeline inside a fresh controlling terminal.

    The child gets a new session whose controlling terminal is the pty —
    the shape of an interactive CLI session, so the hook's ancestor walk
    observes a controlling terminal on the CLI process regardless of
    whether the test runner itself has one. Echo and output
    post-processing are disabled before any data flows, and the hook's
    stderr goes to /dev/null so only its stdout JSON is captured.

    Callers guard with ``skipIf(os.name == "nt" or pty is None, ...)``; the
    check below keeps an unguarded caller skipping instead of raising
    ``AttributeError`` on a host without the POSIX modules.
    """
    if (
        pty is None
        or fcntl is None
        or termios is None
        or not hasattr(select, "poll")
        or not hasattr(os, "fork")
    ):
        raise unittest.SkipTest("pty-based host classification needs POSIX")
    payload = (json.dumps(stdin_data) + "\n").encode()
    master_fd, slave_fd = pty.openpty()
    attrs = termios.tcgetattr(slave_fd)
    attrs[3] &= ~termios.ECHO   # payload must not bounce into the stream
    attrs[1] &= ~termios.OPOST  # keep the hook's JSON byte-exact
    termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)

    devnull = os.open(os.devnull, os.O_WRONLY)
    child_pid = os.fork()
    if child_pid == 0:
        try:
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
            os.dup2(slave_fd, 0)
            os.dup2(slave_fd, 1)
            os.dup2(devnull, 2)
            for fd in (slave_fd, master_fd, devnull):
                if fd > 2:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            os.execvpe(cmd[0], cmd, env)
        finally:
            os._exit(127)

    os.close(slave_fd)
    os.close(devnull)

    deadline = time.monotonic() + 30
    buf = b""
    try:
        # Canonical mode: deliver the one-line payload, then VEOF flushes
        # EOF to the hook's stdin. poll() (not select()): sandboxed hosts
        # can allocate the master fd beyond FD_SETSIZE.
        view = memoryview(payload)
        while view:
            written = os.write(master_fd, view)
            view = view[written:]
        os.write(master_fd, b"\x04")

        poller = select.poll()
        poller.register(master_fd, select.POLLIN)
        reaped = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("pty hook run timed out")
            try:
                events = poller.poll(200)
            except InterruptedError:
                continue
            got = False
            for _fd, event in events:
                if event & select.POLLIN:
                    try:
                        chunk = os.read(master_fd, 65536)
                    except OSError:
                        chunk = b""
                    if chunk:
                        buf += chunk
                        got = True
            if not reaped:
                pid, _ = os.waitpid(child_pid, os.WNOHANG)
                if pid == child_pid:
                    reaped = True
            if reaped and not got:
                break
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
    out = buf.decode("utf-8", "replace").replace("\r", "").strip()
    if not out or out == "{}":
        return {}
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return {"_raw_stdout": out}


_needs_py39 = sys.version_info < (3, 9)


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestBinaryFallbackPaths(unittest.TestCase):
    @staticmethod
    def _hook_utils() -> types.ModuleType:
        hooks_dir = os.path.normpath(os.path.join(
            os.path.dirname(__file__),
            os.pardir, "adapters", "tokenless", "common", "hooks",
        ))
        sys.path.insert(0, hooks_dir)
        try:
            import hook_utils
        finally:
            sys.path.pop(0)
        return hook_utils

    @staticmethod
    def _codex_check_tokenless() -> types.ModuleType:
        script_path = os.path.normpath(
            os.path.join(
                os.path.dirname(__file__),
                os.pardir,
                "adapters",
                "tokenless",
                "codex",
                "scripts",
                "check-tokenless",
            )
        )
        loader = importlib.machinery.SourceFileLoader(
            "codex_check_tokenless", script_path
        )
        spec = importlib.util.spec_from_loader("codex_check_tokenless", loader)
        if spec is None or spec.loader is None:
            raise RuntimeError("unable to load codex check-tokenless")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_supported_install_layouts_are_covered(self) -> None:
        paths = self._hook_utils()._known_binary_paths("tokenless", "/home/alice")
        expected = (
            "/home/alice/.local/bin/tokenless",
            "/usr/local/bin/tokenless",
            "/usr/bin/tokenless",
        )
        self.assertEqual(paths, expected)

    def test_binaries_skip_retired_tokenless_helper_dirs(self) -> None:
        # RTK is linked into tokenless; no layout carries a standalone helper.
        for name in ("docker", "rtk"):
            with self.subTest(name=name):
                paths = self._hook_utils()._known_binary_paths(name, "/home/alice")
                self.assertIn(f"/home/alice/.local/bin/{name}", paths)
                self.assertIn(f"/usr/local/bin/{name}", paths)
                self.assertIn(f"/usr/bin/{name}", paths)
                self.assertFalse(any("tokenless" in path for path in paths))

    def test_user_layouts_require_an_absolute_home(self) -> None:
        hook_utils = self._hook_utils()
        for home in ("", "relative/home"):
            with self.subTest(home=home):
                paths = hook_utils._known_binary_paths("tokenless", home)
                self.assertTrue(all(os.path.isabs(path) for path in paths))
                self.assertFalse(any(".local" in path for path in paths))

    def test_codex_check_tokenless_uses_canonical_order(self) -> None:
        paths = self._codex_check_tokenless()._known_tokenless_paths("/home/alice")
        self.assertEqual(
            paths,
            (
                "/home/alice/.local/bin/tokenless",
                "/usr/local/bin/tokenless",
                "/usr/bin/tokenless",
                "/home/alice/.local/share/anolisa/tokenless/tokenless",
                "/home/alice/.local/lib/anolisa/tokenless/tokenless",
            ),
        )

    def test_codex_check_tokenless_rejects_invalid_home(self) -> None:
        check_tokenless = self._codex_check_tokenless()
        for home in ("", "relative/home"):
            with self.subTest(home=home):
                paths = check_tokenless._known_tokenless_paths(home)
                self.assertEqual(
                    paths,
                    ("/usr/local/bin/tokenless", "/usr/bin/tokenless"),
                )

    def test_resolver_finds_user_install_without_path(self) -> None:
        hook_utils = self._hook_utils()
        with tempfile.TemporaryDirectory() as home:
            local_bin = os.path.join(home, ".local", "bin")
            os.makedirs(local_bin)
            tokenless_path = os.path.join(local_bin, "tokenless")
            with open(tokenless_path, "w", encoding="utf-8") as handle:
                handle.write("#!/bin/sh\n")
            os.chmod(tokenless_path, 0o755)

            hook_utils._resolved_cache.clear()
            with (
                mock.patch.dict(os.environ, {"HOME": home}),
                mock.patch.object(hook_utils.shutil, "which", return_value=None),
            ):
                self.assertEqual(hook_utils.resolve_binary("tokenless"), tokenless_path)
            hook_utils._resolved_cache.clear()

    def test_resolver_prefers_user_layout_to_explicit_legacy_fallback(self) -> None:
        hook_utils = self._hook_utils()
        with tempfile.TemporaryDirectory() as home:
            local_bin = os.path.join(home, ".local", "bin")
            legacy_bin = os.path.join(home, "legacy")
            os.makedirs(local_bin)
            os.makedirs(legacy_bin)
            user_tokenless = os.path.join(local_bin, "tokenless")
            legacy_tokenless = os.path.join(legacy_bin, "tokenless")
            for path in (user_tokenless, legacy_tokenless):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("#!/bin/sh\n")
                os.chmod(path, 0o755)

            hook_utils._resolved_cache.clear()
            with (
                mock.patch.dict(os.environ, {"HOME": home}),
                mock.patch.object(hook_utils.shutil, "which", return_value=None),
            ):
                self.assertEqual(
                    hook_utils.resolve_binary("tokenless", legacy_tokenless), user_tokenless
                )
            hook_utils._resolved_cache.clear()


class TestSkillFrontmatter(unittest.TestCase):
    def test_optional_utf8_bom(self) -> None:
        detect = TestBinaryFallbackPaths._hook_utils().is_skill_file
        for bom in ("", "\ufeff"):
            for field in ("name", "description"):
                with self.subTest(bom=bom, field=field):
                    self.assertTrue(detect(f"{bom}---\r\n{field}: demo\r\n---\r\nBody"))
            with self.subTest(bom=bom, case="plain text"):
                self.assertFalse(detect(f"{bom}plain text\nname: demo"))
            with self.subTest(bom=bom, case="unrelated metadata"):
                self.assertFalse(detect(f"{bom}---\ntitle: demo\n---"))
        self.assertFalse(detect("\ufeff\ufeff---\nname: demo\n---\nBody"))

    def test_codex_passes_through_skill_with_bom(self) -> None:
        adapters = os.path.join(os.path.dirname(__file__), "..", "adapters", "tokenless")
        hooks = os.path.join(adapters, "common", "hooks")
        with mock.patch.object(sys, "path", [adapters, hooks, *sys.path]):
            import hook_dispatch

            adapter = hook_dispatch.load_adapter("codex")

        skill = "\ufeff---\nname: demo\n---\nBody"
        for response in (skill, {"llmContent": skill}):
            with self.subTest(response=response):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout), self.assertRaises(
                    SystemExit
                ) as skipped:
                    adapter.response({"tool_name": "Read", "tool_response": response})
                self.assertEqual(skipped.exception.code, 0)
                self.assertEqual(json.loads(stdout.getvalue()), {})


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestRetrieveCommandClassifier(unittest.TestCase):
    @staticmethod
    def _classify(tool_name: str, command: object) -> bool:
        hook_utils = TestBinaryFallbackPaths._hook_utils()
        return hook_utils.is_tokenless_retrieve_command(
            tool_name, {"command": command}
        )

    def test_accepts_generated_and_direct_retrieve_commands(self):
        marker = "<<tokenless:0123456789abcdef01234567>>"
        commands = (
            f"tokenless retrieve '{marker}'",
            f'tokenless retrieve "{marker}"',
            "tokenless retrieve ABCDEF0123456789ABCDEF01",
        )
        for command in commands:
            with self.subTest(command=command):
                self.assertTrue(self._classify("Bash", command))

    def test_rejects_non_retrieve_shell_syntax_and_invalid_boundaries(self):
        marker = "<<tokenless:0123456789abcdef01234567>>"
        cases = (
            ("Read", f"tokenless retrieve '{marker}'"),
            ("Bash", f"relative/tokenless retrieve '{marker}'"),
            ("Bash", f"/usr/bin/tokenless retrieve '{marker}'"),
            ("Bash", f"'/usr/local/bin/tokenless' retrieve '{marker}'"),
            ("Bash", f"'/tmp/tokenless test/tokenless' retrieve '{marker}'"),
            ("Bash", f"tokenless retrieve {marker}"),
            ("Bash", "tokenless retrieve 0123456789abcdef01234567 # comment"),
            ("Bash", "tokenless retrieve 0123456789abcdef0123456\\7"),
            ("Bash", "tokenless retrieve $'0123456789abcdef01234567'"),
            ("Bash", "tokenless retrieve\n0123456789abcdef01234567"),
            ("Bash", "tokenless retrieve 0123456789abcdef01234567\u00a0"),
            ("Bash", f"tokenless retrieve '{marker}' | jq ."),
            ("Bash", f"tokenless retrieve '{marker}' > recovered.json"),
            ("Bash", f"tokenless retrieve '{marker}'; echo done"),
            ("Bash", f"tokenless retrieve '{marker}' extra"),
            ("Bash", "tokenless retrieve <<tokenless:not-a-hash>>"),
            ("Bash", "tokenless retrieve 'unterminated"),
            ("Bash", 42),
        )
        for tool_name, command in cases:
            with self.subTest(tool_name=tool_name, command=command):
                self.assertFalse(self._classify(tool_name, command))

    def test_recovery_requires_bare_tokenless_on_path(self):
        hook_utils = TestBinaryFallbackPaths._hook_utils()
        with mock.patch.object(hook_utils.shutil, "which", return_value=None):
            self.assertFalse(hook_utils.tokenless_retrieve_command_available())
        with mock.patch.object(
            hook_utils.shutil, "which", return_value="/usr/bin/tokenless"
        ):
            self.assertTrue(hook_utils.tokenless_retrieve_command_available())


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestReplacementProtocol(unittest.TestCase):
    """Verify updatedToolOutput replacement semantics."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
        self.mock_bin = _create_mock_tokenless(self.tmpdir, "compress")
        self.mock_claude = _create_mock_claude(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.isolated_home, ignore_errors=True)

    def test_non_cosh_results_keep_wrapper_named_business_fields(self):
        """Replacement hosts keep fields that only resemble Cosh wrappers."""
        for agent_id in ("claude-code", "qoder-cli", "qwenwork", "opencode"):
            for field in ("llmContent", "returnDisplay"):
                for serialized in (False, True):
                    with self.subTest(
                        agent=agent_id, field=field, serialized=serialized
                    ):
                        payload = {
                            field: {"message": "response details " * 30},
                            "record_id": "record-123",
                            "next_cursor": "page-2",
                        }
                        tool_response = json.dumps(payload) if serialized else payload
                        result = _run_hook(
                            {
                                "tool_name": "mcp__reports__get_report",
                                "tool_response": tool_response,
                                "session_id": "s",
                                "tool_use_id": "t",
                            },
                            agent_id=agent_id,
                            mock_tokenless_path=self.mock_bin,
                            isolated_home=self.isolated_home,
                        )
                        self.assertNotIn("_subprocess_error", result)
                        with open(os.path.join(self.tmpdir, "request.json")) as f:
                            request = json.load(f)
                        self.assertEqual(json.loads(request["content"]), payload)
                        replacement = result["hookSpecificOutput"]["updatedToolOutput"]
                        if isinstance(replacement, str):
                            replacement = json.loads(replacement)
                        self.assertEqual(replacement["record_id"], payload["record_id"])
                        self.assertEqual(replacement["next_cursor"], payload["next_cursor"])
                        self.assertIn(field, replacement)

    def test_cosh_runtime_overrides_declared_replacement_host(self):
        payload = {"message": "response details " * 30}
        wrapper = {"llmContent": payload, "returnDisplay": "display-only text"}
        for agent_id in ("claude-code", "qoder-cli", "qwenwork", "opencode"):
            for serialized in (False, True):
                with self.subTest(agent=agent_id, serialized=serialized):
                    result = _run_hook(
                        {
                            "tool_name": "mcp__reports__get_report",
                            "tool_response": json.dumps(wrapper) if serialized else wrapper,
                        },
                        agent_id=agent_id,
                        mock_tokenless_path=self.mock_bin,
                        isolated_home=self.isolated_home,
                        cosh_runtime=True,
                    )
                    self.assertNotIn("_subprocess_error", result)
                    with open(os.path.join(self.tmpdir, "request.json")) as f:
                        request = json.load(f)
                    self.assertEqual(json.loads(request["content"]), payload)
                    specific = result["hookSpecificOutput"]
                    self.assertEqual(
                        json.loads(specific["updatedToolResponse"]),
                        {"message": payload["message"][:20]},
                    )
                    self.assertNotIn("updatedToolOutput", specific)

    def test_cosh_runtime_preserves_wrapped_error_for_declared_replacement_host(self):
        failure = {"stderr": "sh: rg: command not found", "exitCode": 127}
        wrapper = {"llmContent": failure, "returnDisplay": "command failed"}
        for agent_id in ("claude-code", "qoder-cli", "qwenwork", "opencode"):
            for serialized in (False, True):
                with self.subTest(agent=agent_id, serialized=serialized):
                    result = _run_hook(
                        {
                            "tool_name": "run_shell_command",
                            "tool_response": json.dumps(wrapper) if serialized else wrapper,
                        },
                        agent_id=agent_id,
                        mock_tokenless_path=self.mock_bin,
                        isolated_home=self.isolated_home,
                        cosh_runtime=True,
                    )
                    self.assertNotIn("_subprocess_error", result)
                    with open(os.path.join(self.tmpdir, "request.json")) as f:
                        request = json.load(f)
                    self.assertEqual(request["status"], "error")
                    self.assertEqual(request["content"], failure["stderr"])
                    specific = result["hookSpecificOutput"]
                    self.assertIn("ENV_DEPENDENCY_MISSING", specific["additionalContext"])
                    self.assertNotIn("updatedToolResponse", specific)
                    self.assertNotIn("updatedToolOutput", specific)

    def test_nonreplacement_wrappers_keep_error_attribution(self):
        failure = {"stderr": "sh: rg: command not found", "exitCode": 127}
        for agent_id in ("copilot-shell", "qwencode", "unknown"):
            for payload in (
                {"llmContent": failure, "returnDisplay": "command failed"},
                json.dumps({"llmContent": failure, "returnDisplay": "command failed"}),
                {"returnDisplay": failure},
            ):
                with self.subTest(agent=agent_id, payload=payload):
                    result = _run_hook(
                        {"tool_name": "run_shell_command", "tool_response": payload},
                        agent_id=agent_id,
                        mock_tokenless_path=self.mock_bin,
                        isolated_home=self.isolated_home,
                    )
                    self.assertNotIn("_subprocess_error", result)
                    specific = result["hookSpecificOutput"]
                    self.assertIn("ENV_DEPENDENCY_MISSING", specific["additionalContext"])
                    self.assertNotIn("updatedToolOutput", specific)

    def test_qwencode_error_status_is_independent_of_wrapper_encoding(self):
        failure = {"stderr": "sh: rg: command not found", "exitCode": 127}
        cases = {
            "returnDisplay exitCode": {"returnDisplay": failure},
            "outer isError": {
                "llmContent": failure["stderr"],
                "returnDisplay": "command failed",
                "isError": True,
            },
        }
        for name, wrapper in cases.items():
            for serialized in (False, True):
                with self.subTest(case=name, serialized=serialized):
                    result = _run_hook(
                        {
                            "tool_name": "run_shell_command",
                            "tool_response": json.dumps(wrapper) if serialized else wrapper,
                        },
                        agent_id="qwencode",
                        mock_tokenless_path=self.mock_bin,
                        isolated_home=self.isolated_home,
                    )
                    self.assertNotIn("_subprocess_error", result)
                    with open(os.path.join(self.tmpdir, "request.json")) as f:
                        request = json.load(f)
                    self.assertEqual(request["status"], "error")
                    self.assertEqual(request["content"], failure["stderr"])
                    specific = result["hookSpecificOutput"]
                    self.assertIn("ENV_DEPENDENCY_MISSING", specific["additionalContext"])
                    self.assertNotIn("updatedToolOutput", specific)

    def test_qwencode_bare_serialized_json_keeps_business_is_error_field(self):
        payload = {"isError": True, "description": "example result " * 25}
        result = _run_hook(
            {
                "tool_name": "mcp__reports__get_report",
                "tool_response": json.dumps(payload),
            },
            agent_id="qwencode",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertNotIn("_subprocess_error", result)
        with open(os.path.join(self.tmpdir, "request.json")) as f:
            request = json.load(f)
        self.assertEqual(request["status"], "success")
        self.assertEqual(json.loads(request["content"]), payload)

    def test_claude_code_uses_updated_tool_output(self):
        """Claude Code adapter should use updatedToolOutput, not additionalContext."""
        large_payload = _make_large_json_payload()

        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "test-session",
                "tool_use_id": "toolu_test",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertEqual(hso.get("hookEventName"), "PostToolUse")
        self.assertIn("updatedToolOutput", hso,
                       "Claude Code should use updatedToolOutput for replacement")
        self.assertNotIn("additionalContext", hso,
                         "Compressed content must not be in additionalContext (duplication)")

    def test_qoder_cli_serializes_generic_structured_output(self):
        """Generic structured results remain visible as JSON text in Qoder."""
        large_payload = _make_large_json_payload()

        result = _run_hook(
            {
                "tool_name": "CustomTool",
                "tool_response": large_payload,
                "session_id": "test-session",
                "tool_use_id": "toolu_test",
            },
            agent_id="qoder-cli",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertEqual(hso.get("hookEventName"), "PostToolUse")
        self.assertIn("updatedToolOutput", hso,
                      "Qoder CLI should use updatedToolOutput for replacement")
        updated_output = hso["updatedToolOutput"]
        self.assertIsInstance(
            updated_output,
            str,
            "Only a rewrapped native Bash stdout uses Qoder's object renderer",
        )
        compressed_data = json.loads(updated_output)
        self.assertEqual(compressed_data["stdout"], "x" * 20)
        self.assertEqual(compressed_data["stderr"], "")
        self.assertEqual(compressed_data["exit_code"], 0)
        self.assertFalse(compressed_data["interrupted"])
        self.assertNotIn("additionalContext", hso,
                         "Qoder compressed content must not be additive")

    def test_qwenwork_replaces_shell_and_mcp_outputs(self):
        large_payload = _make_large_json_payload()
        for tool in ("Bash", "mcp__office__list_rows"):
            for response in (large_payload, json.dumps(large_payload)):
                with self.subTest(tool=tool, response_type=type(response).__name__):
                    result = _run_hook(
                        {
                            "tool_name": tool,
                            "tool_response": response,
                            "session_id": "test-session",
                            "tool_use_id": "toolu_test",
                        },
                        agent_id="qwenwork",
                        mock_tokenless_path=self.mock_bin,
                        isolated_home=self.isolated_home,
                    )
                    hso = result["hookSpecificOutput"]
                    self.assertEqual(hso["hookEventName"], "PostToolUse")
                    replacement = hso["updatedToolOutput"]
                    if tool == "Bash" and isinstance(response, dict):
                        self.assertEqual(replacement, "x" * 20)
                    else:
                        self.assertIsInstance(replacement, type(response))
                        if isinstance(replacement, str):
                            replacement = json.loads(replacement)
                        self.assertEqual(replacement, {**large_payload, "stdout": "x" * 20})
                    self.assertNotIn("additionalContext", hso)

    def test_qwenwork_mcp_telemetry_cannot_replace_real_output(self):
        telemetry = {
            "mcp_operation": "call",
            "mcp_invocation_path": "lazy",
            "mcp_operation_outcome": "success",
            "mcp_tool_name": "synthetic_tool_" * 40,
        }
        for tool in ("mcp_list", "mcp_get", "mcp_call"):
            with self.subTest(tool=tool):
                result = _run_hook(
                    {"tool_name": tool, "tool_response": telemetry},
                    agent_id="qwenwork",
                    mock_tokenless_path=self.mock_bin,
                    isolated_home=self.isolated_home,
                )
                self.assertEqual(result, {})
        self.assertEqual(_spawn_log_lines(self.mock_bin), [])

        for agent, tool, response in (
            ("claude-code", "mcp_call", telemetry),
            ("qwenwork", "mcp__office__list_rows", telemetry),
            ("qwenwork", "mcp_call", {"records": "x" * 500}),
            ("qwenwork", "mcp_call", json.dumps({"records": "x" * 500})),
        ):
            with self.subTest(agent=agent, tool=tool):
                result = _run_hook(
                    {"tool_name": tool, "tool_response": response},
                    agent_id=agent,
                    mock_tokenless_path=self.mock_bin,
                    isolated_home=self.isolated_home,
                )
                self.assertIn("updatedToolOutput", result["hookSpecificOutput"])

    def test_opencode_uses_string_replacement(self):
        """OpenCode should receive a replacement that its plugin can apply."""
        large_payload = _make_large_json_payload()

        result = _run_hook(
            {
                "tool_name": "bash",
                "tool_response": json.dumps(large_payload),
                "session_id": "test-session",
                "tool_use_id": "toolu_test",
            },
            agent_id="opencode",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertEqual(hso.get("hookEventName"), "PostToolUse")
        self.assertIsInstance(hso.get("updatedToolOutput"), str)
        self.assertNotIn("additionalContext", hso,
                         "OpenCode compressed content must not be additive")

    def test_business_exit_code_is_not_a_process_failure(self):
        payload = {
            "exitCode": 1,
            "error": "business status, not a host execution failure",
            "message": "permission denied is a documented business status " * 12,
        }
        result = _run_hook(
            {
                "tool_name": "mcp__analytics_report",
                "tool_response": payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertIn("updatedToolOutput", hso)
        self.assertNotIn("additionalContext", hso)

    def test_cosh_ng_nested_shell_failure_uses_llm_content_status(self):
        result = _run_hook(
            {
                "tool_name": "run_shell_command",
                "tool_response": {
                    "llmContent": {
                        "stdout": "",
                        "stderr": "sh: rg: command not found",
                        "exitCode": 127,
                    },
                    "returnDisplay": "ran `rg pattern` (exit 127)",
                },
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="cosh-ng",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertIn("ENV_DEPENDENCY_MISSING", hso.get("additionalContext", ""))
        self.assertNotIn("updatedToolResponse", hso)

    def test_replacement_is_smaller(self):
        """The replacement output should be smaller than the original."""
        large_payload = _make_large_json_payload(1000)

        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        replacement = hso.get("updatedToolOutput", "")
        original_size = len(json.dumps(large_payload, separators=(",", ":")))
        replacement_size = (
            len(json.dumps(replacement, separators=(",", ":")))
            if isinstance(replacement, (dict, list))
            else len(str(replacement))
        )
        self.assertLess(replacement_size, original_size,
                        "Replacement should be smaller than original")

    def test_replacement_content_structure(self):
        """Replacement should contain compressed stdout and valid schema fields."""
        large_payload = _make_large_json_payload()

        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        replacement = hso.get("updatedToolOutput", "")

        # The mock compressor truncates strings > 20 chars, so stdout should
        # be truncated. Verify the compressed content is present and parseable.
        # Note: updatedToolOutput may be a JSON string or already-parsed dict
        # depending on how the hook encodes it.
        if isinstance(replacement, str):
            try:
                compressed_data = json.loads(replacement)
            except json.JSONDecodeError:
                self.fail(f"updatedToolOutput should be valid JSON, got: {replacement!r}")
        elif isinstance(replacement, (dict, list)):
            compressed_data = replacement
        else:
            self.fail(f"updatedToolOutput unexpected type: {type(replacement)}")

        # Verify stdout field was compressed to exactly 20 chars by mock
        # (mock truncates strings > 20 to their first 20 chars).
        self.assertIn("stdout", compressed_data,
                       "Compressed output should preserve stdout key")
        self.assertEqual(compressed_data["stdout"], "x" * 20,
                         "stdout should be truncated to exactly 'x' * 20")

        # Verify schema fields are preserved with correct values
        self.assertEqual(compressed_data["exit_code"], 0)
        self.assertEqual(compressed_data["interrupted"], False)

    def test_no_duplicate_content(self):
        """The original sentinel must not appear alongside compressed output."""
        sentinel = "UNIQUE_SENTINEL_12345"
        # Mock truncates strings > 20 chars; sentinel is 21 chars,
        # so truncated form is first 20 chars.
        truncated_sentinel = sentinel[:20]
        payload = {"stdout": sentinel * 30, "stderr": "", "exit_code": 0, "interrupted": False}

        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})

        # additionalContext must not contain compressed content
        additional = hso.get("additionalContext", "")
        self.assertNotIn(sentinel, additional,
                         "additionalContext must not contain compressed content")

        # updatedToolOutput should exist and contain the truncated sentinel
        self.assertIn("updatedToolOutput", hso,
                       "Claude Code should use updatedToolOutput")
        updated = hso["updatedToolOutput"]
        if isinstance(updated, str):
            updated_data = json.loads(updated)
        else:
            updated_data = updated

        # The mock truncates the sentinel (21 chars) to its first 20 chars.
        # Assert the truncated form IS present (proves content wasn't lost).
        self.assertIn("stdout", updated_data,
                       "updatedToolOutput should contain stdout field")
        self.assertEqual(updated_data["stdout"], truncated_sentinel,
                         "stdout should be the truncated sentinel (first 20 chars)")

        # Full sentinel must NOT appear (proves content wasn't duplicated)
        updated_str = json.dumps(updated) if isinstance(updated, (dict, list)) else str(updated)
        self.assertNotIn(sentinel * 30, updated_str,
                         "updatedToolOutput must not contain the full original sentinel")


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestClaudeMcpSnapshot(unittest.TestCase):
    tool = "mcp__playwright__browser_snapshot"
    snapshot = (
        "### Page\n- Page URL: https://example.test/\n### Snapshot\n```yaml\n"
        + "".join(f'- link "Link {i}" [ref=e{i}] [cursor=pointer]\n' for i in range(1, 41))
        + "```\n"
    )

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        _create_mock_claude(self.directory)

    def run_snapshot(self, response: list, behavior: str, **event: object) -> tuple:
        binary = _create_mock_tokenless(self.directory, behavior)
        result = _run_hook(
            {"tool_name": self.tool, "tool_response": response, **event},
            agent_id="claude-code",
            mock_tokenless_path=binary,
            isolated_home=self.directory,
        )
        self.assertNotIn("_subprocess_error", result)
        with open(os.path.join(self.directory, "request.json")) as captured:
            return json.load(captured), result

    def test_single_text_block_round_trips_its_mcp_envelope(self) -> None:
        original = {"type": "text", "text": self.snapshot, "_meta": {"index": 0}}
        request, result = self.run_snapshot([original], "compress-text")
        self.assertEqual(request["content"], self.snapshot)
        self.assertEqual(request["content_origin"], "api_response")
        self.assertTrue(request["capabilities"]["replace_with_text"])
        self.assertEqual(
            result["hookSpecificOutput"]["updatedToolOutput"],
            [{**original, "text": self.snapshot[:40]}],
        )

    def test_no_savings_keeps_the_original_output(self) -> None:
        request, result = self.run_snapshot(
            [{"type": "text", "text": self.snapshot}], "no-savings",
        )
        self.assertEqual(request["content"], self.snapshot)
        self.assertEqual(result, {})

    def test_multiple_blocks_remain_a_structured_result(self) -> None:
        blocks = [
            {"type": "text", "text": self.snapshot},
            {"type": "image", "data": "abcd", "mimeType": "image/png"},
        ]
        request, result = self.run_snapshot(blocks, "no-savings")
        self.assertEqual(json.loads(request["content"]), blocks)
        self.assertFalse(request["capabilities"]["replace_with_text"])
        self.assertEqual(result, {})

    def test_error_keeps_original_result_and_disables_replacement(self) -> None:
        blocks = [{"type": "text", "text": self.snapshot}]
        request, result = self.run_snapshot(blocks, "no-savings", is_error=True)
        self.assertEqual(json.loads(request["content"]), blocks)
        self.assertEqual(request["status"], "error")
        self.assertFalse(request["capabilities"]["replace_output"])
        self.assertEqual(result, {})

    def test_other_mcp_call_keeps_its_structured_slot(self) -> None:
        blocks = [{"type": "text", "text": self.snapshot}]
        request, result = self.run_snapshot(
            blocks, "no-savings", tool_name="mcp__example__status",
        )
        self.assertEqual(json.loads(request["content"]), blocks)
        self.assertFalse(request["capabilities"]["replace_with_text"])
        self.assertEqual(result, {})


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestClaudeVersionCacheHardening(unittest.TestCase):
    """The cached `claude --version` probe is private state under ~/.tokenless.

    Replacement capability is gated on the detected Claude Code version, so the
    hook caches the probe in ~/.tokenless/.claude-version. On a shared HOME a
    world-readable cache would leak which CLI version a user runs, and a
    world-writable one would let a co-tenant pin a fake version and flip the
    replacement decision. `secure_write_text` is what keeps it 0600 inside a
    0700 directory; assert that here so the guarantee cannot silently regress.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
        self.mock_bin = _create_mock_tokenless(self.tmpdir, "compress")
        self.mock_claude = _create_mock_claude(self.tmpdir, "2.1.210")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.isolated_home, ignore_errors=True)

    def test_version_cache_is_0600_inside_a_0700_dir(self):
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": _make_large_json_payload(),
                "session_id": "test-session",
                "tool_use_id": "toolu_test",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")

        cache_dir = os.path.join(self.isolated_home, ".tokenless")
        cache = os.path.join(cache_dir, ".claude-version")
        self.assertTrue(os.path.isfile(cache),
                        f"version cache was not written: {cache}")
        self.assertEqual(
            stat.S_IMODE(os.stat(cache_dir).st_mode), 0o700,
            "~/.tokenless must not be group/world accessible",
        )
        self.assertEqual(
            stat.S_IMODE(os.stat(cache).st_mode), 0o600,
            ".claude-version must be owner-only",
        )

    @unittest.skipUnless(os.name == "posix", "POSIX file modes are required")
    def test_secure_write_text_tightens_existing_file_and_replaces_symlink(self):
        secure_write_text = TestBinaryFallbackPaths._hook_utils().secure_write_text

        target = os.path.join(self.isolated_home, ".tokenless", "state.txt")
        os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write("old")
        os.chmod(target, 0o644)

        observed_modes = []
        real_replace = os.replace

        def spy_replace(src, dst):
            observed_modes.append(stat.S_IMODE(os.stat(src).st_mode))
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=spy_replace):
            secure_write_text(target, "new-content")
        self.assertEqual(observed_modes, [0o600])
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        with open(target, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "new-content")

        victim = os.path.join(self.isolated_home, "victim.txt")
        with open(victim, "w", encoding="utf-8") as f:
            f.write("untouched")
        link_path = os.path.join(self.isolated_home, ".tokenless", "link.txt")
        os.symlink(victim, link_path)

        secure_write_text(link_path, "replaced")
        self.assertFalse(os.path.islink(link_path))
        self.assertEqual(stat.S_IMODE(os.stat(link_path).st_mode), 0o600)
        with open(victim, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "untouched")

    def test_secure_write_text_relative_bare_filename(self):
        secure_write_text = TestBinaryFallbackPaths._hook_utils().secure_write_text

        prev_cwd = os.getcwd()
        try:
            os.chdir(self.isolated_home)
            secure_write_text("bare.txt", "bare-content")
        finally:
            os.chdir(prev_cwd)

        bare_path = os.path.join(self.isolated_home, "bare.txt")
        with open(bare_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "bare-content")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(bare_path).st_mode), 0o600)

    def test_secure_write_text_cleans_up_temp_file_on_replace_failure(self):
        secure_write_text = TestBinaryFallbackPaths._hook_utils().secure_write_text

        state_dir = os.path.join(self.isolated_home, ".tokenless")
        target = os.path.join(state_dir, "keep.txt")
        secure_write_text(target, "original")

        with mock.patch("os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                secure_write_text(target, "partial")

        with open(target, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "original")
        leftovers = [n for n in os.listdir(state_dir) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_secure_write_text_cleans_up_when_close_fails(self):
        secure_write_text = TestBinaryFallbackPaths._hook_utils().secure_write_text

        state_dir = os.path.join(self.isolated_home, ".tokenless")
        target = os.path.join(state_dir, "state.txt")
        secure_write_text(target, "original")

        with mock.patch("os.fdopen", side_effect=OSError(28, "No space left on device")), \
             mock.patch("os.close", side_effect=OSError(4, "Interrupted system call")):
            with self.assertRaises(OSError) as ctx:
                secure_write_text(target, "new")

        self.assertEqual(ctx.exception.errno, 28)
        with open(target, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "original")
        leftovers = [n for n in os.listdir(state_dir) if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestClaudeVersionProbeFailure(unittest.TestCase):
    """A `claude --version` probe that cannot answer must fail open.

    Replacement capability is gated on the detected Claude Code version, so a
    probe that yields nothing is an ordinary deployment state rather than an
    exotic one: the CLI can exit non-zero, print a banner with no `x.y.z` in
    it, or be unspawnable. `_cached_claude_version` returns None for all
    three, and the hook must then declare no replacement capability — never
    emit `updatedToolOutput`, and never fall back to appending the compressed
    copy through `additionalContext` beside the still-visible original.

    The payload below is compressible and the mock *would* replace it, so a
    regression that reads "version unknown" as "new enough" fails loudly
    instead of passing vacuously. The `exit-nonzero` mock likewise prints a
    supported version before failing, so that subtest pins the exit-status
    guard rather than an empty stdout that parses to None anyway. A failed
    probe must also leave ~/.tokenless/.claude-version unwritten: only a
    parsed version is cached, so one broken invocation cannot pin a verdict
    for later ones.
    """

    # One entry per failure branch of `_cached_claude_version`.
    BROKEN_PROBE_MODES = ("exit-nonzero", "unparseable", "unspawnable")

    def test_broken_probe_disables_replacement_and_fails_open(self) -> None:
        for mode in self.BROKEN_PROBE_MODES:
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as directory:
                    isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
                    try:
                        binary = _create_mock_tokenless(directory, "compress-text")
                        _create_broken_mock_claude(directory, mode)
                        stderr: list = []
                        result = _run_hook(
                            {"tool_name": "Grep", "tool_response": {
                                "mode": "content", "content": "file.rs:1:match\n" * 20,
                            }},
                            "claude-code", binary, isolated_home, stderr_sink=stderr,
                        )
                        self.assertEqual(
                            result, {},
                            "an undetectable claude version must fail open")
                        with open(os.path.join(directory, "request.json")) as captured:
                            request = json.load(captured)
                        self.assertFalse(
                            request["capabilities"]["replace_output"],
                            "the probe must still have run: capability stays off")
                        # When replacement is disabled on the host, the text-replacement
                        # capability stays off alongside replace_output.
                        self.assertFalse(request["capabilities"]["replace_with_text"])
                        self.assertEqual(request["content_origin"], "api_response")
                        self.assertEqual(_spawn_log_lines(binary), ["compress"])
                        self.assertIn(
                            "version unknown", "".join(stderr),
                            f"hook did not report the disabled gate: {stderr}")
                        self.assertFalse(
                            os.path.exists(os.path.join(
                                isolated_home, ".tokenless", ".claude-version")),
                            "a failed probe must not write the version cache")
                    finally:
                        shutil.rmtree(isolated_home, ignore_errors=True)


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestClaudeVersionCacheCorruption(unittest.TestCase):
    """A corrupt or incomplete cached probe must read as a cache miss.

    `~/.tokenless/.claude-version` is written by a hook process the host can
    kill mid-write, and the file itself can be truncated or scribbled on by
    anything else sharing that HOME, so a damaged record is an ordinary
    deployment state rather than an exotic one. Every shape below must fall
    through to the bounded live probe, and a probe that parses must rebuild
    the cache:

    - a key with no version after it, or a version with no digits — trusting
      either pins "version unknown" for the lifetime of the claude binary, so
      every later tool call declares no replacement capability and compression
      stays off until the CLI changes or the cache is removed by hand;
    - bytes that are not UTF-8 at all — they raised `UnicodeDecodeError` out
      of the hook, failing the tool call itself;
    - a matching key whose *version* bytes are not UTF-8 — lenient decoding
      keeps the intact prefix, which parses as a plausible but wrong version;
      below the replacement threshold that is the same pin as above, only
      silent, because a "hit" never re-probes to correct it;
    - a matching key whose version is numerically absurd — the integer
      conversion raised `ValueError` under Python 3.11+'s digit limit, so the
      hook exited 1 before it could probe or answer.

    A valid hit stays a hit (no probe) whichever line ending the record uses:
    the cache is read as bytes now, so the file layer no longer folds CRLF into
    LF, and a record a host rewrote with CRLF is still the same record. And a
    probe that cannot answer still fails open without pinning a verdict,
    exactly as `TestClaudeVersionProbeFailure` requires.
    """

    # Line endings a *valid* record may use. The hook writes LF, but the file
    # lives in a shared HOME and anything on the host can rewrite it.
    CACHE_LINE_ENDINGS = (b"\n", b"\r\n")

    # One entry per way a cache write can end up unusable.
    CORRUPT_CACHE_MODES = (
        "undecodable",
        "key-only",
        "non-version",
        "key-plus-undecodable-version",
        "key-plus-oversized-version",
    )

    # A numeric component past Python 3.11+'s default str→int conversion
    # limit (4300 digits), so it is unusable whether or not the running
    # interpreter enforces that limit.
    OVERSIZED_VERSION = b"2.1." + b"9" * 4301

    @classmethod
    def _corrupt_bytes(cls, mode: str, cache_key: str) -> bytes:
        if mode == "undecodable":
            return b"\xff"
        if mode == "key-only":
            return f"{cache_key}\n".encode()
        if mode == "non-version":
            return f"{cache_key}\nClaude Code (no version)\n".encode()
        if mode == "key-plus-undecodable-version":
            # The key matches, so only the version line is damaged. Decoded
            # leniently its intact prefix still parses — as 2.1.12, below the
            # replacement threshold — which reads as a hit and never re-probes.
            return f"{cache_key}\n".encode() + b"2.1.12\xff"
        if mode == "key-plus-oversized-version":
            return f"{cache_key}\n".encode() + cls.OVERSIZED_VERSION
        raise ValueError(f"Unknown mode: {mode}")

    @staticmethod
    def _bash_payload() -> dict:
        return {
            "tool_name": "Bash",
            "tool_response": _make_large_json_payload(),
            "session_id": "test-session",
            "tool_use_id": "toolu_test",
        }

    def test_corrupt_cache_is_a_miss_and_a_good_probe_rebuilds_it(self) -> None:
        for mode in self.CORRUPT_CACHE_MODES:
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as directory:
                    isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
                    try:
                        binary = _create_mock_tokenless(directory, "compress")
                        claude = _create_mock_claude(directory, "2.1.210")
                        key = _claude_cache_key(claude)
                        cache = _write_version_cache(
                            isolated_home, self._corrupt_bytes(mode, key))
                        result = _run_hook(
                            self._bash_payload(), "claude-code", binary, isolated_home)
                        self.assertNotIn(
                            "_subprocess_error", result,
                            f"a corrupt cache must not fail the tool call: {result}")
                        self.assertIn(
                            "updatedToolOutput", result.get("hookSpecificOutput", {}),
                            "the re-probed version must still replace the output")
                        with open(os.path.join(directory, "request.json")) as captured:
                            request = json.load(captured)
                        self.assertTrue(
                            request["capabilities"]["replace_output"],
                            "the live probe must have run and answered")
                        self.assertEqual(_spawn_log_lines(binary), ["compress"])
                        self.assertEqual(
                            _read_version_cache(cache), f"{key}\n2.1.210".encode(),
                            "a probe that parses must rebuild the cache")
                        self.assertEqual(
                            stat.S_IMODE(os.stat(cache).st_mode), 0o600,
                            "the rebuilt cache keeps the hardened mode")
                    finally:
                        shutil.rmtree(isolated_home, ignore_errors=True)

    def test_valid_cache_hit_still_answers_without_a_probe(self) -> None:
        for newline in self.CACHE_LINE_ENDINGS:
            with self.subTest(newline=newline):
                with tempfile.TemporaryDirectory() as directory:
                    isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
                    try:
                        binary = _create_mock_tokenless(directory, "compress")
                        # Unspawnable on purpose: only the cached answer can
                        # enable replacement here, so a regression that drops
                        # cache hits (or re-probes unconditionally) fails
                        # instead of passing.
                        claude = _create_broken_mock_claude(
                            directory, "unspawnable")
                        staged = (
                            _claude_cache_key(claude).encode()
                            + newline + b"2.1.210")
                        cache = _write_version_cache(isolated_home, staged)
                        result = _run_hook(
                            self._bash_payload(), "claude-code", binary,
                            isolated_home)
                        self.assertNotIn("_subprocess_error", result,
                                         f"Hook subprocess failed: {result}")
                        self.assertIn(
                            "updatedToolOutput",
                            result.get("hookSpecificOutput", {}),
                            "a valid cached version must keep replacement "
                            f"enabled for a {newline!r} record")
                        self.assertEqual(
                            _read_version_cache(cache), staged,
                            "a cache hit must not rewrite the cache")
                    finally:
                        shutil.rmtree(isolated_home, ignore_errors=True)

    def test_corrupt_cache_with_a_failing_probe_fails_open(self) -> None:
        for probe_mode in TestClaudeVersionProbeFailure.BROKEN_PROBE_MODES:
            for cache_mode in self.CORRUPT_CACHE_MODES:
                with self.subTest(probe=probe_mode, cache=cache_mode):
                    with tempfile.TemporaryDirectory() as directory:
                        isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
                        try:
                            binary = _create_mock_tokenless(directory, "compress-text")
                            claude = _create_broken_mock_claude(directory, probe_mode)
                            staged = self._corrupt_bytes(
                                cache_mode, _claude_cache_key(claude))
                            cache = _write_version_cache(isolated_home, staged)
                            stderr: list = []
                            result = _run_hook(
                                {"tool_name": "Grep", "tool_response": {
                                    "mode": "content",
                                    "content": "file.rs:1:match\n" * 20,
                                }},
                                "claude-code", binary, isolated_home,
                                stderr_sink=stderr,
                            )
                            self.assertNotIn(
                                "_subprocess_error", result,
                                f"a corrupt cache must not fail the tool call: {result}")
                            self.assertEqual(
                                result, {},
                                "an undetectable claude version must fail open")
                            with open(os.path.join(directory, "request.json")) as captured:
                                request = json.load(captured)
                            self.assertFalse(
                                request["capabilities"]["replace_output"],
                                "the re-probe answered nothing: capability stays off")
                            self.assertIn(
                                "version unknown", "".join(stderr),
                                f"hook did not report the disabled gate: {stderr}")
                            self.assertEqual(
                                _read_version_cache(cache), staged,
                                "a failed probe must not pin a verdict in the cache")
                        finally:
                            shutil.rmtree(isolated_home, ignore_errors=True)


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestVersionStringParsing(unittest.TestCase):
    """`parse_version` answers a tuple or None — it never raises.

    Its callers are hooks on the tool-call critical path with no error channel
    of their own, and both inputs they hand it — the version cache and
    `claude --version` stdout — are bytes a host can truncate or corrupt. A
    numeric component long enough to trip Python 3.11+'s str→int conversion
    limit used to raise `ValueError` out of the parser, killing the hook
    instead of reporting "no version"; a component too long to be a version is
    now just no version, on every interpreter.
    """

    ABSURD_COMPONENT = "9" * 5000

    def test_version_strings_still_parse(self) -> None:
        hook_utils = TestBinaryFallbackPaths._hook_utils()
        for text, expected in (
            ("2.1.121", (2, 1, 121)),
            ("2.1.210", (2, 1, 210)),
            ("Claude Code 2.1.210 (Claude Code)", (2, 1, 210)),
            ("0.35.0", (0, 35, 0)),
            ("1.2.3.4", (1, 2, 3)),
        ):
            with self.subTest(text=text):
                self.assertEqual(hook_utils.parse_version(text), expected)

    def test_unusable_version_strings_are_none_not_exceptions(self) -> None:
        hook_utils = TestBinaryFallbackPaths._hook_utils()
        absurd = self.ABSURD_COMPONENT
        for text in (
            "",
            "no version here",
            "2.1.",
            f"2.1.{absurd}",
            f"{absurd}.0.0",
            f"2.{absurd}.0",
        ):
            with self.subTest(text=text[:24]):
                self.assertIsNone(hook_utils.parse_version(text))


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestShellEnvelopeUnwrap(unittest.TestCase):
    """Shell envelopes ride the text slot: the dominant stdout/stderr field
    is sent as plain text and the compressed text is re-injected into a
    same-shaped envelope — the host's tool protocol stays intact."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
        self.mock_bin = _create_mock_tokenless(self.tmpdir, "compress-text")
        self.mock_claude = _create_mock_claude(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.isolated_home, ignore_errors=True)

    @staticmethod
    def _bash_envelope(stdout: str, stderr: str) -> dict:
        return {
            "stdout": stdout,
            "stderr": stderr,
            "interrupted": False,
            "isImage": False,
        }

    def test_stderr_dominant_envelope_is_rewrapped_in_place(self):
        log = "error: build failed\n" + "junk line\n" * 300
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": self._bash_envelope("", log),
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        updated = result["hookSpecificOutput"]["updatedToolOutput"]
        self.assertEqual(updated, self._bash_envelope("", log[:40]),
                         "Compressed text must replace exactly the sent field")
        self.assertEqual(len(_spawn_log_lines(self.mock_bin)), 1,
                         "Unwrapping must not add a second subprocess")

    def test_small_bash_diff_uses_text_slot_and_preserves_other_fields(self) -> None:
        diff = "diff --git a/example.py b/example.py\n" + " context\n" * 35
        self.assertLess(len(diff), 2000)
        envelope = self._bash_envelope(diff, "warning: retained verbatim")
        result = _run_hook(
            {"tool_name": "Bash", "tool_response": envelope},
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        with open(os.path.join(self.tmpdir, "request.json")) as captured:
            request = json.load(captured)
        self.assertEqual(request["content"], diff)
        self.assertTrue(request["capabilities"]["replace_with_text"])
        self.assertEqual(
            result["hookSpecificOutput"]["updatedToolOutput"],
            dict(envelope, stdout=diff[:40]),
        )
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

    def test_small_bash_diff_without_savings_keeps_host_output(self) -> None:
        diff = "diff --git a/f b/f\n" + " context\n" * 35
        binary = _create_mock_tokenless(self.tmpdir, "no-savings")
        result = _run_hook(
            {"tool_name": "Bash", "tool_response": self._bash_envelope(diff, "warning")},
            agent_id="claude-code",
            mock_tokenless_path=binary,
            isolated_home=self.isolated_home,
        )
        self.assertEqual(result, {})
        with open(os.path.join(self.tmpdir, "request.json")) as captured:
            self.assertEqual(json.load(captured)["content"], diff)

    def test_small_shell_streams_reach_core_without_domain_guessing(self) -> None:
        binary = _create_mock_tokenless(self.tmpdir, "passthrough")
        for stdout, stderr in [
            ("ordinary output\n" * 30, ""),
            ("prefix\ndiff --git a/f b/f\n" * 15, ""),
            ("", "diff --git a/f b/f\n" * 20),
        ]:
            with self.subTest(stdout=stdout[:30], stderr=stderr[:30]):
                envelope = self._bash_envelope(stdout, stderr)
                result = _run_hook(
                    {"tool_name": "Bash", "tool_response": envelope},
                    agent_id="claude-code",
                    mock_tokenless_path=binary,
                    isolated_home=self.isolated_home,
                )
                self.assertEqual(result, {})
                with open(os.path.join(self.tmpdir, "request.json")) as captured:
                    self.assertEqual(json.load(captured)["content"], stdout or stderr)

    def test_largest_field_wins_and_the_other_stays_verbatim(self):
        stdout = "info: routine progress line\n" * 100
        stderr = "warn: something odd\n" * 110
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": self._bash_envelope(stdout, stderr),
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        updated = result["hookSpecificOutput"]["updatedToolOutput"]
        self.assertEqual(updated, self._bash_envelope(stdout[:40], stderr))

    def test_qoder_rewrapped_envelope_preserves_the_object(self):
        log = "npm ERR! code ELIFECYCLE\n" + "npm verbose stack line\n" * 150
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": self._bash_envelope(log, ""),
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="qoder-cli",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        updated = result["hookSpecificOutput"]["updatedToolOutput"]
        self.assertIsInstance(updated, dict, "Qoder must retain the structured tool result")
        self.assertEqual(updated, self._bash_envelope(log[:40], ""))

    def test_claude_bash_empty_stderr_uses_stdout_slot_below_old_threshold(self) -> None:
        binary = _create_mock_tokenless(self.tmpdir, "no-savings")
        for length in (5, 50, 199):
            with self.subTest(length=length):
                stdout = "x" * length
                envelope = self._bash_envelope(stdout, "")
                result = _run_hook(
                    {"tool_name": "Bash", "tool_response": envelope},
                    agent_id="claude-code",
                    mock_tokenless_path=binary,
                    isolated_home=self.isolated_home,
                )
                self.assertEqual(result, {})
                with open(os.path.join(self.tmpdir, "request.json")) as captured:
                    request = json.load(captured)
                self.assertEqual(request["content"], stdout)
                self.assertTrue(request["capabilities"]["replace_with_text"])

        # A separate stderr keeps the dominant-field route: the slot is taken
        # unconditionally only for a non-empty stdout beside an empty stderr.
        for stdout, stderr in (
            ("x" * 50, "warning: unused variable"),
            # An empty stdout is no stream to select. A Bash envelope without
            # output keeps the envelope route it had before the slot existed.
            ("", ""),
        ):
            with self.subTest(stderr=stderr, stdout_len=len(stdout)):
                envelope = self._bash_envelope(stdout, stderr)
                result = _run_hook(
                    {"tool_name": "Bash", "tool_response": envelope},
                    agent_id="claude-code",
                    mock_tokenless_path=binary,
                    isolated_home=self.isolated_home,
                )
                self.assertEqual(result, {})
                with open(os.path.join(self.tmpdir, "request.json")) as captured:
                    request = json.load(captured)
                self.assertEqual(json.loads(request["content"]), envelope)
                self.assertFalse(request["capabilities"]["replace_with_text"])

    def test_qoder_uses_stdout_text_slot_even_below_compression_threshold(self) -> None:
        binary = _create_mock_tokenless(self.tmpdir, "no-savings")
        for length in (0, 199, 200):
            with self.subTest(length=length):
                stdout = "x" * length
                envelope = self._bash_envelope(stdout, "")
                result = _run_hook(
                    {"tool_name": "Bash", "tool_response": envelope},
                    agent_id="qoder-cli",
                    mock_tokenless_path=binary,
                    isolated_home=self.isolated_home,
                )
                self.assertEqual(result, {})
                with open(os.path.join(self.tmpdir, "request.json")) as captured:
                    request = json.load(captured)
                self.assertEqual(request["content"], stdout)

    def test_qoder_stderr_only_output_keeps_the_original_envelope(self) -> None:
        stderr = "error: build failed\n" * 30
        envelope = self._bash_envelope("", stderr)
        result = _run_hook(
            {"tool_name": "Bash", "tool_response": envelope},
            agent_id="qoder-cli",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        with open(os.path.join(self.tmpdir, "request.json")) as captured:
            request = json.load(captured)
        self.assertFalse(request["capabilities"]["replace_output"])
        self.assertEqual(json.loads(request["content"]), envelope)
        self.assertEqual(result, {})
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

    def test_qoder_non_string_stdout_cannot_replace_the_envelope(self) -> None:
        binary = _create_mock_tokenless(self.tmpdir, "compress")
        for stdout in (
            {}, {"stdout": None}, {"stdout": {"nested": "value"}},
            {"stdout": ["value"]}, {"stdout": 0},
        ):
            for stderr in ("warning", "warning line\n" * 30):
                with self.subTest(stdout=stdout, stderr_length=len(stderr)):
                    envelope = {
                        **stdout,
                        "stderr": stderr,
                        "exit_code": 0,
                        "metadata": "trace data " * 100,
                    }
                    result = _run_hook(
                        {"tool_name": "Bash", "tool_response": envelope},
                        agent_id="qoder-cli",
                        mock_tokenless_path=binary,
                        isolated_home=self.isolated_home,
                    )
                    self.assertEqual(result, {})
                    with open(os.path.join(self.tmpdir, "request.json")) as captured:
                        request = json.load(captured)
                    self.assertFalse(request["capabilities"]["replace_output"])
                    self.assertEqual(json.loads(request["content"]), envelope)

    def test_qoder_non_string_stdout_keeps_error_diagnostics(self) -> None:
        stderr = "bash: rg: command not found"
        result = _run_hook(
            {"tool_name": "Bash", "tool_response": {
                "stdout": None, "stderr": stderr, "exit_code": 127,
            }},
            agent_id="qoder-cli",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        with open(os.path.join(self.tmpdir, "request.json")) as captured:
            request = json.load(captured)
        self.assertFalse(request["capabilities"]["replace_output"])
        self.assertFalse(request["capabilities"]["replace_with_text"])
        self.assertNotIn("stderr", request)
        self.assertNotIn("cwd", request)
        self.assertNotIn("original_command", request)
        self.assertEqual(request["content"], stderr)
        specific = result["hookSpecificOutput"]
        self.assertIn("ENV_DEPENDENCY_MISSING", specific["additionalContext"])
        self.assertNotIn("updatedToolOutput", specific)

    def test_qoder_non_string_stdout_rejects_unexpected_applied_result(self) -> None:
        binary = _create_mock_tokenless(self.tmpdir, "force-applied")
        warnings = []
        result = _run_hook(
            {"tool_name": "Bash", "tool_response": {
                "stdout": None, "stderr": "warning", "exit_code": 0,
            }},
            agent_id="qoder-cli",
            mock_tokenless_path=binary,
            isolated_home=self.isolated_home,
            stderr_sink=warnings,
        )
        self.assertEqual(result, {})
        self.assertIn("non-replaceable Qoder output", "".join(warnings))

    def test_qoder_preserves_bash_envelope_when_auxiliary_fields_present(self) -> None:
        stdout = "build step\n" * 30
        clean = {
            **self._bash_envelope(stdout, ""),
            "kind": "completed",
            "exit_code": 0,
            "metadata": {"duration_ms": 123, "tags": ["one", "two"]},
        }
        clean_res = _run_hook(
            {"tool_name": "Bash", "tool_response": clean},
            agent_id="qoder-cli",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertNotIn("suppressOutput", clean_res)
        self.assertEqual(
            clean_res["hookSpecificOutput"]["updatedToolOutput"],
            {**clean, "stdout": stdout[:40]},
        )
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

        # qodercli extracts only stdout from a dict updatedToolOutput; any auxiliary
        # field or non-completed state would be lost (and returning a string would
        # break CodeMode's object projection), so fail open unchanged.
        request_path = os.path.join(self.tmpdir, "request.json")
        for label, extra in (
            ("stderr", {"stderr": "Shell cwd reset\n"}),
            ("returnCodeInterpretation", {"returnCodeInterpretation": "Files differ", "exitCode": 1}),
            ("staleReadFileStateHint", {"staleReadFileStateHint": "file.py changed"}),
            ("persistedOutput", {"persistedOutput": {"path": "/tmp/out.txt"}}),
            ("persistedOutputPath", {"persistedOutputPath": "/tmp/out.txt"}),
            ("persistedOutputSize", {"persistedOutputSize": 99999}),
            ("backgroundTaskId", {"backgroundTaskId": "bg-1"}),
            ("errorMessage", {"errorMessage": "failed"}),
            ("backgrounded", {"kind": "backgrounded"}),
            ("interrupted", {"interrupted": True}),
            ("isError", {"isError": True}),
            ("signal", {"signal": "SIGTERM"}),
        ):
            with self.subTest(case=label):
                if os.path.exists(request_path):
                    os.remove(request_path)
                envelope = {**self._bash_envelope(stdout, ""), "kind": "completed", **extra}
                res = _run_hook(
                    {"tool_name": "Bash", "tool_response": envelope},
                    agent_id="qoder-cli",
                    mock_tokenless_path=self.mock_bin,
                    isolated_home=self.isolated_home,
                )
                with open(request_path) as captured:
                    self.assertFalse(json.load(captured)["capabilities"]["replace_output"])
                self.assertEqual(res, {})

    def test_qwenwork_shell_envelope_allows_metadata_and_blocks_signal(self):
        log = "npm verbose progress line\n" * 150
        # Non-empty stderr compresses faithfully with explicit [stderr] preservation,
        # and extra host metadata/telemetry keys (including qwencode's signal: null)
        # do not disable replacement.
        with_stderr = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": self._bash_envelope(log, "warning"),
                "session_id": "s",
                "tool_use_id": "t-stderr",
            },
            agent_id="qwenwork",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertEqual(
            with_stderr["hookSpecificOutput"]["updatedToolOutput"],
            f"{log[:40]}\n[stderr]\nwarning",
        )
        with open(os.path.join(self.tmpdir, "request.json")) as captured:
            captured_req = json.load(captured)
            self.assertTrue(captured_req["capabilities"]["replace_output"])
            self.assertNotIn("stderr", captured_req)
            self.assertNotIn("cwd", captured_req)
            self.assertNotIn("original_command", captured_req)

        qwencode_meta = {
            **self._bash_envelope(log, "warning"),
            "kind": "completed",
            "signal": None,
            "telemetryExecutionId": "exec-12995",
            "noOutputExpected": False,
            "metadata": {"keep": True},
        }
        with_meta = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": qwencode_meta,
                "session_id": "s",
                "tool_use_id": "t-meta",
            },
            agent_id="qwenwork",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertEqual(
            with_meta["hookSpecificOutput"]["updatedToolOutput"],
            f"{log[:40]}\n[stderr]\nwarning",
        )
        with open(os.path.join(self.tmpdir, "request.json")) as captured:
            self.assertTrue(json.load(captured)["capabilities"]["replace_output"])

        for bad_signal in ("SIGTERM", 9, "", 0):
            with self.subTest(signal=bad_signal):
                signaled = {**self._bash_envelope(log, ""), "signal": bad_signal}
                result = _run_hook(
                    {
                        "tool_name": "Bash",
                        "tool_response": signaled,
                        "session_id": "s",
                        "tool_use_id": "t-signal",
                    },
                    agent_id="qwenwork",
                    mock_tokenless_path=self.mock_bin,
                    isolated_home=self.isolated_home,
                )
                self.assertEqual(result, {})
                with open(os.path.join(self.tmpdir, "request.json")) as captured:
                    self.assertFalse(json.load(captured)["capabilities"]["replace_output"])

        clean = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": self._bash_envelope(log, ""),
                "session_id": "s",
                "tool_use_id": "t-clean",
            },
            agent_id="qwenwork",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertEqual(clean["hookSpecificOutput"]["updatedToolOutput"], log[:40])

    def test_qwenwork_bash_text_slot_boundary_and_delivered_savings(self):
        adapters_dir = os.path.normpath(
            os.path.join(os.path.dirname(__file__), os.pardir, "adapters", "tokenless")
        )
        hooks_dir = os.path.join(adapters_dir, "common", "hooks")
        sys.path.insert(0, hooks_dir)
        sys.path.insert(0, adapters_dir)
        try:
            import hook_dispatch

            qwenwork = hook_dispatch.load_adapter("qwenwork")
        finally:
            sys.path.remove(adapters_dir)
            sys.path.remove(hooks_dir)

        def host_project(reply):
            hso = reply.get("hookSpecificOutput")
            if not isinstance(hso, dict) or "updatedToolOutput" not in hso:
                return None
            updated = hso["updatedToolOutput"]
            if isinstance(updated, str):
                return updated
            return json.dumps(updated, separators=(",", ":"), ensure_ascii=False)

        # Issue #10036 deterministic boundary: 237 original chars -> 236 candidate chars
        # (60 -> 59 heuristic-v1 tokens) must deliver 236 chars of pure text, not 317.
        original = json.dumps({"message": "x" * 222}, separators=(",", ":")) + "\n"
        candidate = original[:-1]
        data = {
            "tool_name": "Bash",
            "tool_response": {
                "kind": "completed",
                "stdout": original,
                "stderr": "",
                "exitCode": 0,
                "interrupted": False,
            },
        }
        tool_result = qwenwork.response(data)
        reply = qwenwork.response_output(data, tool_result, candidate, "")
        delivered = host_project(reply)
        self.assertEqual(delivered, candidate)
        self.assertEqual(len(delivered), 236)
        self.assertNotIn("exitCode", delivered)

        # 236 -> 235 ASCII chars saves 1 character but 0 heuristic-v1 tokens (59 -> 59):
        # complete replacement has no token benefit and must preserve original output.
        no_token_benefit_orig = json.dumps({"message": "x" * 221}, separators=(",", ":")) + "\n"
        no_token_benefit_cand = no_token_benefit_orig[:-1]
        data_no_benefit = {
            "tool_name": "Bash",
            "tool_response": {
                "kind": "completed",
                "stdout": no_token_benefit_orig,
                "stderr": "",
                "exitCode": 0,
                "interrupted": False,
            },
        }
        res_no_benefit = qwenwork.response(data_no_benefit)
        self.assertEqual(
            qwenwork.response_output(data_no_benefit, res_no_benefit, no_token_benefit_cand, ""),
            {},
        )

        # Sample 1 arithmetic from #10036: 853 chars / 281 tokens -> 797 chars / 267 tokens.
        sample_orig = "汉" * 90 + "a" * 763
        sample_cand = "汉" * 90 + "a" * 707
        self.assertEqual((len(sample_orig), qwenwork._estimate_tokens(sample_orig)), (853, 281))
        self.assertEqual((len(sample_cand), qwenwork._estimate_tokens(sample_cand)), (797, 267))
        sample_data = {
            "tool_name": "Bash",
            "tool_response": {
                "kind": "completed",
                "stdout": sample_orig,
                "stderr": "",
                "exitCode": 0,
                "interrupted": False,
            },
        }
        sample_reply = qwenwork.response_output(
            sample_data, qwenwork.response(sample_data), sample_cand, ""
        )
        self.assertEqual(host_project(sample_reply), sample_cand)

        # If adapter-delivered additionalContext erases the candidate savings, keep original.
        heavy_context = "[tokenless:env] " + "x" * 60
        rejected_with_context = qwenwork.response_output(
            sample_data, qwenwork.response(sample_data), sample_cand, heavy_context
        )
        self.assertNotIn("updatedToolOutput", rejected_with_context["hookSpecificOutput"])
        self.assertEqual(
            rejected_with_context["hookSpecificOutput"]["additionalContext"], heavy_context
        )

    def test_qwenwork_unfaithful_envelopes_and_errors_preserve_native_output(self):
        long_out = "build output line\n" * 30
        with tempfile.TemporaryDirectory() as force_dir:
            force_applied = _create_mock_tokenless(force_dir, "force-applied")
            for envelope, expected_part in (
                (
                    {"kind": "completed", "stdout": long_out, "stderr": "warn", "exitCode": 0},
                    "[stderr]\nwarn",
                ),
                (
                    {"kind": "completed", "stdout": long_out, "stderr": "", "exitCode": 1},
                    "[exit code: 1]",
                ),
                (
                    {
                        "kind": "completed",
                        "stdout": long_out,
                        "stderr": "",
                        "exitCode": 0,
                        "signal": None,
                        "interrupted": None,
                        "isImage": None,
                        "isError": None,
                        "telemetryExecutionId": "exec-1",
                        "noOutputExpected": False,
                    },
                    "changed",
                ),
            ):
                with self.subTest(faithful_envelope=envelope):
                    result = _run_hook(
                        {"tool_name": "Bash", "tool_response": envelope},
                        agent_id="qwenwork",
                        mock_tokenless_path=force_applied,
                        isolated_home=self.isolated_home,
                    )
                    updated = result["hookSpecificOutput"]["updatedToolOutput"]
                    self.assertIn(expected_part, updated)
                    self.assertLess(len(updated), len(long_out) + len(expected_part))

            for bad_envelope in (
                {"kind": "completed", "stdout": long_out, "stderr": "", "exitCode": False},
                {"kind": "completed", "stdout": long_out, "stderr": "", "interrupted": True},
                {"kind": "completed", "stdout": long_out, "stderr": "", "interrupted": 0},
                {"kind": "completed", "stdout": long_out, "stderr": "", "signal": "SIGTERM"},
                {"kind": "completed", "stdout": long_out, "stderr": "", "signal": 9},
                {"kind": "aborted", "stdout": long_out, "stderr": "", "exitCode": 0},
                {"kind": "timeout", "stdout": long_out, "stderr": "", "exitCode": 0},
                {"stdout": long_out, "stderr": "", "isImage": True},
                {"stdout": long_out, "stderr": "", "isImage": 0},
                {"stdout": long_out, "stderr": "", "error": "execution failed"},
                {"stdout": long_out, "stderr": "", "isError": True},
                {"stdout": long_out, "stderr": "", "isError": "false"},
                {"stdout": None, "stderr": "", "exitCode": 0},
                {
                    "stdout": long_out,
                    "stderr": "",
                    "exitCode": 0,
                    "content": [
                        {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}
                    ],
                },
                {"content": [{"type": "text", "text": long_out}]},
            ):
                with self.subTest(envelope=list(bad_envelope.keys())):
                    warnings = []
                    result = _run_hook(
                        {"tool_name": "Bash", "tool_response": bad_envelope},
                        agent_id="qwenwork",
                        mock_tokenless_path=force_applied,
                        isolated_home=self.isolated_home,
                        stderr_sink=warnings,
                    )
                    self.assertEqual(result, {})

            # Multimodal blocks on Bash or MCP tools must pass through untouched.
            multimodal = [
                {"type": "text", "text": long_out},
                {"type": "image", "data": "iVBORw0KGgo=" * 40, "mimeType": "image/png"},
            ]
            for tool in ("Bash", "mcp__browser__capture"):
                with self.subTest(multimodal_tool=tool):
                    self.assertEqual(
                        _run_hook(
                            {"tool_name": tool, "tool_response": multimodal},
                            agent_id="qwenwork",
                            mock_tokenless_path=force_applied,
                            isolated_home=self.isolated_home,
                            stderr_sink=[],
                        ),
                        {},
                    )

        # Structured MCP records with list/object business `type` fields must not crash
        # multimodal block detection and must still compress as structured JSON.
        compress_bin = _create_mock_tokenless(self.tmpdir, "compress")
        for structured_mcp in (
            [
                {"type": ["string", "null"], "description": "schema field " * 25}
                for _ in range(10)
            ],
            {
                "content": [
                    {"type": {"kind": "record"}, "description": "schema field " * 25}
                    for _ in range(10)
                ]
            },
        ):
            with self.subTest(mcp_shape=type(structured_mcp).__name__):
                mcp_res = _run_hook(
                    {
                        "tool_name": "mcp__schema__inspect",
                        "tool_response": structured_mcp,
                        "session_id": "s",
                        "tool_use_id": "t-mcp-type",
                    },
                    agent_id="qwenwork",
                    mock_tokenless_path=compress_bin,
                    isolated_home=self.isolated_home,
                )
                self.assertNotIn("_subprocess_error", mcp_res)
                updated_mcp = mcp_res["hookSpecificOutput"]["updatedToolOutput"]
                self.assertIsInstance(updated_mcp, type(structured_mcp))

        # Failed native Bash commands keep their native output while emitting diagnostics.
        failed = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": {
                    "kind": "completed",
                    "stdout": "",
                    "stderr": "bash: rg: command not found\n",
                    "exitCode": 127,
                    "interrupted": False,
                },
            },
            agent_id="qwenwork",
            mock_tokenless_path=compress_bin,
            isolated_home=self.isolated_home,
        )
        specific = failed["hookSpecificOutput"]
        self.assertIn("ENV_DEPENDENCY_MISSING", specific["additionalContext"])
        self.assertNotIn("updatedToolOutput", specific)

    def test_error_stream_applied_forwards_exit_code_without_unread_fields(self) -> None:
        error_applied = _create_mock_tokenless(self.tmpdir, "error-applied")
        long_out = "Compiling dep v0.1.0\n" * 40
        stderr = "bash: rg: command not found"
        for agent_id in ("claude-code", "qoder-cli", "cosh-ng"):
            with self.subTest(agent_id=agent_id):
                shell = {
                    "stdout": long_out,
                    # Qoder only replaces Bash dicts when stderr is empty.
                    "stderr": "" if agent_id == "qoder-cli" else stderr,
                    "exit_code": 1,
                }
                response = (
                    {"llmContent": json.dumps(shell), "returnDisplay": "err"}
                    if agent_id == "cosh-ng"
                    else shell
                )
                result = _run_hook(
                    {
                        "tool_name": "Bash",
                        "tool_input": {"command": "cargo test"},
                        "tool_response": response,
                        "cwd": "/repo/app",
                    },
                    agent_id=agent_id,
                    mock_tokenless_path=error_applied,
                    isolated_home=self.isolated_home,
                )
                with open(os.path.join(self.tmpdir, "request.json")) as captured:
                    request = json.load(captured)
                self.assertEqual(request["status"], "error")
                self.assertEqual(request["exit_code"], 1)
                self.assertNotIn("stderr", request)
                self.assertNotIn("cwd", request)
                self.assertNotIn("original_command", request)
                self.assertTrue(request["capabilities"]["replace_output"])
                self.assertEqual(request["capabilities"]["recovery"], {"kind": "shell"})
                specific = result["hookSpecificOutput"]
                self.assertNotIn("additionalContext", specific)
                if agent_id == "cosh-ng":
                    replaced = json.loads(specific["updatedToolResponse"])
                else:
                    replaced = specific["updatedToolOutput"]
                self.assertEqual(replaced, {**shell, "stdout": long_out[:40]})

    def test_qwenwork_error_composition_and_net_benefit(self) -> None:
        error_applied = _create_mock_tokenless(self.tmpdir, "error-applied")
        long_out = "x" * 240
        stderr = "bash: rg: command not found"
        # Shrunk composition (40 + len("[stderr]\n...") + len("\n[exit code: 2]")) < original (240 + ...)
        # keeps composed replacement without additionalContext.
        res = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": {
                    "kind": "completed",
                    "stdout": long_out,
                    "stderr": stderr,
                    "exitCode": 2,
                },
            },
            agent_id="qwenwork",
            mock_tokenless_path=error_applied,
            isolated_home=self.isolated_home,
        )
        specific = res["hookSpecificOutput"]
        self.assertEqual(
            specific["updatedToolOutput"],
            f"{long_out[:40]}\n[stderr]\n{stderr}\n[exit code: 2]",
        )
        self.assertNotIn("additionalContext", specific)

        # When replacement offers no net character/token reduction, pass through unchanged.
        borderline = "x" * 205
        adapters_dir = os.path.normpath(
            os.path.join(os.path.dirname(__file__), os.pardir, "adapters", "tokenless")
        )
        hooks_dir = os.path.join(adapters_dir, "common", "hooks")
        sys.path.insert(0, hooks_dir)
        sys.path.insert(0, adapters_dir)
        try:
            import hook_dispatch

            qwenwork = hook_dispatch.load_adapter("qwenwork")
        finally:
            sys.path.remove(adapters_dir)
            sys.path.remove(hooks_dir)

        data = {
            "tool_name": "Bash",
            "tool_response": {
                "kind": "completed",
                "stdout": borderline,
                "stderr": stderr,
                "exitCode": 2,
            },
        }
        tr = qwenwork.response(data)
        self.assertEqual(
            qwenwork.response_output(data, tr, "x" * 205, ""),
            {},
        )

    def test_text_slot_and_non_envelope_json_errors_stay_replaceable(self) -> None:
        adapters_dir = os.path.normpath(
            os.path.join(os.path.dirname(__file__), os.pardir, "adapters", "tokenless")
        )
        hooks_dir = os.path.join(adapters_dir, "common", "hooks")
        sys.path.insert(0, hooks_dir)
        sys.path.insert(0, adapters_dir)
        try:
            import hook_dispatch
            from result_utils import post_tool_payload_fields

            opencode = hook_dispatch.load_adapter("opencode")
            claude = hook_dispatch.load_adapter("claude-code")
        finally:
            sys.path.remove(adapters_dir)
            sys.path.remove(hooks_dir)

        json_payload = json.dumps(
            {
                "stdout": "command data",
                "exit_code": 0,
                "records": [{"id": i, "status": "failed"} for i in range(25)],
            },
            indent=2,
        )
        oc_data = {
            "tool_name": "bash",
            "tool_response": json_payload,
            "exit_code": 1,
            "is_error": True,
        }
        oc_result = opencode.response(oc_data)
        self.assertTrue(oc_result.text_slot)
        self.assertEqual(oc_result.status, "error")
        content, exit_code, replace_output = post_tool_payload_fields(
            oc_result, oc_data
        )
        self.assertEqual(content, json_payload)
        self.assertEqual(exit_code, 1)
        self.assertTrue(replace_output)

        non_env_json = json.dumps(
            {"records": [{"id": i, "status": "failed"} for i in range(25)]}, indent=2
        )
        cc_data = {
            "tool_name": "Bash",
            "tool_response": non_env_json,
            "exit_code": 1,
            "is_error": True,
        }
        with mock.patch.object(claude, "_claude_supports_replacement", return_value=True):
            cc_result = claude.response(cc_data)
        content, exit_code, replace_output = post_tool_payload_fields(
            cc_result, cc_data
        )
        self.assertEqual(content, non_env_json)
        self.assertEqual(exit_code, 1)
        self.assertTrue(replace_output)

        serialized_env = json.dumps(
            {"stdout": "", "stderr": "command failed", "exit_code": 1}
        )
        env_data = {"tool_name": "Bash", "tool_response": serialized_env}
        with mock.patch.object(claude, "_claude_supports_replacement", return_value=True):
            env_result = claude.response(env_data)
        content, exit_code, replace_output = post_tool_payload_fields(
            env_result, env_data
        )
        self.assertEqual(content, "command failed")
        self.assertEqual(exit_code, 1)
        self.assertFalse(replace_output)


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestQwenWorkNativeBashPreview(unittest.TestCase):
    def setUp(self) -> None:
        adapters = os.path.join(os.path.dirname(__file__), "..", "adapters", "tokenless")
        hooks = os.path.join(adapters, "common", "hooks")
        with mock.patch.object(sys, "path", [adapters, hooks, *sys.path]):
            import hook_dispatch
            import hook_runtime

            self.adapter = hook_dispatch.load_adapter("qwenwork")
            self.runtime = hook_runtime

    def test_native_bash_previews_preserve_host_output_on_macos(self) -> None:
        utf8_at_limit = "\u00e9" * 8192
        utf8_below_limit = "\u00e9" * 8191 + "a"
        ascii_at_limit = "a" * 16384
        ascii_below_limit = "a" * 16383
        lines_over_with_nl = "x\n" * 2001
        lines_over_no_nl = "\n".join(["x"] * 2001)
        lines_at_with_nl = "x\n" * 2000
        lines_at_no_nl = "\n".join(["x"] * 2000)
        lines_below_with_nl = "x\n" * 1999
        lines_below_no_nl = "\n".join(["x"] * 1999)

        def run_case(
            platform: str,
            tool: str,
            tool_response: object,
            passthrough: bool,
        ) -> None:
            data = {
                "tool_name": tool,
                "tool_response": tool_response,
                "cwd": tempfile.gettempdir(),
                "tool_use_id": "toolu_native_preview",
            }
            output = io.StringIO()
            with (
                mock.patch.object(sys, "platform", platform),
                mock.patch.object(
                    self.adapter,
                    "resolve_data_directory",
                    return_value=tempfile.gettempdir(),
                ),
                mock.patch.object(self.adapter.hook_utils, "_OPTIMIZATION_STATE_DIR"),
                mock.patch.object(
                    self.runtime, "consume_output_optimization", return_value="none"
                ),
                mock.patch.object(
                    self.runtime, "resolve_binary", return_value="/fixture/tokenless"
                ),
                mock.patch.object(
                    self.runtime,
                    "run_compress",
                    return_value={"disposition": "applied", "output": "short result"},
                ) as compress,
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(data))),
                mock.patch.object(sys, "stdout", output),
            ):
                if passthrough:
                    with self.assertRaises(SystemExit) as exited:
                        self.runtime.post_tool(self.adapter, "qwenwork")
                    self.assertEqual(exited.exception.code, 0)
                    self.assertEqual(json.loads(output.getvalue()), {})
                    compress.assert_not_called()
                else:
                    self.runtime.post_tool(self.adapter, "qwenwork")
                    self.assertEqual(
                        json.loads(output.getvalue())["hookSpecificOutput"][
                            "updatedToolOutput"
                        ],
                        "short result",
                    )
                    compress.assert_called_once()

        for name, platform, tool, stdout, stderr, passthrough in (
            ("utf8_at_limit", "darwin", "Bash", utf8_at_limit, "", True),
            ("utf8_below_limit", "darwin", "Bash", utf8_below_limit, "", False),
            ("ascii_at_limit", "darwin", "Bash", ascii_at_limit, "", True),
            ("ascii_below_limit", "darwin", "Bash", ascii_below_limit, "", False),
            ("lines_over_with_nl", "darwin", "Bash", lines_over_with_nl, "", True),
            ("lines_over_no_nl", "darwin", "Bash", lines_over_no_nl, "", True),
            ("lines_at_with_nl", "darwin", "Bash", lines_at_with_nl, "", True),
            ("lines_at_no_nl", "darwin", "Bash", lines_at_no_nl, "", True),
            ("lines_below_with_nl", "darwin", "Bash", lines_below_with_nl, "", False),
            ("lines_below_no_nl", "darwin", "Bash", lines_below_no_nl, "", False),
            ("stderr_only", "darwin", "Bash", "", ascii_at_limit, True),
            ("stderr_dominant", "darwin", "Bash", "ok\n", ascii_at_limit, True),
            ("combined_bytes", "darwin", "Bash", "a" * 8192, "\u00e9" * 4096, True),
            ("combined_lines", "darwin", "Bash", "x\n" * 1000, "y\n" * 1000, True),
            ("workspace_shell", "darwin", "mcp__workspace__bash", utf8_at_limit, "", False),
            ("non_macos", "linux", "Bash", utf8_at_limit, "", False),
        ):
            envelope = {
                "stdout": stdout,
                "stderr": stderr,
                "exitCode": 0,
                "kind": "completed",
            }
            with self.subTest(case=name, encoding="dict"):
                run_case(platform, tool, envelope, passthrough)

        for name, stdout, passthrough in (
            ("utf8_at_limit", utf8_at_limit, True),
            ("lines_at_no_nl", lines_at_no_nl, True),
            ("below_limit", utf8_below_limit, False),
        ):
            envelope = {
                "stdout": stdout,
                "stderr": "",
                "exitCode": 0,
                "kind": "completed",
            }
            encoded = json.dumps(envelope)
            for encoding, payload in (
                ("json_string", encoded),
                ("double_json_string", json.dumps(encoded)),
            ):
                with self.subTest(case=name, encoding=encoding):
                    run_case("darwin", "Bash", payload, passthrough)

        for name, payload, passthrough in (
            ("plain_at_limit", ascii_at_limit, True),
            ("plain_below_limit", ascii_below_limit, False),
            ("truncated_json", '{"stdout":"' + ascii_at_limit, True),
        ):
            with self.subTest(case=name):
                run_case("darwin", "Bash", payload, passthrough)


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestSerializedToolResponse(unittest.TestCase):
    def setUp(self) -> None:
        adapters = os.path.join(os.path.dirname(__file__), "..", "adapters", "tokenless")
        hooks = os.path.join(adapters, "common", "hooks")
        paths = mock.patch.object(sys, "path", [adapters, hooks, *sys.path])
        paths.start()
        self.addCleanup(paths.stop)
        import hook_dispatch

        self.load_adapter = hook_dispatch.load_adapter

    def test_error_wrappers_and_business_json(self) -> None:
        for host in ("codex", "copilot-shell", "cosh-ng", "unknown"):
            with self.subTest(host=host), mock.patch.dict(
                os.environ, {"COSH_NG_VERSION": "0.21.0"}
            ):
                adapter = self.load_adapter(host)
                for key in ("llmContent", "returnDisplay"):
                    self.check_wrapper(adapter, host, key)
                raw = json.dumps({"isError": True, "count": 3})
                result = adapter.response({"tool_response": raw})
                self.assertEqual(result.status, "success")
                self.assertEqual(result.value, raw)

    def check_wrapper(self, adapter, host: str, key: str) -> None:
        for flag in (True, False, None):
            wrapper = {key: "busy"}
            if flag is not None:
                wrapper["isError"] = flag
            for raw in (wrapper, json.dumps(wrapper)):
                with self.subTest(raw=raw):
                    result = adapter.response({"tool_response": raw})
                    self.assertEqual(result.status, "error" if flag else "success")
                    self.assertEqual(result.value, "busy")
                    self.assertEqual(result.replace_output, host == "cosh-ng")


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestQwenWorkExitCode(unittest.TestCase):
    def setUp(self) -> None:
        adapters = os.path.join(os.path.dirname(__file__), "..", "adapters", "tokenless")
        hooks = os.path.join(adapters, "common", "hooks")
        with mock.patch.object(sys, "path", [adapters, hooks, *sys.path]):
            import hook_dispatch
            from result_utils import post_tool_payload_fields

            self.adapter = hook_dispatch.load_adapter("qwenwork")
            self.payload_fields = post_tool_payload_fields

    def test_data_exit_code_for_shell_response_shapes(self) -> None:
        for key in ("exit_code", "exitCode", "returncode", "return_code"):
            for raw in ("plain stdout", {"stdout": "ok"}, '{"stdout":"ok"}', ["output"]):
                for code, expected, status in (
                    (7, 7, "error"),
                    (0, 0, "success"),
                    (True, None, "success"),
                    (False, None, "success"),
                ):
                    with self.subTest(key=key, raw=raw, code=repr(code)):
                        data = {"tool_name": "Shell", "tool_response": raw, key: code}
                        result = self.adapter.response(data)
                        self.assertEqual((result.exit_code, result.status), (expected, status))
                        self.assertEqual(self.payload_fields(result, data)[1], expected)

    def test_envelope_exit_code_precedence_across_encodings(self) -> None:
        for envelope, expected, status in (
            ({"stdout": "ok", "exit_code": 0}, 0, "success"),
            ({"stderr": "err", "returncode": 3}, 3, "error"),
            ({"process": {"return_code": 4}}, 4, "error"),
            ({"exitCode": 5, "exit_code": 0, "stdout": "ok"}, 0, "error"),
            ({"exitCode": True, "return_code": 0, "stdout": "ok"}, 0, "error"),
            ({"error": "failed", "exit_code": 0}, 0, "error"),
        ):
            with self.subTest(kind="dict", envelope=envelope):
                data = {"tool_name": "Shell", "tool_response": envelope, "returncode": 7}
                result = self.adapter.response(data)
                self.assertEqual((result.exit_code, result.status), (expected, status))
                self.assertEqual(self.payload_fields(result, data)[1], expected)
            encoded = json.dumps(envelope)
            for raw in (encoded, json.dumps(encoded)):
                with self.subTest(kind="encoded_without_data_code", raw=raw):
                    data = {"tool_name": "Shell", "tool_response": raw}
                    result = self.adapter.response(data)
                    self.assertEqual((result.exit_code, result.status), (expected, status))
                    self.assertEqual(self.payload_fields(result, data)[1], expected)

    def test_host_data_exit_code_beats_json_stdout_text(self) -> None:
        data = {
            "tool_name": "Shell",
            "tool_response": json.dumps({"returncode": 0}),
            "returncode": 7,
        }
        result = self.adapter.response(data)
        self.assertEqual((result.exit_code, result.status), (7, "error"))
        self.assertEqual(self.payload_fields(result, data)[1], 7)

    def test_non_string_sibling_stream_preserves_native_output(self) -> None:
        data = {
            "tool_name": "Shell",
            "tool_response": {
                "stdout": "x" * 300,
                "stderr": {"message": "failed"},
                "returncode": 7,
            },
        }
        result = self.adapter.response(data)
        self.assertEqual((result.exit_code, result.status), (7, "error"))
        self.assertIsNone(result.field)
        self.assertFalse(result.replace_output)

    def test_string_envelope_exit_codes_keep_error_status(self) -> None:
        for key in ("exit_code", "exitCode"):
            with self.subTest(key=key):
                data = {"tool_name": "Shell", "tool_response": {"stdout": "ok", key: "7"}}
                result = self.adapter.response(data)
                self.assertEqual((result.exit_code, result.status), (None, "error"))

    def test_status_precedence_and_non_shell_isolation(self) -> None:
        for status, expected in (
            ("interrupted", "interrupted"),
            ("denied", "denied"),
            ("ERROR", "error"),
            ("INTERRUPTED", "interrupted"),
        ):
            with self.subTest(status=status):
                data = {
                    "tool_name": "Shell",
                    "tool_response": {"stdout": "x" * 300},
                    "returncode": 7,
                    "status": status,
                }
                result = self.adapter.response(data)
                self.assertEqual((result.exit_code, result.status), (7, expected))
                self.assertEqual(result.replace_output, expected == "error")
        for tool in ("Read", "mcp_call"):
            with self.subTest(tool=tool):
                result = self.adapter.response(
                    {"tool_name": tool, "tool_response": "plain text", "returncode": 7}
                )
                self.assertEqual((result.exit_code, result.status), (None, "success"))

    def test_shell_slot_preserves_exit_code_aliases(self) -> None:
        stdout = "x" * 300
        for key in ("exit_code", "exitCode", "returncode", "return_code"):
            for code, status, composed in (
                (0, "success", "short"),
                (7, "error", "short\n[exit code: 7]"),
                (-9, "error", "short\n[exit code: -9]"),
            ):
                with self.subTest(key=key, code=code):
                    envelope = {"stdout": stdout, key: code}
                    data = {"tool_name": "Shell", "tool_response": envelope}
                    result = self.adapter.response(data)
                    self.assertEqual(result.field, ("stdout", stdout))
                    self.assertEqual((result.exit_code, result.status), (code, status))
                    self.assertEqual(self.payload_fields(result, data), (stdout, code, True))
                    reply = self.adapter.response_output(data, result, "short", "")
                    self.assertEqual(reply["hookSpecificOutput"]["updatedToolOutput"], composed)
            for invalid in (True, False, "7"):
                with self.subTest(key=key, invalid=invalid):
                    envelope = {"stdout": stdout, key: invalid}
                    self.assertIsNone(self.adapter._replaceable_shell_slot(envelope, "success"))

    def test_data_exit_code_is_composed_for_stdout_slot(self) -> None:
        stdout = "x" * 300
        for code in (7, -9):
            with self.subTest(code=code):
                data = {"tool_name": "Shell", "tool_response": {"stdout": stdout}, "returncode": code}
                result = self.adapter.response(data)
                self.assertEqual((result.status, result.exit_code), ("error", code))
                self.assertEqual(result.field, ("stdout", stdout))
                self.assertEqual(self.payload_fields(result, data), (stdout, code, True))
                reply = self.adapter.response_output(data, result, "short", "")
                self.assertEqual(
                    reply["hookSpecificOutput"]["updatedToolOutput"], f"short\n[exit code: {code}]"
                )

    def test_stderr_slot_preserves_sibling_stdout_and_exit_code(self) -> None:
        stderr = "e" * 300
        for key in ("returncode", "return_code"):
            with self.subTest(key=key):
                data = {
                    "tool_name": "Shell",
                    "tool_response": {"stdout": "ok", "stderr": stderr, key: 7},
                }
                result = self.adapter.response(data)
                self.assertEqual((result.status, result.exit_code), ("error", 7))
                self.assertEqual(result.field, ("stderr", stderr))
                self.assertEqual(self.payload_fields(result, data), (stderr, 7, True))
                reply = self.adapter.response_output(data, result, "short", "")
                self.assertEqual(
                    reply["hookSpecificOutput"]["updatedToolOutput"], "[stdout]\nok\nshort\n[exit code: 7]"
                )

    def test_short_diff_can_be_replaced_on_error(self) -> None:
        diff = "diff --git a/file b/file\n-old\n+new\n"
        data = {"tool_name": "Shell", "tool_response": {"stdout": diff, "returncode": 1}}
        result = self.adapter.response(data)
        self.assertEqual((result.status, result.exit_code), ("error", 1))
        self.assertEqual(result.field, ("stdout", diff))
        self.assertEqual(self.payload_fields(result, data), (diff, 1, True))
        reply = self.adapter.response_output(data, result, "short", "")
        self.assertEqual(reply["hookSpecificOutput"]["updatedToolOutput"], "short\n[exit code: 1]")

    def test_nested_process_exit_code_preserves_native_output(self) -> None:
        data = {"tool_name": "Shell", "tool_response": {"process": {"returncode": 7}}}
        result = self.adapter.response(data)
        self.assertEqual((result.status, result.exit_code), ("error", 7))
        self.assertIsNone(result.field)
        self.assertFalse(result.replace_output)
        self.assertEqual(self.payload_fields(result, data)[1:], (7, False))

    def test_workspace_shell_exit_code_survives_prepare_input(self) -> None:
        cwd = os.path.dirname(os.path.abspath(__file__))
        for tool in (
            "mcp__workspace__bash",
            "mcp__qw-builtin__mcp_workspace_bash",
            "mcp__qw-builtin__mcp__workspace__bash",
        ):
            with self.subTest(tool=tool), mock.patch.dict(
                os.environ, {"QODER_PLUGIN_ROOT": "", "TOKENLESS_DATA_DIR": cwd}
            ), mock.patch.multiple(
                self.adapter, _QWENWORK_RECOVERY=None, _QWENWORK_SHELL_RECOVERY=False
            ), mock.patch.object(self.adapter.hook_utils, "_OPTIMIZATION_STATE_DIR"):
                data = self.adapter.prepare_input(
                    {
                        "cwd": cwd,
                        "tool_name": tool,
                        "tool_response": [{"type": "text", "text": "ok"}],
                        "returncode": 7,
                    }
                )
                self.assertEqual((data["tool_name"], data["tool_response"]), ("Bash", "ok"))
                result = self.adapter.response(data)
                self.assertEqual((result.status, result.exit_code), ("error", 7))
                self.assertEqual(self.payload_fields(result, data), ("ok", 7, True))

    def test_conflicting_shell_metadata_preserves_native_output(self) -> None:
        for other, replaceable in ((0, True), (7, False), (False, False)):
            with self.subTest(other=repr(other)):
                envelope = {"stdout": "x" * 300, "returncode": other, "exit_code": 0}
                data = {"tool_name": "Shell", "tool_response": envelope}
                result = self.adapter.response(data)
                self.assertEqual((result.exit_code, result.status), (0, "success"))
                self.assertEqual(self.payload_fields(result, data)[1:], (0, replaceable))


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestGrepEnvelopeUnwrap(unittest.TestCase):
    def test_claude_content_slot_is_replaced_without_changing_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            binary = _create_mock_tokenless(directory, "compress-text")
            _create_mock_claude(directory)
            content = "crates/long_directory/file.rs:7:  matching text  \n" * 12
            envelope = {
                "mode": "content", "content": content, "numLines": 12,
                "numFiles": 0, "filenames": [], "appliedLimit": 12,
            }
            result = _run_hook(
                {"tool_name": "Grep", "tool_response": envelope},
                "claude-code", binary, directory,
            )
            self.assertEqual(
                result["hookSpecificOutput"]["updatedToolOutput"],
                dict(envelope, content=content[:40]),
            )
            with open(os.path.join(directory, "request.json")) as captured:
                request = json.load(captured)
            self.assertEqual(request["content"], content)
            self.assertEqual(request["content_origin"], "api_response")
            self.assertTrue(request["capabilities"]["replace_with_text"])
            self.assertEqual(len(_spawn_log_lines(binary)), 1)

    def test_invalid_tool_input_keeps_the_existing_route(self) -> None:
        for tool_input in [None, "grep -rn foo", ["-C"], 3]:
            with self.subTest(tool_input=tool_input), tempfile.TemporaryDirectory() as directory:
                binary = _create_mock_tokenless(directory, "compress-text")
                _create_mock_claude(directory)
                result = _run_hook(
                    {"tool_name": "Grep", "tool_input": tool_input, "tool_response": {
                        "mode": "content", "content": "file.rs:1:match\n" * 20,
                    }},
                    "claude-code", binary, directory,
                )
                self.assertEqual(result, {})
                with open(os.path.join(directory, "request.json")) as captured:
                    request = json.load(captured)
                self.assertEqual(request["content_origin"], "file_content")

    def test_other_modes_hosts_and_context_keep_the_existing_json_route(self) -> None:
        cases = [
            ("claude-code", "count", {}),
            ("claude-code", "files_with_matches", {}),
            ("qoder-cli", "content", {}),
            ("opencode", "content", {}),
            *[("claude-code", "content", {flag: 2})
              for flag in ("-A", "-B", "-C", "context")],
        ]
        for agent, mode, tool_input in cases:
            with self.subTest(agent=agent, mode=mode, tool_input=tool_input):
                with tempfile.TemporaryDirectory() as directory:
                    binary = _create_mock_tokenless(directory, "no-savings")
                    _create_mock_claude(directory)
                    envelope = {"mode": mode, "content": "file.rs:1:match\n" * 20}
                    result = _run_hook(
                        {"tool_name": "Grep", "tool_response": envelope,
                         "tool_input": tool_input},
                        agent, binary, directory,
                    )
                    self.assertEqual(result, {})
                    with open(os.path.join(directory, "request.json")) as captured:
                        request = json.load(captured)
                    self.assertEqual(json.loads(request["content"]), envelope)
                    self.assertFalse(request["capabilities"]["replace_with_text"])

    def test_no_savings_and_old_claude_do_not_emit_replacements(self) -> None:
        for version in ["2.1.120", "2.1.259"]:
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                binary = _create_mock_tokenless(directory, "no-savings")
                _create_mock_claude(directory, version)
                result = _run_hook(
                    {"tool_name": "Grep", "tool_response": {
                        "mode": "content", "content": "file.rs:1:match\n" * 20,
                    }},
                    "claude-code", binary, directory,
                )
                self.assertEqual(result, {})
                with open(os.path.join(directory, "request.json")) as captured:
                    request = json.load(captured)
                self.assertEqual(
                    request["capabilities"]["replace_output"], version == "2.1.259"
                )
                self.assertEqual(request["content_origin"], "api_response")


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestPassthrough(unittest.TestCase):
    """Verify pass-through when compression yields no size reduction."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
        self.mock_bin = _create_mock_tokenless(self.tmpdir, "no-savings")
        self.mock_claude = _create_mock_claude(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.isolated_home, ignore_errors=True)

    def test_skip_when_no_compression_savings(self):
        """When compression does not reduce size, output should be empty (skip)."""
        payload = _make_large_json_payload()

        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertEqual(result, {},
                         "Should skip when compression yields no savings")

    def test_version_skewed_response_fails_open(self):
        """A response declaring a protocol version this adapter does not
        speak must never replace model-visible output."""
        for behavior in (
            "wrong-protocol-version", "future-protocol-version"
        ):
            with self.subTest(behavior=behavior):
                mock_dir = tempfile.mkdtemp(dir=self.tmpdir)
                mock_bin = _create_mock_tokenless(mock_dir, behavior)
                _create_mock_claude(mock_dir)
                payload = _make_large_json_payload()
                snapshot = json.loads(json.dumps(payload))
                result = _run_hook(
                    {
                        "tool_name": "Bash",
                        "tool_response": payload,
                        "session_id": "s",
                        "tool_use_id": "t",
                    },
                    agent_id="claude-code",
                    mock_tokenless_path=mock_bin,
                    isolated_home=self.isolated_home,
                )
                self.assertNotIn("_subprocess_error", result,
                                 f"Hook subprocess failed: {result}")
                self.assertEqual(result, {}, "Version skew must not replace host output")
                self.assertEqual(payload, snapshot)
                self.assertEqual(_spawn_log_lines(mock_bin), ["compress"])


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestSkipTools(unittest.TestCase):
    """Verify skip-tools behavior (content retrieval tools)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
        self.mock_bin = _create_mock_tokenless(self.tmpdir, "compress")
        self.mock_claude = _create_mock_claude(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.isolated_home, ignore_errors=True)

    def test_skip_tools_no_replacement(self):
        """Skip-tools (Read) should not use updatedToolOutput."""
        payload = {"stdout": "file content", "stderr": "", "exit_code": 0}

        result = _run_hook(
            {
                "tool_name": "Read",
                "tool_response": payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertEqual(result, {},
                         "Skip-tools (Read) should produce empty result (pass-through)")
        hso = result.get("hookSpecificOutput", {})
        self.assertNotIn("updatedToolOutput", hso,
                         "Skip-tools should not replace tool output")

    def test_skip_tools_are_classified_by_core(self):
        """File-content policy belongs to the PostTool service."""
        result = _run_hook(
            {
                "tool_name": "Read",
                "tool_response": _make_large_json_payload(),
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertEqual(result, {})
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

    def test_shell_commands_reach_core_for_file_read_classification(self):
        """Core decides whether `cat page.html` is a file read; the hook passes the line."""
        for tool_name, tool_input, expected in (
            ("Bash", {"command": "cat page.html"}, "cat page.html"),
            ("Bash", {"command": 7}, None),
            ("Read", {"file_path": "page.html"}, None),
        ):
            with self.subTest(tool_name=tool_name, tool_input=tool_input):
                _run_hook(
                    {
                        "tool_name": tool_name,
                        "tool_input": tool_input,
                        "tool_response": _make_large_json_payload(),
                        "session_id": "s",
                        "tool_use_id": "t",
                    },
                    agent_id="claude-code",
                    mock_tokenless_path=self.mock_bin,
                    isolated_home=self.isolated_home,
                )
                with open(os.path.join(self.tmpdir, "request.json")) as captured:
                    request = json.load(captured)
                self.assertEqual(request.get("command"), expected)


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestNonReplacementAdapters(unittest.TestCase):
    """additionalContext-only hosts pass through (roadmap: additive
    injection would append the compressed copy beside the still-visible
    original, a net token increase)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
        self.mock_bin = _create_mock_tokenless(self.tmpdir, "compress")
        self.mock_claude = _create_mock_claude(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.isolated_home, ignore_errors=True)

    def test_qwencode_passes_through_via_core(self):
        """Qwen Code declares no replacement capability to Core."""
        large_payload = _make_large_json_payload()

        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="qwencode",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertEqual(result, {},
                         "Hosts without true replacement remain passthrough")
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

    def test_qwencode_non_replaceable_error_passes_through_without_unread_fields(self):
        """Non-replaceable hosts do not inject replacement output or forward unread fields."""
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": {"stdout": "", "stderr": "error: build aborted",
                                  "exit_code": 127},
                "session_id": "s",
                "tool_use_id": "t",
                "cwd": "/repo/app",
            },
            agent_id="qwencode",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertEqual(result, {})
        with open(os.path.join(self.tmpdir, "request.json")) as captured:
            req = json.load(captured)
        self.assertEqual(req["status"], "error")
        self.assertEqual(req["exit_code"], 127)
        self.assertFalse(req["capabilities"]["replace_output"])
        self.assertFalse(req["capabilities"]["replace_with_text"])
        self.assertNotIn("stderr", req)
        self.assertNotIn("cwd", req)
        self.assertNotIn("original_command", req)

    def test_error_stream_omits_stderr_and_cwd_even_with_large_stdout(self):
        large_stdout = "routine output\n" * 1_000
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": {
                    "stdout": large_stdout,
                    "stderr": "bash: rg: command not found",
                    "exit_code": 127,
                },
                "session_id": "s",
                "tool_use_id": "t",
                "cwd": "/repo/app",
            },
            agent_id="qoder-cli",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertNotIn("suppressOutput", result)
        hso = result.get("hookSpecificOutput", {})
        self.assertIn("ENV_DEPENDENCY_MISSING", hso.get("additionalContext", ""))
        self.assertNotIn("updatedToolOutput", hso)
        with open(os.path.join(self.tmpdir, "request.json")) as captured:
            req = json.load(captured)
        self.assertFalse(req["capabilities"]["replace_output"])
        self.assertEqual(req["content"], "bash: rg: command not found")
        self.assertEqual(req["exit_code"], 127)
        self.assertNotIn("stderr", req)
        self.assertNotIn("cwd", req)
        self.assertNotIn("original_command", req)

    def _fake_codebuddy(self) -> str:
        """Stage a ``codebuddy`` executable that runs the hook as its child.

        The script forks the command it receives and waits, so the hook
        process really has a ``codebuddy`` ancestor — the exact shape of
        the CodeBuddy Code CLI running a settings.json hook command.
        Leading ``--flags`` stay in the process argv (hosted-mode shapes)
        but are skipped before executing the child command.
        """
        path = os.path.join(self.tmpdir, "codebuddy")
        with open(path, "w") as f:
            # Skip every leading flag (long ``--serve`` and short ``-p``
            # alike) so the remaining words are executed as the child
            # command, while the flags stay in this process' argv for the
            # ancestor walk to observe.
            f.write(
                "#!/bin/sh\n"
                "while [ $# -gt 0 ]; do\n"
                "  case \"$1\" in\n"
                "    -*) shift ;;\n"
                "    *) break ;;\n"
                "  esac\n"
                "done\n"
                "\"$@\"\n"
            )
        os.chmod(path, 0o755)
        return path

    def _pty_env(self, extra_env: dict) -> dict:
        return _build_hook_env(
            "workbuddy", self.mock_bin, self.isolated_home, extra_env
        )

    @unittest.skipIf(os.name == "nt" or pty is None,
                     "interactive-shape test needs a POSIX pty")
    def test_workbuddy_cli_uses_updated_tool_output(self):
        """CodeBuddy Code CLI host: the compressed payload replaces the result.

        The CodeBuddy CLI Hooks contract (v1.16.0+) defines
        updatedToolOutput as a full replacement for built-in and MCP
        tools; additionalContext would keep the original result and
        append. Standalone detection classifies a CLI-binary ancestor
        free of every hosted signal (launcher marker and hosted sidecar
        argv flags); this test exercises the interactive terminal shape
        under a real ``codebuddy`` ancestor in a fresh pty session, with
        all hosted signals absent.
        """
        large_payload = _make_large_json_payload()
        env = self._pty_env({
            "CODEBUDDY_FORCE_HEADLESS_BUNDLE": None,
            "CODEBUDDY_SESSION_KIND": None,
        })
        result = _run_hook_in_pty(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            env,
            [self._fake_codebuddy(), sys.executable, _hook_script_path()],
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertNotIn("_raw_stdout", result, f"unparsable output: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertIn("updatedToolOutput", hso,
                      "CodeBuddy CLI should replace the tool result")
        # The mock compresses long strings to 20 chars: the replacement is
        # the compressed payload, not a copy of the original.
        self.assertEqual(hso["updatedToolOutput"]["stdout"], "x" * 20)
        # No additive duplicate of the compressed payload beside it.
        self.assertNotIn("additionalContext", hso,
                         "CLI replacement must not append the same payload")
        # The CLI path still runs the compressor: exactly one unified
        # entry-point invocation (the one-subprocess contract).
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

    @unittest.skipIf(os.name == "nt", "process ancestry walk is POSIX-only")
    def test_workbuddy_headless_cli_uses_updated_tool_output(self):
        """Supported headless CLI shape (``codebuddy -p`` / ``--print``).

        The Headless Mode documents ``codebuddy -p`` for CI/CD,
        automation scripts and stdin pipelines, where the process
        legitimately owns no controlling terminal; the CLI Hooks contract
        still honors ``updatedToolOutput`` there. This test reproduces
        that shape with a real ``--print`` codebuddy ancestor and no pty:
        the host must be classified as a standalone CLI, the compressed
        payload must replace the tool result, and the compressor must run.
        """
        large_payload = _make_large_json_payload()
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="workbuddy",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
            extra_env={
                "CODEBUDDY_PROJECT_DIR": "/tmp/project",
                "CODEBUDDY_FORCE_HEADLESS_BUNDLE": None,
                "CODEBUDDY_SESSION_KIND": None,
            },
            ancestor_cmd=self._fake_codebuddy(),
            ancestor_args=["--print", "-p"],
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertNotIn("_raw_stdout", result, f"unparsable output: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertIn("updatedToolOutput", hso,
                      "headless CLI must replace the tool result even "
                      "without a controlling terminal")
        self.assertEqual(hso["updatedToolOutput"]["stdout"], "x" * 20)
        self.assertNotIn("additionalContext", hso,
                         "CLI replacement must not append the same payload")
        # The CLI path still runs the compressor: exactly one unified
        # entry-point invocation (the one-subprocess contract).
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

    @unittest.skipIf(os.name == "nt", "process ancestry walk is POSIX-only")
    def test_workbuddy_bg_session_uses_updated_tool_output(self):
        """First-class background session (``codebuddy --bg``).

        The Daemon Mode reference documents the background session as a
        first-class CLI task: the CLI forks it as ``--print -y`` and
        declares CODEBUDDY_SESSION_KIND=bg, which the hook inherits. The
        host must still be classified as a standalone CLI — the compressed
        payload must replace the tool result and the compressor must run —
        even though the session kind is ``bg`` and there is no TTY.
        """
        large_payload = _make_large_json_payload()
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="workbuddy",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
            extra_env={
                "CODEBUDDY_PROJECT_DIR": "/tmp/project",
                "CODEBUDDY_FORCE_HEADLESS_BUNDLE": None,
                "CODEBUDDY_SESSION_KIND": "bg",
            },
            ancestor_cmd=self._fake_codebuddy(),
            ancestor_args=["--print", "-y"],
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertNotIn("_raw_stdout", result, f"unparsable output: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertIn("updatedToolOutput", hso,
                      "bg session must replace the tool result even though "
                      "CODEBUDDY_SESSION_KIND=bg and there is no TTY")
        self.assertEqual(hso["updatedToolOutput"]["stdout"], "x" * 20)
        self.assertNotIn("additionalContext", hso,
                         "CLI replacement must not append the same payload")
        # The CLI path still runs the compressor: exactly one unified
        # entry-point invocation (the one-subprocess contract).
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

    @unittest.skipIf(os.name == "nt" or pty is None,
                     "interactive-shape test needs a POSIX pty")
    def test_workbuddy_web_ui_serve_uses_updated_tool_output(self):
        """User-started ``codebuddy --serve`` Web UI is a standalone CLI.

        The official Web UI reference documents users launching
        ``codebuddy --serve --port <port>`` directly; the CLI Hooks
        contract honors ``updatedToolOutput`` in that host, so the serve
        argv shape must NOT be treated as a spawned sidecar. The
        resident daemon with an identical argv shape is separated by the
        daemon session kind (covered separately). With no launcher
        marker, no daemon kind and no hosted sidecar flag, the host is a
        standalone CLI and the compressed payload replaces the result.
        """
        large_payload = _make_large_json_payload()
        env = self._pty_env({
            "CODEBUDDY_PROJECT_DIR": "/tmp/project",
            "CODEBUDDY_FORCE_HEADLESS_BUNDLE": None,
            "CODEBUDDY_SESSION_KIND": None,
        })
        result = _run_hook_in_pty(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            env,
            [self._fake_codebuddy(), "--serve",
             sys.executable, _hook_script_path()],
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertNotIn("_raw_stdout", result, f"unparsable output: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertIn("updatedToolOutput", hso,
                      "user-started serve (Web UI) must receive the CLI "
                      "replacement path")
        self.assertEqual(hso["updatedToolOutput"]["stdout"], "x" * 20)
        self.assertNotIn("additionalContext", hso,
                         "CLI replacement must not append the same payload")
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

    @unittest.skipIf(os.name == "nt", "process ancestry walk is POSIX-only")
    def test_workbuddy_daemon_worker_skips_replacement(self):
        """Resident daemon worker: documented session kind, ``--serve`` argv.

        ``daemon start`` forks the resident child with ``--serve``
        prepended (Daemon Mode reference), so argv alone cannot separate
        the daemon from a user-started Web UI; the documented
        ``CODEBUDDY_SESSION_KIND=daemon`` worker-type variable is the
        contract-backed discriminator and must classify the host as
        non-CLI. Compression is disabled: Core is consulted once and
        returns a passthrough.
        """
        large_payload = _make_large_json_payload()
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="workbuddy",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
            extra_env={
                "CODEBUDDY_PROJECT_DIR": "/tmp/project",
                "CODEBUDDY_FORCE_HEADLESS_BUNDLE": None,
                "CODEBUDDY_SESSION_KIND": "daemon",
            },
            ancestor_cmd=self._fake_codebuddy(),
            ancestor_args=["--serve"],
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertNotIn("updatedToolOutput", hso,
                         "daemon workers must not receive the CLI-only "
                         "field despite a CLI ancestor with --serve")
        self.assertNotIn("additionalContext", hso)
        self.assertEqual(result, {},
                         "daemon workbuddy hosts pass the result through")
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"],
                         "exactly one Core passthrough; no compression applied")

    def test_workbuddy_ide_host_skips_replacement(self):
        """IDE host: CODEBUDDY_PROJECT_DIR set, no ``codebuddy`` ancestor.

        The IDE Hooks reference lists CODEBUDDY_PROJECT_DIR among the
        environment variables available to IDE hook scripts as well, so
        the variable alone must not route the host to the CLI-only
        updatedToolOutput path. The IDE PostToolUse contract documents
        only the additive additionalContext, which keeps the original
        tool result, so compressing through it would grow the context:
        the hook fails open and passes the result through unchanged.
        """
        large_payload = _make_large_json_payload()
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="workbuddy",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
            extra_env={
                "CODEBUDDY_PROJECT_DIR": "/tmp/project",
                "CODEBUDDY_FORCE_HEADLESS_BUNDLE": None,
            },
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertNotIn("updatedToolOutput", hso,
                         "IDE hosts must not receive the CLI-only field")
        self.assertNotIn("additionalContext", hso,
                         "compressed payload must not be appended beside "
                         "the original result on non-CLI hosts")
        self.assertEqual(result, {},
                         "Non-CLI workbuddy hosts pass the result through")
        # Non-CLI hosts declare no replacement capability: Core is
        # consulted once and returns a passthrough without running the
        # compression pipeline.
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"],
                         "exactly one Core passthrough; no compression applied")

    @unittest.skipIf(os.name == "nt", "process ancestry walk is POSIX-only")
    def test_workbuddy_desktop_sidecar_host_skips_replacement(self):
        """WorkBuddy desktop: CLI sidecar ancestry + host launcher env.

        WorkBuddy desktop runs its agent inside an embedded headless
        CodeBuddy Code bundle: the host spawns ``cbc`` for the sidecar
        and prewarm processes with CODEBUDDY_FORCE_HEADLESS_BUNDLE=1
        (documented in the published CLI package's bin/codebuddy entry),
        and the hook executor merges the bundle's process environment
        into the hook environment. The hook's ancestor chain therefore
        really contains the CLI binary on the desktop host — ancestry
        alone would misroute it. The launcher variable must classify the
        host as non-CLI; compression is disabled.
        """
        large_payload = _make_large_json_payload()
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": large_payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="workbuddy",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
            extra_env={
                "CODEBUDDY_PROJECT_DIR": "/tmp/project",
                "CODEBUDDY_FORCE_HEADLESS_BUNDLE": "1",
            },
            ancestor_cmd=self._fake_codebuddy(),
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertNotIn("updatedToolOutput", hso,
                         "desktop host must not receive the CLI-only field "
                         "despite CLI ancestry in its process tree")
        self.assertNotIn("additionalContext", hso)
        self.assertEqual(result, {},
                         "desktop workbuddy hosts pass the result through")
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"],
                         "exactly one Core passthrough; no compression applied")

    def test_workbuddy_non_cli_host_keeps_env_attribution(self):
        """Non-CLI hosts still get genuinely additive env attribution."""
        payload = {
            "stdout": "x" * 500,
            "stderr": "bash: foo: command not found",
            "exit_code": 127,
        }
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": payload,
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="workbuddy",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
            extra_env={
                "CODEBUDDY_PROJECT_DIR": "/tmp/project",
                "CODEBUDDY_FORCE_HEADLESS_BUNDLE": None,
            },
        )

        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        hso = result.get("hookSpecificOutput", {})
        self.assertNotIn("updatedToolOutput", hso)
        context = hso.get("additionalContext", "")
        self.assertIn("[tokenless:env]", context,
                      "environment attribution is genuinely additive and "
                      "supported by every workbuddy host")
        # The compressed payload itself must not be appended beside the
        # original result on hosts without a replacement contract.
        self.assertNotIn("x" * 20, context)
        # Attribution is owned by the PostTool service: the hook declares
        # no replacement capability, Core's diagnosis is still delivered,
        # and the compression pipeline never runs.
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"],
                         "exactly one Core passthrough; no compression applied")


@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestSingleSubprocess(unittest.TestCase):
    """One Tokenless subprocess per hook invocation (roadmap §5.6).

    TOON selection and its 500-char gate live behind the entry point now
    (see the Rust entry tests, including the non-BMP code-point cases);
    what the hook owes the contract is that everything happens in a single
    `tokenless compress` spawn.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
        self.mock_bin = _create_mock_tokenless(self.tmpdir, "compress")
        self.mock_claude = _create_mock_claude(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.isolated_home, ignore_errors=True)

    def test_compressible_payload_spawns_exactly_once(self):
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": _make_large_json_payload(1000),
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertIn("updatedToolOutput", result.get("hookSpecificOutput", {}))
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"],
                         "exactly one tokenless subprocess per invocation")

    def test_small_payload_is_gated_by_core(self):
        result = _run_hook(
            {
                "tool_name": "Bash",
                "tool_response": {"stdout": "short", "exit_code": 0},
                "session_id": "s",
                "tool_use_id": "t",
            },
            agent_id="claude-code",
            mock_tokenless_path=self.mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertNotIn("_subprocess_error", result,
                         f"Hook subprocess failed: {result}")
        self.assertEqual(result, {})
        self.assertEqual(_spawn_log_lines(self.mock_bin), ["compress"])

@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestWorkBuddyCliDetection(unittest.TestCase):
    """Unit tests for the CodeBuddy Code CLI host discriminator."""

    @staticmethod
    def _hook() -> types.ModuleType:
        """Load the workbuddy adapter that owns the CLI discriminator.

        The host-adapter split moved the discriminator out of the shared
        post_tool entrypoint into ``workbuddy/hook_adapter.py``; the shared
        hooks directory stays on sys.path because the adapter imports
        ``hook_utils`` and ``result_utils`` from there.
        """
        adapters_dir = os.path.normpath(os.path.join(
            os.path.dirname(__file__), os.pardir, "adapters", "tokenless",
        ))
        sys.path.insert(0, os.path.join(adapters_dir, "common", "hooks"))
        try:
            loader = importlib.machinery.SourceFileLoader(
                "workbuddy_hook_adapter_under_test",
                os.path.join(adapters_dir, "workbuddy", "hook_adapter.py"),
            )
            spec = importlib.util.spec_from_loader(
                "workbuddy_hook_adapter_under_test", loader
            )
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            sys.path.pop(0)
        return module

    def test_cli_argv_shapes_match(self):
        m = self._hook()
        # The published CLI package registers three bin entries pointing
        # at the same entry script: codebuddy, codebuddy-code and cbc.
        for argv in (
            ["codebuddy"],
            ["codebuddy-code"],
            ["cbc"],
            ["/usr/local/bin/codebuddy", "--debug"],
            ["/bin/sh", "/tmp/hooks/codebuddy", "python3", "hook.py"],
            ["python3", "/opt/codebuddy-cli/codebuddy"],
            ["node", "/usr/lib/node_modules/@tencent-ai/codebuddy-code/bin/codebuddy"],
        ):
            self.assertTrue(m._argv_is_codebuddy_cli(argv), argv)

    def test_non_cli_argv_shapes_do_not_match(self):
        m = self._hook()
        for argv in (
            [],
            ["bash", "-c", "codebuddy"],
            ["/opt/codebuddy-ide/bin/codebuddy-ide"],
            ["vim", "codebuddy-notes.md"],
        ):
            self.assertFalse(m._argv_is_codebuddy_cli(argv), argv)

    def _cli_procs(self):
        """A standalone-CLI-shaped ancestor tree: argv lists."""
        return [
            ["/bin/bash", "-c", "python3 compress_response_hook.py"],
            ["/usr/local/bin/codebuddy"],
            ["/bin/bash", "-lc", "codebuddy"],
        ]

    def test_host_launcher_env_disables_cli_detection(self):
        """CODEBUDDY_FORCE_HEADLESS_BUNDLE marks a WorkBuddy-host spawn.

        The desktop host sets it before spawning the headless bundle and
        the hook inherits it, so even a CLI-shaped ancestor chain must
        not select the CLI-only replacement path. Values follow the
        official entry script's parsing: 1 / true (any case) count,
        anything else is ignored.
        """
        m = self._hook()
        for value in ("1", "true", "TRUE", "True"):
            with mock.patch.object(m, "_ancestor_procs",
                                   return_value=iter(self._cli_procs())):
                with mock.patch.dict(os.environ,
                                     {"CODEBUDDY_FORCE_HEADLESS_BUNDLE": value,
                                      "CODEBUDDY_SESSION_KIND": ""}):
                    self.assertFalse(m._workbuddy_cli_host(), value)
        for value in ("0", "yes", "disabled", ""):
            with mock.patch.object(m, "_ancestor_procs",
                                   return_value=iter(self._cli_procs())):
                with mock.patch.dict(os.environ,
                                     {"CODEBUDDY_FORCE_HEADLESS_BUNDLE": value,
                                      "CODEBUDDY_SESSION_KIND": ""}):
                    self.assertTrue(m._workbuddy_cli_host(), value)

    def test_session_kind_daemon_disables_cli_detection(self):
        """CODEBUDDY_SESSION_KIND=daemon marks the resident daemon worker.

        The official Daemon Mode reference documents the session kind as
        the worker type (interactive / bg / daemon), and the hook
        inherits it from the daemon child that ``daemon start`` forks
        with ``--serve`` prepended. The kind is the contract-backed
        signal separating the daemon from a user-started ``--serve``
        Web UI session, so it must route a CLI-shaped ancestor to the
        non-CLI path; every other value (interactive / bg / teammate /
        unset, any case) belongs to the standalone CLI's own sessions
        and never disables detection.
        """
        m = self._hook()
        for kind in ("daemon", "Daemon", "DAEMON", " daemon "):
            with mock.patch.object(m, "_ancestor_procs",
                                   return_value=iter(self._cli_procs())):
                with mock.patch.dict(os.environ,
                                     {"CODEBUDDY_FORCE_HEADLESS_BUNDLE": "",
                                      "CODEBUDDY_SESSION_KIND": kind}):
                    self.assertFalse(m._workbuddy_cli_host(), kind)
        for kind in ("interactive", "bg", "teammate", "BG", ""):
            with mock.patch.object(m, "_ancestor_procs",
                                   return_value=iter(self._cli_procs())):
                with mock.patch.dict(os.environ,
                                     {"CODEBUDDY_FORCE_HEADLESS_BUNDLE": "",
                                      "CODEBUDDY_SESSION_KIND": kind}):
                    self.assertTrue(m._workbuddy_cli_host(), kind)

    def test_bg_session_kind_is_standalone_cli(self):
        """A real ``codebuddy --bg`` background session is a standalone CLI.

        Reproduces the documented background-session shape: the CLI forks
        the task as ``--print -y`` and declares CODEBUDDY_SESSION_KIND=bg,
        which the hook inherits. The host must still be classified as a
        standalone CLI (the Hooks contract honors updatedToolOutput there),
        whether detected by the bg argv flag or by the declared kind.
        """
        m = self._hook()
        bg_tree = [
            ["/bin/bash", "-c", "python3 compress_response_hook.py"],
            ["/usr/local/bin/codebuddy", "--print", "-y", "--name", "task"],
        ]
        for kind in ("bg", "BG", ""):
            with mock.patch.object(m, "_ancestor_procs",
                                   return_value=iter(bg_tree)):
                with mock.patch.dict(os.environ,
                                     {"CODEBUDDY_FORCE_HEADLESS_BUNDLE": "",
                                      "CODEBUDDY_SESSION_KIND": kind}):
                    self.assertTrue(m._workbuddy_cli_host(), kind)

    def test_hosted_argv_shapes_disable_cli_detection(self):
        """Hosted sidecar flags predate the launcher marker and must win.

        Artifacts before 2.136.0 carry no CODEBUDDY_FORCE_HEADLESS_BUNDLE
        but already ship the hosted prewarm and team-sidecar modes, so a
        CLI ancestor with one of these flags stays non-CLI even though a
        bare CLI ancestor would be treated as standalone. ``--serve`` is
        deliberately absent: the Web UI reference documents users
        starting ``codebuddy --serve`` directly (standalone CLI); the
        daemon child with the same argv is excluded by the session kind.
        """
        m = self._hook()
        for flag in ("--prewarm", "--prewarm-force", "--teammate-mode"):
            tree = [
                ["/bin/bash", "-c", "python3 compress_response_hook.py"],
                ["/usr/local/bin/codebuddy", flag, "--team-name", "t"],
            ]
            with mock.patch.object(m, "_ancestor_procs",
                                   return_value=iter(tree)):
                with mock.patch.dict(os.environ,
                                     {"CODEBUDDY_FORCE_HEADLESS_BUNDLE": "",
                                      "CODEBUDDY_SESSION_KIND": ""}):
                    self.assertFalse(m._workbuddy_cli_host(), flag)

    def test_serve_argv_without_daemon_kind_is_standalone_cli(self):
        """``--serve`` alone is the user-started Web UI, not a sidecar."""
        m = self._hook()
        tree = [
            ["/bin/bash", "-c", "python3 compress_response_hook.py"],
            ["/usr/local/bin/codebuddy", "--serve", "--port", "7890"],
        ]
        for kind in ("interactive", ""):
            with mock.patch.object(m, "_ancestor_procs",
                                   return_value=iter(tree)):
                with mock.patch.dict(os.environ,
                                     {"CODEBUDDY_FORCE_HEADLESS_BUNDLE": "",
                                      "CODEBUDDY_SESSION_KIND": kind}):
                    self.assertTrue(m._workbuddy_cli_host(), kind)

    def test_env_var_alone_does_not_select_cli(self):
        """CODEBUDDY_PROJECT_DIR also exists on IDE hosts (IDE Hooks
        reference), so it must not select the CLI-only replacement path."""
        m = self._hook()
        ide_tree = [["/usr/bin/codebuddy-ide", "--project", "/tmp/p"]]
        with mock.patch.object(m, "_ancestor_procs",
                               return_value=iter(ide_tree)):
            with mock.patch.dict(os.environ,
                                 {"CODEBUDDY_PROJECT_DIR": "/tmp/p",
                                  "CODEBUDDY_FORCE_HEADLESS_BUNDLE": "",
                                  "CODEBUDDY_SESSION_KIND": ""}):
                self.assertFalse(m._workbuddy_cli_host())

    def test_headless_cli_ancestor_selects_cli(self):
        """A supported headless CLI shape is standalone even without a TTY.

        The Headless Mode documents ``codebuddy -p`` / ``--print`` for
        CI/CD, automation scripts and stdin pipelines — processes that
        legitimately own no controlling terminal — and the CLI Hooks
        contract still honors ``updatedToolOutput`` there. Such an
        ancestor carries no hosted marker, no hosted session kind and no
        hosted sidecar flag, so it must be classified as a standalone
        CLI; a controlling terminal is not required.
        """
        m = self._hook()
        env = {"CODEBUDDY_FORCE_HEADLESS_BUNDLE": "",
               "CODEBUDDY_SESSION_KIND": ""}
        for argv in (
            ["codebuddy", "-p", "fix the build"],
            ["codebuddy", "--print", "--output-format", "json"],
            ["cbc", "-p", "--resume", "abc123"],
            ["/usr/local/bin/codebuddy", "--acp"],
            ["codebuddy", "daemon", "start"],
            ["codebuddy", "--bg", "run the tests"],
        ):
            tree = [
                ["/bin/bash", "-c", "python3 compress_response_hook.py"],
                argv,
            ]
            with mock.patch.object(m, "_ancestor_procs",
                                   return_value=iter(tree)):
                with mock.patch.dict(os.environ, env):
                    self.assertTrue(m._workbuddy_cli_host(), argv)

    def test_cli_ancestor_selects_cli(self):
        m = self._hook()
        with mock.patch.object(m, "_ancestor_procs",
                               return_value=iter(self._cli_procs())):
            with mock.patch.dict(os.environ,
                                 {"CODEBUDDY_FORCE_HEADLESS_BUNDLE": "",
                                  "CODEBUDDY_SESSION_KIND": ""}):
                self.assertTrue(m._workbuddy_cli_host())

@unittest.skipIf(_needs_py39, "hook_utils requires Python 3.9+")
class TestStructuredMcpAndHostContracts(unittest.TestCase):
    """Verify per-host MCP block wrapping, multimodal pass-through, and Qoder/QwenWork contracts."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp()
        self.isolated_home = tempfile.mkdtemp(prefix="test_hook_home_")
        self.mock_claude = _create_mock_claude(self.tmpdir, "2.1.352")
        self.adapters_dir = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "adapters", "tokenless")
        )

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        shutil.rmtree(self.isolated_home, ignore_errors=True)

    def _canned_mock(self, output: str, name: str = "default") -> str:
        mock_dir = tempfile.mkdtemp(prefix=f"{name}_", dir=self.tmpdir)
        path = os.path.join(mock_dir, "tokenless")
        req_path = os.path.join(mock_dir, "request.json")
        shutil.copy(self.mock_claude, os.path.join(mock_dir, "claude"))
        script = textwrap.dedent(f"""\
            #!/usr/bin/env python3
            import json, sys
            if sys.argv[1:] == ["compress"]:
                req = json.load(sys.stdin)
                with open({req_path!r}, "w") as f:
                    json.dump(req, f)
                print(json.dumps({{
                    "protocol_version": 2,
                    "operation": "post_tool",
                    "result": {{"disposition": "applied", "output": {output!r}}},
                }}))
                sys.exit(0)
            sys.exit(1)
        """)
        with open(path, "w") as f:
            f.write(script)
        os.chmod(path, 0o755)
        return path

    def test_adapters_use_python39_compatible_syntax(self) -> None:
        for host in ("claude-code", "qoder", "qwenwork"):
            source_path = os.path.join(self.adapters_dir, host, "hook_adapter.py")
            with open(source_path, encoding="utf-8") as f:
                source = f.read()
            tree = ast.parse(source, filename=source_path, feature_version=(3, 9))
            self.assertTrue(
                any(
                    isinstance(node, ast.ImportFrom)
                    and node.module == "__future__"
                    and any(alias.name == "annotations" for alias in node.names)
                    for node in tree.body
                ),
                host,
            )

    def test_mcp_bare_notice_wrapping_across_hosts(self) -> None:
        notice = "8 of 40 records omitted. If needed, run in shell: tokenless retrieve 0123456789abcdef01234567"
        blocks = [{"type": "text", "text": f"entry {i}: payload_{i}"} for i in range(40)]
        reduced = blocks[:32] + [notice]
        mock_bin = self._canned_mock(json.dumps(reduced, separators=(",", ":")))

        for agent_id, expect_newline, expect_suppress in (
            ("claude-code", False, True),
            ("qoder-cli", True, False),
            ("qwenwork", True, False),
        ):
            with self.subTest(agent_id=agent_id):
                res = _run_hook(
                    {"tool_name": "mcp__demo__list", "tool_response": blocks},
                    agent_id=agent_id,
                    mock_tokenless_path=mock_bin,
                    isolated_home=self.isolated_home,
                )
                self.assertEqual("suppressOutput" in res, expect_suppress)
                updated = res["hookSpecificOutput"]["updatedToolOutput"]
                self.assertIsInstance(updated, list)
                self.assertEqual(len(updated), 33)
                self.assertTrue(all(isinstance(item, dict) for item in updated))
                expected_notice = ("\n" + notice) if expect_newline else notice
                self.assertEqual(updated[-1], {"type": "text", "text": expected_notice})

        # Do not prepend a second newline when the previous block already ends with one.
        trailing_blocks = [{"type": "text", "text": f"entry {i}: payload_{i}\n"} for i in range(40)]
        trailing_mock = self._canned_mock(
            json.dumps(trailing_blocks[:32] + [notice], separators=(",", ":")),
            name="tokenless_nl",
        )
        for agent_id in ("qoder-cli", "qwenwork"):
            with self.subTest(trailing_newline=agent_id):
                res = _run_hook(
                    {"tool_name": "mcp__demo__list", "tool_response": trailing_blocks},
                    agent_id=agent_id,
                    mock_tokenless_path=trailing_mock,
                    isolated_home=self.isolated_home,
                )
                updated = res["hookSpecificOutput"]["updatedToolOutput"]
                self.assertEqual(updated[-1], {"type": "text", "text": notice})

    def test_mcp_wrapping_rejects_visible_text_inflation(self) -> None:
        notice = "8 of 40 records omitted. If needed, run in shell: tokenless retrieve 0123456789abcdef01234567"
        tiny_blocks = [{"type": "text", "text": "x"} for _ in range(40)]
        mock_bin = self._canned_mock(
            json.dumps(tiny_blocks[:32] + [notice], separators=(",", ":")),
            name="tokenless_tiny",
        )
        for agent_id in ("claude-code", "qoder-cli", "qwenwork"):
            with self.subTest(agent_id=agent_id):
                res = _run_hook(
                    {"tool_name": "mcp__demo__tiny", "tool_response": tiny_blocks},
                    agent_id=agent_id,
                    mock_tokenless_path=mock_bin,
                    isolated_home=self.isolated_home,
                )
                self.assertEqual(res, {})

    def test_mcp_dict_content_wraps_notice_and_keeps_structured_savings(self) -> None:
        notice = "8 of 40 records omitted. If needed, run in shell: tokenless retrieve 0123456789abcdef01234567"
        blocks = [{"type": "text", "text": f"entry {i}: payload_{i}"} for i in range(40)]
        envelope = {"content": blocks}
        mock_bin = self._canned_mock(
            json.dumps({"content": blocks[:32] + [notice]}, separators=(",", ":")),
            name="tokenless_dict",
        )
        for agent_id, expect_str, expect_nl in (
            ("claude-code", False, False),
            ("qoder-cli", True, True),
            ("qwenwork", False, True),
        ):
            with self.subTest(agent_id=agent_id):
                res = _run_hook(
                    {"tool_name": "mcp__demo__wrapped", "tool_response": envelope},
                    agent_id=agent_id,
                    mock_tokenless_path=mock_bin,
                    isolated_home=self.isolated_home,
                )
                updated = res["hookSpecificOutput"]["updatedToolOutput"]
                if expect_str:
                    self.assertIsInstance(updated, str)
                    parsed = json.loads(updated)
                else:
                    parsed = updated
                self.assertEqual(
                    parsed["content"][-1],
                    {"type": "text", "text": ("\n" + notice) if expect_nl else notice},
                )

        # Compressing structuredContent while leaving content unchanged must still apply.
        with_struct = {
            "content": [{"type": "text", "text": "ok"}],
            "structuredContent": {"items": [{"k": "value " * 30} for _ in range(10)]},
        }
        struct_mock = self._canned_mock(
            json.dumps(
                {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"items": []}},
                separators=(",", ":"),
            ),
            name="tokenless_struct",
        )
        res = _run_hook(
            {"tool_name": "mcp__demo__struct", "tool_response": with_struct},
            agent_id="claude-code",
            mock_tokenless_path=struct_mock,
            isolated_home=self.isolated_home,
        )
        self.assertEqual(
            res["hookSpecificOutput"]["updatedToolOutput"],
            {"content": [{"type": "text", "text": "ok"}], "structuredContent": {"items": []}},
        )

    def test_multimodal_mcp_passes_through_without_replacement(self) -> None:
        force_bin = _create_mock_tokenless(self.tmpdir, "force-applied")
        payloads = (
            [
                {"type": "text", "text": "caption " * 40},
                {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"},
            ],
            [
                {"type": "text", "text": "caption " * 40},
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="},
                },
            ],
        )
        for agent_id in ("claude-code", "qoder-cli", "qwenwork"):
            for idx, blocks in enumerate(payloads):
                with self.subTest(agent_id=agent_id, variant=idx):
                    warnings: list[str] = []
                    res = _run_hook(
                        {"tool_name": "mcp__media__shot", "tool_response": blocks},
                        agent_id=agent_id,
                        mock_tokenless_path=force_bin,
                        isolated_home=self.isolated_home,
                        stderr_sink=warnings,
                    )
                    self.assertEqual(res, {})
                    self.assertNotIn("2.1.121", "".join(warnings))

    def test_qoder_mcp_call_resolution_and_telemetry_skip(self) -> None:
        mock_bin = _create_mock_tokenless(self.tmpdir, "no-savings")
        cases = (
            (
                {
                    "tool_name": "mcp_call",
                    "mcp_context": {"server_name": "docs", "tool_name": "search"},
                    "tool_input": {"toolName": "fallback_name"},
                    "tool_response": [{"type": "text", "text": "result"}],
                },
                "mcp__docs__search",
            ),
            (
                {
                    "tool_name": "mcp_call",
                    "mcp_context": {"tool_name": "bare_tool"},
                    "tool_response": [{"type": "text", "text": "result"}],
                },
                "mcp__bare_tool",
            ),
            (
                {
                    "tool_name": "mcp_call",
                    "mcp_context": {"tool_name": "read_file"},
                    "tool_response": [{"type": "text", "text": "result"}],
                },
                "mcp__read_file",
            ),
            (
                {
                    "tool_name": "mcp_call",
                    "mcp_context": {"tool_name": "exec"},
                    "tool_response": [{"type": "text", "text": "result"}],
                },
                "mcp__exec",
            ),
            (
                {
                    "tool_name": "mcp_call",
                    "mcp_context": {"tool_name": "run_command"},
                    "tool_response": [{"type": "text", "text": "result"}],
                },
                "mcp__run_command",
            ),
            (
                {
                    "tool_name": "mcp_call",
                    "tool_input": {"toolName": "mcp__srv__lazy"},
                    "tool_response": [{"type": "text", "text": "result"}],
                },
                "mcp__srv__lazy",
            ),
            (
                {
                    "tool_name": "mcp_call",
                    "tool_input": {"toolName": "read_file"},
                    "tool_response": [{"type": "text", "text": "result"}],
                },
                "mcp__read_file",
            ),
            (
                {
                    "tool_name": "mcp_call",
                    "tool_input": {"serverName": "fs", "toolName": "exec"},
                    "tool_response": [{"type": "text", "text": "result"}],
                },
                "mcp__fs__exec",
            ),
        )
        for idx, (payload, expected_name) in enumerate(cases):
            with self.subTest(case=idx, expected=expected_name):
                _run_hook(
                    payload,
                    agent_id="qoder-cli",
                    mock_tokenless_path=mock_bin,
                    isolated_home=self.isolated_home,
                )
                with open(os.path.join(self.tmpdir, "request.json")) as f:
                    req = json.load(f)
                self.assertEqual(req["tool_name"], expected_name)
                self.assertEqual(req["content_origin"], "api_response")

        # Telemetry-only lazy MCP callbacks must skip across mcp_list, mcp_get, and mcp_call.
        for tool_name, op in (
            ("mcp_list", "list"),
            ("mcp_get", "get"),
            ("mcp_call", "call"),
        ):
            with self.subTest(telemetry_tool=tool_name):
                telemetry_dir = tempfile.mkdtemp(
                    prefix=f"telemetry_{tool_name}_", dir=self.tmpdir
                )
                telemetry_bin = _create_mock_tokenless(telemetry_dir, "compress")
                res = _run_hook(
                    {
                        "tool_name": tool_name,
                        "tool_input": {"toolName": "mcp__srv__missing"},
                        "tool_response": {
                            "mcp_operation": op,
                            "mcp_invocation_path": "lazy",
                            "mcp_dispatch_success": False,
                        },
                    },
                    agent_id="qoder-cli",
                    mock_tokenless_path=telemetry_bin,
                    isolated_home=self.isolated_home,
                )
                self.assertEqual(res, {})
                self.assertEqual(_spawn_log_lines(telemetry_bin), [])

    def test_qoder_powershell_formats_plain_text_and_fails_open(self) -> None:
        mock_bin = _create_mock_tokenless(self.tmpdir, "compress")
        stdout = "line\n" * 100
        res = _run_hook(
            {
                "tool_name": "PowerShell",
                "tool_response": {
                    "stdout": stdout,
                    "stderr": "warn",
                    "exitCode": 0,
                    "interrupted": False,
                    "isImage": False,
                    "returnCodeInterpretation": "Files differ",
                },
            },
            agent_id="qoder-cli",
            mock_tokenless_path=mock_bin,
            isolated_home=self.isolated_home,
        )
        self.assertNotIn("suppressOutput", res)
        self.assertEqual(
            res["hookSpecificOutput"]["updatedToolOutput"],
            f"stdout:\n{stdout[:20]}\nstderr:\nwarn\nFiles differ",
        )

        # Persisted, nonzero-exit (including recognized aliases, nested process,
        # and top-level payload metadata), diagnostic, backgrounded, or
        # error-flagged PowerShell output must fail open rather than dropping
        # host facts.
        request_path = os.path.join(self.tmpdir, "request.json")
        fail_open_cases = (
            ({}, {"persistedOutput": {"path": "C:/tmp/out.txt"}}),
            ({}, {"persistedOutputPath": "C:/tmp/out.txt", "persistedOutputSize": 99999}),
            ({}, {"backgroundTaskId": "bg-1"}),
            ({}, {"exitCode": 1}),
            ({}, {"exit_code": 2}),
            ({}, {"returncode": 1}),
            ({}, {"return_code": 1}),
            ({}, {"process": {"exitCode": 1}}),
            ({}, {"exitCode": 0, "returncode": 1}),
            ({}, {"exitCode": False}),
            ({"returncode": 1}, {}),
            ({"status": "error"}, {}),
            ({}, {"exitCode": 1, "errorMessage": "permission denied detail"}),
            ({}, {"errorMessage": "permission denied detail"}),
            ({}, {"staleReadFileStateHint": "file.py changed"}),
            ({}, {"interrupted": True}),
            ({}, {"timedOut": True}),
            ({}, {"isError": True}),
            ({}, {"signal": "SIGTERM"}),
        )
        for top_extra, env_extra in fail_open_cases:
            with self.subTest(top=top_extra, env=env_extra):
                if os.path.exists(request_path):
                    os.remove(request_path)
                skipped = _run_hook(
                    {
                        "tool_name": "PowerShell",
                        **top_extra,
                        "tool_response": {"stdout": stdout, "stderr": "", **env_extra},
                    },
                    agent_id="qoder-cli",
                    mock_tokenless_path=mock_bin,
                    isolated_home=self.isolated_home,
                )
                with open(request_path) as captured:
                    self.assertFalse(json.load(captured)["capabilities"]["replace_output"])
                self.assertEqual(skipped, {})

    def test_write_and_edit_are_skipped_and_matcher_excludes_them(self) -> None:
        hooks_path = os.path.join(self.adapters_dir, "claude-code", "hooks", "hooks.json")
        with open(hooks_path, encoding="utf-8") as f:
            matcher = json.load(f)["hooks"]["PostToolUse"][0]["matcher"]
        for tool in ("Write", "Edit", "Read", "Glob", "NotebookRead"):
            self.assertIsNone(re.match(matcher, tool), tool)
        self.assertIsNotNone(re.match(matcher, "Bash"))
        self.assertIsNotNone(re.match(matcher, "mcp__demo__write"))

        mock_bin = _create_mock_tokenless(self.tmpdir, "no-savings")
        for agent_id in ("claude-code", "qoder-cli", "qwenwork"):
            for tool in ("Write", "Edit"):
                with self.subTest(agent_id=agent_id, tool=tool):
                    res = _run_hook(
                        {"tool_name": tool, "tool_response": {"filePath": "/tmp/a.py", "content": "x" * 400}},
                        agent_id=agent_id,
                        mock_tokenless_path=mock_bin,
                        isolated_home=self.isolated_home,
                    )
                    self.assertEqual(res, {})
                    with open(os.path.join(self.tmpdir, "request.json")) as f:
                        self.assertEqual(json.load(f)["content_origin"], "file_content")

        manifest_path = os.path.join(self.adapters_dir, "manifest.json.in")
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(
            manifest["targets"]["qwenwork"]["compatibleVersions"],
            "1.2.5 || 1.3.2 || 2.6.2",
        )


if __name__ == "__main__":
    unittest.main()
